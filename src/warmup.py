"""

    Warm-up game for new players of the Explo app

    Copyright © 2026 Miðeind ehf.
    Author: Vilhjálmur Þorsteinsson

    The Creative Commons Attribution-NonCommercial 4.0
    International Public License (CC-BY-NC 4.0) applies to this software.
    For further information, see https://github.com/mideind/Netskrafl


    This module implements the warm-up game: a short game of a fixed
    number of turns against a gentler version of the level-20 robot,
    offered to brand-new players of the Explo app before they have an
    account.

    A warm-up game is never stored. The server deals the tiles, checks
    the moves and plays the robot, but keeps nothing between requests:
    the client holds the game, as a signed token, and sends it back with
    each call. Nothing in this module writes to the database, sends a
    Firebase notification or touches a user, a game, a rating or any
    statistic.

    The game is played by WarmupGame, a subclass of Game whose storing
    methods do nothing, so that the client receives exactly the JSON it
    gets for a normal robot game. The robot is WarmupRobot, a subclass of
    the level-20 robot class with a ceiling on the score of the move it
    picks. The normal robots are not changed in any way.

    The contract between the app and this module is in the app
    repository (doc/first-game/warmup-api.md).

"""

from __future__ import annotations

from typing import (
    Any,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    TypedDict,
    Union,
    cast,
)

import base64
import binascii
import hashlib
import hmac
import json
import logging
import re
from datetime import UTC, datetime, timedelta
from functools import wraps

from flask import Blueprint, request
from flask.typing import ResponseReturnValue

from config import (
    ANONYMOUS_PREFIX,
    DEFAULT_LOCALE,
    FLASK_SESSION_KEY,
    Error,
    ResponseType,
    RouteType,
)
from basics import is_cron_request, jsonify, RequestData
from applog import log_fields
from auth import authorized_as_anonymous, firebase_key
from cache import memcache
from languages import (
    RECOGNIZED_TO_SUPPORTED_LOCALES,
    set_game_locale,
    to_supported_locale,
)
from wordbase import Wordbase
from dawgdictionary import PackedDawgDictionary
from skrafldb import ConfigModel, PrefsDict, UserModel
from skraflmechanics import (
    BOARD_SIZE,
    Board,
    ChallengeMove,
    ExchangeMove,
    Move,
    MoveBase,
    MoveSummaryTuple,
    PassMove,
    Rack,
    State,
)
from skraflplayer import (
    AutoPlayer,
    AutoPlayer_Custom,
    AutoPlayerKwargs,
    LeftPermutationNavigator,
    MoveList as ScoredMoveList,
)
from skraflgame import ClientStateDict, Game, MoveTuple
from autoplayers import ADAPTIVE, autoplayer_for_level, autoplayer_name


# The game languages of the warm-up; anything else is played as WARMUP_DEFAULT_LOCALE
WARMUP_LOCALES = frozenset(("is_IS", "en_US", "en_GB", "nb_NO", "nn_NO", "pl_PL"))
WARMUP_DEFAULT_LOCALE = "en_US"

# The warm-up opponent is the level-20 (adaptive) robot of the game language
ROBOT_LEVEL = ADAPTIVE

# The human is player 0 and moves first; the robot is player 1
HUMAN = 0
ROBOT = 1

# The board type of a warm-up game
WARMUP_BOARD_TYPE = "explo"

# Default number of the human's turns in a warm-up game
DEFAULT_MOVES = 5

# Default ceiling on the score of the robot's moves, chosen by
# simulation (utils/warmup_simulate.py, 600 games per setting against a
# stand-in that plays the level-20 robot's moves of at most 20 points).
# With a ceiling of 20 the robot averages 13.7 points per move in both
# Icelandic and U.S. English (12.4 and 12.7 with 18; 14.8 and 14.5 with
# 22; 20.3 and 16.8 with no ceiling). Set against the totals that real
# new players reached over five moves of an ordinary first game, 20 puts
# about three in four of them ahead of the robot at the end, which is the
# aim; 18 puts about 82% ahead and 22 about 71%. The opening rack rule
# and the guidance in the app should raise the share somewhat, so the
# ceiling is the first thing to revisit when real figures arrive; it is
# changed in the configuration document, not here.
DEFAULT_MAX_SCORE = 20
# The level-20 robot leaves out a larger share of its best candidates when
# it is ahead than when it is behind. The warm-up robot leaves out the same
# share either way.
DEFAULT_DISCARD_BEST_RATIO = 0.25
# Catching up. A human who plays well, or who accepts every suggested
# word, is soon far ahead of a robot that never plays more than
# DEFAULT_MAX_SCORE points a move, and the game is no contest. So the
# ceiling rises with the human's lead: when the robot is to move and the
# human leads by more than DEFAULT_CATCHUP_AFTER points, the ceiling is
# raised by DEFAULT_CATCHUP_SHARE of the lead beyond that. With a ceiling
# of 20, a lead of 20 and a share of one half, a lead of 60 points gives
# a ceiling of 40. The raised ceiling is always below the lead (as long
# as the lead it starts from is at least the ceiling and the share at
# most one), so a move it allows narrows the gap and never takes the
# lead; and a new player, who is seldom that far ahead, meets the robot
# as it was.
# The ceiling alone changes little, as the level-20 robot picks at random
# among its 30 best candidates and leaves the best of them out. So while
# it is catching up the robot also picks among only its
# DEFAULT_CATCHUP_PICK_FROM best candidates within the ceiling, and
# leaves none out. Its word list stays the level-20 robot's.
# By simulation (utils/warmup_simulate.py, 400 games per setting, U.S.
# English / Icelandic), the mean margin of the human over the robot at
# the end, without catching up and with these defaults:
#   a stand-in for a new player (moves of at most 20 points)  12 / 13   10 / 11
#   a player who places every suggested word                  51 / 61   38 / 46
#   the robot of the common words (level 15) as the human     42 / 58   27 / 34
# and the share of real new players' totals ahead of the robot goes from
# 76% to 75% / 73%. The human stand-ins win as often as before: the robot
# narrows the gap and does not turn the game.
DEFAULT_CATCHUP_AFTER = 20
DEFAULT_CATCHUP_SHARE = 0.5
DEFAULT_CATCHUP_PICK_FROM = 5

# The opening rack of the human must hold at least one word of this
# many letters from the level-20 robot's word list
OPENING_WORD_MIN = 4
OPENING_WORD_MAX = 6
# ...and this many vowels
OPENING_VOWELS_MIN = 2
OPENING_VOWELS_MAX = 3
# Number of racks drawn at most while looking for an acceptable opening rack
OPENING_MAX_DRAWS = 1000

# The vowels of each game language, for the opening rack rule
VOWELS: Mapping[str, str] = {
    "is_IS": "aáeéiíoóuúyýæö",
    "en_US": "aeiou",
    "en_GB": "aeiou",
    "nb_NO": "aeiouyæøå",
    "nn_NO": "aeiouyæøå",
    "pl_PL": "aąeęioóuy",
}

# Selection rules of the suggested word (hint)
HINT_WORD_MIN = 3
HINT_WORD_MAX = 6
HINT_MIN_TILES = 2
HINT_SCORE_FLOOR = 12
HINT_SCORE_FACTOR = 1.5
# Sort key of a candidate: score (negated or not), word length, position
HintKey = Tuple[int, int, List[Tuple[int, int]]]


class RobotTuning(TypedDict, total=False):
    """Tuning of the warm-up robot. max_score is the ceiling on the
    score of the moves it picks (None for no ceiling); catchup_after and
    catchup_share raise that ceiling when the human is far ahead (see
    catchup_ceiling(); without a share there is no catching up), and
    catchup_pick_from is then the number of its best candidates that the
    robot picks among; the other keys override the level-20 robot's own
    constructor arguments."""

    max_score: Optional[int]
    catchup_after: int
    catchup_share: float
    catchup_pick_from: int
    pick_from: int
    adaptive: bool
    discard_best_ratio_winning: float
    discard_best_ratio_losing: float


class WarmupSettings(TypedDict):
    """The settings in force for one warm-up game, fixed when it starts"""

    # The human's number of turns
    moves: int
    # Tuning of the robot
    robot: RobotTuning
    # The variant reported to the app and written to the log
    variant: str


class WarmupProgressDict(TypedDict):
    """The 'warmup' field of the replies: the human's turns made and in all,
    and the level of the robot (so that the app can show its picture)"""

    made: int
    total: int
    robot_level: int


class HintDict(TypedDict):
    """A suggested word for the human"""

    word: str
    score: int
    moves: List[str]


def default_settings() -> WarmupSettings:
    """Return the default settings of a warm-up game"""
    return WarmupSettings(
        moves=DEFAULT_MOVES,
        robot=RobotTuning(
            max_score=DEFAULT_MAX_SCORE,
            catchup_after=DEFAULT_CATCHUP_AFTER,
            catchup_share=DEFAULT_CATCHUP_SHARE,
            catchup_pick_from=DEFAULT_CATCHUP_PICK_FROM,
            discard_best_ratio_winning=DEFAULT_DISCARD_BEST_RATIO,
            discard_best_ratio_losing=DEFAULT_DISCARD_BEST_RATIO,
        ),
        variant="w1",
    )


def game_locale(lc: Optional[str]) -> str:
    """Map a locale from a request (what the app sends at anonymous sign-in:
    its language setting, perhaps a bare language code such as 'is' or a
    form with a hyphen) to a warm-up game language. The mapping is the one
    that gives a new user their locale: hyphens become underscores and the
    result goes through to_supported_locale(), so that 'is' gives 'is_IS'
    and 'en-AU' gives 'en_GB', and an empty locale gives DEFAULT_LOCALE.
    A supported locale that is not a game language (such as 'no_NO')
    is played in the game language of its language code ('nb_NO'), and
    anything else is played as WARMUP_DEFAULT_LOCALE."""
    lc = to_supported_locale((lc or "").strip().replace("-", "_") or DEFAULT_LOCALE)
    if lc in WARMUP_LOCALES:
        return lc
    mapped = RECOGNIZED_TO_SUPPORTED_LOCALES.get(lc.split("_")[0])
    if mapped is not None and mapped in WARMUP_LOCALES:
        return mapped
    return WARMUP_DEFAULT_LOCALE


def robot_kwargs(locale: str, tuning: RobotTuning) -> AutoPlayerKwargs:
    """Return the constructor arguments of the warm-up robot: a copy of
    the level-20 robot's own, with the overrides in the tuning. The
    shared dictionary of the level-20 robot is never modified."""
    apl = autoplayer_for_level(locale, ROBOT_LEVEL)
    kwargs = AutoPlayerKwargs(**apl.kwargs)
    if (pick_from := tuning.get("pick_from")) is not None:
        kwargs["pick_from"] = pick_from
    if (adaptive := tuning.get("adaptive")) is not None:
        kwargs["adaptive"] = adaptive
    if (ratio := tuning.get("discard_best_ratio_winning")) is not None:
        kwargs["discard_best_ratio_winning"] = ratio
    if (ratio := tuning.get("discard_best_ratio_losing")) is not None:
        kwargs["discard_best_ratio_losing"] = ratio
    return kwargs


def robot_vocabulary(locale: str) -> Optional[PackedDawgDictionary]:
    """Return the word list of the level-20 robot of the given language"""
    vocab = autoplayer_for_level(locale, ROBOT_LEVEL).kwargs.get("vocab")
    return Wordbase.dawg_for_vocab(vocab) if vocab else None


class AllMoves(AutoPlayer):
    """Generates every legal move for the player to move, in a reproducible
    way: on the empty board, only horizontal moves through the start square
    are generated, instead of the base class's random choice of an axis.
    (The board is symmetric, so the vertical moves are the same moves
    reflected.) Used for the opening rack rule and for the hint, both
    of which must not depend on chance."""

    def _generate_candidates(self) -> None:
        """Generate a fresh candidate list"""
        if not self.board().is_empty():
            super()._generate_candidates()
            return
        self._candidates = []
        lpn: Optional[LeftPermutationNavigator] = None
        if len(self.rack()) > 1:
            lpn = LeftPermutationNavigator(self.rack())
            Wordbase.dawg().navigate(lpn)
        ssq_row, ssq_col = self.board().start_square
        axis = self._axis_from_row(ssq_row)
        axis.init_crosschecks()
        axis.mark_anchor(ssq_col)
        axis.generate_moves(lpn)

    def all_moves(self) -> List[Move]:
        """Return all legal tile moves for the player to move"""
        self._generate_candidates()
        return [m for m in self.candidates() if isinstance(m, Move)]


def catchup_ceiling(
    max_score: Optional[int],
    lead: int,
    after: Optional[int],
    share: Optional[float],
) -> Optional[int]:
    """Return the ceiling on the score of the robot's move, given the
    ceiling of its tuning and the human's lead in points when the robot
    is to move (negative when the robot is ahead). The ceiling rises by
    the given share of the lead beyond 'after' points; without a share,
    or while the lead is no more than that, it is the tuning's own."""
    if max_score is None or not share or after is None or lead <= after:
        return max_score
    return max_score + int(share * (lead - after))


def is_catching_up(lead: int, tuning: RobotTuning) -> bool:
    """Return True if the robot, about to move with the human leading by
    the given number of points, is catching up under the given tuning"""
    after = tuning.get("catchup_after")
    return bool(tuning.get("catchup_share")) and after is not None and lead > after


class WarmupRobot(AutoPlayer_Custom):
    """The warm-up robot: the level-20 robot's word list and way of
    choosing among candidates, with a ceiling on the score of the move
    it picks. Moves above the ceiling are simply not considered; the
    robot does not otherwise play worse on purpose. The ceiling given is
    the one for this move (see catchup_ceiling())."""

    def __init__(
        self, state: State, *, max_score: Optional[int], **kwargs: Any
    ) -> None:
        super().__init__(ROBOT_LEVEL, state, **kwargs)
        self.max_score = max_score

    def _find_best_move(self, depth: int) -> Optional[MoveBase]:
        """Pick a move from the candidates. Unlike the base class, a single
        candidate goes through the same checks as several: it must be
        within the ceiling and in the robot's word list."""
        if not self._candidates:
            # No moves: must exchange or pass instead
            return None
        return self._pick_candidate(self._score_candidates())

    def _pick_candidate(self, scored_candidates: ScoredMoveList) -> Optional[MoveBase]:
        """From a sorted list of scored candidates, pick a move to make"""
        if self.max_score is not None:
            ceiling = self.max_score
            scored_candidates = [c for c in scored_candidates if c.score <= ceiling]
            if not scored_candidates:
                if self._candidates_truncated:
                    # The candidates were only the best of all legal moves
                    # (from the moves sidecar): ask for all of them
                    self._needs_all_candidates = True
                # Otherwise, no move within the ceiling: exchange or pass
                return None
        return super()._pick_candidate(scored_candidates)


def count_vowels(locale: str, tiles: str) -> int:
    """Return the number of vowels among the tiles"""
    vowels = VOWELS.get(locale, VOWELS[WARMUP_DEFAULT_LOCALE])
    return sum(1 for t in tiles if t in vowels)


def opening_words(state: State, vocab: Optional[PackedDawgDictionary]) -> List[str]:
    """Return the words of OPENING_WORD_MIN to OPENING_WORD_MAX letters from
    the given word list that the player to move can play through the start
    square of the empty board of the state"""
    words: List[str] = []
    for m in AllMoves(0, state).all_moves():
        w = m.word()
        if (
            OPENING_WORD_MIN <= len(w) <= OPENING_WORD_MAX
            and (vocab is None or w in vocab)
        ):
            words.append(w)
    return words


def is_opening_rack(state: State, tiles: str) -> bool:
    """Return True if the tiles are an acceptable opening rack for the
    human: no blank, two or three vowels, and at least one word of four
    to six letters from the level-20 robot's word list that can be played
    through the start square. The human's rack in the state is set to
    the tiles."""
    if "?" in tiles or len(tiles) < Rack.MAX_TILES:
        return False
    if not OPENING_VOWELS_MIN <= count_vowels(state.locale, tiles) <= OPENING_VOWELS_MAX:
        return False
    state.set_rack(HUMAN, tiles)
    return bool(opening_words(state, robot_vocabulary(state.locale)))


def draw_opening_racks(state: State) -> None:
    """Draw the racks of a fresh state whose bag is full and whose racks
    are empty. The human's rack is drawn from the bag until it is an
    acceptable opening rack (see is_opening_rack()); the tiles of each
    refused rack go back into the bag. The robot's rack is then drawn as
    usual."""
    bag = state.bag()
    tiles = ""
    for _ in range(OPENING_MAX_DRAWS):
        rack = Rack()
        rack.replenish(bag)
        tiles = rack.contents()
        if is_opening_rack(state, tiles):
            break
        bag.return_tiles(tiles)
        tiles = ""
    else:
        # Should not happen: accept the next rack as it comes
        logging.warning(f"No acceptable warm-up opening rack found in {state.locale}")
        rack = Rack()
        rack.replenish(bag)
        tiles = rack.contents()
    state.set_rack(HUMAN, tiles)
    rack = Rack()
    rack.replenish(bag)
    state.set_rack(ROBOT, rack.contents())


def move_from_summary(board: Board, coord: str, tiles: str) -> MoveBase:
    """Return the move described by a move summary, as recorded in the
    game token. Raises ValueError if the summary is not one that a
    warm-up game produces."""
    if coord:
        if not tiles:
            raise ValueError("Tile move without tiles")
        return Move.from_summary(board, coord, tiles)
    if tiles == "PASS":
        return PassMove()
    if tiles.startswith("EXCH "):
        return ExchangeMove(tiles[5:])
    raise ValueError(f"Unexpected move in a warm-up game: {tiles}")


# A recorded move: coordinate, tiles and the mover's rack after the move
RecordedMove = Tuple[str, str, str]


class WarmupGameData(TypedDict):
    """What is needed to rebuild a warm-up game without reproducing any
    random draw: the game language, the settings, the initial racks and
    the moves so far, each with the rack of the mover after the move"""

    lc: str
    set: WarmupSettings
    ir: List[str]
    mv: List[RecordedMove]


class WarmupGame(Game):
    """A warm-up game: a Game that is never stored, ends after the human
    has made a fixed number of turns, makes no end-of-game adjustment,
    and is played against the warm-up robot. The human is player 0 and
    always moves first."""

    def __init__(self, locale: str, settings: WarmupSettings) -> None:
        super().__init__(locale=locale)
        self.settings = settings
        # The game preferences of an Explo robot game in this language
        self._preferences = PrefsDict(
            newbag=True, locale=locale, board_type=WARMUP_BOARD_TYPE
        )
        # The human has no user id: an empty string rather than None,
        # since None denotes a robot
        self.player_ids = ["", None]
        self.robot_level = ROBOT_LEVEL
        self.timestamp = self.ts_last_move = datetime.now(UTC)

    def _fresh_state(self) -> State:
        """Return a fresh state for this game, with a full bag and empty racks"""
        return State(
            drawtiles=False,
            tileset=self.tileset,
            manual_wordcheck=False,
            locale=self.locale,
            board_type=self.board_type,
        )

    @classmethod
    def start(cls, locale: str, settings: WarmupSettings) -> WarmupGame:
        """Start a new warm-up game in the given game language"""
        set_game_locale(locale)
        game = cls(locale, settings)
        game.state = state = game._fresh_state()
        draw_opening_racks(state)
        game.initial_racks = [state.rack(HUMAN), state.rack(ROBOT)]
        return game

    @classmethod
    def rebuild(cls, data: WarmupGameData) -> WarmupGame:
        """Rebuild a warm-up game from its recorded data, as Game._do_load()
        rebuilds a stored game: the moves are applied without drawing tiles,
        and the racks are set as recorded. Raises ValueError, KeyError or
        IndexError if the data does not describe a game."""
        locale = data["lc"]
        if locale not in WARMUP_LOCALES:
            raise ValueError(f"Not a warm-up game language: {locale}")
        set_game_locale(locale)
        game = cls(locale, data["set"])
        game.state = state = game._fresh_state()
        irack0, irack1 = data["ir"]
        game.initial_racks = [irack0, irack1]
        state.set_rack(HUMAN, irack0)
        state.set_rack(ROBOT, irack1)
        if len(data["mv"]) > 2 * game.total_turns():
            raise ValueError("Too many moves for a warm-up game")
        player = HUMAN
        now = datetime.now(UTC)
        tileset = game.tileset
        for coord, tiles, rack in data["mv"]:
            m = move_from_summary(state.board(), coord, tiles)
            # Raises KeyError for a tile that is not in the tile set
            tileset.score(rack)
            state.apply_move(m, shallow=True)
            game.moves.append(MoveTuple(player, m, rack, now))
            state.set_rack(player, rack)
            player = 1 - player
        # Find out what tiles are now in the bag
        state.recalc_bag()
        return game

    def data(self) -> WarmupGameData:
        """Return the data from which the game can be rebuilt"""
        assert self.state is not None
        state = self.state
        moves: List[RecordedMove] = []
        for mt in self.moves:
            coord, tiles, _ = mt.move.summary(state)
            moves.append((coord, tiles, mt.rack))
        return WarmupGameData(
            lc=self.locale,
            set=self.settings,
            ir=[self.initial_racks[HUMAN] or "", self.initial_racks[ROBOT] or ""],
            mv=moves,
        )

    # The storing methods do nothing: a warm-up game is never stored

    def store(self, *, calc_elo_points: bool) -> None:
        """A warm-up game is never stored"""
        pass

    def _do_store(self, *, calc_elo_points: bool) -> None:
        """A warm-up game is never stored"""
        pass

    # Players

    def player_nickname(self, index: int) -> str:
        """The human has no name; the robot has its usual name"""
        if index == HUMAN:
            return ""
        return autoplayer_name(self.locale, self.robot_level)

    def player_fullname(self, index: int) -> str:
        """The human has no name; the robot has its usual name"""
        return self.player_nickname(index)

    # The length of the game

    def total_turns(self) -> int:
        """The number of turns the human has in this game"""
        return self.settings["moves"]

    def turns_made(self) -> int:
        """The number of turns the human has made so far. A tile move,
        a pass and an exchange each count as one turn."""
        return sum(1 for mt in self.moves if mt.player == HUMAN)

    def progress_info(self) -> WarmupProgressDict:
        """Return the 'warmup' field of the replies"""
        return WarmupProgressDict(
            made=self.turns_made(), total=self.total_turns(), robot_level=self.robot_level
        )

    def is_over(self) -> bool:
        """The game is over when the human has made all of their turns,
        or when it is over by the normal rules (which should not happen)"""
        if super().is_over():
            return True
        if self.turns_made() >= self.total_turns():
            self._game_over = True
            return True
        return False

    def finalize_score(self) -> None:
        """No adjustment for the tiles left on the racks:
        the scores on the board are the result"""
        pass

    def _append_final_adjustments(self, movelist: List[MoveSummaryTuple]) -> None:
        """Only the synthetic 'game over' entry: there are no adjustments"""
        lastplayer = self.moves[-1].player if self.moves else HUMAN
        movelist.append((1 - lastplayer, ("", "OVER", 0)))

    # The robot

    def autoplayer_move(self) -> None:
        """Generate a move by the warm-up robot and register it"""
        assert self.state is not None
        tuning = self.settings["robot"]
        # The human's lead, now that the robot is to move
        scores = self.state.scores()
        lead = scores[HUMAN] - scores[ROBOT]
        kwargs = robot_kwargs(self.locale, tuning)
        if is_catching_up(lead, tuning):
            # Far behind: the robot also chooses among fewer of its best
            # candidates, and leaves none of them out
            if (pick_from := tuning.get("catchup_pick_from")) is not None:
                kwargs["pick_from"] = pick_from
                kwargs["adaptive"] = False
        robot = WarmupRobot(
            self.state,
            max_score=catchup_ceiling(
                tuning.get("max_score"),
                lead,
                tuning.get("catchup_after"),
                tuning.get("catchup_share"),
            ),
            **kwargs,
        )
        move = robot.generate_move()
        self.register_move(move)
        self.last_move = move  # Store a response move

    # The human's moves

    def best_human_score(self) -> int:
        """Return the score of the human's best move so far, or 0"""
        assert self.state is not None
        state = self.state
        return max(
            (mt.move.summary(state)[2] for mt in self.moves if mt.player == HUMAN),
            default=0,
        )

    def human_state(self) -> ClientStateDict:
        """Return the full game state for the human, as /gamestate does"""
        return self.client_state(HUMAN, deep=True)


# A reply to a move: the short game state, or a refusal
MoveReply = Dict[str, Any]


def parse_move(game: WarmupGame, movelist: Iterable[Any]) -> Optional[MoveBase]:
    """Parse the move strings of a request, as logic.process_move() does:
    'pass', 'exch=<tiles>', 'chall', or '<square>=<tile>' strings, with
    '?x' for a blank meaning x. Returns None for a resignation, which is
    not allowed in a warm-up game."""
    m: MoveBase = Move("", 0, 0)
    # pylint: disable=broad-except
    try:
        for mstr in movelist:
            if not isinstance(mstr, str):
                continue
            if mstr == "pass":
                m = PassMove()
                break
            if mstr.startswith("exch="):
                m = ExchangeMove(mstr[5:])
                break
            if mstr == "rsgn":
                return None
            if mstr == "chall":
                m = ChallengeMove()
                break
            sq, tile = mstr.split("=", 1)
            row = "ABCDEFGHIJKLMNO".index(sq[0])
            col = int(sq[1:]) - 1
            if tile.startswith("?"):
                # A blank tile, followed by the letter it stands for
                letter = tile[1]
                tile = "?"
            else:
                letter = tile
            assert isinstance(m, Move)
            m.add_cover(row, col, tile, letter)
    except Exception as e:
        logging.info(f"Exception in warm-up parse_move(): {e}")
    return m


def process_move(game: WarmupGame, movelist: Iterable[Any], mcount: int) -> MoveReply:
    """Process the human's move in a warm-up game: check it, apply it and,
    unless the game is now over, let the robot answer. This is the warm-up
    counterpart of logic.submit_move() and logic.process_move(), without
    any storing or notification. Returns the short game state, as
    /submitmove does, or a refusal with a 'result' code."""
    # Make sure the client is in sync with the server
    if mcount != game.num_moves():
        return dict(result=Error.OUT_OF_SYNC)
    if game.is_over():
        # As /submitmove answers a move in a finished game
        return dict(result=Error.GAME_NOT_FOUND)
    assert game.state is not None
    set_game_locale(game.locale)
    m = parse_move(game, movelist)
    if m is None:
        # No resignation in a warm-up game
        return dict(result=Error.NULL_MOVE, msg="")
    err: Union[int, Tuple[int, str]] = game.check_legality(m, True)
    msg = ""
    if isinstance(err, tuple):
        err, msg = err
    if err != Error.LEGAL:
        return dict(result=err, msg=msg)
    game.register_move(m)
    if not game.is_over():
        # The robot answers, unless that was the human's last turn
        game.autoplayer_move()
    return dict(game.client_state(HUMAN))


def is_refusal(reply: MoveReply) -> bool:
    """Return True if a reply of process_move() refuses the move. An accepted
    move gives result 0, or 99 if the game is now over; a refusal never has
    either code, since a move in a finished game is refused with
    GAME_NOT_FOUND before it is checked."""
    return reply.get("result") not in (Error.LEGAL, Error.GAME_OVER)


def find_hint(game: WarmupGame) -> Optional[HintDict]:
    """Return a suggested word for the human, or None. Only words from the
    level-20 robot's word list, of three to six letters, placing at least
    two tiles and no blank. Of those that score at most max(12, 1.5 x the
    human's best move so far), the highest-scoring one. If every such word
    scores more than that (as can happen on the first move, where the
    start square doubles the word), the lowest-scoring one instead, so
    that there is a suggestion whenever the rack holds a suitable word.
    Ties are broken by the shorter word and then by position, so that the
    same position always gives the same hint."""
    if game.is_over():
        return None
    assert game.state is not None
    set_game_locale(game.locale)
    rack = game.state.rack(HUMAN).replace("?", "")
    if len(rack) < HINT_MIN_TILES:
        return None
    # Generate the moves without the blanks: no hint uses one, and
    # blanks make the move generation much slower
    state = State(copy=game.state)
    state.set_rack(HUMAN, rack)
    vocab = robot_vocabulary(game.locale)
    limit = max(HINT_SCORE_FLOOR, HINT_SCORE_FACTOR * game.best_human_score())
    # The best move within the limit, and the lowest-scoring one above it
    best: Optional[Tuple[HintKey, Move, int]] = None
    lowest: Optional[Tuple[HintKey, Move, int]] = None
    for m in AllMoves(0, state).all_moves():
        w = m.word()
        if not HINT_WORD_MIN <= len(w) <= HINT_WORD_MAX:
            continue
        if m.num_covers() < HINT_MIN_TILES:
            continue
        if vocab is not None and w not in vocab:
            continue
        score = state.score(m)
        position = [(c.row, c.col) for c in m.covers()]
        if score > limit:
            key = (score, len(w), position)
            if lowest is None or key < lowest[0]:
                lowest = (key, m, score)
            continue
        key = (-score, len(w), position)
        if best is None or key < best[0]:
            best = (key, m, score)
    chosen = best or lowest
    if chosen is None:
        return None
    _, m, score = chosen
    return HintDict(
        word=m.word().upper(),
        score=score,
        moves=[f"{Board.ROWIDS[c.row]}{c.col + 1}={c.tile}" for c in m.covers()],
    )



# The game token
#
# The client holds the game as a token, which it sends back with each
# call. The token is "<version>.<payload>.<signature>": the version is
# a short string such as "w1", the payload is the game data (see
# WarmupGameData) with an expiry time, as base64url-encoded JSON, and the
# signature is an HMAC-SHA256 of "<version>.<payload>". A token is
# refused if it is malformed, changed, expired or of an unknown version.
#
# The signing key is derived from the Flask session key, which never
# leaves the server, with a context string of its own, so that no new
# secret is needed and the key is used for nothing else. It is a
# different key from the one that signs login tokens (JWTs), and a
# warm-up token is not a JWT: its first part is not a JWT header, so it
# can never be accepted as a login token, nor a login token as a
# warm-up token. The token is signed, not encrypted: a client that
# decodes it can see the robot's rack, which gains it nothing.

# The current token format version
TOKEN_VERSION = "w1"
# The form of a token version (a version of this form that is not
# TOKEN_VERSION is reported as 'version' rather than 'invalid')
_TOKEN_VERSION_RE = re.compile(r"^w[0-9]{1,3}$")
# A token is valid for this long after it was issued
TOKEN_LIFETIME = timedelta(days=30)
# Tokens longer than this are refused without further ado. A finished
# game of five turns gives a token of about a kilobyte.
MAX_TOKEN_LENGTH = 4096
# The context string from which the signing key is derived
_TOKEN_KEY_CONTEXT = b"netskrafl.warmup.token.v1"
_TOKEN_KEY = hmac.new(FLASK_SESSION_KEY, _TOKEN_KEY_CONTEXT, hashlib.sha256).digest()

# Token errors, as reported to the client in the 'err' field
TOKEN_INVALID = "invalid"
TOKEN_EXPIRED = "expired"
TOKEN_VERSION_ERR = "version"

# Upper bounds on robot tuning values, for validation
_MAX_PICK_FROM = 100
_MAX_MOVES = 10


class TokenError(Exception):
    """A warm-up token that cannot be used; code is one of
    TOKEN_INVALID, TOKEN_EXPIRED and TOKEN_VERSION_ERR"""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _b64encode(b: bytes) -> str:
    """Encode bytes as unpadded base64url"""
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")


def _b64decode(s: str) -> bytes:
    """Decode unpadded base64url; raises ValueError if malformed"""
    if not s or not re.fullmatch(r"[A-Za-z0-9_-]+", s):
        raise ValueError("Not base64url")
    try:
        return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))
    except binascii.Error as e:
        raise ValueError(str(e)) from e


def _signature(signed: str) -> bytes:
    """Return the HMAC-SHA256 signature of the signed part of a token"""
    return hmac.new(_TOKEN_KEY, signed.encode("ascii"), hashlib.sha256).digest()


def parse_robot_tuning(value: Any) -> RobotTuning:
    """Check and return a robot tuning dictionary; raises ValueError
    if it is not one"""
    if not isinstance(value, dict):
        raise ValueError("The robot tuning must be an object")
    d = cast(Dict[str, Any], value)
    tuning = RobotTuning()
    for key, val in d.items():
        if key == "max_score":
            if val is not None and (
                not isinstance(val, int) or isinstance(val, bool) or val < 0
            ):
                raise ValueError("robot.max_score must be null or an integer >= 0")
            tuning["max_score"] = val
        elif key == "catchup_after":
            if not isinstance(val, int) or isinstance(val, bool) or val < 0:
                raise ValueError("robot.catchup_after must be an integer >= 0")
            tuning["catchup_after"] = val
        elif key == "catchup_share":
            if (
                not isinstance(val, (int, float))
                or isinstance(val, bool)
                or not 0.0 <= val <= 1.0
            ):
                raise ValueError("robot.catchup_share must be a number from 0 to 1")
            tuning["catchup_share"] = float(val)
        elif key == "catchup_pick_from":
            if (
                not isinstance(val, int)
                or isinstance(val, bool)
                or not 1 <= val <= _MAX_PICK_FROM
            ):
                raise ValueError(
                    f"robot.catchup_pick_from must be an integer 1-{_MAX_PICK_FROM}"
                )
            tuning["catchup_pick_from"] = val
        elif key == "pick_from":
            if (
                not isinstance(val, int)
                or isinstance(val, bool)
                or not 1 <= val <= _MAX_PICK_FROM
            ):
                raise ValueError(f"robot.pick_from must be an integer 1-{_MAX_PICK_FROM}")
            tuning["pick_from"] = val
        elif key == "adaptive":
            if not isinstance(val, bool):
                raise ValueError("robot.adaptive must be true or false")
            tuning["adaptive"] = val
        elif key in ("discard_best_ratio_winning", "discard_best_ratio_losing"):
            if (
                not isinstance(val, (int, float))
                or isinstance(val, bool)
                or not 0.0 <= val < 1.0
            ):
                raise ValueError(f"robot.{key} must be a number from 0 up to 1")
            tuning[key] = float(val)
        else:
            raise ValueError(f"Unknown robot tuning field: {key}")
    return tuning


def _parse_settings(value: Any) -> WarmupSettings:
    """Check and return the settings recorded in a token"""
    if not isinstance(value, dict):
        raise ValueError("Settings must be an object")
    d = cast(Dict[str, Any], value)
    moves = d.get("moves")
    variant = d.get("variant")
    if not isinstance(moves, int) or isinstance(moves, bool) or not 1 <= moves <= _MAX_MOVES:
        raise ValueError("Bad number of moves")
    if not isinstance(variant, str):
        raise ValueError("Bad variant")
    return WarmupSettings(moves=moves, robot=parse_robot_tuning(d.get("robot")), variant=variant)


def _parse_game_data(payload: Mapping[str, Any]) -> WarmupGameData:
    """Check and return the game data in a token payload"""
    lc = payload.get("lc")
    if not isinstance(lc, str) or lc not in WARMUP_LOCALES:
        raise ValueError("Bad game language")
    ir = payload.get("ir")
    if (
        not isinstance(ir, list)
        or len(cast(List[Any], ir)) != 2
        or not all(isinstance(r, str) for r in cast(List[Any], ir))
    ):
        raise ValueError("Bad initial racks")
    mv = payload.get("mv")
    if not isinstance(mv, list):
        raise ValueError("Bad move list")
    moves: List[RecordedMove] = []
    for m in cast(List[Any], mv):
        if (
            not isinstance(m, list)
            or len(cast(List[Any], m)) != 3
            or not all(isinstance(x, str) for x in cast(List[Any], m))
        ):
            raise ValueError("Bad move")
        coord, tiles, rack = cast(List[str], m)
        moves.append((coord, tiles, rack))
    return WarmupGameData(
        lc=lc,
        set=_parse_settings(payload.get("set")),
        ir=cast(List[str], ir),
        mv=moves,
    )


def encode_token(data: WarmupGameData, *, now: Optional[datetime] = None) -> str:
    """Return a signed token holding the given game data,
    valid for TOKEN_LIFETIME from now"""
    now = now or datetime.now(UTC)
    payload: Dict[str, Any] = dict(data)
    payload["exp"] = int((now + TOKEN_LIFETIME).timestamp())
    body = _b64encode(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )
    signed = f"{TOKEN_VERSION}.{body}"
    return f"{signed}.{_b64encode(_signature(signed))}"


def decode_token(token: Any, *, now: Optional[datetime] = None) -> WarmupGameData:
    """Verify a token and return the game data it holds.
    Raises TokenError if the token cannot be used."""
    if not isinstance(token, str) or not token or len(token) > MAX_TOKEN_LENGTH:
        raise TokenError(TOKEN_INVALID)
    parts = token.split(".")
    if len(parts) != 3:
        raise TokenError(TOKEN_INVALID)
    version, body, sig = parts
    if version != TOKEN_VERSION:
        raise TokenError(
            TOKEN_VERSION_ERR if _TOKEN_VERSION_RE.match(version) else TOKEN_INVALID
        )
    try:
        signature = _b64decode(sig)
    except ValueError:
        raise TokenError(TOKEN_INVALID)
    if not hmac.compare_digest(signature, _signature(f"{version}.{body}")):
        raise TokenError(TOKEN_INVALID)
    try:
        payload = json.loads(_b64decode(body).decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("The payload is not an object")
        p = cast(Dict[str, Any], payload)
        exp = p.get("exp")
        if not isinstance(exp, int) or isinstance(exp, bool):
            raise ValueError("No expiry time")
        data = _parse_game_data(p)
    except (ValueError, UnicodeDecodeError):
        # Signed by us, but not in the form we write: should not happen
        logging.warning("Warm-up token with a valid signature could not be parsed")
        raise TokenError(TOKEN_INVALID)
    if (now or datetime.now(UTC)).timestamp() >= exp:
        raise TokenError(TOKEN_EXPIRED)
    return data


def game_from_token(token: Any) -> WarmupGame:
    """Verify a token and rebuild the game it holds.
    Raises TokenError if the token cannot be used."""
    data = decode_token(token)
    try:
        return WarmupGame.rebuild(data)
    except (ValueError, KeyError, IndexError, TypeError) as e:
        # Signed by us, but not a game we can rebuild: should not happen
        logging.warning(f"Warm-up token with a valid signature is not a game: {e!r}")
        raise TokenError(TOKEN_INVALID)


def game_token(game: WarmupGame) -> str:
    """Return a fresh token for the game"""
    return encode_token(game.data())


# The HTTP endpoints
#
# All calls are POST with a JSON body and a JSON reply. Every reply has
# 'ok' (except /warmup/wordcheck, whose 'ok' means what it does in
# /wordcheck), and a token that cannot be used is answered with
# {"ok": false, "err": "invalid" | "expired" | "version"}. None of the
# calls uses a session: /warmup/start is authorised like the anonymous
# sign-in, and the others by the token alone.

# Only allow POST requests to the warm-up endpoints
_ONLY_POST: Sequence[str] = ["POST"]

# Register the Flask blueprint for the warm-up endpoints
warmup_blueprint = Blueprint("warmup", __name__, url_prefix="/warmup")


def warmup_route(route: str, methods: Sequence[str] = _ONLY_POST) -> Any:
    """Decorator for warm-up routes; checks that the name of the route function ends with '_api'"""

    def decorator(f: RouteType) -> RouteType:

        route_name = getattr(f, "__name__", "")
        assert route_name.endswith(
            "_api"
        ), f"Name of warm-up API function '{route_name}' must end with '_api'"

        @warmup_blueprint.route(route, methods=methods)
        @wraps(f)
        def wrapper(*args: Any, **kwargs: Any) -> ResponseReturnValue:
            return f(*args, **kwargs)

        return wrapper

    return decorator


@warmup_route("/state")
def state_api() -> ResponseType:
    """Return the full state of the game in the token, for continuing
    a warm-up game after the app was restarted"""
    rq = RequestData(request)
    try:
        game = game_from_token(rq.get("token"))
    except TokenError as e:
        return jsonify(ok=False, err=e.code)
    return jsonify(
        ok=True,
        token=game_token(game),
        warmup=game.progress_info(),
        game=game.human_state(),
    )


@warmup_route("/move")
def move_api() -> ResponseType:
    """Make the human's move in the game in the token and return the
    robot's answer, as /submitmove does for a robot game, with a new token.
    A move refused by the rules gets the result code of /submitmove and
    no token: the client keeps the one it has."""
    rq = RequestData(request)
    try:
        game = game_from_token(rq.get("token"))
    except TokenError as e:
        return jsonify(ok=False, err=e.code)
    reply = process_move(game, rq.get_list("moves"), rq.get_int("mcount"))
    if is_refusal(reply):
        return jsonify(ok=True, **reply)
    return jsonify(
        ok=True,
        **reply,
        token=game_token(game),
        warmup=game.progress_info(),
    )


@warmup_route("/wordcheck")
def wordcheck_api() -> ResponseType:
    """Check a list of words against the dictionary of the game's language.
    The reply is that of /wordcheck, where 'ok' is True if all the words
    are valid; a token that cannot be used is told apart by 'err'."""
    rq = RequestData(request)
    try:
        lc = decode_token(rq.get("token"))["lc"]
    except TokenError as e:
        return jsonify(ok=False, err=e.code)
    words: List[Any] = rq.get_list("words")
    word: Any = rq["word"]
    # The same sanity check as /wordcheck: never more than 16 words
    # (major-axis word plus up to 15 cross-axis words)
    if (
        not words
        or len(words) > BOARD_SIZE + 1
        or not all(isinstance(w, str) and len(w) <= BOARD_SIZE for w in words)
    ):
        return jsonify(ok=False)
    wdb = Wordbase.dawg_for_locale(lc)
    valid = [(w, w in wdb) for w in cast(List[str], words)]
    ok = all(v[1] for v in valid)
    return jsonify(word=word, ok=ok, valid=valid)


@warmup_route("/hint")
def hint_api() -> ResponseType:
    """Suggest a word for the human in the game in the token, or null"""
    rq = RequestData(request)
    try:
        game = game_from_token(rq.get("token"))
    except TokenError as e:
        return jsonify(ok=False, err=e.code)
    return jsonify(ok=True, hint=find_hint(game))


# The rollout configuration
#
# Who gets the warm-up, and with which settings, is decided by one
# configuration document, which can be changed without a deploy. It is
# stored and cached like the app version record (see appversion.py): a
# JSON document in the generic configuration table, with its own id,
# cached for a minute, validated when it is written and again when it
# is read, and replaced in full through an endpoint (/warmup/config)
# that only accepts authorized scheduler/operations requests, as
# /appversion does. Fields left out of the document take their defaults,
# so a missing document means that the feature is off. Reads fail
# closed: if the document cannot be read or is not valid, the defaults
# apply.

# The id of the configuration document
WARMUP_CONFIG_ID = "warmup"
# Cache namespace and key of the document. The app version record's
# namespace is used, since cache.py's flush() covers only the namespaces
# listed there, and this one is ("appversion|*").
_CACHE_NAMESPACE = "appversion"
_CACHE_KEY = "warmup"
# Cache lifetime in seconds. Updates through /warmup/config invalidate
# the cache at once; this only bounds staleness in other processes.
_CACHE_TTL = 60
# Stored in the cache when there is no document
_NOT_CONFIGURED: Dict[str, Any] = {}

# Bounds on the values in the configuration document
_MAX_EXPERIMENT_LENGTH = 64
_MAX_VARIANT_LENGTH = 32
_MAX_FORCE_DEVICES = 1000
MAX_DEVICE_ID_LENGTH = 256

# The flows reported by /warmup/start
CLASSIC = "classic"
WARMUP = "warmup"

# Client types, as in anonymous sign-in
_CLIENT_TYPES = frozenset(("ios", "android", "web"))
# Accepted app version strings, for the log
_CLIENT_VERSION_RE = re.compile(r"^[0-9A-Za-z._+-]{1,32}$")


class WarmupConfig(TypedDict):
    """The rollout configuration of the warm-up game"""

    # Master switch
    enabled: bool
    # Share of new devices that get the warm-up, 0-100
    percent: int
    # Game languages in the rollout, or None for all
    locales: Optional[List[str]]
    # Salt of the stable hash of device ids; changing it reshuffles
    experiment: str
    # Reported to the app and written to the log
    variant: str
    # The human's number of turns
    moves: int
    # Tuning of the warm-up robot
    robot: RobotTuning
    # Device ids that always get the warm-up
    force: List[str]


CONFIG_FIELDS = frozenset(
    ("enabled", "percent", "locales", "experiment", "variant", "moves", "robot", "force")
)


def default_config() -> WarmupConfig:
    """Return the default configuration: the feature is off"""
    settings = default_settings()
    return WarmupConfig(
        enabled=False,
        percent=0,
        locales=None,
        experiment="warmup-1",
        variant=settings["variant"],
        moves=settings["moves"],
        robot=settings["robot"],
        force=[],
    )


def _is_int(val: Any) -> bool:
    """True if the value is an integer (and not a boolean)"""
    return isinstance(val, int) and not isinstance(val, bool)


def validate_config(values: Mapping[str, Any]) -> Tuple[Optional[Dict[str, Any]], str]:
    """Validate a candidate configuration document. Returns (document, "")
    if it is valid, or (None, error_message) otherwise. The document holds
    only the fields given; the others take their defaults when it is read."""
    doc: Dict[str, Any] = {}
    for key, val in values.items():
        if key not in CONFIG_FIELDS:
            return None, f"Unknown field: {key}"
        if key == "enabled":
            if not isinstance(val, bool):
                return None, "enabled must be true or false"
        elif key == "percent":
            if not _is_int(val) or not 0 <= val <= 100:
                return None, "percent must be an integer 0-100"
        elif key == "locales":
            if val is not None:
                if not isinstance(val, list) or not all(
                    isinstance(lc, str) and lc in WARMUP_LOCALES
                    for lc in cast(List[Any], val)
                ):
                    return None, (
                        "locales must be null or a list of "
                        + ", ".join(sorted(WARMUP_LOCALES))
                    )
                val = list(cast(List[str], val))
        elif key == "experiment":
            if not isinstance(val, str) or not 0 < len(val) <= _MAX_EXPERIMENT_LENGTH:
                return None, f"experiment must be a string of 1-{_MAX_EXPERIMENT_LENGTH} characters"
        elif key == "variant":
            if not isinstance(val, str) or not 0 < len(val) <= _MAX_VARIANT_LENGTH:
                return None, f"variant must be a string of 1-{_MAX_VARIANT_LENGTH} characters"
        elif key == "moves":
            if not _is_int(val) or not 1 <= val <= _MAX_MOVES:
                return None, f"moves must be an integer 1-{_MAX_MOVES}"
        elif key == "robot":
            try:
                val = dict(parse_robot_tuning(val))
            except ValueError as e:
                return None, str(e)
        elif key == "force":
            if (
                not isinstance(val, list)
                or len(cast(List[Any], val)) > _MAX_FORCE_DEVICES
                or not all(
                    isinstance(d, str) and 0 < len(d) <= MAX_DEVICE_ID_LENGTH
                    for d in cast(List[Any], val)
                )
            ):
                return None, (
                    f"force must be a list of at most {_MAX_FORCE_DEVICES} device ids"
                )
            val = list(cast(List[str], val))
        doc[key] = val
    return doc, ""


def effective_config(doc: Optional[Mapping[str, Any]]) -> WarmupConfig:
    """Return the configuration in force, given a validated document:
    the defaults, with the fields of the document. The robot tuning in
    the document is added to the default tuning."""
    cfg = default_config()
    if doc:
        robot = RobotTuning(**cfg["robot"])
        robot.update(cast(RobotTuning, doc.get("robot") or {}))
        cfg.update(cast(WarmupConfig, doc))
        cfg["robot"] = robot
    return cfg


def load_stored_config() -> Optional[Dict[str, Any]]:
    """Return the stored configuration document, or None if there is
    none. Raises an exception if the database cannot be read."""
    cached = memcache.get(_CACHE_KEY, namespace=_CACHE_NAMESPACE)
    if cached is not None:
        return cast(Optional[Dict[str, Any]], cached or None)
    doc = ConfigModel.get_doc(WARMUP_CONFIG_ID)
    memcache.set(
        _CACHE_KEY,
        _NOT_CONFIGURED if doc is None else dict(doc),
        time=_CACHE_TTL,
        namespace=_CACHE_NAMESPACE,
    )
    return doc


def load_config() -> WarmupConfig:
    """Return the configuration in force. Fails closed: if the document
    cannot be read or is not valid, the defaults apply (the feature is off)."""
    try:
        doc = load_stored_config()
    except Exception as e:
        logging.warning(f"Unable to load the warm-up configuration: {e}")
        return default_config()
    if doc is None:
        return default_config()
    valid, err = validate_config(doc)
    if valid is None:
        logging.warning(f"Invalid warm-up configuration: {err}")
        return default_config()
    return effective_config(valid)


def save_config(doc: Mapping[str, Any]) -> None:
    """Store a (validated) configuration document and invalidate the cache"""
    ConfigModel.set_doc(WARMUP_CONFIG_ID, dict(doc))
    memcache.delete(_CACHE_KEY, namespace=_CACHE_NAMESPACE)


def delete_config() -> None:
    """Remove the configuration document and invalidate the cache"""
    ConfigModel.delete_doc(WARMUP_CONFIG_ID)
    memcache.delete(_CACHE_KEY, namespace=_CACHE_NAMESPACE)


def settings_from_config(cfg: WarmupConfig) -> WarmupSettings:
    """Return the settings of a new warm-up game under the configuration"""
    return WarmupSettings(
        moves=cfg["moves"], robot=RobotTuning(**cfg["robot"]), variant=cfg["variant"]
    )


# Who gets the warm-up


def bucket(experiment: str, device: str) -> int:
    """Return the stable bucket, 0-99, of a device in an experiment"""
    digest = hashlib.sha256(f"{experiment}\n{device}".encode("utf-8")).digest()
    return int.from_bytes(digest[0:8], "big") % 100


def device_has_account(device: str) -> bool:
    """Return True if a user exists for the device: the user that
    anonymous sign-in would give it (read-only lookups). The user is
    looked up by id as well as by account: a guest who has since signed
    in with a provider keeps the user id but has another account."""
    uid = ANONYMOUS_PREFIX + firebase_key(device)
    return UserModel.fetch(uid) is not None or UserModel.fetch_account(uid) is not None


def assign(cfg: WarmupConfig, device: str, locale: str, replay: bool) -> Tuple[str, str]:
    """Decide whether a device gets the warm-up or the classic flow, and
    why. Returns (flow, reason). The decision is stable: the same device
    gets the same answer as long as the configuration (and whether the
    device has an account) is unchanged."""
    if not cfg["enabled"]:
        return CLASSIC, "off"
    if replay:
        return WARMUP, "replay"
    if device in cfg["force"]:
        return WARMUP, "forced"
    if device_has_account(device):
        return CLASSIC, "has_account"
    if (locales := cfg["locales"]) is not None and locale not in locales:
        return CLASSIC, "locale"
    if bucket(cfg["experiment"], device) < cfg["percent"]:
        return WARMUP, "assigned"
    return CLASSIC, "not_selected"


def _log_start(
    *, flow: str, reason: str, variant: str, locale: str, client_type: str, client_version: str
) -> None:
    """Write the structured log entry of a /warmup/start call.
    The device id is never logged."""
    logging.info(
        f"Warm-up start: {flow} ({reason}), variant {variant}, locale {locale}, "
        f"client {client_type or '?'} {client_version or '?'}",
        extra=log_fields(
            "warmup_start",
            flow=flow,
            reason=reason,
            variant=variant,
            locale=locale,
            client_type=client_type,
            client_version=client_version,
        ),
    )


@warmup_route("/start")
def start_api() -> ResponseType:
    """Decide whether a new device gets the warm-up game, and if so, start
    one. Authorised with the same shared secret and the same check as the
    anonymous sign-in; no session is needed or created."""
    if not authorized_as_anonymous(request):
        return jsonify(ok=False, err="unauthorized"), 401
    rq = RequestData(request)
    device = rq.get("device", "")
    if not isinstance(device, str) or not device or len(device) > MAX_DEVICE_ID_LENGTH:
        return jsonify(ok=False, err="device")
    locale = rq.get("locale", "")
    lc = game_locale(locale if isinstance(locale, str) else "")
    client_type = rq.get("clientType", "")
    if client_type and client_type not in _CLIENT_TYPES:
        client_type = "other"
    client_version = rq.get("clientVersion", "")
    if client_version and (
        not isinstance(client_version, str) or not _CLIENT_VERSION_RE.match(client_version)
    ):
        client_version = "other"
    replay = rq.get_bool("replay", False)

    cfg = load_config()
    flow, reason = assign(cfg, device, lc, replay)
    _log_start(
        flow=flow,
        reason=reason,
        variant=cfg["variant"],
        locale=lc,
        client_type=cast(str, client_type),
        client_version=cast(str, client_version),
    )
    if flow == CLASSIC:
        return jsonify(ok=True, flow=flow, reason=reason)

    game = WarmupGame.start(lc, settings_from_config(cfg))
    return jsonify(
        ok=True,
        flow=flow,
        reason=reason,
        variant=cfg["variant"],
        warmup=game.progress_info(),
        token=game_token(game),
        game=game.human_state(),
    )


@warmup_route("/config", methods=["GET", "POST"])
def config_api() -> ResponseType:
    """Read (GET) or replace (POST) the warm-up configuration document.
    Restricted to authorized scheduler/operations requests, i.e. those
    carrying a valid X-Cron-Secret header, as /appversion is. A POST body
    of {"delete": true} removes the document (turning the feature off);
    otherwise the body replaces it in full. The reply holds the stored
    document and the configuration in force.

    On a development server (RUNNING_LOCAL=true) no secret is needed, so
    the warm-up is turned on for every new device with:

        curl -X POST http://127.0.0.1:<port>/warmup/config \\
            -H 'Content-Type: application/json' \\
            -d '{"enabled": true, "percent": 100}'

    and off again with -d '{"delete": true}'."""
    if not is_cron_request():
        return jsonify(ok=False, err="Restricted URL"), 403
    if request.method == "POST":
        j = request.get_json(silent=True)
        if not isinstance(j, dict):
            return jsonify(ok=False, err="Invalid JSON body"), 400
        body = cast(Dict[str, Any], j)
        if body.get("delete") is True:
            delete_config()
        else:
            doc, err = validate_config(body)
            if doc is None:
                return jsonify(ok=False, err=err), 400
            save_config(doc)
    return jsonify(ok=True, config=load_stored_config(), effective=load_config())
