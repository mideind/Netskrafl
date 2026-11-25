"""

    Simulation of warm-up games, for tuning the warm-up robot

    Copyright © 2026 Miðeind ehf.
    Author: Vilhjálmur Þorsteinsson

    The Creative Commons Attribution-NonCommercial 4.0
    International Public License (CC-BY-NC 4.0) applies to this software.
    For further information, see https://github.com/mideind/Netskrafl


    This utility plays warm-up games (src/warmup.py) in-process, without
    HTTP, and prints for each game language and each ceiling on the
    robot's move score (robot.max_score): the robot's mean points per
    move, and the mean, quartiles and 10th/90th percentiles of the
    robot's total over its moves. The human is played by a stand-in; its
    share of won games, its mean total and its mean margin are shown too.
    The stand-ins (--standins):

        novice   the level-20 robot of the language, limited to moves of
                 at most 20 points (the default; a new player)
        hints    a player who places the suggested word in every turn
                 (find_hint()), and plays as the novice when there is none
        common   the robot that plays the best move from the common words
                 (level 15; a player who knows the game)
        top      the robot that plays the highest-scoring move (level 0)

    With --catchups, each setting is also played with the robot catching
    up with a human who is far ahead: robot.catchup_after:
    robot.catchup_share, optionally followed by :robot.catchup_pick_from,
    or 'off'.

    The games are played exactly as the server plays them (opening rack
    rule, move cap, the warm-up robot); nothing is stored and no database
    is read or written. The script needs the same environment variables
    as the test suites (see CLAUDE.md), since importing the game modules
    reads the server configuration.

    Usage:

        venv/bin/python utils/warmup_simulate.py [--locales is_IS en_US]
            [--games 300] [--max-scores none,20,18,16,14,12,10]
            [--catchups off,20:0.5] [--standins novice,hints,common,top]
            [--workers 8] [--seed 1] [--target 13.5]

"""

from __future__ import annotations

from typing import List, Optional, Sequence, Tuple

import argparse
import os
import random
import statistics
import sys
import time
from multiprocessing import Pool

# The game modules read the server configuration at import time. Make
# sure that the database layer, should anything ever touch it, points at
# the local throwaway test database and never at a deployed one.
os.environ.setdefault("DATABASE_BACKEND", "postgresql")
os.environ.setdefault(
    "DATABASE_URL", "postgresql://test:test@localhost:5432/netskrafl_test"
)
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

import skraflmechanics  # noqa: E402
import skraflplayer  # noqa: E402
from warmup import (  # noqa: E402
    HUMAN,
    ROBOT,
    DEFAULT_MOVES,
    RobotTuning,
    WarmupGame,
    WarmupRobot,
    WarmupSettings,
    default_settings,
    find_hint,
    parse_move,
    robot_kwargs,
)
from autoplayers import COMMON, TOP_SCORE, autoplayer_for_level  # noqa: E402

# The novice stand-in never plays a move worth more than this
STANDIN_MAX_SCORE = 20

DEFAULT_MAX_SCORES = "none,20,18,16,14,12,10"

STANDINS = ("novice", "hints", "common", "top")

# Catching up with a human who is far ahead: (after, share, pick_from),
# or None; pick_from 0 leaves the robot's way of choosing as it is
Catchup = Optional[Tuple[int, float, int]]
# One simulation task: (locale, max_score, catchup, stand-in, seed)
Task = Tuple[str, Optional[int], Catchup, str, int]
# The result of one game: the robot's move scores and the stand-in's total
GameResult = Tuple[List[int], int]


def standin_move(game: WarmupGame, locale: str, standin: str) -> skraflmechanics.MoveBase:
    """Return the move of the stand-in for the human"""
    assert game.state is not None
    if standin in ("common", "top"):
        level = COMMON if standin == "common" else TOP_SCORE
        apl = autoplayer_for_level(locale, level)
        return apl.ctor(level, game.state, **apl.kwargs).generate_move()
    if standin == "hints":
        hint = find_hint(game)
        if hint is not None:
            move = parse_move(game, hint["moves"])
            assert move is not None
            # As process_move() does: the check also completes the move
            err = game.check_legality(move, True)
            assert err == skraflmechanics.Error.LEGAL, err
            return move
    return WarmupRobot(
        game.state, max_score=STANDIN_MAX_SCORE, **robot_kwargs(locale, RobotTuning())
    ).generate_move()


def play_game(task: Task) -> GameResult:
    """Play one warm-up game; return the robot's move scores
    and the stand-in's total"""
    locale, max_score, catchup, standin, seed = task
    # Reproducible draws and choices within this process
    setattr(skraflmechanics.Bag, "RNG", random.Random(seed))
    setattr(skraflplayer, "random", random.Random(seed + 1))
    # The default tuning of the warm-up robot, with the ceiling and the
    # catching up under test
    tuning = RobotTuning(**default_settings()["robot"])
    tuning["max_score"] = max_score
    tuning.pop("catchup_after", None)
    tuning.pop("catchup_share", None)
    tuning.pop("catchup_pick_from", None)
    if catchup is not None:
        tuning["catchup_after"], tuning["catchup_share"], pick_from = catchup
        if pick_from:
            tuning["catchup_pick_from"] = pick_from
    settings = WarmupSettings(moves=DEFAULT_MOVES, robot=tuning, variant="sim")
    game = WarmupGame.start(locale, settings)
    while not game.is_over():
        game.register_move(standin_move(game, locale, standin))
        if not game.is_over():
            game.autoplayer_move()
    assert game.state is not None
    state = game.state
    robot = [mt.move.summary(state)[2] for mt in game.moves if mt.player == ROBOT]
    human = sum(mt.move.summary(state)[2] for mt in game.moves if mt.player == HUMAN)
    return robot, human


def parse_max_scores(s: str) -> List[Optional[int]]:
    """Parse a comma-separated list of ceilings; 'none' means no ceiling"""
    result: List[Optional[int]] = []
    for part in s.split(","):
        part = part.strip().lower()
        if part:
            result.append(None if part == "none" else int(part))
    return result


def parse_catchups(s: str) -> List[Catchup]:
    """Parse a comma-separated list of catch-up settings, each
    'after:share' or 'after:share:pick_from' (as 20:0.5:5), or 'off'"""
    result: List[Catchup] = []
    for part in s.split(","):
        part = part.strip().lower()
        if not part:
            continue
        if part == "off":
            result.append(None)
        else:
            fields = part.split(":")
            pick_from = int(fields[2]) if len(fields) > 2 else 0
            result.append((int(fields[0]), float(fields[1]), pick_from))
    return result


def read_totals(path: str) -> List[int]:
    """Read a file with one total per line (the totals real players
    reached over their turns in a game of this length)"""
    with open(path, "r", encoding="utf-8") as f:
        return [int(line) for line in f if line.strip()]


def share_ahead(human_totals: Sequence[int], results: Sequence[GameResult]) -> float:
    """Return the share, in percent, of all pairings of a human total
    with a simulated robot total in which the human is ahead"""
    robot_totals = sorted(sum(robot) for robot, _ in results)
    n = len(robot_totals)
    ahead = 0
    for h in human_totals:
        # Number of robot totals strictly below h, by binary search
        lo, hi = 0, n
        while lo < hi:
            mid = (lo + hi) // 2
            if robot_totals[mid] < h:
                lo = mid + 1
            else:
                hi = mid
        ahead += lo
    return 100.0 * ahead / (n * len(human_totals))


def summarize(
    results: Sequence[GameResult],
) -> Tuple[float, List[float], float, float, List[float]]:
    """Return the robot's mean points per move, the statistics of its
    total per game (mean, p10, q1, median, q3, p90), the stand-in's
    share of won games, in percent, the stand-in's mean total, and the
    stand-in's margin over the robot (mean, median, p90)"""
    moves = [s for robot, _ in results for s in robot]
    totals = [float(sum(robot)) for robot, _ in results]
    pct = statistics.quantiles(totals, n=100, method="inclusive")
    stats = [statistics.mean(totals), pct[9], pct[24], pct[49], pct[74], pct[89]]
    wins = sum(1 for robot, human in results if human > sum(robot))
    margins = [float(human - sum(robot)) for robot, human in results]
    mpct = statistics.quantiles(margins, n=100, method="inclusive")
    return (
        statistics.mean(moves),
        stats,
        100.0 * wins / len(results),
        statistics.mean(float(human) for _, human in results),
        [statistics.mean(margins), mpct[49], mpct[89]],
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Simulate warm-up games")
    parser.add_argument("--locales", nargs="+", default=["is_IS", "en_US"])
    parser.add_argument("--games", type=int, default=300, help="games per setting")
    parser.add_argument(
        "--max-scores",
        default=DEFAULT_MAX_SCORES,
        help=f"comma-separated ceilings, 'none' for no ceiling (default {DEFAULT_MAX_SCORES})",
    )
    parser.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) - 2))
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument(
        "--target",
        type=float,
        default=13.5,
        help="suggest the highest ceiling whose mean is at most this many points per move",
    )
    parser.add_argument(
        "--human-totals",
        help="file with one total per line, as reached by real players over their "
        "turns; adds a column with the share of them ahead of the robot",
    )
    parser.add_argument(
        "--catchups",
        default="off",
        help="comma-separated settings of the ceiling's rise with the human's "
        "lead, each 'after:share' (as 20:0.5) or 'off' (default off)",
    )
    parser.add_argument(
        "--standins",
        default="novice",
        help=f"comma-separated stand-ins for the human, of {', '.join(STANDINS)} "
        "(default novice)",
    )
    args = parser.parse_args()
    max_scores = parse_max_scores(args.max_scores)
    catchups = parse_catchups(args.catchups)
    standins = [s.strip() for s in args.standins.split(",") if s.strip()]
    for s in standins:
        if s not in STANDINS:
            parser.error(f"unknown stand-in: {s}")
    human_totals = read_totals(args.human_totals) if args.human_totals else []

    tasks: List[Task] = [
        (lc, ms, cu, si, args.seed * 1_000_000 + n * 2)
        for lc in args.locales
        for si in standins
        for ms in max_scores
        for cu in catchups
        for n in range(args.games)
    ]
    t0 = time.time()
    with Pool(args.workers) as pool:
        results = pool.map(play_game, tasks, chunksize=4)
    elapsed = time.time() - t0

    print(
        f"{args.games} games per setting; robot: {DEFAULT_MOVES - 1} moves a game; "
        f"the novice stand-in plays moves of at most {STANDIN_MAX_SCORE} points"
    )
    print()
    header = (
        f"{'locale':<7} {'stand-in':<8} {'max_score':>9} {'catch-up':>9} {'pts/move':>8} "
        f"{'total':>6} {'p10':>5} {'q1':>5} {'median':>6} {'q3':>5} {'p90':>5} "
        f"{'stand-in wins':>13} {'its total':>9} {'margin':>7} {'median':>6} {'p90':>5}"
        + (f" {'real totals ahead':>17}" if human_totals else "")
    )
    print(header)
    print("-" * len(header))
    i = 0
    for lc in args.locales:
        for si in standins:
            suggestion: Optional[str] = None
            for ms in max_scores:
                for cu in catchups:
                    chunk = results[i : i + args.games]
                    i += args.games
                    per_move, (mean, p10, q1, med, q3, p90), wins, own, margin = (
                        summarize(chunk)
                    )
                    label = "none" if ms is None else str(ms)
                    cu_label = (
                        "off"
                        if cu is None
                        else f"{cu[0]}:{cu[1]:g}" + (f":{cu[2]}" if cu[2] else "")
                    )
                    print(
                        f"{lc:<7} {si:<8} {label:>9} {cu_label:>9} {per_move:8.1f} "
                        f"{mean:6.1f} {p10:5.0f} {q1:5.0f} {med:6.0f} {q3:5.0f} "
                        f"{p90:5.0f} {wins:12.0f}% {own:9.1f} {margin[0]:7.1f} "
                        f"{margin[1]:6.0f} {margin[2]:5.0f}"
                        + (
                            f" {share_ahead(human_totals, chunk):16.0f}%"
                            if human_totals and si == "novice"
                            else ""
                        )
                    )
                    if per_move <= args.target and ms is not None and cu is None:
                        if suggestion is None or int(suggestion) < ms:
                            suggestion = str(ms)
            if si == "novice" and None in catchups:
                print(
                    f"{lc}: highest max_score with at most {args.target} points "
                    f"per move, without catching up: "
                    f"{suggestion or 'none of those tried'}"
                )
            print()
    print(f"({len(tasks)} games in {elapsed:.0f} s with {args.workers} workers)")


if __name__ == "__main__":
    main()

