"""

    Tests of the shared pieces of move handling

    Copyright © 2026 Miðeind ehf.

    The parsing of moves (from the strings a client sends, and from the
    summaries in a stored move list), the generator of all legal moves
    and the vowels of each language are used by the normal games and by
    the warm-up game alike. These tests pin their behaviour down
    directly. They need no database; they live in this directory because
    importing the game modules needs the application's environment, which
    this directory's conftest sets up.

"""

from __future__ import annotations

from typing import List

import random

import pytest

import skraflplayer
from languages import set_game_locale, tileset_for_locale, vowels_for_locale
from skraflmechanics import (
    ChallengeMove,
    ExchangeMove,
    Move,
    PassMove,
    ResignMove,
    ResponseMove,
    State,
    move_from_client,
    move_from_summary,
)
from skraflplayer import MoveGenerator


def new_state(lc: str = "en_US") -> State:
    """Return a fresh state in the given game language, with racks drawn"""
    set_game_locale(lc)
    return State(locale=lc, tileset=tileset_for_locale(lc))


class TestMoveFromClient:
    def test_pass_exchange_challenge(self) -> None:
        assert isinstance(move_from_client(["pass"], 0), PassMove)
        assert isinstance(move_from_client(["chall"], 0), ChallengeMove)
        m = move_from_client(["exch=abc"], 0)
        assert isinstance(m, ExchangeMove)
        assert m.summary(new_state()) == ("", "EXCH abc", 0)

    def test_resignation_forfeits_the_points_given(self) -> None:
        m = move_from_client(["rsgn"], 37)
        assert isinstance(m, ResignMove)
        assert m.summary(new_state()) == ("", "RSGN", -37)

    def test_tiles(self) -> None:
        m = move_from_client(["H7=c", "H8=?a", "H9=t"], 0)
        assert isinstance(m, Move)
        covers = [(c.row, c.col, c.tile, c.letter) for c in m.covers()]
        assert covers == [(7, 6, "c", "c"), (7, 7, "?", "a"), (7, 8, "t", "t")]

    def test_a_special_move_ends_the_parsing(self) -> None:
        # As before: the first special string decides, whatever follows
        assert isinstance(move_from_client(["pass", "H8=a"], 0), PassMove)
        assert isinstance(move_from_client(["H8=a", "rsgn"], 5), ResignMove)

    @pytest.mark.parametrize(
        "movelist",
        [[], ["nonsense"], ["Z9=a"], ["H=a"], ["H8"], ["H8=?"]],
    )
    def test_what_cannot_be_understood_is_an_empty_move(self, movelist: List[str]) -> None:
        # The parsing stops without an exception, and the move that is
        # returned holds no tiles: the legality check refuses it
        m = move_from_client(movelist, 0)
        assert isinstance(m, Move)
        assert m.num_covers() == 0

    def test_parsing_stops_at_the_first_bad_string(self) -> None:
        m = move_from_client(["H7=c", "nonsense", "H9=t"], 0)
        assert isinstance(m, Move)
        assert m.num_covers() == 1


class TestMoveFromSummary:
    def test_special_moves(self) -> None:
        board = new_state().board()
        assert isinstance(move_from_summary(board, "", "PASS"), PassMove)
        assert isinstance(move_from_summary(board, "", "CHALL"), ChallengeMove)
        assert isinstance(move_from_summary(board, "", "RESP", -10), ResponseMove)
        m = move_from_summary(board, "", "EXCH abc")
        assert isinstance(m, ExchangeMove)
        assert m.summary(new_state()) == ("", "EXCH abc", 0)
        m = move_from_summary(board, "", "RSGN", -37)
        assert isinstance(m, ResignMove)
        assert m.summary(new_state()) == ("", "RSGN", -37)

    def test_tile_moves_in_both_directions(self) -> None:
        state = new_state()
        m = move_from_summary(state.board(), "H7", "c?at")
        assert isinstance(m, Move)
        assert [(c.row, c.col, c.tile, c.letter) for c in m.covers()] == [
            (7, 6, "c", "c"), (7, 7, "?", "a"), (7, 8, "t", "t"),
        ]
        m = move_from_summary(state.board(), "8G", "cat")
        assert isinstance(m, Move)
        assert [(c.row, c.col) for c in m.covers()] == [(6, 7), (7, 7), (8, 7)]

    def test_what_is_not_a_move_is_none(self) -> None:
        board = new_state().board()
        # A coordinate without tiles, nothing at all, and an unknown word
        assert move_from_summary(board, "H8", "") is None
        assert move_from_summary(board, "", "") is None
        assert move_from_summary(board, "", "OVER") is None

    def test_round_trip_of_generated_moves(self) -> None:
        state = new_state("is_IS")
        moves = MoveGenerator(state).all_moves()
        assert moves
        for m in moves[0:50]:
            coord, tiles, score = m.summary(state)
            again = move_from_summary(state.board(), coord, tiles, score)
            assert isinstance(again, Move)
            assert again.summary(state) == (coord, tiles, score)


class TestMoveGenerator:
    def test_first_moves_are_horizontal_and_the_same_every_time(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        state = new_state()
        ssq_row, _ = state.board().start_square
        summaries = None
        for seed in range(8):
            # Whatever the robots' random choices would be
            monkeypatch.setattr(skraflplayer, "random", random.Random(seed))
            moves = MoveGenerator(state).all_moves()
            assert all(m.row == ssq_row for m in moves)
            assert all(c.row == ssq_row for m in moves for c in m.covers())
            this = sorted(m.summary(state) for m in moves)
            assert summaries is None or this == summaries
            summaries = this

    def test_the_robots_choose_an_orientation_at_random(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The base class is unchanged: over some seeds, both orientations occur
        state = new_state()
        seen = set()
        for seed in range(16):
            monkeypatch.setattr(skraflplayer, "random", random.Random(seed))
            apl = skraflplayer.AutoPlayer(0, state)
            best = apl.generate_best_moves(1)
            if best:
                coord = best[0].move.summary(state)[0]
                seen.add(coord[0].isalpha())
        assert seen == {True, False}


class TestVowels:
    def test_vowels_of_the_game_languages(self) -> None:
        assert vowels_for_locale("en_US") == frozenset("aeiou")
        assert vowels_for_locale("en_GB") == vowels_for_locale("en_US")
        assert vowels_for_locale("is_IS") == frozenset("aáeéiíoóuúyýæö")
        assert vowels_for_locale("pl_PL") == frozenset("aąeęioóuy")
        assert vowels_for_locale("nb_NO") == vowels_for_locale("nn_NO")
        assert {"æ", "ø", "å", "y"} <= vowels_for_locale("nb_NO")
        # A language without an entry of its own gets the English vowels
        assert vowels_for_locale("xx_XX") == vowels_for_locale("en_US")

    @pytest.mark.parametrize("lc", ["is_IS", "en_US", "en_GB", "pl_PL", "nb_NO", "nn_NO"])
    def test_the_tiles_of_each_language_have_vowels_and_consonants(self, lc: str) -> None:
        tiles = set(tileset_for_locale(lc).scores) - {"?"}
        vowels = vowels_for_locale(lc)
        assert tiles & vowels
        assert tiles - vowels

