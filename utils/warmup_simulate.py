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
    robot's total over its moves. The human is played by a stand-in: the
    level-20 robot of the language, limited to moves of at most 20 points.
    The stand-in's share of won games is shown too.

    The games are played exactly as the server plays them (opening rack
    rule, move cap, the warm-up robot); nothing is stored and no database
    is read or written. The script needs the same environment variables
    as the test suites (see CLAUDE.md), since importing the game modules
    reads the server configuration.

    Usage:

        venv/bin/python utils/warmup_simulate.py [--locales is_IS en_US]
            [--games 300] [--max-scores none,20,18,16,14,12,10]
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
    robot_kwargs,
)

# The stand-in for the human never plays a move worth more than this
STANDIN_MAX_SCORE = 20

DEFAULT_MAX_SCORES = "none,20,18,16,14,12,10"

# One simulation task: (locale, max_score, seed)
Task = Tuple[str, Optional[int], int]
# The result of one game: the robot's move scores and the stand-in's total
GameResult = Tuple[List[int], int]


def play_game(task: Task) -> GameResult:
    """Play one warm-up game; return the robot's move scores
    and the stand-in's total"""
    locale, max_score, seed = task
    # Reproducible draws and choices within this process
    setattr(skraflmechanics.Bag, "RNG", random.Random(seed))
    setattr(skraflplayer, "random", random.Random(seed + 1))
    # The default tuning of the warm-up robot, with the ceiling under test
    tuning = RobotTuning(**default_settings()["robot"])
    tuning["max_score"] = max_score
    settings = WarmupSettings(moves=DEFAULT_MOVES, robot=tuning, variant="sim")
    game = WarmupGame.start(locale, settings)
    standin_kwargs = robot_kwargs(locale, RobotTuning())
    while not game.is_over():
        assert game.state is not None
        standin = WarmupRobot(game.state, max_score=STANDIN_MAX_SCORE, **standin_kwargs)
        game.register_move(standin.generate_move())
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


def summarize(results: Sequence[GameResult]) -> Tuple[float, List[float], float]:
    """Return the robot's mean points per move, the statistics of its
    total per game (mean, p10, q1, median, q3, p90) and the stand-in's
    share of won games, in percent"""
    moves = [s for robot, _ in results for s in robot]
    totals = [float(sum(robot)) for robot, _ in results]
    pct = statistics.quantiles(totals, n=100, method="inclusive")
    stats = [statistics.mean(totals), pct[9], pct[24], pct[49], pct[74], pct[89]]
    wins = sum(1 for robot, human in results if human > sum(robot))
    return statistics.mean(moves), stats, 100.0 * wins / len(results)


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
    args = parser.parse_args()
    max_scores = parse_max_scores(args.max_scores)
    human_totals = read_totals(args.human_totals) if args.human_totals else []

    tasks: List[Task] = [
        (lc, ms, args.seed * 1_000_000 + n * 2)
        for lc in args.locales
        for ms in max_scores
        for n in range(args.games)
    ]
    t0 = time.time()
    with Pool(args.workers) as pool:
        results = pool.map(play_game, tasks, chunksize=4)
    elapsed = time.time() - t0

    print(
        f"{args.games} games per setting; robot: {DEFAULT_MOVES - 1} moves a game; "
        f"stand-in: level-20 robot, moves of at most {STANDIN_MAX_SCORE} points"
    )
    print()
    header = (
        f"{'locale':<7} {'max_score':>9} {'pts/move':>8} {'total':>6} "
        f"{'p10':>5} {'q1':>5} {'median':>6} {'q3':>5} {'p90':>5} {'stand-in wins':>13}"
        + (f" {'real totals ahead':>17}" if human_totals else "")
    )
    print(header)
    print("-" * len(header))
    i = 0
    for lc in args.locales:
        suggestion: Optional[str] = None
        for ms in max_scores:
            chunk = results[i : i + args.games]
            i += args.games
            per_move, (mean, p10, q1, med, q3, p90), wins = summarize(chunk)
            label = "none" if ms is None else str(ms)
            print(
                f"{lc:<7} {label:>9} {per_move:8.1f} {mean:6.1f} {p10:5.0f} {q1:5.0f} "
                f"{med:6.0f} {q3:5.0f} {p90:5.0f} {wins:12.0f}%"
                + (f" {share_ahead(human_totals, chunk):16.0f}%" if human_totals else "")
            )
            if per_move <= args.target and ms is not None:
                if suggestion is None or int(suggestion) < ms:
                    suggestion = str(ms)
        print(
            f"{lc}: highest max_score with at most {args.target} points per move: "
            f"{suggestion or 'none of those tried'}"
        )
        print()
    print(f"({len(tasks)} games in {elapsed:.0f} s with {args.workers} workers)")


if __name__ == "__main__":
    main()

