#!/usr/bin/env python3
"""
ring2_group_sizes.py

Purpose:
    Reads a 6x6 store's Ring_2 (.rsfzl) files directly -- same on-disk
    format OthelloRingMaster's Utility/RingStoreFile.cpp writes (LEB128
    varint + zigzag delta per field, LZ4-framed) -- to recover the exact
    size of every Ring_2 group (how many Ring_3_4 boards share one
    CellsInUse+Ring_2 prefix), without decompressing Ring_3_4 at all.

    Written to test Clara's crowding/entropy hypothesis for
    project_calculator_forced_result_margin_design's compression-rate
    side discussion (see NOTES.md on this branch, 2026-12-22). Read-only
    against the store; never writes to it.

Format notes (reverse-engineered from Utility/RingStoreFile.cpp, not
guessed): a .rsfzl file is [LZ4-frame-compressed varint stream][64-byte
RSFTrailer]. The trailer's recordCount field (offset 32) gives the record
count; its _reserved field's first 8 bytes (offset 40) give the
compressed byte length preceding the trailer. Each Ring_2 record has two
fields, pattern (u32) and offset (u64), each independently delta+zigzag+
varint encoded against the same field's own previous value (starting at
0), exactly mirroring RSFReadShaped's decode loop.

Usage:
    python ring2_group_sizes.py <level> [--store-dir PATH]

    Prints, per color: group count, mean/median/max group size, whether
    group sizes sum to the color's true Ring_3_4 board count, and whether
    any group exceeds 65,536 (the max possible distinct 16-bit pattern).

Known limitation, found during testing on level 14 (2026-12-22): decoding
is pure-Python LEB128 parsing, about 1.9M records/second. That's fine for
one level, but the full 14-32 range is ~31.5 BILLION Ring_2 records
total (dominated by levels 20-25), which extrapolates to roughly 4.6
hours -- well past the ~1 hour budget this was run under. Only level 14
was actually run; see NOTES.md for the full explanation and options for
spot-checking or running the rest. Correctness is not in question here --
level 14's group sizes summed to exactly 632,940,283 (black) and
575,896,600 (white), matching Results/6x6/store_stats_6x6.csv exactly --
only speed is.
"""

import struct
import sys
import statistics
import lz4.frame


def zzdec(v):
    return -((v >> 1) + 1) if (v & 1) else (v >> 1)


def read_trailer(path):
    with open(path, 'rb') as f:
        f.seek(-64, 2)
        t = f.read(64)
    _minKey, _maxKey, recordCount, reserved, _magic = struct.unpack('<16s16sQ16sQ', t)
    compressedBytes, = struct.unpack_from('<Q', reserved, 0)
    return recordCount, compressedBytes


def read_shaped_records(path, field_bytes):
    """field_bytes: byte width per field, e.g. [4, 8] for Ring_2's (pattern, offset)."""
    recordCount, compressedBytes = read_trailer(path)
    with open(path, 'rb') as f:
        comp = f.read(compressedBytes)
    raw = lz4.frame.decompress(comp)

    pos = 0
    nfields = len(field_bytes)
    prev = [0] * nfields
    mask = [(1 << (8 * w)) - 1 for w in field_bytes]
    records = []
    for _ in range(recordCount):
        rec = []
        for i in range(nfields):
            v = 0
            sh = 0
            while True:
                b = raw[pos]
                pos += 1
                v |= (b & 0x7F) << sh
                sh += 7
                if not (b & 0x80):
                    break
            prev[i] = (prev[i] + zzdec(v)) & mask[i]
            rec.append(prev[i])
        records.append(tuple(rec))
    assert pos == len(raw), f"did not consume full stream: {pos} vs {len(raw)}"
    return records


def validate_level(level, store_dir):
    for color in ("black", "white"):
        padded = f"{level:04d}"
        r2path = f"{store_dir}\\Level_{padded}_6x6_{color}_0000.ring2.rsfzl"
        r34path = f"{store_dir}\\Level_{padded}_6x6_{color}_0000.ring34.rsfzl"
        r34_count, _ = read_trailer(r34path)
        recs = read_shaped_records(r2path, [4, 8])
        offsets = [r[1] for r in recs]
        sizes = [offsets[i + 1] - offsets[i] for i in range(len(offsets) - 1)]
        sizes.append(r34_count - offsets[-1])
        total = sum(sizes)
        print(f"level {level} {color}: groups={len(sizes)} mean={total/len(sizes):.3f} "
              f"median={statistics.median(sizes)} max={max(sizes)} sum={total} "
              f"ring34_count={r34_count} MATCH={total == r34_count} "
              f"max<=65536={max(sizes) <= 65536}")


if __name__ == "__main__":
    level = int(sys.argv[1]) if len(sys.argv) > 1 else 14
    store_dir = sys.argv[sys.argv.index("--store-dir") + 1] if "--store-dir" in sys.argv \
        else r"Y:\OthelloRingMaster\Store\storeDir"
    validate_level(level, store_dir)
