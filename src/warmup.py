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
    Tuple,
    TypedDict,
    Union,
)

import logging
from datetime import UTC, datetime

from config import Error
from languages import RECOGNIZED_TO_SUPPORTED_LOCALES, set_game_locale
from wordbase import Wordbase
from dawgdictionary import PackedDawgDictionary
from skrafldb import PrefsDict
from skraflmechanics import (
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
# simulation (utils/warmup_simulate.py): the highest ceiling at which
# the robot averages at most 13.5 points per move in Icelandic
DEFAULT_MAX_SCORE = 14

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


class RobotTuning(TypedDict, total=False):
    """Tuning of the warm-up robot. max_score is the ceiling on the
    score of the moves it picks (None for no ceiling); the other keys
    override the level-20 robot's own constructor arguments."""

    max_score: Optional[int]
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
    """The 'warmup' field of the replies: turns made and turns in all"""

    made: int
    total: int


class HintDict(TypedDict):
    """A suggested word for the human"""

    word: str
    score: int
    moves: List[str]


def default_settings() -> WarmupSettings:
    """Return the default settings of a warm-up game"""
    return WarmupSettings(
        moves=DEFAULT_MOVES,
        robot=RobotTuning(max_score=DEFAULT_MAX_SCORE),
        variant="w1",
    )


def game_locale(lc: Optional[str]) -> str:
    """Map a locale from a request to a warm-up game language. Hyphens and
    underscores are both accepted, a language code alone ('is', 'nb') maps
    to its game language, as do recognized variants ('en_AU' to 'en_GB');
    anything else is played as WARMUP_DEFAULT_LOCALE."""
    lc = (lc or "").strip().replace("-", "_")
    if lc in WARMUP_LOCALES:
        return lc
    mapped = RECOGNIZED_TO_SUPPORTED_LOCALES.get(lc)
    if mapped is None and "_" in lc:
        # A language code with a region that is not listed, such as 'is_XY'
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


class WarmupRobot(AutoPlayer_Custom):
    """The warm-up robot: the level-20 robot's word list and way of
    choosing among candidates, with a ceiling on the score of the move
    it picks. Moves above the ceiling are simply not considered; the
    robot does not otherwise play worse on purpose."""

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
        return WarmupProgressDict(made=self.turns_made(), total=self.total_turns())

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
        robot = WarmupRobot(
            self.state,
            max_score=tuning.get("max_score"),
            **robot_kwargs(self.locale, tuning),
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


def find_hint(game: WarmupGame) -> Optional[HintDict]:
    """Return a suggested word for the human, or None. Only words from the
    level-20 robot's word list, of three to six letters, placing at least
    two tiles and no blank, scoring at most max(12, 1.5 x the human's best
    move so far). Of those, the highest-scoring one, ties broken by the
    shorter word and then by position, so that the same position always
    gives the same hint."""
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
    best: Optional[Tuple[Tuple[int, int, List[Tuple[int, int]]], Move, int]] = None
    for m in AllMoves(0, state).all_moves():
        w = m.word()
        if not HINT_WORD_MIN <= len(w) <= HINT_WORD_MAX:
            continue
        if m.num_covers() < HINT_MIN_TILES:
            continue
        if vocab is not None and w not in vocab:
            continue
        score = state.score(m)
        if score > limit:
            continue
        key = (-score, len(w), [(c.row, c.col) for c in m.covers()])
        if best is None or key < best[0]:
            best = (key, m, score)
    if best is None:
        return None
    _, m, score = best
    return HintDict(
        word=m.word().upper(),
        score=score,
        moves=[f"{Board.ROWIDS[c.row]}{c.col + 1}={c.tile}" for c in m.covers()],
    )

