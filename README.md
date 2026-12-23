# OthelloRingMaster

> **WARNING -- CPU hardware risk on Intel 13th/14th-gen K/KF/KS ("Raptor Lake") chips.**
> This solver's normal workload is a sustained, multi-day, 100%-all-core compute run. On
> the reference machine this project is developed and run on (Intel Core i9-14900KF), that
> workload has caused real, confirmed hardware degradation to **two separate CPUs**, each
> replaced or in the process of being replaced under Intel warranty (case 06968815 as of
> 2026-09). This is not a bug in this code -- it is the well-documented Intel 13th/14th-gen
> "Raptor Lake" voltage-degradation issue (a microcode bug that requested excessive core
> voltage under sustained load), and this kind of long-running, all-core workload is
> exactly the stress profile that triggers and accelerates it.
>
> **Do not run this solver unattended for extended periods on a K/KF/KS-series 13th- or
> 14th-gen Intel chip without knowing this risk.** Confirm your BIOS/microcode is on
> Intel's fixed revision first, and treat any Prime95/CoreCycler rounding error or
> unexplained data-corruption Fatal from this solver (see Data-integrity checks below) as
> a possible hardware symptom, not just a software one. Non-K parts (e.g. i9-14900F) are
> not subject to the same unlocked-multiplier/enthusiast power profile and are a
> materially safer choice for this kind of sustained workload.

GPU-accelerated BFS enumeration of unique Othello (Reversi) board states by level, storing
each board in a **ring-gathered** bit layout instead of row-major -- and, as of real 6x6-scale
measurement, meaningfully smaller and at least as fast as the row-major sibling project
(`OthelloLevelBlaster`) it was built to supersede.

Each *level* corresponds to one piece placed on the board (starting from 4 pre-placed pieces).
The solver expands all legal moves from every unique board at level N, canonicalizes each
result under the 16-element D4 x color-swap symmetry group, and deduplicates to produce
the set of unique boards at level N+1. The output for each level is a **4-file ring
nested-index** per player-to-move (`CellsInUse` -> `Ring_1` -> `Ring_2` -> `Ring_3_4`) on the
store drive, written directly by the merge -- there is no flat intermediate file at any point.

This is a fresh, isolated solution, separate from the sibling `OthelloLevelBlaster` project
(a precious, actively-running production solver) -- `OthelloLevelBlaster` is never modified,
only read from as reusable raw material. A companion project,
`OthelloRingMasterCalculator`, walks a completed store backward from its deepest level to
level 0 to compute per-board win/tie/loss retrograde counts -- the actual best-move oracle
this whole storage design exists to make possible.

**Status: the 6x6 forward enumeration is complete** (finished 2026-12-13). It found
41,641,253,119,985 unique boards across levels 0-32, stored in 20.03 TB. Full per-level
results, the run's timeline and all its logs are in [`Results/6x6/`](Results/6x6/README.md).
The next step is the retrograde calculator's real 6x6 run.

## Architecture

```
Store drive (Y:)
  Level_N_black.cellsinuse.rsfzl / .ring1.rsfzl / .ring2.rsfzl / .ring34.rsfzl  ──┐
  Level_N_white.cellsinuse.rsfzl / .ring1.rsfzl / .ring2.rsfzl / .ring34.rsfzl  ──┘
         │
    GPU feeder (ping-pong buffer, one batch at a time)
    ── ring -> row-major boundary conversion on load ──
         │
    ExpandKernel (row-major move-gen/flip/canonicalize) → two-stack GPU accumulator
    ── row-major -> ring boundary conversion before scatter into the accumulator ──
    (black ↑ from 0, white ↓ from cap; accumulator is ring-ordered from the moment
    it's written, so CUB dedup/sort downstream never needs to know about row-major at all)
         │
    GpuFlushPrepare: CUB DeviceRadixSort + dedup (two independent passes)
         │
    D2H to merge-writer thread's staging buffer (one per NVMe directory)
         │
    LZ4-compress staging → in-memory pool segment (no disk I/O)
         │  [pool full: flusher pool k-way merges pool (black + white concurrently)
         │              → writer_black/white_NNNN.rsfz on D:, E:, ..., registering each
         │              real file in that drive's own file registry as it lands]
         │  [event-driven consolidation master: wakes on any flush/consolidator/iMerge
         │              completion, dispatches bounded merges of small registry-eligible
         │              writer files onto a worker pool -- shrinks what DoEndOfLevelMerge
         │              has to process]
         │  [NVMe full (a flush can't reserve): one coordinated space-relief event --
         │              gate all flushes, drain in-flight writes, and (if still full) sweep
         │              BOTH colors off D:/E: in parallel → imerge files on F: (→ Y: if F: full)]
         │
    DoEndOfLevelMerge (parallel: black thread + white thread)
      ├─ black: merge remaining pool segments + writer/imerge files, straight into
      │         Level_(N+1)_black's 4 ring files on Y: (RingNestedIndexBuilder)
      └─ white: same, for white                          (both direct to Y:, no NVMe
                                                            round-trip, no flat intermediate)
```

### Key components

- **GPU feeder** -- reads a level's boards from the store drive in batches via a ping-pong
  buffer (`RingNestedIndexStreamAll`, O(1) memory regardless of level size) and feeds the
  GPU accumulator. Two sub-passes per level: black-to-move files first, then white-to-move.
- **Ring <-> row-major boundary conversion** -- the CPU never interprets row-major bit
  structure; it only organizes (sorting, merging, grouping into the nested index, file I/O).
  All actual board manipulation is GPU-exclusive. `ExpandKernel` converts a loaded parent's
  ring-ordered bits to row-major, runs the existing row-major move-gen/flip/canonicalize
  device functions unchanged, then converts each child back to ring order before the atomic
  scatter into `d_accum` -- so the accumulator, and everything downstream of it (CUB sort,
  dedup, the merge), is ring-ordered from the very first write and never needs to know a
  row-major representation exists.
- **GPU accumulator (two-stack)** -- a single `BOARD_KEY*` array holds both players: black
  grows from index 0 upward, white grows from `capacity-1` downward. Flushed to
  merge-writer threads when VRAM is ~80% full.
- **Merge-writer threads** -- one per fast NVMe directory, same staging/pool/flush design as
  `OthelloLevelBlaster`'s own (see that project's README for the full mechanics) -- opaque
  16-byte board keys move through this whole stage without any ring-specific handling.
- **Writer-drive file registry** (`Registry.h`, v1.0.0) -- the single source of truth for
  "does this file exist, and is it currently in use," one thread-safe list per writer
  drive. Every housekeeping mechanism below (flush, background consolidation, cross-drive
  iMerge) reserves and releases real file nodes directly instead of going through any
  ticket-number or low-water-mark proxy for the same question -- see
  [Writer-drive registry redesign](#writer-drive-registry-redesign-v100) below for why.
- **Background small-file consolidation** -- a single event-driven master thread (not a
  poller) sleeps until woken by a flush, a consolidator worker, or an iMerge completing,
  then for each (writer drive, color) pair with a free consolidator-pool worker, scans the
  registry for eligible files under the size cap and dispatches a bounded merge. Files at
  or above `CONSOLIDATION_SIZE_CAP_GB` (`--max-file-size-gb`, 100GB default) are excluded
  as merge *inputs* -- not worth the merge cost once a file is already that large -- but
  the cap never constrains how large a merge's *output* can grow: two files each
  individually under the cap always merge freely, and the result then naturally excludes
  itself from future consideration once it crosses the cap on its own next examination.
  Shrinks both the file count and the total volume `DoEndOfLevelMerge` has to process, on
  top of whatever the iMerge pool itself later folds in -- both draw from the same
  registry reservation state, so they can never race the same file.
- **Intermediate merge / cascading merge** -- same fan-in-bounded (`MAX_MERGE_INPUT_FILES`)
  grouped-merge design as `OthelloLevelBlaster`. When a level's merge target is ring format
  (i.e. always, for the real per-level store), cascade's own intermediate group files become
  ring-format too, via a pull-style incremental ring reader (`RingNestedIndexPullReader`) that
  lets a k-way merge heap interleave several ring-format inputs at once -- single-round only;
  a level needing a second cascade round would require well over 12 million real input files
  for one color, never seen at this project's scale, so that case Fatals with a clear
  diagnostic rather than running an untested path.
- **End-of-level merge, writing ring format directly** -- `DoEndOfLevelMerge` opens the next
  level's 4 ring files up front and merges every remaining writer/intermediate file plus any
  in-memory pool leftovers straight into them (`KWayMergeFilesToRingIndex`,
  `RingNestedIndexBuilder`). No flat intermediate file is ever written for a level's store
  output, and no separate "convert flat to ring format" pass exists -- an earlier version of
  this project did write one, then immediately reread and rewrote it as ring format; that
  doubled the actual store I/O for zero benefit and was removed once found.
- **Drive space ledger** -- same atomic per-drive ledger design as `OthelloLevelBlaster`,
  seeded from the OS after startup cleanup with a safety buffer subtracted.

### Writer-drive registry redesign (v1.0.0)

Before v1.0.0, whether real merge backlog existed was answered indirectly: a raw,
ever-incrementing file-ticket counter compared against a separately-maintained low-water
mark. Live production debugging at level 22 of a real multi-day 6x6 solve found a real
bug in that scheme -- the two counters could drift apart under normal operation (ticket
churn included every consolidation merge *and* every empty flush attempt, which has
nothing to do with real file count), triggering a needless multi-hour cross-drive merge
that plausibly explained a real ~41-hour GPU stall. It was also the second time this
project hit the same bug *class* (two counters meant to stay in sync silently drifting
apart) -- the first was an July-2026 issue in the predecessor design.

v1.0.0 replaces every ticket/low-water-mark mechanism with one thread-safe **file
registry** per writer drive (`Registry.h`) that tracks real file identity and reservation
state directly -- "how many real files exist right now, and which are in use" is always
answered by looking at the registry itself, never derived from a counter that could
drift. Four dedicated thread pools replace the old ad-hoc thread spawning and 12-thread
polling pool:

- **Flusher pool** -- one job per color per GPU-buffer-full event; reserves a new
  registry node before writing. If it can't reserve, it drives a coordinated **space-relief
  event** (below) and retries.
- **iMerge pool** -- the cross-drive sweep: gathers unreserved files for a color across all
  NVMe drives, capped to what a medium drive currently has room for (so one sweep can't
  balloon into a many-hour merge that stalls every later flush behind the relief gate;
  anything left uncapped stays on disk for a future round), and k-way-merges (deduping
  across drives) to the medium drive, falling back to the store drive if no medium drive
  has room even for the first file. Runs as part of a space-relief event, not on a
  standalone per-color trigger.
- **Consolidator worker pool** -- runs the actual bounded merges the master thread below
  dispatches to it.
- **Consolidation master thread** -- a single event-driven thread (not a poller) that
  wakes on any flush/consolidator/iMerge completion, scans the registry for eligible
  files, and dispatches bounded consolidation work onto the consolidator pool.

**Space relief (v1.0.5)** is a single, coordinated, global event rather than an independent
per-color trigger. When a flush can't reserve, exactly one flusher thread becomes the
coordinator and: (1) **gates** every other flush (new or reserve-failed) so no write starts
mid-relief -- which stalls the GPU feeder, deliberately; (2) **drains** all in-flight writes
to zero, so the drives go quiescent and each finished flush reclaims its worst-case
over-reservation -- often enough on its own that no sweep is needed; (3) only if it's still
full, **pauses consolidation** (freeing its in-flight files), sweeps **both** colors off
every NVMe drive in parallel, and restarts consolidation. Making it one global both-color
event fixes a livelock the earlier per-color design allowed -- a flush stuck behind the
*other* color's space hog could never free enough of its own color to proceed. See
`IMergePool.h`/`.cpp` and the design memory for the full deadlock/livelock analysis.

Two background auditors (own dedicated threads, `--audit-interval-seconds` to tune) catch
drift early rather than only at the next checkpoint: a **registry-vs-disk** auditor
(WARNING-severity; size-mismatch and stuck-reservation checks, each requiring 2
consecutive passes to fire) and a **drive-space reconciliation** auditor (recomputes real
available bytes from the OS plus outstanding registry reservations every pass, correcting
the drive ledger if it disagrees -- immediately if real space is lower than expected,
after 2 passes if higher).

Mid-level checkpoints record only a tiny payload (feeder position + a last-record
cross-check + the level's cumulative counters -- no file list). On restart, every data
file across all drives is validated for an intact trailer (crash-partials are removed with
`--forcerestart`, else listed and Fatal), and every work dir's next-file index is seeded
from a disk scan so resumed writes never overwrite a pre-checkpoint file -- see
[Mid-level checkpointing](#mid-level-checkpointing) below.

## Requirements

| Component | Minimum |
|-----------|---------|
| CPU       | Any x64 -- **see the hardware warning at the top of this README before running sustained on an Intel 13th/14th-gen K/KF/KS chip** |
| OS        | Windows 10/11 x64 |
| Compiler  | Visual Studio 2026 (v180 toolset) with CUDA 13.4 -- if the CUDA installer doesn't register with VS, copy `CUDA\v13.4\extras\visual_studio_integration\MSBuildExtensions\*` into VS's `MSBuild\Microsoft\VC\v180\BuildCustomizations\` |
| GPU       | NVIDIA sm_120 (RTX 50-series, Blackwell) -- change `compute_120,sm_120` (`CodeGeneration`) in the three CUDA vcxproj files for other architectures |
| RAM       | 40 GB recommended (scales with VRAM and number of NVMe drives) |
| Fast drives | 1-4 NVMe drives for merge-writer working space |
| Intermediate drive | HDD/SATA SSD for overflow merge (F: by default) |
| Store drive | Large slow drive for level output files (Y: by default) -- real 6x6 measurements so far show meaningfully less growth per level than the row-major store format needs for the same data (see Performance below), but the run is still in progress; size generously |

## Build

Open `OthelloRingMaster.slnx` in Visual Studio 2022 and build the solution in **Release | x64**.

Outputs:
- `x64/Release/OthelloRingMaster.exe` -- main solver
- `x64/Release/OthelloRingMasterStatus.exe` -- live status client (TCP)
- `x64/Release/OthelloRingMasterCalculator.exe` -- retrograde win/tie/loss calculator
- `x64/Release/OthelloRingMasterCalculatorStatus.exe` -- calculator's live status client (TCP)
- `x64/Release/OthelloRingMasterStoreStats.exe` -- per-level CSV store statistics (read-only)
- `x64/Release/OthelloRingMasterStoreCompare.exe` -- confirms two stores hold the exact same set of boards per level, not just matching counts (read-only, no GPU/CUDA dependency)
- `x64/Release/OthelloRingMasterCalculatorCountsStats.exe` -- per-level CSV calculator counts statistics (read-only)
- `x64/Release/OthelloRingMasterLevelIndexer.exe` -- splits a level's Ring_2 and/or Ring_3_4 files into independently-decodable segments (whichever ring's real size needs it)
- `x64/Release/OthelloRingMasterBoardLookup.exe` -- interactive CLI: type in a board, get its level/player/segment file/offset

## Usage

### Solver

```
OthelloRingMaster.exe [options]

  --board-size N    Board size: 4, 6, or 8                     [default: 6]
  --drives LETTERS  Drive letters to use, e.g. DEFY             [default: DEFY]
  --store-drive L   Drive letter for NAS/store output           [default: Y]
  --store-dir PATH  Sub-path on store drive (no drive letter)   [default: \OthelloRingMaster\Store]
  --cache-dir PATH  Full path for logs and drive-bench cache    [default: C:\OthelloRingMaster\Cache]
  --port N          Stats listener TCP port                     [default: 17532]
  --compress        Compress writer/intermediate merge files as .rsfz [default]
  --compress-store-only  Compress only intermediate merge output; writer files stay .rsf
  --no-compress     Write writer/intermediate merge files as .rsf (uncompressed)
  --lz4-drives DEF  Drive letters that get LZ4 on top of varint (.rsfzl) [default: DEF]
  --memory-limit SZ Force the memory budget instead of using real free RAM (e.g. "4GB",
                    "512MB") -- testing/validation only, e.g. to force more frequent
                    merge-writer flushes at small levels. Still capped by actual free RAM.
                    Real floor: each merge-writer buffer must hold at least one full GPU
                    flush, so the limit must clear (GPU VRAM * 80%) per writer drive --
                    e.g. a 16GB-VRAM GPU with 2 fast drives needs >= ~25.6GB total to keep
                    both writers active (below that, the solver drops to a single writer
                    instead of Fataling). [default: unset, uses recommended-vs-free-RAM]
  --checkpoint-interval-hours H
                    Mid-level checkpoint interval in hours (fractional allowed, e.g.
                    0.05 for testing). <= 0 disables periodic checkpointing. [default: 5]
  --drive-space-low-gb N
                    Override the free-space threshold that triggers a cross-drive
                    iMerge -- testing/validation only, to force real iMerge activity
                    on a small real drive/level. [default: 20, DRIVE_SPACE_LOW_GB]
  --max-file-size-gb N
                    Override the consolidation-eligibility size cap -- testing/
                    validation only. Must be a comfortable multiple (5-10x) of what an
                    individual flushed file actually comes out to under whatever
                    --memory-limit is set, or nothing will ever be eligible to merge.
                    [default: 100, CONSOLIDATION_SIZE_CAP_GB]
  --audit-interval-seconds N
                    Override the interval for both background auditors (registry-vs-
                    disk, drive-space reconciliation) -- testing/validation only, to
                    observe them fire within a short run. [default: 120]
  --forcerestart    On a mid-level checkpoint restart, delete any crash-partial
                    (no-trailer) data files instead of Fatal-ing with the list.
                    Use after inspecting the listed files from a prior aborted run.
  --help            Show this help
```

Note: `--compress`/`--no-compress`/`--compress-store-only`/`--lz4-drives` only affect writer
and intermediate/cascade merge files -- a level's actual permanent store output (the 4 ring
nested-index files) is **always** written via the same delta+varint+LZ4 shaped compression
regardless of these flags, since that tier is what the ring format's own space savings depend on.

While the solver runs, query live status from another terminal:

```
OthelloRingMasterStatus.exe
OthelloRingMasterStatus.exe --consol    # per-file background-consolidation detail
OthelloRingMasterStatus.exe --checkpt   # request an immediate on-demand mid-level checkpoint
OthelloRingMasterStatus.exe --stop      # graceful shutdown
```

### Mid-level checkpointing

Every level's solve is periodically checkpointed (`--checkpoint-interval-hours`, default 5)
so a crash or restart mid-level resumes from the last checkpoint instead of re-solving the
whole level from board 0. The design rests on three ideas that keep it both cheap to take
and safe to resume:

**Durability, not immutability.** A checkpoint only needs all output produced so far to be
in *complete* files on disk, wherever they sit (fast writer drives, medium/iMerge drives,
or the store-drive fallback). It pauses the GPU feeder, drains the GPU->pool handoff,
force-flushes the in-memory pool buffers out to real files, and waits for any in-flight
flush/iMerge to finish -- then records position. No files are moved or swept, so a checkpoint
costs about what a normal flush costs. The pause is taken **in place**, synchronously, from
inside the GPU feeder's own read callback, so the store-side read stream is never closed
(v1.0.8); a real process restart is the only case that skip-decodes back to the checkpointed
position. The written `Level_NNNN_WxH_checkpoint` file is tiny: just the feeder position, a
last-record cross-check value, and the level's cumulative counters -- no file list.

**Trailer-completeness, not a file manifest.** The fast drives are a live work area
(consolidation continuously merges and deletes writer files), so pinning exact file
names/sizes is futile. On restart, every data file across all drives is validated for an
intact trailer instead (the trailer magic is written last, so its absence marks a
crash-partial write). A file with no valid trailer is crash debris: `--forcerestart` deletes
such files and resumes; without it, the run lists them and Fatals so they can be inspected
first. Only files matching this solver's own `writer_*` / `imerge_L*` naming are ever
examined -- foreign files on those drives are never touched.

**Disk-scan file indices, never a recorded value.** Because consolidation keeps running
after a checkpoint and can move pre-checkpoint boards into higher-indexed files, restart
seeds every work dir's next-file index from a scan of what's actually on disk (one past the
highest index found). Resumed writes therefore always land above every existing file and can never overwrite
a pre-checkpoint file. On restart the writer/medium/store dirs are preserved (not wiped), the
registry is rebuilt from a directory scan, and the last skip-decoded record is verified
against the checkpoint's recorded value (Fatal if the supposedly-immutable input stream
changed). A resumed level reprocesses the records between the last checkpoint and the crash,
so its running generated/written/dup counts read high, but end-of-level dedup makes the final
unique board count exact.

A checkpoint is only accepted if the level's solve step is genuinely still in progress
(this step's `_complete`/`_merging` output sentinels absent, its input `_complete` present);
otherwise the solver falls back to a full writer-dir wipe and restarts the level from board 0.
`--checkpt` requests a checkpoint immediately rather than waiting for the next interval.

**Merge-resume.** The end-of-level merge is itself crash-recoverable, and cheaply so. When the
merge starts it writes a `_merging` sentinel carrying the level's solve counters, and — crucially —
all merge inputs are made durable first (each writer's in-memory pool is flushed to real files) and
are not deleted until the whole merge commits. So if the process dies mid-merge, a restart re-runs
*only* the merge from those preserved inputs (trailer-validated, registry rebuilt from a disk scan,
solve skipped entirely) rather than re-solving the level from board 0 — turning a days-long redo of
a large level into a minutes/hours re-merge. Every stored and reported figure is identical to a
straight-through solve. (A pre-this-version zero-byte `_merging` sentinel with no stats payload
falls back to the old full re-solve.)

### Failure reporting

A multi-day run has to say why it died, on its own. The run's log file (`log_<N>x<N>_<start>.txt`
in the cache directory) is the place to look, and every way the solver can stop leaves a record in
it:

- **A deliberate stop (`Fatal`)** prints its reason on the console *and* appends it to the log as
  a `FATAL (exit code N): ...` line.
- **A native crash** (access violation, invalid handle, heap corruption, uncaught C++ exception,
  `abort()`, C runtime invalid-parameter failure) appends a `*** NATIVE CRASH ***` /
  `*** ABNORMAL TERMINATION ***` record: time, thread, exception code and name, fault address as
  `module+offset`, key registers, and a stack scan of the program's own return addresses as
  `exe+offset` (resolve them with the `.pdb` from the exact build that crashed). The crash
  handler uses only raw Win32 calls, so it works even when the heap or C runtime is damaged, and
  Windows Error Reporting still writes its normal dump. To capture full memory for deeper
  analysis, set `DumpType` = 2 under
  `HKLM\SOFTWARE\Microsoft\Windows\Windows Error Reporting\LocalDumps\OthelloRingMaster.exe`.
- **A dying log itself** is reported: a failed write to the log or console is announced once on
  stderr (a full disk otherwise makes a dead run look quiet).
- A `.bat` launcher can append the process exit code and a timestamp to a file after the run, so a
  run that ended without a trace is still unmistakable.

### Data-integrity checks

The solver never trusts that a file operation worked, and never deletes anything it cannot prove
has been safely replaced:

- **Closes, deletes and marker writes are checked.** A failed `fclose`, delete, sentinel or
  checkpoint write stops the run immediately, naming the file and the Windows error. Deletes retry
  through short locks (antivirus scanners) for about 90 seconds first.
- **Merge inputs are deleted last.** After a consolidation, iMerge or end-of-level merge, the output
  is reopened and its record counts are checked against what the merge reported (and, for the
  end-of-level merge, against the index builder's own counts) before a single input is removed.
  A merge cut short by a stop request keeps every input.
- **Merges check their own ordering, and memory is guarded.** Every k-way merge stops if a key comes
  out smaller than the one before it (an input was not sorted). Every `MemMalloc` block carries a
  guard header and trailer derived from its address; `MemFree` (and explicit `MemCheckBlock` calls
  after decompress/read/compress steps) stop the run, naming the block, if either was overwritten
  or the block is freed twice.
- **Results are never ignored.** Functions whose result matters are `[[nodiscard]]` and a discarded
  one is a build error (`Directory.Build.props`); the outside APIs the compiler cannot check are covered
  by `python Tools/DiscardedResultScan.py`. A deliberate discard is written `(void)Call(...)`.
- **A level that starts from scratch must start clean.** If any writer or imerge file for the level
  already exists, the run stops and lists them instead of merging them in.

### Retrograde calculator

```
OthelloRingMasterCalculator.exe [options]

  --board-size N          Board size: 4, 6, or 8                    [default: 6]
  --store-drive L         Drive letter holding RingMaster's finished store [default: Y]
  --store-dir PATH        Sub-path on store drive (no drive letter) -- same value given to RingMaster
  --counts-drive L        Drive letter this calculator writes its own counts files to [default: Y]
  --counts-dir PATH       Sub-path on counts drive (no drive letter) [default: \OthelloRingMasterCalculator\Counts]
  --cache-dir PATH        Full path for logs and the width-config file [default: C:\OthelloRingMasterCalculator\Cache]
  --drive-cache-dir PATH  Cache dir for the shared drive-benchmark file (driveinfo.json) -- defaults to RingMaster's own cache dir
  --use-drives STR        Drive letters available for segmented scratch (e.g. DEFG) [default: DEFY, same as RingMaster's own default]
  --scratch-dir PATH      Sub-path (on whichever scratch drive) segments are written under [default: \OthelloRingMasterCalculator\Scratch]
  --port N                Stats listener TCP port                   [default: 17632]
  --force                 Delete this board size's own sentinel/counts files before starting, ignoring any prior run's completed levels
  --help                  Show this help
```

```
OthelloRingMasterCalculatorStatus.exe
```

Walks the completed store backward from its deepest level to level 0: classifies terminal
boards directly, sums non-terminal ones by regenerating children on the GPU and looking each
one up against level+1's already-computed results -- via four drive-spanning segmented
scratch stores (`CellsInUse`/`Ring_1`/`Ring_2`/`Ring_3_4`, decompressed but still ring-shaped,
never rehydrated to flat board-key records, and never holding a whole level resident in
memory), with adaptive per-level counter width (nibble through arbitrary byte widths,
widening automatically on overflow). Validated end to end on 4x4: reproduces the known-correct
whole-tree result exactly -- 24,632 black wins / 30,116 white wins / 5,312 ties.

### Store stats

```
OthelloRingMasterStoreStats.exe [options]

  --board-size N    Board size: 4, 6, or 8                     [default: 6]
  --store-drive L   Drive letter the store lives on            [default: Y]
  --store-dir PATH  Sub-path on store drive (no drive letter)  [default: \OthelloRingMaster\Store]
  --output PATH     Write CSV to PATH instead of stdout
  --help            Show this help
```

Reads every completed level's ring-store file trailers directly (no decompression --
every figure comes from each file's 64-byte trailer and its real on-disk size) and prints
one CSV row per level: `Level,TotalBoards,WhiteBoards,BlackBoards,CompressedBytes,
UncompressedBytes,Ratio,ReductionPercent,BitsPerBoard,BoardsGenerated,DupsRemoved,
DupsRemovedPercent,CumulativeBoardsGenerated`, with both colors' files folded into one set
of per-level totals. `DupsRemovedPercent` is `DupsRemoved / BoardsGenerated * 100`.
`BoardsGenerated`/`DupsRemoved` come from the level's own `_complete` sentinel (which embeds
the solver's `LevelStats` for the step that produced it) -- raw GPU-generated boards before
dedup, and the **full three-stage dedup total**: GPU intra-flush dedup (`gpuDupsRemoved`),
merge-writer pool cross-segment dedup (`MergePoolToWriter` -- boards that survive one GPU
flush's own dedup but duplicate a board from a *different* flush sitting in the same
thread's pool; `LevelStats` has no dedicated counter for this stage, so it's derived as
`boardsReceivedFromGpu - boardsWrittenToDisk`), and the final end-of-level k-way merge dedup
(`mrgDupsRemoved`). Without stage 2, `BoardsGenerated - DupsRemoved` would undercount actual
dedup (and so overstate `TotalBoards` predicted from `BoardsGenerated` alone) for any level
whose merge-writer pool held more than one GPU flush's data before spilling to disk -- first
happens around level 15-16 at real 6x6 scale, confirmed on a live run. Blank for a level
whose sentinel predates the stats payload entirely (always level 0). `CumulativeBoardsGenerated`
is the running total of `BoardsGenerated` through that level. Safe to run against a store
while the solver is actively writing to it -- only completed levels are read.

**Diagnostic mode: `Ring_3_4` bit-occupancy report for one level**

```
OthelloRingMasterStoreStats.exe --ring34-bitstats --level N [--limit N]
```

Unlike the normal CSV table (trailers only, no decompression), this mode actually decompresses
`Ring_3_4` record bodies (real delta+varint+LZ4 decode) for one level, both colors, and reports
per-bit-position occupancy (how often each of the 16 bits is set) plus a popcount histogram and
average -- i.e. how many of the 16 board-cell positions that field covers are typically occupied
at that depth, versus still contributing a fixed-zero (unoccupied) bit. Answers whether `Ring_3_4`
still has real *uncompressed* headroom (structural sparsity from unoccupied cells) at a given
level, or whether it's already close to fully occupied by then -- a different question from the
*compressed*-size questions the normal CSV table answers. `--limit` bounds how many records get
read (default 50,000,000; `0` means read every record in both files). Since the compressed stream
can only be decoded sequentially from the start, a bounded `--limit` reads a *leading* sample
(the numerically-smallest `CellsInUse` patterns first), not a uniformly-random one across the
whole level -- for a fully unbiased answer, run with `--limit 0` on a level cheap enough to afford
a full decode.

### Store compare

```
OthelloRingMasterStoreCompare.exe [options]

  --board-size N        Board size: 4, 6, or 8                         [default: 6]
  --old-store-drive L   Drive letter the OLD store lives on            [default: Y]
  --old-store-dir PATH  Sub-path on the old store's drive (no drive letter)
                                                      [default: \OthelloRingMaster.save\Store]
  --new-store-drive L   Drive letter the NEW store lives on            [default: Y]
  --new-store-dir PATH  Sub-path on the new store's drive (no drive letter)
                                                      [default: \OthelloRingMaster\Store]
  --start-level N       First level to compare                        [default: 0]
  --threads N           Levels compared concurrently                  [default: 3]
  --cache-dir PATH      Full path for this run's log file             [default: C:\OthelloRingMasterStoreCompare\Cache]
  --help                Show this help
```

Confirms two stores hold the exact same *set* of boards per level, not just matching counts
(`OthelloRingMasterStoreStats` already covers counts) -- rules out the edge case of one board
swapped for a different one that happens to preserve the total. A streaming sorted two-pointer
merge per level/color via `RingNestedIndexPullReader` (the same reader the live solver's own
cascade k-way merge uses), so it reads whatever on-disk format either side actually has without
a separate "legacy format" path, and never loads a whole level into memory regardless of size.

Walks level 0 upward (or `--start-level`), stopping -- not erroring -- at the first level not
`_complete` on both sides, since comparing against an in-progress rerun is the normal case this
tool runs against. The comparable range is dispatched across a small thread pool (`--threads`,
default 3) since levels are fully independent and each one's work mixes network I/O (both stores
typically share one NAS) with CPU decode, so a few concurrent levels keep both busy without
over-saturating one shared NAS link. Each level/color reports progress roughly every 10%
(percent complete, boards processed, straight-line ETA), then one line per level (match or
mismatch with counts), a sample of up to 20 actual mismatched board keys when a level diverges,
and a final summary; exit code is non-zero if anything mismatched or a file read came back
corrupted. All output goes through the same dual console+file logger the main solver uses
(`log_compare_<N>x<N>_<timestamp>.txt` under `--cache-dir`), so a run's full output is always
on disk, not just whatever scrolled past on screen. No CUDA/GPU dependency at all, unlike the
solver and calculator.

### Calculator counts stats

```
OthelloRingMasterCalculatorCountsStats.exe [options]

  --board-size N     Board size: 4, 6, or 8                      [default: 6]
  --counts-drive L   Drive letter the counts live on             [default: Y]
  --counts-dir PATH  Sub-path on counts drive (no drive letter)  [default: \OthelloRingMasterCalculator\Counts]
  --output PATH      Write CSV to PATH instead of stdout
  --help             Show this help
```

The calculator's own counterpart to Store stats above. For each level with a completed
`calc_complete` sentinel, prints one CSV row: `Level,TotalBoards,BlackBoards,WhiteBoards,
CounterTier,CompressedBytes,DecompressedBytes,Ratio,ReductionPercent,BitsPerBoard`. Board
counts and `CounterTier` (`nibble` or a byte width) come straight from the level's own
sentinel -- ground truth the calculator already recorded, not re-derived. `CompressedBytes`
is each color's real on-disk `.counts` file size; `DecompressedBytes` comes from actually
decompressing each color's LZ4 stream to end-of-stream (never derived from record-count*width
math). Safe to run against a counts directory while the calculator is actively writing to it --
only levels with a completed sentinel are read.

### Level indexer

```
OthelloRingMasterLevelIndexer.exe --level N [options]

  --level N           Level to index (real, already-complete level)
  --color C           black or white                                          [default: black]
  --board-size N      Board size: 4, 6, or 8                                   [default: 6]
  --store-drive L     Drive letter the source store lives on                   [default: Y]
  --store-dir P       Sub-path on store drive (no drive letter)                [default: \OthelloRingMaster\Store]
  --levelindex-drive L  Drive letter for the level-index output              [default: Y]
  --levelindex-dir P  Sub-path on that drive (no drive letter)                [default: \OthelloRingMaster\Store\levelIndexDir]
  --target-size SIZE  Nominal segment size trigger (e.g. 100MB)                [default: 100MB]
  --help              Show this help
```

Splits an already-completed level's CellsInUse, Ring_2, and Ring_3_4 files into independent,
individually-decodable segments -- the real building block for fast random lookups against the
store without decompressing a whole level. Every ring is ALWAYS segmented, even one well under
`--target-size` -- that case just naturally produces exactly one segment, since the size trigger
never fires. This is deliberate consistency, not a size optimization: the goal is one standard
directory+manifest interface every reader goes through for every ring at every level, with no
"is this one flat or segmented" branch anywhere -- CellsInUse today only ever produces a single
segment at real 6x6 sizes (well under 20MB at its real peak), but a future 8x8 run could plausibly
need it segmented for real.

Each level/player gets its own directory under `--levelindex-dir`, and each ring gets its own
subdirectory within that (`CellsInUse`/`Ring2`/`Ring34` -- one real level can produce thousands of
segments per ring). Within a ring's subdirectory, each segment is named by its own starting record
ordinal in hex, so a plain directory listing already sorts in ordinal order; no separate index
file exists or is needed. Ring_2 and Ring_3_4 segment boundaries are aligned to the next ring up's
own group-boundary field (CellsInUse's for Ring_2, Ring_2's for Ring_3_4 -- found via one cheap
real pass over the parent ring, never guessed), so a segment never splits one group's children
across two files; once the `--target-size` trigger crosses, the actual cut waits for the next real
group boundary. CellsInUse sits at the root of the hierarchy with no parent to align to, so it has
no such constraint -- its cuts fire immediately once the trigger crosses.

500MB was the original target, chosen from real measurements (`Ring34SegmentSizeCheck`) showing
~3.8-3.9s decode time per segment with ~0.00% compression-ratio cost, confirmed on real Ring_3_4
data at levels 16 and 20. A later real, measured comparison against the exact same real board at
level 16 -- not just a scaled-down projection -- found 100MB gives a further ~4.3x real total
lookup speedup (10.37s -> 2.42s), with ~0.00% compression-ratio cost still holding and no
measurable fixed per-segment overhead from the extra file opens, so 100MB is now the default.
Real segments-per-level grow accordingly (Ring_3_4 alone: 20 -> 96 segments at level 16),
acceptable at real NTFS/lookup scale since a lookup never enumerates a directory to begin with --
segment boundaries are self-detecting either way, since the tool checks each ring's real size
directly rather than hardcoding a level number.

A ring's segment directory only gets a `manifest.txt` once segmenting completes and self-verifies
(segmented record count matches the source exactly) -- that manifest's presence is what a lookup
consumer should trust to know a ring is really, safely segmented, since a killed or interrupted
run can otherwise leave partial segment files with no other way to tell from a directory listing.
Every run purges any stale manifest and any stale segments for a ring before writing a single new
one.

Read-only against the source store; writes only to `--levelindex-dir`, which defaults to a
dedicated area kept separate from `storeDir`/`storeMergeDir`/`writerDir` specifically so this
never collides with a live solver's own I/O. Verifies its own output before reporting success --
Fatals if a ring's segments' combined record count doesn't exactly match its source file's real
record count.

### Board lookup

```
OthelloRingMasterBoardLookup.exe [options]

  --board-size N        Board size (6 is the only real, indexed size today)  [default: 6]
  --levelindex-drive L  Drive letter the segmented index lives on            [default: Y]
  --levelindex-dir P    Sub-path on that drive (no drive letter)               [default: \OthelloRingMaster\Store\levelIndexDir]
  --help                Show this help
```

Interactively prompts for a board (6 rows of 6 characters -- space/b/w) and whose turn it is, then
reports where it lives in the real, already-indexed store: level, player, and for each of
CellsInUse/Ring_2/Ring_3_4, which segment file and what offset within it, plus real lookup timing.

Requires the level to already be indexed (see Level indexer above) -- a board from an unindexed
level, or one that was legitimately never reached during the real solve, is a normal "not found"
result, not an error. All the real work (canonicalization, random-access search) lives in the
`BoardLookup` static library, not this CLI's own code -- see that project's own header comments
for the full design, including why it's a from-scratch CPU port of the GPU's canonicalization
kernel rather than an extension to `OthelloBasics.h`/`OthelloBasicsForCUDA.h`.

Both the solver and the calculator auto-resume: if their respective output directories
already contain completed level data, they pick up from the first incomplete level.
Press **Ctrl+C** on the solver for a graceful shutdown -- merge loops check the terminate
flag and stop promptly; partial output is cleaned up automatically on the next run.

### Drive layout convention

| Drive | Role | Notes |
|-------|------|-------|
| D:, E: | Fast (NVMe) | Merge-writer working space; needs room for one full level's writer output |
| F: | Intermediate (HDD/SATA) | Overflow intermediate merge + cascade temp files (ring-format when the final target is ring format) |
| Y: | Store (NAS/large HDD) | Accumulates the 4 ring nested-index files per player per level; needs total of all level output |

Drives are auto-detected and categorized by benchmark speed. The cache file
`C:\OthelloRingMaster\Cache\driveinfo.json` stores benchmark results across runs (shared with
the calculator via `--drive-cache-dir`, since drive speed is a property of the machine, not
of which program is asking).

## File format

Board states are stored in **RSF** (Ring Store File) format, in three compression tiers
sharing one 64-byte trailer layout (magic, record count, min/max key):
- `.rsf` -- plain, uncompressed 16-byte `{hi, lo}` records.
- `.rsfz` -- delta+zigzag+varint compressed.
- `.rsfzl` -- delta+zigzag+varint, then LZ4-framed on top.

A **shaped** variant of the same machinery (`RSF_SHAPE_PAIR64`/`RSF_SHAPE_RING_LEVEL`/
`RSF_SHAPE_LEAF16`) generalizes this to narrower, differently-laid-out records without
changing the underlying delta+varint+LZ4 core, which is what lets all 4 ring nested-index
files share one compression tier instead of mixing formats.

### The ring nested-index (a level's actual permanent store)

Each level/player is stored as 4 files forming a hierarchy, not one flat sorted stream:

- **`CellsInUse`** (`.cellsinuse.rsfzl`) -- unique ring-gathered occupancy pattern + offset
  into the next stored level.
- **`Ring_1`** (`.ring1.rsfzl`) -- 28-bit outermost-ring color subpattern + offset into
  `Ring_2`. Skipped entirely for 4x4 and 6x6 boards (their active cells, centered within the
  8x8 word the ring geometry always assumes, never reach this ring).
- **`Ring_2`** (`.ring2.rsfzl`) -- 20-bit second-ring color subpattern + offset into
  `Ring_3_4`. Skipped for 4x4.
- **`Ring_3_4`** (`.ring34.rsfzl`) -- 16-bit combined mid+inner-ring color subpattern, one
  record per board (the leaf -- every group here has exactly 1 member, by construction).
  Deliberately kept as one combined field rather than split into a `Ring_3`
  grouping level + `Ring_4` leaf -- tested directly on real 6x6 data (see Performance below)
  and found to make total storage ~5-6% *worse*, not better, both times tried.

None of `CellsInUse`/`Ring_1`/`Ring_2` store an explicit child count -- a group's span in the
next level down is implied by the next record's own offset (or "consume until EOF" for the
very last group), the same trick applied at every level of the hierarchy.

**Key trick**: ring geometry is always the full 8x8 depth regardless of actual board size,
since a smaller board's active cells are already centered within the 8x8 word by the
production encoding -- this lets every board size share one fixed layout, just with the
degenerate outer ring(s) skipped where they're provably always empty.

Player turn (black-to-move / white-to-move) is encoded in the filename, not the record.

### Filename conventions

| Pattern | Description |
|---------|-------------|
| `Level_NNNN_SxS_black_0000.cellsinuse.rsfzl` (+ `.ring1`/`.ring2`/`.ring34.rsfzl`) | Level N black-to-move store files on Y: |
| `Level_NNNN_SxS_white_0000.cellsinuse.rsfzl` (+ ...) | Level N white-to-move store files on Y: |
| `writer_black_NNNN.rsfz` | In-progress flush output from a merge-writer thread |
| `imerge_LNNN_black_NNNN.rsfz` | Intermediate merge output on F: (flat) |
| `cascade_temp_LNNN_black_NNNN.rsf` | Flat cascade temp file on F: (deleted after use) |
| `cascade_ring_LNNN_black_NNNN.cellsinuse.rsfzl` (+ ...) | Ring-format cascade group temp files on F: (deleted after use) |

## Storage results (6x6)

The complete 6x6 store (D:/E: NVMe, F: HDD, Y: NAS), read directly from each level's
ring-store file trailers via `OthelloRingMasterStoreStats.exe` -- no decompression, real
on-disk sizes. Levels 0-11 are omitted here because they're tiny; the full table is in
[`Results/6x6/`](Results/6x6/README.md). A board's raw representation is a 16-byte `{hi, lo}` key -- **128 bits** --
so the `Bits/Board` column below is the real yardstick for how much the ring format plus
delta+varint+LZ4 compression is actually squeezing out of each stored board.

| Level | Unique boards | Compressed | Uncompressed | Ratio | Reduction | Bits/Board |
|-------|---------------|------------|---------------|-------|-----------|------------|
| 12 | 51.1 M  | 94.46 MB    | 228.91 MB   | 2.42 | 58.73% | 14.80 |
| 13 | 251.1 M | 392.20 MB   | 857.79 MB   | 2.19 | 54.28% | 12.50 |
| 14 | 1.21 B  | 1.65 GB     | 3.40 GB     | 2.06 | 51.55% | 10.90 |
| 15 | 5.01 B  | 5.88 GB     | 12.31 GB    | 2.09 | 52.24% | 9.38 |
| 16 | 19.8 B  | 20.46 GB    | 44.72 GB    | 2.19 | 54.24% | 8.27 |
| 17 | 65.9 B  | 59.62 GB    | 141.56 GB   | 2.37 | 57.89% | 7.24 |
| 18 | 203.5 B | 165.01 GB   | 425.11 GB   | 2.58 | 61.19% | 6.49 |
| 19 | 526.0 B | 381.84 GB   | 1,080.46 GB | 2.83 | 64.66% | 5.81 |
| 20 | 1.23 T  | 816.21 GB   | 2,511.34 GB | 3.08 | 67.50% | 5.29 |
| 21 | 2.42 T  | 1,459.16 GB | 4,888.74 GB | 3.35 | 70.15% | 4.83 |
| 22 | 4.19 T  | 2,332.71 GB | 8,442.26 GB | 3.62 | 72.37% | 4.45 |
| 23 | 6.02 T  | 3,098.07 GB | 12,087.51 GB | 3.90 | 74.37% | 4.12 |
| 24 | 7.38 T  | 3,537.28 GB | 14,812.80 GB | 4.19 | 76.12% | 3.83 |
| 25 | 7.34 T  | 3,281.31 GB | 14,711.09 GB | 4.48 | 77.69% | 3.58 |
| 26 | 5.95 T  | 2,485.07 GB | 11,909.34 GB | 4.79 | 79.13% | 3.34 |
| 27 | 3.73 T  | 1,462.18 GB | 7,475.89 GB | 5.11 | 80.44% | 3.13 |
| 28 | 1.78 T  | 654.86 GB   | 3,568.42 GB | 5.45 | 81.65% | 2.94 |
| 29 | 610.8 B | 211.39 GB   | 1,222.13 GB | 5.78 | 82.70% | 2.77 |
| 30 | 141.4 B | 46.25 GB    | 282.91 GB   | 6.12 | 83.65% | 2.62 |
| 31 | 19.6 B  | 6.04 GB     | 39.12 GB    | 6.48 | 84.56% | 2.47 |
| 32 | 1.22 B  | 359.39 MB   | 2.44 GB     | 6.78 | 85.26% | 2.36 |
| **All** | **41.64 T** | **20,025.86 GB** | **83,662.72 GB** | **4.18** | **76.06%** | **3.85** |

**Compression keeps improving as the board fills** -- reduction crossed 50% by level 14,
passed 76% at level 24 and reached 85% by level 32. Against the raw 128-bit representation,
the whole store averages 3.85 bits/board, a ~33x reduction, not just the ~4.2x shown by the
`Ratio` column (which is only against this format's own already-compact uncompressed tier).

## Project layout

```
OthelloRingMaster/
  OthelloRingMaster.cpp         Main loop, argument parsing, level driver
  OthelloTypes.h                Shared structs: config, state, stats, driveLedger
  DriveLedger.h                 Per-drive atomic space ledger (Reserve/Reclaim/Debit)
  InitSolver.cpp / .h           Resource allocation, drive setup, cleanup, ledger init, resume scan
  GpuKernels.cu / .h            CUDA move expansion, ring<->row-major boundary conversion,
                                  canonical form, two-stack accumulator
  GpuInfo.cu / .h                GPU device query
  LevelSolverThread.cpp / .h    Merge-writer job + GPU feeder thread (ping-pong reader → GPU)
  MergeFiles.cpp / .h           KWayMergeFiles / MergePoolToWriter (merge mechanics),
                                  CascadingMerge / CascadeGroupsToRingIndex, DoEndOfLevelMerge
  Registry.h                    Per-writer-drive file registry (v1.0.0) -- the single source
                                  of truth for real file identity + reservation state
  FlusherPool.cpp / .h          Flusher pool: GPU-buffer-full → real writer-drive file
  IMergePool.cpp / .h           Coordinated space-relief event (gate + drain + both-color cross-drive sweep)
  ConsolidationMaster.cpp / .h  Event-driven consolidation master + worker pool dispatch
  RegistryAuditor.cpp / .h      Background registry-vs-disk drift auditor
  DriveSpaceAuditor.cpp / .h    Background drive-space-ledger reconciliation auditor
  Checkpoint.cpp / .h           Mid-level checkpoint capture/restore + integrity manifest
  RSFFileName.h                 RSF filename construction and pattern helpers (flat + ring)
  StatsListener.cpp / .h        TCP stats server (port 17532)
  CreateSeedFile.cpp / .h       Level-0 seed file generator (ring nested-index format directly)
  GetMachineInfo.cpp / .h       Drive detection, GPU detection, benchmarking
  InitLogger.cpp / .h           Log file setup

  OthelloBasics/                BOARD_KEY allocate/compare/print, ring-order-only logic (CPU) --
                                  deliberately NEVER interprets a key's bits by row/col position;
                                  RingNestedIndex.h/.cpp -- the ring nested-index builder/reader/
                                  pull-reader, shared by the solver and the calculator
  OthelloBasicsForCUDA/          Row-major bit interpretation (GPU-exclusive by policy): move
                                  generation, flip computation, canonicalization; RingConversion.h/.cu --
                                  the ring<->row-major boundary conversion tables/kernels
  BoardLookup/                   Standalone CPU port of canonicalization + ring conversion
                                  (BoardCanonicalize.h/.cpp, for lookup-only use, not the live
                                  solve pipeline) and real random-access store search
                                  (BoardLookupSearch.h/.cpp) -- see OthelloRingMasterBoardLookup
  Utility/                       Threading, memory, clocks, drive info, logging, RingStoreFile.h/.cpp
                                  (the generic RSF record-file format, plain + shaped)
  lz4/                           Vendored LZ4 library

  OthelloRingMasterStatus/       Solver's status client project
  OthelloRingMasterCalculator/   Retrograde win/tie/loss calculator (see its own --help)
  OthelloRingMasterCalculatorStatus/  Calculator's status client project
  OthelloRingMasterStoreStats/   Per-level CSV store statistics tool (read-only, see its own --help)
  OthelloRingMasterStoreCompare/  Board-set-equality comparison between two stores (read-only, no CUDA, see its own --help)
  OthelloRingMasterCalculatorCountsStats/  Per-level CSV calculator counts statistics tool (read-only, see its own --help)
  OthelloRingMasterLevelIndexer/  Splits a level's Ring_2/Ring_3_4 files into segments (whichever ring needs it, see its own --help)
  OthelloRingMasterBoardLookup/  Interactive board-lookup CLI (see its own --help)

  Results/6x6/                   Final 6x6 run: per-level results, store stats CSV, solver
                                   history CSV, and every log from the run
```

## Related

`OthelloLevelBlaster` (sibling solution, not touched by this project) is the source of the
design work and reusable infrastructure behind this project, and remains an actively-running
production solver in its own right.
