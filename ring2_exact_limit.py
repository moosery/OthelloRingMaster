#!/usr/bin/env python3
"""
ring2_exact_limit.py -- exact Ring_2 group sizes and random-set limits, 6x6.

Same format as ring2_group_sizes.py, but the varint decode is vectorized with
numpy and streamed, so memory stays small. Reads CellsInUse and Ring_2 only.
Of Ring_3_4 it reads just the 64-byte trailer and the file size.
Never writes to the store.

Per (level, color) it builds a histogram of (k, n):
  n = boards in the Ring_2 group
  k = filled squares among the 16 that Ring_3_4 covers (popcount of the low
      16 bits of the parent CellsInUse pattern), so a group holds <= 2^k boards
Limits, in bits/board:
  limit16 = sum log2 C(65536, n) / boards
  limitK  = sum log2 C(2^k,  n) / boards

Usage:
  python ring2_exact_limit.py 14 --store-dir DIR [--jobs 4] [--csv out.csv]
  python ring2_exact_limit.py 14 26 27 28 ...
"""
import argparse, csv, math, os, struct, time
from concurrent.futures import ProcessPoolExecutor
import lz4.frame
import numpy as np

READ = 4 << 20
CHUNK = 16 << 20
NMAX = 65536


def trailer(path):
    with open(path, "rb") as f:
        f.seek(-64, 2)
        t = f.read(64)
    _, _, count, res, _ = struct.unpack("<16s16sQ16sQ", t)
    return count, struct.unpack_from("<Q", res, 0)[0]


def raw_chunks(path, clen):
    d = lz4.frame.LZ4FrameDecompressor()
    with open(path, "rb") as f:
        left, buf, size = clen, [], 0
        while left:
            c = f.read(min(READ, left))
            if not c:
                raise IOError("short read: " + path)
            left -= len(c)
            o = d.decompress(c)
            buf.append(o)
            size += len(o)
            if size >= CHUNK:
                yield b"".join(buf)
                buf, size = [], 0
        if size:
            yield b"".join(buf)
    if not d.eof:
        raise IOError("LZ4 frame did not end: " + path)


def varints(b):
    """All complete varints in b -> (uint64 values, leftover bytes)."""
    a = np.frombuffer(b, np.uint8)
    ends = np.flatnonzero(a < 0x80)
    if not len(ends):
        return np.empty(0, np.uint64), b
    starts = np.empty_like(ends)
    starts[0] = 0
    starts[1:] = ends[:-1] + 1
    v = (a[starts] & 0x7F).astype(np.uint64)
    idx = np.flatnonzero(ends > starts)
    k = 1
    while len(idx):
        p = starts[idx] + k
        v[idx] |= (a[p] & 0x7F).astype(np.uint64) << np.uint64(7 * k)
        idx = idx[ends[idx] > p]
        k += 1
        if k > 10:
            raise ValueError("varint longer than 10 bytes")
    return v, b[ends[-1] + 1:]


def pairs(path):
    """Yield (pattern, offset) uint64 arrays; checks the record count."""
    count, clen = trailer(path)
    left, held, prev, seen = b"", np.empty(0, np.uint64), [np.uint64(0)] * 2, 0
    for c in raw_chunks(path, clen):
        v, left = varints(left + c)
        if len(held):
            v = np.concatenate([held, v])
        m = len(v) & ~1
        held, v = v[m:].copy(), v[:m]
        if not m:
            continue
        # zigzag decode, modulo 2^64
        dz = (v >> np.uint64(1)) ^ (np.uint64(0) - (v & np.uint64(1)))
        out = []
        for i in (0, 1):
            s = np.cumsum(dz[i::2], dtype=np.uint64) + prev[i]
            prev[i] = s[-1]
            out.append(s)
        seen += m // 2
        yield out[0], out[1]
    if left or len(held) or seen != count:
        raise ValueError(f"{path}: decoded {seen} of {count} records")


def log2c(M, n):
    if n > M:
        return math.inf
    return (math.lgamma(M + 1) - math.lgamma(n + 1) - math.lgamma(M - n + 1)) / math.log(2)


def one(job):
    level, color, store = job
    t0 = time.time()
    base = os.path.join(store, f"Level_{level:04d}_6x6_{color}_0000.")
    r34 = base + "ring34.rsfzl"
    boards, r34bytes = trailer(r34)
    groups, _ = trailer(base + "ring2.rsfzl")

    pats, offs = zip(*pairs(base + "cellsinuse.rsfzl"))
    k_of = np.bitwise_count(np.concatenate(pats) & np.uint64(0xFFFF)).astype(np.int64)
    ciu = np.concatenate(offs).astype(np.int64)
    if ciu[0] != 0 or np.any(np.diff(ciu) <= 0) or ciu[-1] >= groups:
        raise ValueError(base + ": CellsInUse offsets are not increasing")

    W = NMAX + 1
    hist = np.zeros(17 * W, np.int64)

    def add(sizes, first):
        if sizes.min() < 1 or sizes.max() > NMAX:
            raise ValueError(f"{base}: group size {sizes.min()}..{sizes.max()}")
        p = np.searchsorted(ciu, first, side="right") - 1
        q = np.searchsorted(ciu, first + len(sizes) - 1, side="right") - 1
        edge = np.append(ciu[p:q + 1], first + len(sizes))
        edge[0] = first
        k = np.repeat(k_of[p:q + 1], np.diff(edge))
        hist[:] += np.bincount(k * W + sizes, minlength=17 * W)

    last, done = None, 0
    for _, off in pairs(base + "ring2.rsfzl"):
        off = off.astype(np.int64)
        if last is None:
            if off[0] != 0:
                raise ValueError(base + ": first offset is not 0")
        else:
            off = np.concatenate([[last], off])
        s = np.diff(off)
        if len(s):
            add(s, done)
            done += len(s)
        last = off[-1]
    add(np.array([boards - last]), done)

    return dict(level=level, color=color, boards=boards, groups=groups,
                r34bytes=os.path.getsize(r34), hist=hist, secs=time.time() - t0)


def summary(level, color, boards, groups, r34bytes, hist, secs):
    W = NMAX + 1
    h = hist.reshape(17, W)
    byn = h.sum(0)
    n = np.arange(W)
    total, ng = int((byn * n).sum()), int(byn.sum())
    l16 = sum(int(byn[i]) * log2c(65536, int(i)) for i in np.flatnonzero(byn))
    lk, over = 0.0, 0
    for k in range(17):
        for i in np.flatnonzero(h[k]):
            if i > (1 << k):
                over += int(h[k][i])
            else:
                lk += int(h[k][i]) * log2c(1 << k, int(i))
    kb = (h * n).sum(1)
    bits = r34bytes * 8 / boards
    r = dict(Level=level, Color=color, Boards=boards, Groups=groups,
             Mean=round(total / ng, 3),
             Median=int(np.searchsorted(np.cumsum(byn), (ng + 1) // 2)),
             Max=int(np.flatnonzero(byn)[-1]),
             MeanK=round(float((kb * np.arange(17)).sum() / total), 3),
             MeasuredBits=round(bits, 4),
             Limit16=round(l16 / total, 4), LimitK=round(lk / total, 4),
             MeasMinus16=round(bits - l16 / total, 4),
             MeasMinusK=round(bits - lk / total, 4),
             GroupsOver2K=over, SumOK=total == boards, CountOK=ng == groups,
             Secs=round(secs, 1))
    return r


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("levels", type=int, nargs="+")
    ap.add_argument("--store-dir", default=r"Y:\OthelloRingMaster\Store\storeDir")
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--csv")
    a = ap.parse_args()
    jobs = [(l, c, a.store_dir) for l in a.levels for c in ("black", "white")]
    rows, by = [], {}
    with ProcessPoolExecutor(a.jobs) as ex:
        for r in ex.map(one, jobs):
            rows.append(summary(**r))
            print(rows[-1], flush=True)
            by.setdefault(r["level"], []).append(r)
            if len(by[r["level"]]) == 2:
                x, y = by.pop(r["level"])
                rows.append(summary(x["level"], "both", x["boards"] + y["boards"],
                                    x["groups"] + y["groups"], x["r34bytes"] + y["r34bytes"],
                                    x["hist"] + y["hist"], x["secs"] + y["secs"]))
                print(rows[-1], flush=True)
            if a.csv:
                with open(a.csv, "w", newline="") as f:
                    w = csv.DictWriter(f, rows[0].keys())
                    w.writeheader()
                    w.writerows(rows)


if __name__ == "__main__":
    main()
