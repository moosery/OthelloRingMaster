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

    It also classifies every (board, player) state it visits into one of
    three kinds -- a player stuck with no legal move is NOT always a real
    pass, and conflating the two was a real bug here until Clara (the
    Claude in John's chat app) caught it on 2026-12-22:
      - normal: the player to move has a legal move.
      - real_pass: the player to move is stuck, but the OPPONENT has a
        legal move (a genuine pass -- the opponent becomes the chooser).
      - finished: BOTH players are stuck (the game is actually over; not
        a pass at all, even though the player-to-move check alone can't
        tell the two apart without also checking the opponent).
    Among the real_pass states, it also reports how many are "chooser
    matters" states -- ones where picking the wrong player's max/min
    preference over the same children would actually change the margin
    (i.e. the children's margins aren't all identical). This is the exact
    failure mode Trap 2 in project_calculator_forced_result_margin_design.md
    describes: RetrogradeKernels.cu's RetrogradeExpandKernel has no
    per-parent flag today recording that a pass happened, so a naive
    margin implementation could use the wrong chooser for exactly these
    states.

Usage:
    python Tools/Othello4x4BruteForce.py

TODO (not yet done -- see project_calculator_forced_result_margin_design.md):
    Once the calculator's own margin feature exists, extend this script (or
    a sibling one) to walk EVERY reachable 4x4 (board, player) state --- not
    just the start --- call solve_margin/solve_counts on each, and compare
    against the calculator's own per-board output for both the margin and
    the win/tie/loss counts. Report real_pass / finished / chooser_matters
    separately, same as the start-only run below. That comparison needs the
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

# (board, player) -> 'normal' | 'real_pass' | 'finished', populated by
# solve_margin as it runs. A player having no legal move is NOT by itself
# a pass -- it's only a real pass if the OPPONENT has a move; if neither
# does, the game is simply over. Checking the opponent's moves directly
# (instead of inferring it from an extra recursion-depth flag) is what
# fixes that distinction.
_state_kind = {}


@lru_cache(maxsize=None)
def solve_margin(board, player):
    """Forced final disc margin (black - white) under best play. Returns an
    ABSOLUTE margin (not per-player-relative) at every node, including
    terminal ones, so callers never need to negate based on whose turn it is.
    """
    moves = legal_moves(board, player)
    opp = 3 - player
    if not moves:
        opp_moves = legal_moves(board, opp)
        if not opp_moves:
            _state_kind[(board, player)] = 'finished'
            black, white = count_discs(board)
            return black - white
        _state_kind[(board, player)] = 'real_pass'
        return solve_margin(board, opp)  # opp is the real chooser here

    _state_kind.setdefault((board, player), 'normal')
    vals = [solve_margin(apply_move(board, player, m, f), opp) for m, f in moves.items()]
    return max(vals) if player == BLACK else min(vals)


def count_chooser_matters():
    """Among real_pass states already classified by solve_margin, how many
    would get a different margin if the WRONG player's max/min preference
    were applied to the same children -- i.e. the children's margins aren't
    all identical, so the choice of chooser genuinely matters. Must be
    called after solve_margin has already explored the states of interest
    (so both _state_kind and solve_margin's own cache are populated).
    """
    matters = 0
    for (board, player), kind in _state_kind.items():
        if kind != 'real_pass':
            continue
        opp = 3 - player
        opp_moves = legal_moves(board, opp)
        vals = [solve_margin(apply_move(board, opp, m, f), player) for m, f in opp_moves.items()]
        if max(vals) != min(vals):
            matters += 1
    return matters


@lru_cache(maxsize=None)
def solve_counts(board, player):
    """(black_wins, white_wins, ties): sum of every reachable game's
    terminal outcome from here, one count per root-to-leaf path (NOT
    deduplicated across transpositions -- matches the calculator's own
    backward-sum semantics).
    """
    moves = legal_moves(board, player)
    opp = 3 - player
    if not moves:
        opp_moves = legal_moves(board, opp)
        if not opp_moves:
            black, white = count_discs(board)
            if black > white:
                return (1, 0, 0)
            if white > black:
                return (0, 1, 0)
            return (0, 0, 1)
        return solve_counts(board, opp)

    total = [0, 0, 0]
    for move, flips in moves.items():
        nb = apply_move(board, player, move, flips)
        b, w, t = solve_counts(nb, opp)
        total[0] += b
        total[1] += w
        total[2] += t
    return tuple(total)


def main():
    start = initial_board()

    margin = solve_margin(start, BLACK)
    black_wins, white_wins, ties = solve_counts(start, BLACK)

    normal = sum(1 for k in _state_kind.values() if k == 'normal')
    real_pass = sum(1 for k in _state_kind.values() if k == 'real_pass')
    finished = sum(1 for k in _state_kind.values() if k == 'finished')
    matters = count_chooser_matters()

    print(f"Margin (black - white) under best play: {margin}")
    print(f"Counts: black={black_wins} white={white_wins} ties={ties} "
          f"total={black_wins + white_wins + ties}")
    print(f"States visited (margin solve): {len(_state_kind)} "
          f"(normal={normal} real_pass={real_pass} finished={finished})")
    print(f"real_pass states where the chooser matters: {matters}")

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
