#!/usr/bin/env python3
"""
Othello4x4BruteForce.py

Purpose:
    An independent, from-scratch reference for 4x4 Othello: full game-tree
    recursion, no board-size-specific shortcuts, no symmetry/canonicalization
    (deliberately -- this exists to cross-check OthelloRingMasterCalculator's
    own canonicalizing/retrograde machinery against something that does NOT
    share any of its code). For a given (board, player-to-move) it computes:

      - margin: the forced final disc margin (black discs - white discs)
        under best play (minimax; black maximizes, white minimizes).
      - counts: (black_wins, white_wins, ties), the sum of every reachable
        game's terminal outcome from here (NOT deduplicated by transposition
        -- the same terminal board reached via two different move orders
        counts twice, matching how the real calculator's backward sum works:
        every child edge is counted once per parent, never globally deduped).

    Run directly, it solves from the standard start and checks both values
    against known-good numbers:
      - counts: B=24632, W=30116, T=5312 (OthelloLevelBlaster ground truth,
        already validated against OthelloRingMasterCalculator's own Phase 6).
      - margin: -8 (White wins 11-3) -- independently verified 2026-12-22,
        the test case behind [[project-calculator-forced-result-margin-design]].

Usage:
    python Tools/Othello4x4BruteForce.py

    Prints the start position's margin and counts, plus how many distinct
    (board, player) states were visited and how many of those had at least
    one player unable to move (a pass).

TODO (not yet done -- see project_calculator_forced_result_margin_design.md):
    Once the calculator's own margin feature exists, extend this script (or
    a sibling one) to walk EVERY reachable 4x4 (board, player) state --- not
    just the start --- call solve_margin/solve_counts on each, and compare
    against the calculator's own per-board output for both the margin and
    the win/tie/loss counts. Report the total boards checked and, separately,
    how many of those boards involved a pass (the exact case
    RetrogradeKernels.cu's RetrogradeExpandKernel has no per-parent flag for
    today -- see the design doc's Trap 2). That comparison needs the
    calculator's real on-disk format (canonicalized boards, ring-ordered
    keys) as the join key, which this script does not yet speak.
"""

import sys
from functools import lru_cache

N = 4
DIRS = [(-1, -1), (-1, 0), (-1, 1), (0, -1), (0, 1), (1, -1), (1, 0), (1, 1)]

BLACK = 1
WHITE = 2


def initial_board():
    b = [[0] * N for _ in range(N)]
    b[1][1] = WHITE
    b[1][2] = BLACK
    b[2][1] = BLACK
    b[2][2] = WHITE
    return tuple(tuple(row) for row in b)


def legal_moves(board, player):
    opp = 3 - player
    moves = {}
    for r in range(N):
        for c in range(N):
            if board[r][c] != 0:
                continue
            flips = []
            for dr, dc in DIRS:
                line = []
                rr, cc = r + dr, c + dc
                while 0 <= rr < N and 0 <= cc < N and board[rr][cc] == opp:
                    line.append((rr, cc))
                    rr += dr
                    cc += dc
                if line and 0 <= rr < N and 0 <= cc < N and board[rr][cc] == player:
                    flips.extend(line)
            if flips:
                moves[(r, c)] = flips
    return moves


def apply_move(board, player, move, flips):
    nb = [list(row) for row in board]
    r, c = move
    nb[r][c] = player
    for (fr, fc) in flips:
        nb[fr][fc] = player
    return tuple(tuple(row) for row in nb)


def count_discs(board):
    black = sum(row.count(BLACK) for row in board)
    white = sum(row.count(WHITE) for row in board)
    return black, white


sys.setrecursionlimit(10000)

# Every state visited by either solver, keyed (board, player) -- shared so a
# single enumeration pass can report both the total and the pass count.
_visited_states = set()
_pass_states = set()


def _record_visit(board, player, passed):
    _visited_states.add((board, player))
    if passed:
        _pass_states.add((board, player))


@lru_cache(maxsize=None)
def solve_margin(board, player, after_pass=False):
    """Forced final disc margin (black - white) under best play. Returns an
    ABSOLUTE margin (not per-player-relative) at every node, including
    terminal ones, so callers never need to negate based on whose turn it is.
    """
    moves = legal_moves(board, player)
    if not moves:
        _record_visit(board, player, passed=not after_pass)
        if after_pass:
            black, white = count_discs(board)
            return black - white
        return solve_margin(board, 3 - player, after_pass=True)

    _record_visit(board, player, passed=False)
    best = None
    for move, flips in moves.items():
        nb = apply_move(board, player, move, flips)
        val = solve_margin(nb, 3 - player, after_pass=False)
        if best is None:
            best = val
        elif player == BLACK:
            best = max(best, val)
        else:
            best = min(best, val)
    return best


@lru_cache(maxsize=None)
def solve_counts(board, player, after_pass=False):
    """(black_wins, white_wins, ties): sum of every reachable game's
    terminal outcome from here, one count per root-to-leaf path (NOT
    deduplicated across transpositions -- matches the calculator's own
    backward-sum semantics).
    """
    moves = legal_moves(board, player)
    if not moves:
        if after_pass:
            black, white = count_discs(board)
            if black > white:
                return (1, 0, 0)
            if white > black:
                return (0, 1, 0)
            return (0, 0, 1)
        return solve_counts(board, 3 - player, after_pass=True)

    total = [0, 0, 0]
    for move, flips in moves.items():
        nb = apply_move(board, player, move, flips)
        b, w, t = solve_counts(nb, 3 - player, after_pass=False)
        total[0] += b
        total[1] += w
        total[2] += t
    return tuple(total)


def main():
    start = initial_board()

    margin = solve_margin(start, BLACK)
    black_wins, white_wins, ties = solve_counts(start, BLACK)

    print(f"Margin (black - white) under best play: {margin}")
    print(f"Counts: black={black_wins} white={white_wins} ties={ties} "
          f"total={black_wins + white_wins + ties}")
    print(f"States visited (margin solve): {len(_visited_states)}")
    print(f"States with a pass: {len(_pass_states)}")

    ok = True
    if margin != -8:
        print(f"MISMATCH: expected margin -8, got {margin}")
        ok = False
    if (black_wins, white_wins, ties) != (24632, 30116, 5312):
        print(f"MISMATCH: expected counts (24632, 30116, 5312), "
              f"got ({black_wins}, {white_wins}, {ties})")
        ok = False

    if ok:
        print("OK: both known-good values confirmed.")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
