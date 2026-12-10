"""
Engine-level tests of the warm-up game (src/warmup.py), without HTTP.

The warm-up game is a short game against a gentler level-20 robot that is
never stored. These tests play it in-process: the cap on the number of
turns, the end of the game without rack adjustments, the opening rack
rule, the robot's ceiling, the untouched normal robots, the refusal of a
resignation, the rebuilding of a game from its recorded data, and the
suggested word.

They live in this directory because importing the game modules needs the
same environment as the end-to-end tests (see conftest.py); they use
neither the database nor the Flask app.
"""

from __future__ import annotations

import copy
import random
from typing import Any, Dict, Iterator, List, Tuple

import pytest

import warmup
from warmup import (
    HUMAN,
    ROBOT,
    WARMUP_LOCALES,
    WarmupGame,
    WarmupSettings,
    RobotTuning,
    count_vowels,
    find_hint,
    game_locale,
    process_move,
    robot_vocabulary,
)
from config import Error
from languages import set_game_locale
from skraflmechanics import Move, State
from skraflplayer import AutoPlayer
import autoplayers
import skraflmechanics
import skraflplayer


ALL_LOCALES = sorted(WARMUP_LOCALES)


def settings(
    moves: int = 5, max_score: Any = warmup.DEFAULT_MAX_SCORE, **robot: Any
) -> WarmupSettings:
    """Return warm-up settings with the given number of turns and robot tuning"""
    tuning = RobotTuning(max_score=max_score)
    tuning.update(robot)  # type: ignore[typeddict-item]
    return WarmupSettings(moves=moves, robot=tuning, variant="w-test")


def client_state(game: WarmupGame) -> Dict[str, Any]:
    """Return the game state that is sent to the client, as a plain dictionary"""
    return dict(game.human_state())


@pytest.fixture
def seeded(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """Return a function that seeds the tile draws and the robot's choices"""

    def seed(n: int) -> None:
        monkeypatch.setattr(skraflmechanics.Bag, "RNG", random.Random(n))
        monkeypatch.setattr(skraflplayer, "random", random.Random(n + 1))

    yield seed


def human_move(game: WarmupGame, kind: str) -> List[str]:
    """Return the move strings of a human move of the given kind:
    'word' (the suggested word, or a pass if there is none), 'pass'
    or 'exchange' (of the first two tiles of the rack)"""
    assert game.state is not None
    if kind == "word":
        hint = find_hint(game)
        return hint["moves"] if hint else ["pass"]
    if kind == "exchange":
        return ["exch=" + game.state.rack(HUMAN)[0:2]]
    return ["pass"]


def play(game: WarmupGame, kinds: List[str]) -> List[Dict[str, Any]]:
    """Play the human's moves of the given kinds; return the replies"""
    replies: List[Dict[str, Any]] = []
    for kind in kinds:
        reply = process_move(game, human_move(game, kind), game.num_moves())
        assert reply["result"] in (Error.LEGAL, Error.GAME_OVER), reply
        replies.append(reply)
    return replies


def move_scores(game: WarmupGame, player: int) -> List[int]:
    """Return the scores of the moves of one player"""
    assert game.state is not None
    return [mt.move.summary(game.state)[2] for mt in game.moves if mt.player == player]


class TestLocale:
    def test_game_languages(self) -> None:
        for lc in ALL_LOCALES:
            assert game_locale(lc) == lc
            assert game_locale(lc.replace("_", "-")) == lc

    def test_mapped_and_unknown(self) -> None:
        assert game_locale("is") == "is_IS"
        assert game_locale("nb") == "nb_NO"
        assert game_locale("no-NO") == "nb_NO"
        assert game_locale("en-AU") == "en_GB"
        assert game_locale("pl_XX") == "pl_PL"
        assert game_locale("no_NO") == "nb_NO"
        assert game_locale("nn") == "nn_NO"
        assert game_locale("en") == "en_US"
        assert game_locale(" is-IS ") == "is_IS"
        assert game_locale("de_DE") == "en_US"
        assert game_locale("xx") == "en_US"
        assert game_locale("") == "en_US"
        assert game_locale(None) == "en_US"

    def test_as_for_a_new_user(self) -> None:
        """The game language is the locale that anonymous sign-in gives
        a new user, wherever that is a game language"""
        from languages import to_supported_locale

        for lc in ("is", "is-IS", "en", "en-GB", "en_AU", "en-US", "pl", "nb", "nn-NO"):
            assert game_locale(lc) == to_supported_locale(lc.replace("-", "_"))


class TestStart:
    @pytest.mark.parametrize("lc", ALL_LOCALES)
    def test_new_game(self, lc: str) -> None:
        game = WarmupGame.start(lc, settings())
        assert game.state is not None
        assert game.locale == lc
        assert game.board_type == "explo"
        assert game.player_to_move() == HUMAN
        assert game.num_moves() == 0
        assert not game.is_over()
        assert game.progress_info() == {"made": 0, "total": 5, "robot_level": 20}
        # The racks and the bag make up the full tile set
        full = sorted(game.tileset.full_bag())
        in_play = game.state.rack(HUMAN) + game.state.rack(ROBOT)
        assert sorted(in_play + game.state.bag().contents()) == full
        assert game.initial_racks == [game.state.rack(HUMAN), game.state.rack(ROBOT)]

    def test_players(self) -> None:
        game = WarmupGame.start("is_IS", settings())
        state = client_state(game)
        assert state["autoplayer"] == [False, True]
        assert state["userid"] == ["", None]
        assert state["nickname"][0] == ""
        assert state["fullname"][0] == ""
        robot_name = autoplayers.autoplayer_name("is_IS", 20)
        assert state["nickname"][1] == robot_name
        assert state["fullname"][1] == robot_name
        assert "elo_delta" not in state and "elo_now" not in state


class TestOpeningRack:
    """The human's opening rack has no blank, two or three vowels and a word
    of four to six letters from the level-20 robot's word list"""

    GAMES = 60

    @pytest.mark.parametrize("lc", ALL_LOCALES)
    def test_rule_holds(self, lc: str, seeded: Any) -> None:
        vocab = robot_vocabulary(lc)
        assert vocab is not None
        for n in range(self.GAMES):
            seeded(1000 + n)
            game = WarmupGame.start(lc, settings())
            assert game.state is not None
            rack = game.state.rack(HUMAN)
            assert len(rack) == 7
            assert "?" not in rack
            assert 2 <= count_vowels(lc, rack) <= 3, rack
            # Look for the word with the standard move generator, which
            # chooses an axis at random on the empty board
            state = State(copy=game.state)
            words = [
                m.word()
                for m, _ in AutoPlayer(0, state).generate_best_moves(0)
                if isinstance(m, Move)
            ]
            assert any(4 <= len(w) <= 6 and w in vocab for w in words), rack

    def test_robot_rack_is_ordinary(self, seeded: Any) -> None:
        """Later draws are ordinary: the robot's rack may hold blanks"""
        blanks = 0
        for n in range(80):
            seeded(5000 + n)
            game = WarmupGame.start("en_US", settings())
            assert game.state is not None
            blanks += game.state.rack(ROBOT).count("?")
        assert blanks > 0


class TestCap:
    @pytest.mark.parametrize(
        "kinds",
        [
            ["word", "word", "word", "word", "word"],
            ["pass", "word", "exchange", "word", "pass"],
            ["exchange", "exchange", "pass", "pass", "word"],
        ],
    )
    def test_game_over_after_fifth_turn(self, kinds: List[str], seeded: Any) -> None:
        seeded(42)
        game = WarmupGame.start("en_US", settings())
        for n, kind in enumerate(kinds[:-1], start=1):
            [reply] = play(game, [kind])
            # The robot answered each of the first four turns
            assert reply["result"] == Error.LEGAL
            assert [p for p, _ in reply["newmoves"]] == [HUMAN, ROBOT]
            assert "lastmove" in reply
            assert game.progress_info() == {"made": n, "total": 5, "robot_level": 20}
        assert not game.is_over()
        [last] = play(game, kinds[-1:])
        assert game.is_over()
        assert last["result"] == Error.GAME_OVER
        # Nine moves: five by the human, four by the robot, alternating
        assert [mt.player for mt in game.moves] == [0, 1, 0, 1, 0, 1, 0, 1, 0]
        assert game.progress_info() == {"made": 5, "total": 5, "robot_level": 20}
        # The robot did not answer the last turn
        assert "lastmove" not in last
        # newmoves: the human's last move and the OVER entry, nothing between
        assert len(last["newmoves"]) == 2
        assert last["newmoves"][0][0] == HUMAN
        assert last["newmoves"][1] == (ROBOT, ("", "OVER", 0))

    def test_other_cap(self, seeded: Any) -> None:
        seeded(7)
        game = WarmupGame.start("is_IS", settings(moves=2))
        play(game, ["word", "pass"])
        assert game.is_over()
        assert len(game.moves) == 3

    def test_no_rack_adjustment(self, seeded: Any) -> None:
        for n in range(5):
            seeded(100 + n)
            game = WarmupGame.start("is_IS", settings())
            play(game, ["word"] * 5)
            assert game.state is not None
            # Both racks still hold tiles, which normally cost their value
            assert game.state.rack(HUMAN) and game.state.rack(ROBOT)
            expected = (sum(move_scores(game, HUMAN)), sum(move_scores(game, ROBOT)))
            assert game.final_scores() == expected
            state = client_state(game)
            assert tuple(state["scores"]) == expected
            # The full move list ends with the OVER entry, without adjustments
            entries = state["moves"] + state["newmoves"]
            assert entries[-1] == (ROBOT, ("", "OVER", 0))
            assert all(coord or tiles in ("PASS", "OVER") or tiles.startswith("EXCH")
                       for _, (coord, tiles, _) in entries)
            assert len(entries) == 10

    def test_moves_after_the_end(self, seeded: Any) -> None:
        seeded(3)
        game = WarmupGame.start("en_GB", settings())
        play(game, ["pass"] * 5)
        reply = process_move(game, ["pass"], game.num_moves())
        assert reply == {"result": Error.GAME_NOT_FOUND}
        assert len(game.moves) == 9


class TestRefusals:
    def test_resign_refused(self) -> None:
        game = WarmupGame.start("pl_PL", settings())
        reply = process_move(game, ["rsgn"], 0)
        assert reply["result"] == Error.NULL_MOVE
        assert game.num_moves() == 0
        assert not game.is_over()

    def test_challenge_refused(self) -> None:
        game = WarmupGame.start("nb_NO", settings())
        reply = process_move(game, ["chall"], 0)
        assert reply["result"] == Error.NOT_MANUAL_WORDCHECK
        assert game.num_moves() == 0

    def test_wrong_mcount(self) -> None:
        game = WarmupGame.start("nn_NO", settings())
        assert process_move(game, ["pass"], 1) == {"result": Error.OUT_OF_SYNC}
        assert game.num_moves() == 0

    def test_illegal_moves(self) -> None:
        game = WarmupGame.start("en_US", settings())
        assert game.state is not None
        rack = game.state.rack(HUMAN)
        # Not through the start square
        reply = process_move(game, [f"A1={rack[0]}", f"A2={rack[1]}"], 0)
        assert reply["result"] in (
            Error.FIRST_MOVE_NOT_THROUGH_START,
            Error.WORD_NOT_IN_DICTIONARY,
        )
        # Not in a line
        reply = process_move(game, [f"D4={rack[0]}", f"E5={rack[1]}"], 0)
        assert reply["result"] == Error.DISJOINT
        # No tiles at all
        assert process_move(game, [], 0)["result"] == Error.NULL_MOVE
        assert game.num_moves() == 0


class TestRobot:
    def test_ceiling(self, seeded: Any) -> None:
        for lc, ceiling in (("is_IS", 8), ("en_US", 10), ("pl_PL", 12)):
            for n in range(6):
                seeded(200 + n)
                game = WarmupGame.start(lc, settings(max_score=ceiling))
                play(game, ["word"] * 5)
                scores = move_scores(game, ROBOT)
                assert len(scores) == 4
                assert all(s <= ceiling for s in scores), (lc, scores)

    def test_no_ceiling(self, seeded: Any) -> None:
        seeded(9)
        game = WarmupGame.start("en_US", settings(max_score=None))
        play(game, ["word"] * 5)
        assert len(move_scores(game, ROBOT)) == 4

    def test_robot_settings_untouched(self, seeded: Any) -> None:
        before = copy.deepcopy(autoplayers.AUTOPLAYERS)
        for lc in ALL_LOCALES:
            seeded(300)
            game = WarmupGame.start(
                lc,
                settings(
                    max_score=10,
                    pick_from=5,
                    adaptive=False,
                    discard_best_ratio_winning=0.5,
                    discard_best_ratio_losing=0.5,
                ),
            )
            play(game, ["word", "pass"])
        assert autoplayers.AUTOPLAYERS == before
        # The normal level-20 robot is constructed as before
        for lc in ALL_LOCALES:
            set_game_locale(lc)
            state = State(locale=lc, tileset=WarmupGame(lc, settings()).tileset)
            robot = autoplayers.autoplayer_create(state, 20)
            assert type(robot) is skraflplayer.AutoPlayer_Custom
            apl = autoplayers.autoplayer_for_level(lc, 20)
            assert robot.pick_from == apl.kwargs.get("pick_from")
            assert robot.adaptive == apl.kwargs.get("adaptive")
            # ...and without a ceiling on the score of its moves
            assert robot.max_score is None
            assert "max_score" not in apl.kwargs

    def test_robot_kwargs_are_a_copy(self) -> None:
        kwargs = warmup.robot_kwargs("is_IS", RobotTuning(pick_from=3))
        assert kwargs.get("pick_from") == 3
        level_20 = autoplayers.autoplayer_for_level("is_IS", 20)
        assert level_20.kwargs.get("pick_from") == 30


def robot_moves_with_leads(game: WarmupGame) -> List[Tuple[int, int]]:
    """Return, for each of the robot's moves, the human's lead when the
    robot was to move, and the score of the move"""
    assert game.state is not None
    result: List[Tuple[int, int]] = []
    totals = [0, 0]
    for mt in game.moves:
        score = mt.move.summary(game.state)[2]
        if mt.player == ROBOT:
            result.append((totals[HUMAN] - totals[ROBOT], score))
        totals[mt.player] += score
    return result


class TestCatchingUp:
    """The ceiling on the robot's moves rises with the human's lead"""

    CATCHUP: Dict[str, Any] = dict(
        catchup_after=20, catchup_share=0.5, catchup_pick_from=5
    )

    def test_default_settings_catch_up(self) -> None:
        robot = warmup.default_settings()["robot"]
        assert robot.get("catchup_after") == warmup.DEFAULT_CATCHUP_AFTER
        assert robot.get("catchup_share") == warmup.DEFAULT_CATCHUP_SHARE
        assert robot.get("catchup_pick_from") == warmup.DEFAULT_CATCHUP_PICK_FROM

    def test_ceiling_rises_with_the_lead(self) -> None:
        ceiling = warmup.catchup_ceiling
        # The tuning's own ceiling up to a lead of 'after' points
        for lead in (-30, 0, 19, 20):
            assert ceiling(20, lead, 20, 0.5) == 20
        # Half of the lead beyond that is added
        assert ceiling(20, 21, 20, 0.5) == 20
        assert ceiling(20, 22, 20, 0.5) == 21
        assert ceiling(20, 60, 20, 0.5) == 40
        assert ceiling(20, 120, 20, 0.5) == 70
        assert ceiling(20, 60, 20, 1.0) == 60
        assert ceiling(18, 60, 30, 0.25) == 25

    def test_no_catching_up_without_a_share(self) -> None:
        # As in a game started before the robot could catch up, whose
        # token has no such fields
        ceiling = warmup.catchup_ceiling
        assert ceiling(20, 100, None, None) == 20
        assert ceiling(20, 100, 20, None) == 20
        assert ceiling(20, 100, 20, 0.0) == 20
        assert ceiling(20, 100, None, 0.5) == 20
        assert ceiling(None, 100, 20, 0.5) is None
        assert not warmup.is_catching_up(100, RobotTuning(max_score=20))
        assert not warmup.is_catching_up(100, RobotTuning(catchup_after=20))
        assert not warmup.is_catching_up(
            100, RobotTuning(catchup_after=20, catchup_share=0.0)
        )
        assert not warmup.is_catching_up(
            20, RobotTuning(catchup_after=20, catchup_share=0.5)
        )
        assert warmup.is_catching_up(
            21, RobotTuning(catchup_after=20, catchup_share=0.5)
        )

    def test_raised_ceiling_is_below_the_lead(self) -> None:
        # With the lead it starts from at least the ceiling, and a share
        # of at most one: a move it allows cannot take the lead
        for share in (0.25, 0.5, 0.75):
            for lead in range(21, 300):
                ceiling = warmup.catchup_ceiling(20, lead, 20, share)
                assert ceiling is not None and ceiling < lead
        # A share of one can draw level, and no more
        for lead in range(21, 300):
            assert warmup.catchup_ceiling(20, lead, 20, 1.0) == lead

    def test_moves_stay_within_the_ceiling_of_the_moment(self, seeded: Any) -> None:
        raised = 0
        for lc in ("en_US", "is_IS", "pl_PL"):
            for n in range(8):
                seeded(700 + n)
                game = WarmupGame.start(lc, settings(**self.CATCHUP))
                # The human places the suggested word in every turn
                play(game, ["word"] * 5)
                moves = robot_moves_with_leads(game)
                assert len(moves) == 4
                for lead, score in moves:
                    ceiling = warmup.catchup_ceiling(20, lead, 20, 0.5)
                    assert ceiling is not None
                    assert score <= ceiling, (lc, n, lead, score)
                    if lead > 20:
                        # Catching up: the gap narrows, the lead is not taken
                        assert score < lead, (lc, n, lead, score)
                    if score > 20:
                        raised += 1
        # The raised ceiling was put to use in some of these games
        assert raised > 0

    def test_robot_scores_more_against_a_human_far_ahead(self, seeded: Any) -> None:
        def robot_total(**robot: Any) -> int:
            total = 0
            for n in range(12):
                seeded(800 + n)
                game = WarmupGame.start("en_US", settings(**robot))
                play(game, ["word"] * 5)
                total += sum(move_scores(game, ROBOT))
            return total

        assert robot_total(**self.CATCHUP) > robot_total()

    def test_a_human_who_is_not_ahead_meets_the_same_robot(self, seeded: Any) -> None:
        # The human passes throughout: the robot is never behind, and
        # plays the same game with and without the catching up
        def robot_scores(**robot: Any) -> List[int]:
            seeded(900)
            game = WarmupGame.start("en_US", settings(**robot))
            play(game, ["pass"] * 5)
            return move_scores(game, ROBOT)

        assert robot_scores(**self.CATCHUP) == robot_scores()

    def test_tuning_fields(self) -> None:
        parse = warmup.parse_robot_tuning
        tuning = parse(dict(max_score=20, **self.CATCHUP))
        assert tuning.get("catchup_after") == 20
        assert tuning.get("catchup_share") == 0.5
        assert tuning.get("catchup_pick_from") == 5
        assert parse({"catchup_share": 1}).get("catchup_share") == 1.0
        # A tuning without them is still one (a token from before)
        assert "catchup_share" not in parse({"max_score": 20})
        for bad in (
            {"catchup_after": -1},
            {"catchup_after": 2.5},
            {"catchup_after": True},
            {"catchup_share": -0.1},
            {"catchup_share": 1.5},
            {"catchup_share": "half"},
            {"catchup_pick_from": 0},
            {"catchup_pick_from": 1.5},
            {"catchup_pick_from": True},
        ):
            with pytest.raises(ValueError):
                parse(bad)


class TestRebuild:
    def test_round_trip(self, seeded: Any) -> None:
        for lc in ALL_LOCALES:
            seeded(400)
            game = WarmupGame.start(lc, settings())
            play(game, ["word", "exchange", "word"])
            rebuilt = WarmupGame.rebuild(game.data())
            assert rebuilt.data() == game.data()
            # A rebuilt game, like a reloaded stored game, has no 'last move'
            game.last_move = None
            assert rebuilt.human_state() == game.human_state()
            assert rebuilt.progress_info() == game.progress_info()

    def test_play_on_after_rebuild(self, seeded: Any) -> None:
        seeded(500)
        game = WarmupGame.start("is_IS", settings())
        play(game, ["word", "word"])
        rebuilt = WarmupGame.rebuild(game.data())
        play(rebuilt, ["word", "word", "word"])
        assert rebuilt.is_over()
        assert len(rebuilt.moves) == 9

    def test_bad_data(self) -> None:
        game = WarmupGame.start("en_US", settings())
        data = game.data()
        bad_locale = dict(data, lc="de_DE")
        with pytest.raises(ValueError):
            WarmupGame.rebuild(bad_locale)  # type: ignore[arg-type]
        bad_move = dict(data, mv=[("", "RSGN", "abcdefg")])
        with pytest.raises(ValueError):
            WarmupGame.rebuild(bad_move)  # type: ignore[arg-type]
        bad_tile = dict(data, mv=[("", "PASS", "abc€")])
        with pytest.raises(KeyError):
            WarmupGame.rebuild(bad_tile)  # type: ignore[arg-type]
        too_many = dict(data, mv=[("", "PASS", data["ir"][i % 2]) for i in range(11)])
        with pytest.raises(ValueError):
            WarmupGame.rebuild(too_many)  # type: ignore[arg-type]


class TestHint:
    def candidates(
        self, game: WarmupGame, any_score: bool = False
    ) -> List[Tuple[int, str, int]]:
        """All moves that the selection rules allow, as (score, word, tiles);
        with any_score, also those that score more than the limit"""
        assert game.state is not None
        set_game_locale(game.locale)
        vocab = robot_vocabulary(game.locale)
        assert vocab is not None
        limit = 10**6 if any_score else max(12, 1.5 * game.best_human_score())
        result: List[Tuple[int, str, int]] = []
        state = State(copy=game.state)
        for m, score in AutoPlayer(0, state).generate_best_moves(0):
            assert isinstance(m, Move)
            w = m.word()
            if (
                3 <= len(w) <= 6
                and m.num_covers() >= 2
                and all(c.tile != "?" for c in m.covers())
                and w in vocab
                and score <= limit
            ):
                result.append((score, w, m.num_covers()))
        return result

    @pytest.mark.parametrize("lc", ALL_LOCALES)
    def test_selection_rules(self, lc: str, seeded: Any) -> None:
        for n in range(3):
            seeded(600 + n)
            game = WarmupGame.start(lc, settings())
            for _ in range(4):
                hint = find_hint(game)
                allowed = self.candidates(game)
                suitable = self.candidates(game, any_score=True)
                if hint is None:
                    assert not suitable
                    play(game, ["pass"])
                    continue
                # Deterministic
                assert find_hint(game) == hint
                if allowed:
                    # The best allowed score, by the shortest allowed word
                    best = max(s for s, _, _ in allowed)
                else:
                    # Every suitable word is above the limit: the lowest one
                    allowed = suitable
                    best = min(s for s, _, _ in allowed)
                assert hint["score"] == best
                shortest = min(len(w) for s, w, _ in allowed if s == best)
                assert len(hint["word"]) == shortest
                assert hint["word"].lower() in [w for _, w, _ in allowed]
                assert len(hint["moves"]) >= 2
                assert all("?" not in mv for mv in hint["moves"])
                # The hint is a move that is accepted, for the score given
                reply = process_move(game, hint["moves"], game.num_moves())
                assert reply["result"] in (Error.LEGAL, Error.GAME_OVER)
                assert move_scores(game, HUMAN)[-1] == hint["score"]

    def test_limit_follows_best_move(self, seeded: Any) -> None:
        """Once the human has scored more than 8, the limit is 1.5 x the best"""
        seeded(700)
        game = WarmupGame.start("en_US", settings())
        for _ in range(4):
            hint = find_hint(game)
            if hint is not None and self.candidates(game):
                assert hint["score"] <= max(12, 1.5 * game.best_human_score())
            play(game, ["word"])

    @pytest.mark.parametrize("lc", ALL_LOCALES)
    def test_first_move_always_has_a_hint(self, lc: str, seeded: Any) -> None:
        """The opening rack holds a suitable word, so there is a suggestion
        even when every such word scores more than the limit"""
        for n in range(60):
            seeded(900 + n)
            game = WarmupGame.start(lc, settings())
            hint = find_hint(game)
            assert hint is not None
            if hint["score"] > 12:
                # Nothing within the limit, and nothing lower than this
                assert not self.candidates(game)
                suitable = self.candidates(game, any_score=True)
                assert hint["score"] == min(s for s, _, _ in suitable)
            reply = process_move(game, hint["moves"], game.num_moves())
            assert reply["result"] == Error.LEGAL

    def test_lowest_word_when_all_are_above_the_limit(
        self, seeded: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With a limit that no word can meet, the suggestion is the
        lowest-scoring suitable word, by the shortest such word"""
        monkeypatch.setattr(warmup, "HINT_SCORE_FLOOR", 0)
        seeded(950)
        game = WarmupGame.start("en_US", settings())
        suitable = self.candidates(game, any_score=True)
        assert suitable
        hint = find_hint(game)
        assert hint is not None
        assert find_hint(game) == hint
        lowest = min(s for s, _, _ in suitable)
        assert hint["score"] == lowest
        assert len(hint["word"]) == min(len(w) for s, w, _ in suitable if s == lowest)

    def test_blank_only_rack(self) -> None:
        game = WarmupGame.start("en_US", settings())
        assert game.state is not None
        game.state.set_rack(HUMAN, "??")
        assert find_hint(game) is None

    def test_no_hint_when_over(self, seeded: Any) -> None:
        seeded(800)
        game = WarmupGame.start("en_US", settings(moves=1))
        play(game, ["pass"])
        assert find_hint(game) is None

