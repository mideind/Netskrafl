"""
Protocol definitions for database backends.

This module defines the interface contracts that both NDB and PostgreSQL
backends must implement. Using Protocol classes enables structural subtyping,
so backends don't need to explicitly inherit from these classes.

The protocols mirror the existing NDB model API to minimize changes to
application code during migration.
"""

from __future__ import annotations

from typing import (
    Protocol,
    Optional,
    Callable,
    List,
    Dict,
    Any,
    Iterator,
    Mapping,
    NamedTuple,
    TypeVar,
    Generic,
    Sequence,
    Set,
    Tuple,
    TypedDict,
    runtime_checkable,
)
from datetime import datetime, timedelta
from dataclasses import dataclass


# =============================================================================
# Data Transfer Objects (shared across backends)
# =============================================================================


@dataclass
class EloDict:
    """Elo ratings for a user in a specific locale."""

    elo: int
    human_elo: int
    manual_elo: int


@dataclass
class MoveDict:
    """A single move in a game."""

    coord: str
    tiles: str
    score: int
    rack: Optional[str] = None
    timestamp: Optional[datetime] = None

    def is_resignation(self) -> bool:
        """Check if this move is a resignation."""
        return self.coord == "resign"


class PrefsDict(TypedDict, total=False):
    """Dictionary of user or game preferences."""

    full_name: str
    email: str
    locale: str
    duration: int
    fairplay: bool
    newbag: bool
    manual: bool
    board_type: str
    friend: bool
    haspaid: bool
    beginner: bool
    ready: bool
    ready_timed: bool
    audio: bool
    fanfare: bool


# The type of a challenge: (duration, manual, fairplay, locale)
ChallengeType = Tuple[int, bool, bool, str]


def challenge_type(prefs: Optional[Mapping[str, object]]) -> ChallengeType:
    """The type of a challenge with the given preferences, i.e. what kind
    of game it is for: the duration (minutes per player, 0 for a game
    without a clock), whether the word check is manual, whether it is a
    fair play game, and the locale. A user can have one challenge of each
    type pending to another user, not more: two of the same type are the
    same offer made twice."""
    if not prefs:
        return (0, False, False, "")
    duration = prefs.get("duration")
    locale = prefs.get("locale")
    return (
        duration if isinstance(duration, int) else 0,
        bool(prefs.get("manual")),
        bool(prefs.get("fairplay")),
        locale if isinstance(locale, str) else "",
    )


@dataclass
class LiveGameInfo:
    """Information about an active (live) game."""

    uuid: str
    ts: datetime
    opp: Optional[str]
    robot_level: int
    my_turn: bool
    sc0: int
    sc1: int
    prefs: Optional[PrefsDict]
    tile_count: int
    locale: Optional[str]


@dataclass
class FinishedGameInfo:
    """Information about a completed game."""

    uuid: str
    ts: datetime
    ts_last_move: Optional[datetime]
    opp: Optional[str]
    robot_level: int
    sc0: int
    sc1: int
    # None where no rating was adjusted: human and manual Elo in robot games
    elo_adj: Optional[int]
    human_elo_adj: Optional[int]
    manual_elo_adj: Optional[int]
    prefs: Optional[PrefsDict]
    locale: Optional[str]
    # Whether the opponent was a beginner; None if not stored with the game
    opp_beginner: Optional[bool] = None


@dataclass
class ZombieGameInfo:
    """Information about a zombie game (unfinished but abandoned)."""

    uuid: str
    ts: datetime
    opp: Optional[str]
    robot_level: int
    sc0: int
    sc1: int
    locale: Optional[str]


@dataclass
class UserPrefixInfo:
    """User information returned from prefix searches."""

    id: str
    nickname: str
    prefs: Optional[PrefsDict]
    timestamp: Optional[datetime]
    ready: bool
    ready_timed: bool
    elo: int
    human_elo: int
    manual_elo: int
    image: Optional[str]
    has_image_blob: bool


@dataclass
class ChallengeInfo:
    """Information about a challenge between users."""

    opp: Optional[str]
    prefs: Optional[PrefsDict]
    ts: datetime
    key: str


@dataclass
class ChatMessage:
    """A chat message."""

    user: str
    name: str
    ts: datetime
    msg: str


@dataclass
class ChatHistoryEntry:
    """An entry in the chat history."""

    user: str
    ts: datetime
    last_msg: str
    unread: bool


@dataclass
class RatingInfo:
    """Rating table entry with historical data."""

    rank: int
    userid: Optional[str]
    robot_level: int
    games: int
    elo: int
    score: int
    score_against: int
    wins: int
    losses: int
    # Yesterday's values
    rank_yesterday: int
    games_yesterday: int
    elo_yesterday: int
    score_yesterday: int
    score_against_yesterday: int
    wins_yesterday: int
    losses_yesterday: int
    # Week ago values
    rank_week_ago: int
    games_week_ago: int
    elo_week_ago: int
    score_week_ago: int
    score_against_week_ago: int
    wins_week_ago: int
    losses_week_ago: int
    # Month ago values
    rank_month_ago: int
    games_month_ago: int
    elo_month_ago: int
    score_month_ago: int
    score_against_month_ago: int
    wins_month_ago: int
    losses_month_ago: int


@dataclass
class RatingForLocale:
    """Locale-specific rating entry."""

    rank: int
    userid: str
    elo: int


@dataclass
class StatsInfo:
    """Statistics for a user or robot."""

    user: Optional[str]
    robot_level: int
    timestamp: datetime
    games: int
    elo: int
    score: int
    score_against: int
    wins: int
    losses: int
    rank: int


# =============================================================================
# Application-level TypedDicts (used by the skrafldb facade layer)
# =============================================================================


ChallengeTuple = NamedTuple(
    "ChallengeTuple",
    [
        ("opp", Optional[str]),  # Challenged user
        ("prefs", Optional[PrefsDict]),  # Parameters of the challenge
        ("ts", datetime),  # Timestamp of the challenge
        ("key", str),  # Key of the ChallengeModel entity
    ],
)


class StatsDict(TypedDict):
    """Summarized result from a StatsModel query."""

    user: Optional[str]
    robot_level: int
    timestamp: datetime
    games: int
    elo: int
    score: int
    score_against: int
    wins: int
    losses: int
    rank: int


StatsResults = List[StatsDict]


class LiveGameDict(TypedDict):
    """The dictionary returned from the iter_live_games() method."""

    uuid: str
    ts: datetime
    opp: Optional[str]
    robot_level: int
    my_turn: bool
    sc0: int
    sc1: int
    prefs: Optional[PrefsDict]
    tile_count: int
    locale: str


class FinishedGameDict(TypedDict):
    """The dictionary returned from the list_finished_games() method."""

    uuid: str
    ts: datetime
    ts_last_move: datetime
    opp: Optional[str]
    robot_level: int
    sc0: int
    sc1: int
    elo_adj: Optional[int]
    human_elo_adj: Optional[int]
    manual_elo_adj: Optional[int]
    opp_beginner: Optional[bool]
    prefs: Optional[PrefsDict]
    locale: str


class ZombieGameDict(TypedDict):
    """The dictionary returned from the ZombieModel.list_games() method."""

    uuid: str
    ts: datetime
    opp: Optional[str]
    robot_level: int
    sc0: int
    sc1: int
    locale: str


class ChatModelHistoryDict(TypedDict):
    """The dictionary returned from the ChatModel.chat_history() method."""

    user: str
    ts: datetime
    last_msg: str
    unread: bool


class ListPrefixDict(TypedDict):
    """The dictionary returned from the UserModel.list_prefix() method."""

    id: str
    nickname: str
    prefs: PrefsDict
    timestamp: datetime
    ready: Optional[bool]
    ready_timed: Optional[bool]
    elo: int
    human_elo: int
    manual_elo: int
    image: Optional[str]
    has_image_blob: bool


class RatingDict(TypedDict):
    """The dictionary returned from RatingModel.list_rating() function."""

    rank: int
    userid: str
    games: int
    elo: int
    score: int
    score_against: int
    wins: int
    losses: int
    rank_yesterday: int
    games_yesterday: int
    elo_yesterday: int
    score_yesterday: int
    score_against_yesterday: int
    wins_yesterday: int
    losses_yesterday: int
    rank_week_ago: int
    games_week_ago: int
    elo_week_ago: int
    score_week_ago: int
    score_against_week_ago: int
    wins_week_ago: int
    losses_week_ago: int
    rank_month_ago: int
    games_month_ago: int
    elo_month_ago: int
    score_month_ago: int
    score_against_month_ago: int
    wins_month_ago: int
    losses_month_ago: int


class RatingForLocaleDict(TypedDict):
    """The dictionary returned from EloModel.list_rating() function."""

    rank: int
    userid: str
    elo: int


# =============================================================================
# Entity Protocols
# =============================================================================

T = TypeVar("T", covariant=True)
T_co = TypeVar("T_co", covariant=True)
# Covariant type variable for QueryProtocol - T only appears in return positions
T_Query = TypeVar("T_Query", covariant=True)


@runtime_checkable
class EntityProtocol(Protocol):
    """Base protocol for all database entities."""

    @property
    def key_id(self) -> str:
        """The entity's unique identifier."""
        ...


@runtime_checkable
class UserEntityProtocol(EntityProtocol, Protocol):
    """Protocol for User entities."""

    @property
    def nickname(self) -> str: ...

    @property
    def email(self) -> str: ...

    @property
    def image(self) -> str: ...

    @property
    def account(self) -> Optional[str]: ...

    @property
    def plan(self) -> Optional[str]: ...

    @property
    def nick_lc(self) -> Optional[str]: ...

    @property
    def name_lc(self) -> Optional[str]: ...

    @property
    def inactive(self) -> bool: ...

    @property
    def locale(self) -> Optional[str]: ...

    @property
    def location(self) -> Optional[str]: ...

    @property
    def prefs(self) -> PrefsDict: ...

    @property
    def timestamp(self) -> datetime: ...

    @property
    def last_login(self) -> Optional[datetime]: ...

    @property
    def ready(self) -> bool: ...

    @property
    def ready_timed(self) -> bool: ...

    @property
    def chat_disabled(self) -> bool: ...

    @property
    def elo(self) -> int: ...

    @property
    def human_elo(self) -> int: ...

    @property
    def manual_elo(self) -> int: ...

    @property
    def highest_score(self) -> int: ...

    @property
    def highest_score_game(self) -> Optional[str]: ...

    @property
    def best_word(self) -> Optional[str]: ...

    @property
    def best_word_score(self) -> int: ...

    @property
    def best_word_game(self) -> Optional[str]: ...

    @property
    def games(self) -> int: ...


@runtime_checkable
class GameEntityProtocol(EntityProtocol, Protocol):
    """Protocol for Game entities."""

    @property
    def player0_id(self) -> Optional[str]: ...

    @property
    def player1_id(self) -> Optional[str]: ...

    @property
    def locale(self) -> Optional[str]: ...

    @property
    def rack0(self) -> str: ...

    @property
    def rack1(self) -> str: ...

    @property
    def score0(self) -> int: ...

    @property
    def score1(self) -> int: ...

    @property
    def to_move(self) -> int: ...

    @property
    def robot_level(self) -> int: ...

    @property
    def over(self) -> bool: ...

    @property
    def timestamp(self) -> datetime: ...

    @property
    def ts_last_move(self) -> Optional[datetime]: ...

    @property
    def moves(self) -> List[MoveDict]: ...

    @property
    def irack0(self) -> Optional[str]: ...

    @property
    def irack1(self) -> Optional[str]: ...

    @property
    def prefs(self) -> Optional[PrefsDict]: ...

    @property
    def tile_count(self) -> Optional[int]: ...

    # Elo fields at game end
    @property
    def elo0(self) -> Optional[int]: ...

    @property
    def elo1(self) -> Optional[int]: ...

    @property
    def elo0_adj(self) -> Optional[int]: ...

    @property
    def elo1_adj(self) -> Optional[int]: ...

    @property
    def human_elo0(self) -> Optional[int]: ...

    @property
    def human_elo1(self) -> Optional[int]: ...

    @property
    def human_elo0_adj(self) -> Optional[int]: ...

    @property
    def human_elo1_adj(self) -> Optional[int]: ...

    @property
    def manual_elo0(self) -> Optional[int]: ...

    @property
    def manual_elo1(self) -> Optional[int]: ...

    @property
    def manual_elo0_adj(self) -> Optional[int]: ...

    @property
    def manual_elo1_adj(self) -> Optional[int]: ...

    def manual_wordcheck(self) -> bool:
        """Check if manual wordcheck is enabled for this game."""
        ...


@runtime_checkable
class EloEntityProtocol(EntityProtocol, Protocol):
    """Protocol for Elo rating entities (per user per locale)."""

    @property
    def locale(self) -> str: ...

    @property
    def user_id(self) -> str: ...

    @property
    def timestamp(self) -> datetime: ...

    @property
    def elo(self) -> int: ...

    @property
    def human_elo(self) -> int: ...

    @property
    def manual_elo(self) -> int: ...


@runtime_checkable
class StatsEntityProtocol(EntityProtocol, Protocol):
    """Protocol for Stats entities."""

    @property
    def user_id(self) -> Optional[str]: ...

    @property
    def robot_level(self) -> int: ...

    @property
    def timestamp(self) -> datetime: ...

    @property
    def games(self) -> int: ...

    @property
    def human_games(self) -> int: ...

    @property
    def manual_games(self) -> int: ...

    @property
    def elo(self) -> int: ...

    @property
    def human_elo(self) -> int: ...

    @property
    def manual_elo(self) -> int: ...

    @property
    def score(self) -> int: ...

    @property
    def human_score(self) -> int: ...

    @property
    def manual_score(self) -> int: ...

    @property
    def score_against(self) -> int: ...

    @property
    def human_score_against(self) -> int: ...

    @property
    def manual_score_against(self) -> int: ...

    @property
    def wins(self) -> int: ...

    @property
    def losses(self) -> int: ...

    @property
    def human_wins(self) -> int: ...

    @property
    def human_losses(self) -> int: ...

    @property
    def manual_wins(self) -> int: ...

    @property
    def manual_losses(self) -> int: ...


@runtime_checkable
class ChatEntityProtocol(EntityProtocol, Protocol):
    """Protocol for Chat message entities."""

    @property
    def channel(self) -> str: ...

    @property
    def user_id(self) -> str: ...

    @property
    def recipient_id(self) -> Optional[str]: ...

    @property
    def timestamp(self) -> datetime: ...

    @property
    def msg(self) -> str: ...


@runtime_checkable
class RiddleEntityProtocol(EntityProtocol, Protocol):
    """Protocol for Riddle entities."""

    @property
    def date(self) -> str: ...

    @property
    def locale(self) -> str: ...

    @property
    def riddle_json(self) -> str: ...

    @property
    def riddle(self) -> Optional[Dict[str, Any]]: ...

    @property
    def created(self) -> datetime: ...

    @property
    def version(self) -> int: ...


# =============================================================================
# Query Protocol
# =============================================================================


class QueryProtocol(Protocol, Generic[T_Query]):
    """Protocol for query objects supporting filtering, ordering, and fetching."""

    def filter(self, *conditions: Any) -> QueryProtocol[T_Query]:
        """Add filter conditions to the query."""
        ...

    def order(self, *columns: Any) -> QueryProtocol[T_Query]:
        """Add ordering to the query."""
        ...

    def fetch(self, limit: Optional[int] = None) -> Sequence[T_Query]:
        """Execute the query and return results."""
        ...

    def get(self) -> Optional[T_Query]:
        """Execute the query and return the first result."""
        ...

    def count(self) -> int:
        """Return the count of matching entities."""
        ...

    def iter(self, limit: int = 0) -> Iterator[T_Query]:
        """Iterate over query results."""
        ...


# =============================================================================
# Repository Protocols
# =============================================================================


class UserRepositoryProtocol(Protocol):
    """Protocol for User repository operations."""

    def get_by_id(self, user_id: str) -> Optional[UserEntityProtocol]:
        """Fetch a user by their ID."""
        ...

    def get_by_account(self, account: str) -> Optional[UserEntityProtocol]:
        """Fetch a user by their OAuth2 account identifier."""
        ...

    def get_by_nickname(
        self, nickname: str, ignore_case: bool = False
    ) -> Optional[UserEntityProtocol]:
        """Fetch a user by their nickname."""
        ...

    def get_by_email(self, email: str) -> Optional[UserEntityProtocol]:
        """Fetch a user by their email address."""
        ...

    def get_multi(self, user_ids: List[str]) -> Sequence[Optional[UserEntityProtocol]]:
        """Fetch multiple users by their IDs."""
        ...

    def create(
        self,
        user_id: str,
        account: str,
        email: Optional[str],
        nickname: str,
        image: Optional[str] = None,
        preferences: Optional[PrefsDict] = None,
        locale: Optional[str] = None,
    ) -> Tuple[str, PrefsDict]:
        """Create a new user.

        Returns:
            Tuple of (user_id, preferences dict)
        """
        ...

    def update(self, user: UserEntityProtocol, **kwargs: Any) -> None:
        """Update a user's attributes."""
        ...

    def delete(self, user_id: str) -> None:
        """Delete a user and their related entities."""
        ...

    def count(self) -> int:
        """Return the total number of users."""
        ...

    def list_prefix(
        self, prefix: str, max_len: int = 50, locale: Optional[str] = None
    ) -> Iterator[UserPrefixInfo]:
        """List users whose nicknames start with the given prefix."""
        ...

    def list_similar_elo(
        self, elo: int, max_len: int = 40, locale: Optional[str] = None
    ) -> Sequence[Tuple[str, EloDict]]:
        """List users with similar Elo ratings."""
        ...

    def list_top_elo(self, kind: str, limit: int) -> List[str]:
        """List the ids of the users with the highest current 'old style'
        Elo rating of the given kind ('all', 'human' or 'manual'),
        in descending order."""
        ...

    def query(self) -> QueryProtocol[UserEntityProtocol]:
        """Return a query object for users."""
        ...


class GameRepositoryProtocol(Protocol):
    """Protocol for Game repository operations."""

    def get_by_id(
        self, game_id: str, for_update: bool = False
    ) -> Optional[GameEntityProtocol]:
        """Fetch a game by its UUID. If for_update is True, backends that
        support row locking lock the game row for the duration of the
        enclosing transaction; other backends may ignore the flag."""
        ...

    def create(self, **kwargs: Any) -> GameEntityProtocol:
        """Create a new game."""
        ...

    def update(self, game: GameEntityProtocol, **kwargs: Any) -> None:
        """Update a game's attributes."""
        ...

    def delete(self, game_id: str) -> None:
        """Delete a game."""
        ...

    def list_finished_games(
        self, user_id: str, versus: Optional[str] = None, max_len: int = 10
    ) -> List[FinishedGameInfo]:
        """List finished games for a user."""
        ...

    def iter_live_games(self, user_id: str, max_len: int = 10) -> Iterator[LiveGameInfo]:
        """Iterate over live (active) games for a user."""
        ...

    def count_live_games(self, user_id: str, max_count: int = 0) -> int:
        """Return the number of live (active) games for a user.
        If max_count > 0, stop counting once that threshold is reached."""
        ...

    def delete_for_user(self, user_id: str) -> None:
        """Delete all games for a user."""
        ...

    def query(self) -> QueryProtocol[GameEntityProtocol]:
        """Return a query object for games."""
        ...


class EloRepositoryProtocol(Protocol):
    """Protocol for Elo rating repository operations."""

    def get_for_user(self, locale: str, user_id: str) -> Optional[EloEntityProtocol]:
        """Get Elo ratings for a user in a specific locale."""
        ...

    def create(
        self, locale: str, user_id: str, ratings: EloDict
    ) -> Optional[EloEntityProtocol]:
        """Create Elo ratings for a user in a locale."""
        ...

    def upsert(
        self,
        existing: Optional[EloEntityProtocol],
        locale: str,
        user_id: str,
        ratings: EloDict,
    ) -> bool:
        """Create or update Elo ratings.

        Returns:
            True if created/updated successfully
        """
        ...

    def delete_for_user(self, user_id: str) -> None:
        """Delete all Elo ratings for a user."""
        ...

    def list_rating(
        self, kind: str, locale: str, limit: int = 100
    ) -> Iterator[RatingForLocale]:
        """List ratings by kind (human, manual, all) for a locale."""
        ...

    def list_similar(
        self, locale: str, elo: int, max_len: int = 40
    ) -> Iterator[Tuple[str, EloDict]]:
        """List users with similar Elo in a locale."""
        ...

    def load_multi(self, locale: str, user_ids: List[str]) -> Dict[str, EloDict]:
        """Load Elo ratings for multiple users."""
        ...


class StatsRepositoryProtocol(Protocol):
    """Protocol for Stats repository operations."""

    def create(
        self, user_id: Optional[str] = None, robot_level: int = 0
    ) -> StatsEntityProtocol:
        """Create a new stats entry."""
        ...

    def newest_for_user(self, user_id: str) -> Optional[StatsEntityProtocol]:
        """Get the most recent stats for a user."""
        ...

    def newest_before(
        self, ts: datetime, user_id: Optional[str], robot_level: int = 0
    ) -> StatsEntityProtocol:
        """Get the most recent stats at or before a timestamp.
        A user_id of None denotes a robot, further identified
        by its robot_level."""
        ...

    def newest_before_multi(
        self, ts: datetime, keys: Sequence[Tuple[Optional[str], int]]
    ) -> Sequence[StatsEntityProtocol]:
        """Get the most recent stats at or before a timestamp for multiple
        (user_id, robot_level) keys at once. The result is aligned with
        the keys sequence; keys without a stored record yield an
        unpersisted default entity."""
        ...

    def last_for_user(self, user_id: str, days: int) -> Sequence[StatsEntityProtocol]:
        """Get stats entries for a user over the last N days."""
        ...

    def list_elo(
        self, timestamp: Optional[datetime] = None, max_len: int = 100
    ) -> Tuple[List[StatsInfo], Optional[datetime]]:
        """List stats ordered by Elo."""
        ...

    def list_human_elo(
        self, timestamp: Optional[datetime] = None, max_len: int = 100
    ) -> Tuple[List[StatsInfo], Optional[datetime]]:
        """List stats ordered by human Elo."""
        ...

    def list_manual_elo(
        self, timestamp: Optional[datetime] = None, max_len: int = 100
    ) -> Tuple[List[StatsInfo], Optional[datetime]]:
        """List stats ordered by manual Elo."""
        ...

    def delete_for_user(self, user_id: str) -> None:
        """Delete all stats for a user."""
        ...

    def delete_at_timestamp(self, timestamp: datetime) -> None:
        """Delete stats at a specific timestamp."""
        ...


class FavoriteRepositoryProtocol(Protocol):
    """Protocol for Favorite (friend) repository operations."""

    def list_favorites(self, user_id: str, max_len: int = 100) -> Iterator[str]:
        """List favorite user IDs for a user."""
        ...

    def has_relation(self, src_user_id: str, dest_user_id: str) -> bool:
        """Check if a favorite relationship exists."""
        ...

    def add_relation(self, src_user_id: str, dest_user_id: str) -> None:
        """Add a favorite relationship."""
        ...

    def delete_relation(self, src_user_id: str, dest_user_id: str) -> None:
        """Delete a favorite relationship."""
        ...

    def delete_for_user(self, user_id: str) -> None:
        """Delete all favorites for a user."""
        ...


class ChallengeRepositoryProtocol(Protocol):
    """Protocol for Challenge repository operations."""

    def has_relation(self, src_user_id: str, dest_user_id: str) -> bool:
        """Check if a challenge exists between users."""
        ...

    def find_relation(
        self, src_user_id: str, dest_user_id: str, key: Optional[str] = None
    ) -> Tuple[bool, Optional[PrefsDict]]:
        """Find a challenge relationship and its preferences."""
        ...

    def add_relation(
        self, src_user_id: str, dest_user_id: str, prefs: Optional[PrefsDict] = None
    ) -> None:
        """Add a challenge."""
        ...

    def add_unique_relation(
        self,
        src_user_id: str,
        dest_user_id: str,
        prefs: Optional[PrefsDict] = None,
        *,
        replace_after: Optional[timedelta] = None,
    ) -> bool:
        """Add a challenge, unless the source user already has a challenge
        of the same type (see challenge_type()) pending to the
        destination user. Returns True if the challenge was added.

        If replace_after is given, pending challenges of the same type
        that are all older than that are not in the way: they are deleted
        and the new challenge takes their place."""
        ...

    def delete_relation(
        self, src_user_id: str, dest_user_id: str, key: Optional[str] = None
    ) -> Tuple[bool, Optional[PrefsDict]]:
        """Delete a challenge and return its preferences."""
        ...

    def delete_for_user(self, user_id: str) -> None:
        """Delete all challenges for a user."""
        ...

    def list_issued(self, user_id: str, max_len: int = 20) -> Iterator[ChallengeInfo]:
        """List challenges issued by a user."""
        ...

    def list_received(self, user_id: str, max_len: int = 20) -> Iterator[ChallengeInfo]:
        """List challenges received by a user."""
        ...


class ChatRepositoryProtocol(Protocol):
    """Protocol for Chat repository operations."""

    def list_conversation(
        self, channel: str, max_len: int = 250
    ) -> Iterator[ChatMessage]:
        """List messages in a conversation channel."""
        ...

    def check_conversation(self, channel: str, user_id: str) -> bool:
        """Check if there are unread messages for a user in a channel."""
        ...

    def add_msg(
        self,
        channel: str,
        from_user: str,
        to_user: Optional[str],
        msg: str,
        timestamp: Optional[datetime] = None,
    ) -> datetime:
        """Add a message to a channel."""
        ...

    def add_msg_in_game(
        self,
        game_uuid: str,
        from_user: str,
        to_user: Optional[str],
        msg: str,
        timestamp: Optional[datetime] = None,
    ) -> datetime:
        """Add a message in a game channel."""
        ...

    def add_msg_between_users(
        self,
        from_user: str,
        to_user: str,
        msg: str,
        timestamp: Optional[datetime] = None,
    ) -> datetime:
        """Add a direct message between users."""
        ...

    def chat_history(
        self, for_user: str, max_len: int = 20, blocked_users: Optional[Set[str]] = None
    ) -> Sequence[ChatHistoryEntry]:
        """Get chat history for a user."""
        ...

    def delete_for_user(self, user_id: str) -> None:
        """Delete all chat messages sent or received by a user."""
        ...


class BlockRepositoryProtocol(Protocol):
    """Protocol for Block (user blocking) repository operations."""

    def list_blocked_users(self, user_id: str, max_len: int = 100) -> Iterator[str]:
        """List users blocked by a user."""
        ...

    def list_blocked_by(self, user_id: str, max_len: int = 100) -> Iterator[str]:
        """List users who have blocked a user."""
        ...

    def block_user(self, blocker_id: str, blocked_id: str) -> bool:
        """Block a user. The operation is idempotent: it returns True if
        the blocker is blocking the user after the call, which is also
        the case when the block was already there. A repeated block
        leaves the one block that exists as it is."""
        ...

    def unblock_user(self, blocker_id: str, blocked_id: str) -> bool:
        """Unblock a user. Returns True if was blocked."""
        ...

    def is_blocking(self, blocker_id: str, blocked_id: str) -> bool:
        """Check if one user is blocking another."""
        ...


class ZombieRepositoryProtocol(Protocol):
    """Protocol for Zombie game repository operations."""

    def add_game(self, game_id: str, user_id: str) -> None:
        """Mark a game as zombie for a user."""
        ...

    def delete_game(self, game_id: str, user_id: str) -> None:
        """Remove zombie marking for a game/user."""
        ...

    def delete_for_user(self, user_id: str) -> None:
        """Delete all zombie entries for a user."""
        ...

    def list_games(self, user_id: str) -> Iterator[ZombieGameInfo]:
        """List zombie games for a user."""
        ...


class RatingRepositoryProtocol(Protocol):
    """Protocol for Rating table repository operations."""

    def get_or_create(self, kind: str, rank: int) -> Any:
        """Get or create a rating entry."""
        ...

    def list_rating(self, kind: str) -> Iterator[RatingInfo]:
        """List all ratings of a kind."""
        ...

    def delete_all(self) -> None:
        """Delete all rating entries."""
        ...


class RatingArchiveRepositoryProtocol(Protocol):
    """Protocol for archived daily rating table storage.
    Tables are stored as opaque JSON documents, keyed by
    (kind, ISO date), and are only ever accessed by key."""

    def put_archive(self, kind: str, key_date: str, table_json: str) -> None:
        """Store or overwrite the archived table for a kind and ISO date."""
        ...

    def get_archive(self, kind: str, key_date: str) -> Optional[str]:
        """Fetch the archived table for a kind and ISO date, or None."""
        ...

    def delete_archive(self, kind: str, key_date: str) -> None:
        """Delete the archived table for a kind and ISO date, if present."""
        ...


class RiddleRepositoryProtocol(Protocol):
    """Protocol for Riddle repository operations."""

    def get_riddle(self, date_str: str, locale: str) -> Optional[RiddleEntityProtocol]:
        """Get a riddle by date and locale."""
        ...

    def get_riddles_for_date(self, date_str: str) -> Sequence[RiddleEntityProtocol]:
        """Get all riddles for a date."""
        ...

    def save_riddle(
        self, date_str: str, locale: str, riddle_json: str, version: int = 1
    ) -> RiddleEntityProtocol:
        """Save a riddle."""
        ...


class ImageRepositoryProtocol(Protocol):
    """Protocol for Image repository operations."""

    def get_thumbnail(
        self, user_id: str, size: int = 384
    ) -> Optional[bytes]:
        """Get a user's thumbnail image."""
        ...

    def set_thumbnail(
        self, user_id: str, image: bytes, size: int = 384
    ) -> None:
        """Set a user's thumbnail image."""
        ...

    def delete_for_user(self, user_id: str) -> None:
        """Delete all stored images (thumbnails) of a user."""
        ...


class ReportRepositoryProtocol(Protocol):
    """Protocol for Report repository operations."""

    def report_user(
        self, reporter_id: str, reported_id: str, code: int, text: str
    ) -> bool:
        """Report a user. Returns True if successful."""
        ...

    def list_reported_by(self, user_id: str, max_len: int = 100) -> Iterator[str]:
        """List users reported by a user."""
        ...


class PromoRepositoryProtocol(Protocol):
    """Protocol for Promotion tracking repository operations."""

    def add_promotion(self, user_id: str, promotion: str) -> None:
        """Record that a user has seen a promotion."""
        ...

    def list_promotions(self, user_id: str, promotion: str) -> Iterator[datetime]:
        """List when a user has seen a promotion."""
        ...


class TransactionRepositoryProtocol(Protocol):
    """Protocol for Transaction log repository operations."""

    def add_transaction(
        self, user_id: str, plan: str, kind: str, op: str
    ) -> None:
        """Log a transaction."""
        ...

    def count_for_user(self, user_id: str) -> int:
        """Count transactions for a user."""
        ...


class SubmissionRepositoryProtocol(Protocol):
    """Protocol for word Submission repository operations."""

    def submit_word(
        self, user_id: str, locale: str, word: str, comment: str
    ) -> None:
        """Submit a word for review."""
        ...

    def count_for_user(self, user_id: str) -> int:
        """Count submissions for a user."""
        ...


class CompletionRepositoryProtocol(Protocol):
    """Protocol for Completion log repository operations."""

    def add_completion(
        self, proctype: str, ts_from: datetime, ts_to: datetime
    ) -> None:
        """Log a successful completion."""
        ...

    def add_failure(
        self, proctype: str, ts_from: datetime, ts_to: datetime, reason: str
    ) -> None:
        """Log a failed completion."""
        ...

    def count_for_proctype(self, proctype: str) -> int:
        """Count completions for a process type."""
        ...


# Id of the app version / client configuration document (see ConfigModel)
APP_VERSION_ID = "app_version"


class GuestHostDict(TypedDict, total=False):
    """The timing settings of the guest host on the Home screen of the
    Explo app (see guesthost.py). A missing key leaves the app's built-in
    number in effect."""

    # A short name for this set of numbers, reported with the app's analytics
    label: str
    # Wins over a robot before the next robot becomes the host
    wins_to_move_up: int
    # A subscribers' robot dares the guest at most on every this many visits
    paid_dare_every_visits: int
    # A game against a person is offered on every this many visits; more
    # often once this many games are finished; and rarely once the guest
    # has opened the sign-in and backed out this many times
    doors_every_visits: int
    doors_later_after_games: int
    doors_every_visits_later: int
    sign_in_abandons_for_rare: int
    doors_every_visits_rare: int
    # Away for at least this many days counts as a long absence
    long_absence_days: int
    # A loss by more than this many points is a heavy one
    heavy_loss_margin: int


class AppVersionDict(TypedDict, total=False):
    """Plain-dict form of the app version / client configuration singleton.
    All fields are optional, and strings unless noted; None or a missing
    key means 'not set'."""

    # Minimum version the mobile client must have to function (all platforms)
    min_supported_version: str
    # Latest available version of the mobile client (all platforms)
    latest_version: str
    # Optional custom message to display in the update prompt
    update_message: Optional[str]
    # Optional per-platform overrides of the two version fields
    ios_min_supported_version: Optional[str]
    android_min_supported_version: Optional[str]
    ios_latest_version: Optional[str]
    android_latest_version: Optional[str]
    # Optional backend endpoint overrides, allowing clients to be
    # redirected to a new backend host without a client release
    api_url: Optional[str]
    moves_url: Optional[str]
    # Optional timing settings of the app's guest host (a JSON object)
    guest_host: Optional[GuestHostDict]


class ConfigEntityProtocol(EntityProtocol, Protocol):
    """Protocol for Config entities: singleton JSON documents keyed by id"""

    @property
    def doc(self) -> Dict[str, Any]: ...


class ConfigRepositoryProtocol(Protocol):
    """Protocol for configuration document repository operations."""

    def get(self, id: str) -> Optional[ConfigEntityProtocol]:
        """Retrieve the configuration document with the given id."""
        ...

    def set(self, id: str, doc: Dict[str, Any]) -> None:
        """Create or replace the configuration document with the given id."""
        ...

    def delete(self, id: str) -> None:
        """Delete the configuration document with the given id, if it exists."""
        ...


class RobotRepositoryProtocol(Protocol):
    """Protocol for Robot Elo repository operations."""

    def get_elo(self, locale: str, level: int) -> Optional[int]:
        """Get the Elo rating for a robot at a level."""
        ...

    def upsert_elo(self, locale: str, level: int, elo: int) -> bool:
        """Create or update robot Elo. Returns True if successful."""
        ...


# =============================================================================
# Transaction Context Protocol
# =============================================================================


class TransactionContextProtocol(Protocol):
    """Protocol for transaction context managers."""

    def __enter__(self) -> TransactionContextProtocol:
        ...

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        ...


# =============================================================================
# Database Backend Protocol
# =============================================================================


class DatabaseBackendProtocol(Protocol):
    """Protocol for the complete database backend.

    This is the main entry point for database operations. Implementations
    provide access to all entity repositories and transaction management.
    """

    @property
    def users(self) -> UserRepositoryProtocol:
        """Access the User repository."""
        ...

    @property
    def games(self) -> GameRepositoryProtocol:
        """Access the Game repository."""
        ...

    @property
    def elo(self) -> EloRepositoryProtocol:
        """Access the Elo repository."""
        ...

    @property
    def stats(self) -> StatsRepositoryProtocol:
        """Access the Stats repository."""
        ...

    @property
    def favorites(self) -> FavoriteRepositoryProtocol:
        """Access the Favorite repository."""
        ...

    @property
    def challenges(self) -> ChallengeRepositoryProtocol:
        """Access the Challenge repository."""
        ...

    @property
    def chat(self) -> ChatRepositoryProtocol:
        """Access the Chat repository."""
        ...

    @property
    def blocks(self) -> BlockRepositoryProtocol:
        """Access the Block repository."""
        ...

    @property
    def zombies(self) -> ZombieRepositoryProtocol:
        """Access the Zombie repository."""
        ...

    @property
    def ratings(self) -> RatingRepositoryProtocol:
        """Access the Rating repository."""
        ...

    @property
    def rating_archive(self) -> RatingArchiveRepositoryProtocol:
        """Access the RatingArchive repository."""
        ...

    @property
    def riddles(self) -> RiddleRepositoryProtocol:
        """Access the Riddle repository."""
        ...

    @property
    def images(self) -> ImageRepositoryProtocol:
        """Access the Image repository."""
        ...

    @property
    def reports(self) -> ReportRepositoryProtocol:
        """Access the Report repository."""
        ...

    @property
    def promos(self) -> PromoRepositoryProtocol:
        """Access the Promo repository."""
        ...

    @property
    def transactions(self) -> TransactionRepositoryProtocol:
        """Access the Transaction repository."""
        ...

    @property
    def submissions(self) -> SubmissionRepositoryProtocol:
        """Access the Submission repository."""
        ...

    @property
    def completions(self) -> CompletionRepositoryProtocol:
        """Access the Completion repository."""
        ...

    @property
    def robots(self) -> RobotRepositoryProtocol:
        """Access the Robot repository."""
        ...

    @property
    def configs(self) -> ConfigRepositoryProtocol:
        """Access the Config (JSON document) repository."""
        ...

    def transaction(self) -> TransactionContextProtocol:
        """Begin a database transaction.

        Usage:
            with db.transaction():
                db.users.update(user, elo=new_elo)
                db.games.update(game, over=True)
        """
        ...

    def flush(self) -> None:
        """Flush pending changes to the database.

        For PostgreSQL: Writes pending changes to the database without
        committing the transaction. Changes become visible within the
        same transaction but can still be rolled back.

        For NDB: No-op since each put() is immediately persisted.
        """
        ...

    def commit(self) -> None:
        """Commit the current transaction.

        For PostgreSQL: Makes all changes permanent and ends the transaction.

        For NDB: No-op since each put() is immediately persisted.
        Provided for API compatibility.
        """
        ...

    def rollback(self) -> None:
        """Roll back the current transaction.

        For PostgreSQL: Discards all uncommitted changes.

        For NDB: No-op since puts cannot be rolled back.
        Provided for API compatibility.
        """
        ...

    def on_commit(self, callback: Callable[[], Optional[bool]]) -> None:
        """Register a callback to run once the current transaction has
        committed, i.e. once the data written so far is visible to
        other requests.

        For PostgreSQL: The callback is deferred until the request-scoped
        transaction commits successfully (see db.session) and is discarded
        if the transaction is rolled back.

        For NDB: Delegates to the NDB context's call_on_commit(): inside an
        ndb.transactional() function the callback runs after that
        transaction commits; outside a transaction it runs immediately,
        since each put() is then already persisted.

        Use this for side effects that make clients re-read the database,
        such as Firebase notifications; sent before the commit, they can
        make a client fetch the old state.
        """
        ...

    def close(self) -> None:
        """Close database connections and clean up resources."""
        ...

    def generate_id(self) -> str:
        """Generate a new unique ID for entities."""
        ...
