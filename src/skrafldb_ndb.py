"""

Skrafldb - persistent data management for the Netskrafl application

Copyright © 2025 Miðeind ehf.
Author: Vilhjálmur Þorsteinsson

The Creative Commons Attribution-NonCommercial 4.0
International Public License (CC-BY-NC 4.0) applies to this software.
For further information, see https://github.com/mideind/Netskrafl

This module stores data in the Google App Engine NDB
(see https://developers.google.com/appengine/docs/python/ndb/).

The data model is as follows:

UserModel:
    nickname : string
    inactive : boolean
    prefs : dict
    timestamp : timestamp

MoveModel:
    coord : string
    tiles : string # Blanks are denoted by '?' followed by meaning
    score : integer
    rack : string # Contents of rack after move
    timestamp : timestamp

GameModel:
    player0 : key into UserModel
    player1 : key into UserModel
    irack0 : string # Initial rack
    irack1 : string
    rack0 : string # Current rack
    rack1 : string
    score0 : integer
    score1 : integer
    to_move : integer # Whose move is it, 0 or 1
    over : boolean # Is the game over?
    timestamp : timestamp # Start time of game
    ts_last_move : timestamp # Time of last move
    moves : array of MoveModel

FavoriteModel:
    parent = key into UserModel
    destuser: key into UserModel

ChallengeModel:
    parent = key into UserModel
    destuser : key into UserModel
    timestamp : timestamp
    prefs : dict

According to the NDB documentation, an ideal index for a query
should contain - in the order given:
1) Properties used in equality filters
2) Property used in an inequality filter (only one allowed)
3) Properties used for ordering

"""

# pylint: disable=too-many-lines

from __future__ import annotations

from typing import (
    ContextManager,
    Dict,
    Generic,
    Literal,
    Sequence,
    Set,
    Tuple,
    Optional,
    Iterator,
    Iterable,
    List,
    Any,
    Type,
    TypeVar,
    Callable,
    cast,
    overload,
)

import logging
import uuid
from datetime import UTC, datetime, timedelta
from itertools import zip_longest
import json

from google.cloud import ndb

# Re-export ndb.transactional so that application code can import it
# from skrafldb instead of depending directly on google.cloud.ndb
transactional = ndb.transactional


def on_commit(callback: Callable[[], Optional[bool]]) -> None:
    """Run callback after the enclosing ndb.transactional() function
    commits, or immediately if no transaction is active. Side effects
    that make clients re-read the database (Firebase notifications)
    must be registered here rather than run directly inside a
    transaction, where the data is not yet visible to other requests.
    See also DatabaseBackendProtocol.on_commit()."""
    ndb.get_context().call_on_commit(callback)

from config import (
    DEFAULT_ELO,
    DEFAULT_LOCALE,
    DEFAULT_THUMBNAIL_SIZE,
    ESTABLISHED_MARK,
    NETSKRAFL,
)
from cache import memcache
from authmanager import auth_manager


# Shared type definitions - canonical definitions are in src.db.protocols
from db.protocols import (
    PrefsDict,
    ChallengeTuple,
    challenge_type,
    StatsDict,
    StatsResults,
    LiveGameDict,
    FinishedGameDict,
    ZombieGameDict,
    ChatModelHistoryDict,
    ListPrefixDict,
    RatingDict,
    RatingForLocaleDict,
    EloDict,
)

# Type variables
_T = TypeVar("_T", covariant=True)
_T_Model = TypeVar("_T_Model", bound=ndb.Model)

DEFAULT_ELO_DICT = EloDict(
    elo=DEFAULT_ELO, human_elo=DEFAULT_ELO, manual_elo=DEFAULT_ELO
)


class Query(Generic[_T_Model], ndb.Query):
    """A type-safer wrapper around ndb.Query"""

    # Be careful with this class: It is included for type checking only.
    # At run-time, query instances will typically be of type ndb.Query,
    # not of this class. Functionality included here will thus rarely
    # be invoked, if at all.

    def order(self, *args: Any, **kwargs: Any) -> Query[_T_Model]:
        f: Callable[..., Query[_T_Model]] = cast(Any, super()).order
        return f(*args, **kwargs)

    def filter(self, *args: Any, **kwargs: Any) -> Query[_T_Model]:
        f: Callable[..., Query[_T_Model]] = cast(Any, super()).filter
        return f(*args, **kwargs)

    @overload
    def fetch(self, keys_only: Literal[True], **kwargs: Any) -> Sequence[Key[_T_Model]]:  # type: ignore
        """Special signature for a key-only fetch"""
        ...

    @overload
    def fetch(self, *args: Any, **kwargs: Any) -> Sequence[_T_Model]: ...  # type: ignore

    def fetch(
        self, *args: Any, **kwargs: Any
    ) -> Sequence[Key[_T_Model]] | Sequence[_T_Model]:
        f: Callable[..., Sequence[Key[_T_Model]] | Sequence[_T_Model]] = cast(
            Any, super()
        ).fetch
        return f(*args, **kwargs)

    def fetch_async(self, limit: int | None = None, **kwargs: Any) -> Future[_T_Model]:
        f: Callable[..., Future[_T_Model]] = cast(Any, super()).fetch_async
        return f(limit=limit, **kwargs)

    def fetch_page(
        self, *args: Any, **kwargs: Any
    ) -> Tuple[Iterable[_T_Model], int, bool]:
        f: Callable[..., Tuple[Iterable[_T_Model], int, bool]] = cast(
            Any, super()
        ).fetch_page
        return f(*args, **kwargs)

    @overload
    def get(self, keys_only: Literal[True], **kwargs: Any) -> Optional[Key[_T_Model]]:  # type: ignore
        """Special signature for a key-only get"""
        ...

    @overload
    def get(self, *args: Any, **kwargs: Any) -> None | _T_Model: ...  # type: ignore

    def get(self, *args: Any, **kwargs: Any) -> None | Key[_T_Model] | _T_Model:
        f: Callable[..., None | Key[_T_Model] | _T_Model] = cast(Any, super()).get
        return f(*args, **kwargs)

    def count(self, *args: Any, **kwargs: Any) -> int:
        return cast(Any, super()).count(*args, **kwargs)

    @overload
    def iter(self, keys_only: Literal[True], **kwargs: Any) -> Iterator[Key[_T_Model]]:  # type: ignore
        """Special signature for key-only iteration"""
        ...

    @overload
    def iter(self, *args: Any, **kwargs: Any) -> Iterator[_T_Model]: ...  # type: ignore

    def iter(
        self, *args: Any, **kwargs: Any
    ) -> Iterator[Key[_T_Model]] | Iterator[_T_Model]:
        f: Callable[..., Iterator[Key[_T_Model]] | Iterator[_T_Model]] = cast(
            Any, super()
        ).iter
        return f(*args, **kwargs)


class Future(Generic[_T], ndb.Future):
    """A type-safer wrapper around ndb.Future"""

    def get_result(self) -> List[_T]:
        f: Callable[[], List[_T]] = cast(Any, super()).get_result
        return f()

    @staticmethod
    def wait_all(futures: Sequence[Future[_T]]) -> None:
        cast(Any, ndb.Future).wait_all(futures)


class Key(Generic[_T_Model], ndb.Key):
    """A type-safer wrapper around ndb.Key"""

    def __init__(self, *args: Any) -> None:
        super().__init__()  # Resist the temptation to put (*args) here; it doesn't work

    def id(self) -> str:
        return cast(str, cast(Any, super()).id())

    def kind(self) -> str:
        return cast(str, cast(Any, super()).kind())

    def parent(self) -> Key[ndb.Model] | None:
        return cast(Key[ndb.Model] | None, cast(Any, super()).parent())

    def get(self, *args: Any, **kwargs: Any) -> None | _T_Model:
        return cast(None | _T_Model, cast(Any, super()).get(*args, **kwargs))

    def delete(self, *args: Any, **kwargs: Any) -> None:
        cast(Any, super()).delete(*args, **kwargs)


class Model(Generic[_T_Model], ndb.Model):
    """A type-safer wrapper around ndb.Model"""

    @property
    def key(self) -> Key[_T_Model]:  # type: ignore
        return cast(Key[_T_Model], cast(Any, super()).key)

    def put(self, **kwargs: Any) -> Key[_T_Model]:
        return cast(Any, super()).put(**kwargs)

    @classmethod
    def put_multi(cls: Type[_T_Model], recs: Iterable[_T_Model]) -> None:
        ndb.put_multi(list(recs))

    @classmethod
    def get_by_id(
        cls: Type[_T_Model], id: int | str | None, *args: Any, **kwargs: Any
    ) -> _T_Model | None:
        return cast(Any, super()).get_by_id(id, *args, **kwargs)

    @classmethod
    def query(cls: Type[_T_Model], *args: Any, **kwargs: Any) -> Query[_T_Model]:
        return cast(Query[_T_Model], cast(Any, super()).query(*args, **kwargs))

    @staticmethod
    def DbKey(kind: Type[_T_Model], indexed: bool = True) -> Key[_T_Model]:
        return cast(
            Key[_T_Model], ndb.KeyProperty(kind=kind, required=True, indexed=indexed)
        )

    @staticmethod
    def OptionalDbKey(
        kind: Type[_T_Model], indexed: bool = True
    ) -> Key[_T_Model] | None:
        return cast(
            Key[_T_Model] | None,
            ndb.KeyProperty(kind=kind, required=False, indexed=indexed, default=None),
        )

    @staticmethod
    def Str() -> str:
        """This is indexed by default"""
        return cast(str, ndb.StringProperty(required=True))

    @staticmethod
    def EmptyStr() -> str:
        """Non-required string that defaults to empty string, never None."""
        return cast(str, ndb.StringProperty(required=False, default=""))

    @staticmethod
    def OptionalStr(default: Optional[str] = None) -> Optional[str]:
        """This is indexed by default"""
        return cast(Optional[str], ndb.StringProperty(required=False, default=default))

    @staticmethod
    def Text() -> str:
        """Nonindexed string"""
        return cast(str, ndb.TextProperty(required=True))

    @staticmethod
    def Blob() -> bytes:
        """Nonindexed byte string"""
        return cast(bytes, ndb.BlobProperty(required=True))

    @staticmethod
    def OptionalBlob(default: Optional[bytes] = None) -> Optional[bytes]:
        """Nonindexed byte string, optional"""
        return cast(Optional[bytes], ndb.BlobProperty(required=False, default=default))

    @staticmethod
    def Bool() -> bool:
        return cast(bool, ndb.BooleanProperty(required=True))

    @staticmethod
    def OptionalBool(
        default: Optional[bool] = None, indexed: bool = True
    ) -> Optional[bool]:
        return cast(
            Optional[bool],
            ndb.BooleanProperty(required=False, default=default, indexed=indexed),
        )

    @staticmethod
    def Int(default: Optional[int] = None, indexed: bool = False) -> int:
        return cast(
            int,
            ndb.IntegerProperty(
                required=(default is None), default=default, indexed=indexed
            ),
        )

    @staticmethod
    def OptionalInt(
        default: Optional[int] = None, indexed: bool = False
    ) -> Optional[int]:
        return cast(
            Optional[int],
            ndb.IntegerProperty(required=False, default=default, indexed=indexed),
        )

    @staticmethod
    def Datetime(
        default: Optional[datetime] = None,
        indexed: bool = False,
        auto_now_add: bool = False,
    ) -> datetime:
        return cast(
            datetime,
            ndb.DateTimeProperty(
                required=True,
                default=default,
                indexed=indexed,
                auto_now_add=auto_now_add,
                tzinfo=UTC,
            ),
        )

    @staticmethod
    def OptionalDatetime(
        default: Optional[datetime] = None, indexed: bool = False
    ) -> Optional[datetime]:
        return cast(
            Optional[datetime],
            ndb.DateTimeProperty(
                required=False,
                default=default,
                indexed=indexed,
                tzinfo=UTC,
            ),
        )


class Client:
    """Wrapper for the ndb client instance singleton"""

    # We use the centrally managed Google Cloud credentials from auth_manager
    credentials = auth_manager.get_credentials()
    _client = ndb.Client(credentials=credentials)
    _global_cache = ndb.RedisCache(memcache.get_redis_client())

    def __init__(self) -> None:
        pass

    @classmethod
    def get_context(cls) -> ContextManager[ndb.Context]:
        """Return the ndb client instance singleton"""
        return cls._client.context(global_cache=cls._global_cache)


class Context:
    """Wrapper for ndb context operations"""

    def __init__(self) -> None:
        pass

    @staticmethod
    def disable_cache() -> None:
        """Disable the ndb in-context cache for this context"""
        ctx = cast(Any, ndb).get_context()
        assert ctx is not None
        ctx.set_cache_policy(False)

    @staticmethod
    def disable_global_cache() -> None:
        """Disable the ndb global memcache for this context"""
        ctx = cast(Any, ndb).get_context()
        assert ctx is not None
        ctx.set_memcache_policy(False)


class Unique:
    """Utility class for generation of unique id strings for keys"""

    def __init__(self) -> None:
        pass

    @staticmethod
    def id() -> str:
        """Generates unique id strings"""
        return str(uuid.uuid1())  # Random UUID


def interleave(iter1: Iterable[_T], iter2: Iterable[_T]) -> Iterator[_T]:
    """Interleave two iterators, returning elements from each until both are exhausted"""
    for item1, item2 in zip_longest(iter1, iter2, fillvalue=None):
        if item1 is not None:
            yield item1
        if item2 is not None:
            yield item2


def iter_q(
    q: Query[_T_Model],
    chunk_size: int = 50,
    limit: int = 0,
    projection: Optional[List[str]] = None,
) -> Iterator[_T_Model]:
    """Generator for iterating through a query using a cursor"""
    if 0 < limit < chunk_size:
        # Don't fetch more than we want
        chunk_size = limit
    items, next_cursor, more = q.fetch_page(chunk_size, projection=projection)
    count = 0
    while items:
        for item in items:
            yield item
            count += 1
            if limit and count >= limit:
                # A limit was set and we'we reached it: stop
                return
        if not more or not next_cursor:
            # The query is exhausted: stop
            return
        # Get the next chunk
        items, next_cursor, more = q.fetch_page(
            chunk_size, start_cursor=next_cursor, projection=projection
        )


def put_multi(recs: Iterable[_T_Model]) -> None:
    """Type-safer call to ndb.put_multi()"""
    ndb.put_multi(list(recs))


def delete_multi(keys: Iterable[Key[_T_Model]]) -> None:
    """Type-safer call to ndb.delete_multi()"""
    ndb.delete_multi(list(keys))


class UserModel(Model["UserModel"]):
    """Models an individual user"""

    nickname = Model.Str()

    email = Model.EmptyStr()

    # A user image can be either a URL
    # or a complete JPEG image stored in a BLOB
    # Note: indexing of string properties is mandatory
    image: str = Model.EmptyStr()
    image_blob = Model.OptionalBlob()  # Not indexed

    # OAuth2 account identifier (unfortunately different from GAE user id)
    # optionally prefixed by the authentication provider id (default: 'google:')
    account = Model.OptionalStr()

    # User subscription plan; currently either empty or "friend"
    plan = Model.OptionalStr()

    # Lower case nickname and full name of user - used for search
    nick_lc = Model.OptionalStr()
    name_lc = Model.OptionalStr()

    # Is the user no longer active/enabled?
    inactive = Model.Bool()
    # The user's preferred locale, i.e. language and other settings
    locale = Model.OptionalStr(default=DEFAULT_LOCALE)
    # The user's location (normally an ISO country code)
    location = Model.OptionalStr(default="")
    # Preferences dictionary
    prefs = cast(PrefsDict, ndb.JsonProperty())
    # Creation time of the user entity
    timestamp = Model.Datetime(auto_now_add=True)
    # Last login for the user
    last_login = Model.OptionalDatetime()
    # Ready for challenges?
    ready = Model.OptionalBool(default=True)
    # Ready for timed challenges?
    ready_timed = Model.OptionalBool(default=True)
    # Chat disabled?
    chat_disabled = Model.OptionalBool(default=False)
    # Elo points
    elo = Model.Int(default=0, indexed=True)
    # Elo points for human-only games
    human_elo = Model.Int(default=0, indexed=True)
    # Elo points for manual (competition) games
    manual_elo = Model.Int(default=0, indexed=True)
    # Best total score in a game
    highest_score = Model.Int(default=0, indexed=True)
    # Note: indexing of string properties is mandatory
    highest_score_game = Model.OptionalStr()
    # Best word laid down
    # Note: indexing of string properties is mandatory
    best_word = Model.OptionalStr()
    best_word_score = Model.Int(default=0, indexed=True)
    # Note: indexing of string properties is mandatory
    best_word_game = Model.OptionalStr()
    # Number of completed human games
    games = Model.Int(default=0, indexed=False)

    @classmethod
    def create(
        cls,
        user_id: str,
        account: str,
        email: str,
        nickname: str,
        image: str,
        preferences: Optional[PrefsDict] = None,
        locale: Optional[str] = None,
    ) -> Tuple[str, PrefsDict]:
        """Create a new user"""
        user: UserModel = cls(id=user_id)
        user.account = account
        user.email = email
        user.image = image
        user.image_blob = None
        user.nickname = nickname  # Default to the same nickname
        user.nick_lc = nickname.lower()
        user.inactive = False  # A new user is always active
        user.prefs = preferences or {}  # Default to no preferences
        if user.prefs.get("friend", False):
            user.plan = "friend"
        user.name_lc = user.prefs.get("full_name", "").lower()
        user.ready = True  # Ready for new challenges by default
        user.ready_timed = True  # Ready for timed games by default
        user.locale = locale or DEFAULT_LOCALE
        user.last_login = datetime.now(UTC)
        user.games = 0
        # Return the preferences of this user, including defaults
        all_prefs = PrefsDict(
            beginner=True,
            ready=True,
            ready_timed=True,
            fanfare=False,
            audio=False,
            fairplay=False,
        )
        all_prefs.update(user.prefs)
        return user.put().id(), all_prefs

    @classmethod
    def fetch(cls, user_id: str) -> Optional[UserModel]:
        """Fetch a user entity by id"""
        return cls.get_by_id(user_id, use_cache=False, use_global_cache=False)

    @classmethod
    def fetch_cached(cls, user_id: str) -> Optional[UserModel]:
        """Fetch a user entity by id, allowing the NDB context cache and
        the Redis global cache to serve the result. Used on the hot
        session-authentication path, where a Datastore round trip per
        request is prohibitively expensive. The global cache is
        invalidated by put(), so in-application updates remain coherent;
        out-of-band writers (local utility scripts) must be followed by
        a /cacheflush, as documented in CLAUDE.md."""
        return cls.get_by_id(user_id, use_cache=True, use_global_cache=True)

    @classmethod
    def fetch_account(cls, account: str) -> Optional[UserModel]:
        """Attempt to fetch a user by OAuth2 account id,
        eventually prefixed by the authentication provider"""
        if not account:
            return None
        q = cls.query(UserModel.account == account)
        return q.get()

    @classmethod
    def fetch_nickname(cls, nickname: str, ignore_case: bool) -> Optional[UserModel]:
        """Attempt to fetch a user by nickname"""
        lc = nickname.lower()
        if ignore_case:
            # Do a lowercase lookup first, it's more general
            q = cls.query(UserModel.nick_lc == lc)
            if (u := q.get()) is not None:
                return u
            if lc == nickname:
                # The nickname is already all lowercase: no need to do another lookup
                return None
        # Do a case-sensitive lookup
        q = cls.query(UserModel.nickname == nickname)
        return q.get()

    @classmethod
    def fetch_email(cls, email: str) -> Optional[UserModel]:
        """Attempt to fetch a user by email"""
        if not email:
            return None
        # Note that multiple records with the same e-mail may occur
        # Do not return inactive accounts
        q = cls.query(UserModel.email == email.lower()).filter(
            UserModel.inactive == False  # noqa: E712
        )
        result = q.fetch()
        if not result:
            return None
        # If multiple user records have the same email, return the newest one
        # - but try to keep user records with elo==0 out of the picture
        return sorted(result, key=lambda u: (u.elo > 0, u.timestamp), reverse=True)[0]

    @classmethod
    def fetch_multi(cls, user_ids: Iterable[str]) -> List[Optional[UserModel]]:
        """Fetch multiple user entities by id list"""
        # Google NDB/RPC doesn't allow more than 1000 entities per get_multi() call
        MAX_CHUNK = 1000
        result: List[Optional[UserModel]] = []
        ix = 0
        user_ids = list(user_ids)
        end = len(user_ids)
        while ix < end:
            keys: Sequence[Key[UserModel]] = [
                Key(UserModel, uid) for uid in user_ids[ix : ix + MAX_CHUNK]
            ]
            len_keys = len(keys)
            recs = cast(
                List[Optional[UserModel]],
                ndb.get_multi(keys),
            )
            if ix == 0 and len_keys == end:
                # Most common case: just a single, complete read
                return recs
            # Otherwise, accumulate chunks
            result.extend(recs)
            ix += len_keys
        return result

    def user_id(self) -> str:
        """Return the ndb key of a user as a string"""
        return self.key.id()

    def get_image(self) -> Tuple[str, Optional[bytes]]:
        """Obtain image data about the user, consisting of
        a string and a BLOB (bytes)"""
        image = self.image
        if image and image.startswith("/image?"):
            # Wrong URL in the database: act as if no URL is stored
            image = ""
        return image, self.image_blob

    @property
    def has_image_blob(self) -> bool:
        """True if the user has a stored picture. (On PostgreSQL, this is
        answered without reading the picture; here the entity has it.)"""
        return bool(self.image_blob)

    def set_image(self, image: str, image_blob: Optional[bytes]) -> None:
        """Set image data about the user, consisting of
        a string and a BLOB (bytes)"""
        if image and image.startswith("/image?"):
            # Attempting to set the URL of the image API endpoint: not allowed
            image = ""
        self.image = image
        self.image_blob = image_blob
        self.put()

    @classmethod
    def count(cls) -> int:
        """Return a count of user entities"""
        # Beware: this seems to be EXTREMELY slow on Google Cloud Datastore
        return cls.query().count()

    @classmethod
    def list_top_elo(cls, kind: str, limit: int) -> List[str]:
        """Return the ids of the users with the highest current
        'old style' (locale-independent) Elo rating of the given kind
        ('all', 'human' or 'manual'), in descending order. These fields
        are maintained canonically by the nightly stats run."""
        prop: int
        if kind == "human":
            prop = UserModel.human_elo
        elif kind == "manual":
            prop = UserModel.manual_elo
        else:
            # Default, kind == 'all'
            prop = UserModel.elo
        q = cls.query().order(-cast(int, prop))
        return [k.id() for k in q.fetch(keys_only=True, limit=limit)]

    @classmethod
    def filter_locale(
        cls, q: Query[UserModel], locale: Optional[str]
    ) -> Query[UserModel]:
        """Filter the query by locale, if given, otherwise stay with the default"""
        if NETSKRAFL:
            assert locale is None or locale == DEFAULT_LOCALE, (
                f"Netskrafl only allows {DEFAULT_LOCALE}"
            )
            return q
        if not locale:
            return q.filter(
                ndb.OR(
                    UserModel.locale == DEFAULT_LOCALE,
                    UserModel.locale == None,  # noqa: E711
                )
            )
        return q.filter(UserModel.locale == locale)

    @classmethod
    def list_prefix(
        cls, prefix: str, max_len: int = 50, locale: Optional[str] = None
    ) -> Iterator[ListPrefixDict]:
        """Query for a list of users having a name or nick with the given prefix"""
        if not prefix:
            # No prefix means nothing is returned
            return

        prefix = prefix.lower()
        id_set: Set[str] = set()

        def list_q(
            q: Query[UserModel], f: Callable[[UserModel], str]
        ) -> Iterator[ListPrefixDict]:
            """Yield the results of a user query"""
            CHUNK_SIZE = 50
            for um in iter_q(q, chunk_size=CHUNK_SIZE):
                if not f(um).startswith(prefix):
                    # Iterated past the prefix
                    return
                if not um.inactive and um.key.id() not in id_set:
                    # This entity matches and has not already been
                    # returned: yield a dict describing it
                    yield ListPrefixDict(
                        id=um.key.id(),
                        nickname=um.nickname,
                        prefs=um.prefs,
                        timestamp=um.timestamp,
                        ready=um.ready,
                        ready_timed=um.ready_timed,
                        elo=um.elo,
                        human_elo=um.human_elo,
                        manual_elo=um.manual_elo,
                        image=um.image,
                        has_image_blob=bool(um.image_blob),
                    )
                    id_set.add(um.key.id())

        counter = 0

        # Return users with nicknames matching the prefix
        q = cls.query(cast(str, UserModel.nick_lc) >= prefix).order(UserModel.nick_lc)
        q = cls.filter_locale(q, locale)

        for ud in list_q(q, lambda um: um.nick_lc or ""):
            yield ud
            counter += 1
            if 0 < max_len <= counter:
                # Hit limit on returned users: stop iterating
                return

        # Return users with full names matching the prefix
        q = cls.query(cast(str, UserModel.name_lc) >= prefix).order(UserModel.name_lc)
        q = cls.filter_locale(q, locale)

        def um_func(um: UserModel) -> str:
            return um.name_lc or ""

        for ud in list_q(q, um_func):
            yield ud
            counter += 1
            if 0 < max_len <= counter:
                # Hit limit on returned users: stop iterating
                return

    @classmethod
    def list_similar_elo(
        cls, elo: int, max_len: int = 40, locale: Optional[str] = None
    ) -> List[Tuple[str, EloDict]]:
        """List users with a similar (human) Elo rating. This uses the
        'old-style', locale-independent Elo rating."""
        # Start with max_len users with a lower Elo rating

        def fetch(q: Query[UserModel], max_len: int) -> Iterator[Tuple[str, EloDict]]:
            """Generator for returning query result keys"""
            assert max_len > 0
            counter = 0  # Number of results already returned
            for k in iter_q(
                q, chunk_size=max_len, projection=["human_elo", "highest_score"]
            ):
                if k.highest_score > 0:
                    # Has played at least one game: Yield the key value
                    # Note that inactive users will be filtered out at a later stage
                    ed: EloDict = EloDict(
                        # Note! For optimization reasons, we only return the human_elo
                        # property. This is currently the only Elo rating shown in the UI.
                        elo=DEFAULT_ELO,
                        human_elo=k.human_elo,
                        manual_elo=DEFAULT_ELO,
                    )
                    yield k.key.id(), ed
                    counter += 1
                    if counter >= max_len:
                        # Returned the requested number of records: done
                        return

        # Descending order
        q = cls.query(UserModel.human_elo < elo).order(-UserModel.human_elo)
        q = cls.filter_locale(q, locale)
        lower = list(fetch(q, max_len))
        # Convert to an ascending list
        lower.reverse()
        # Repeat the query for same or higher rating
        # Ascending order
        q = cls.query(UserModel.human_elo >= elo).order(UserModel.human_elo)
        q = cls.filter_locale(q, locale)
        higher = list(fetch(q, max_len))
        # Concatenate the upper part of the lower range with the
        # lower part of the higher range in the most balanced way
        # available (considering that either of the lower or upper
        # ranges may be empty or have fewer than max_len//2 entries)
        len_lower = len(lower)
        len_higher = len(higher)
        # Ideal balanced length from each range
        half_len = max_len // 2
        ix = 0  # Default starting index in the lower range
        if len_lower >= half_len:
            # We have enough entries in the lower range for a balanced result,
            # if the higher range allows
            # Move the start index
            ix = len_lower - half_len
            if len_higher < half_len:
                # We don't have enough entries in the upper range
                # to balance the result: move the beginning index down
                if ix >= half_len - len_higher:
                    # Shift the entire missing balance to the lower range
                    ix -= half_len - len_higher
                else:
                    # Take as much slack as possible
                    ix = 0
        # Concatenate the two slices into one result and return it
        assert max_len >= (len_lower - ix)
        result = lower[ix:] + higher[0 : max_len - (len_lower - ix)]
        return result

    @classmethod
    def delete_related_entities(cls, user_id: str) -> None:
        """Delete entities that are related to a particular user"""
        if not user_id:
            return
        # FavoriteModel: delete all favorite relations for this user
        FavoriteModel.delete_user(user_id)
        # ChallengeModel: delete all challenges issued or received by this user
        ChallengeModel.delete_user(user_id)
        # Delete Elo ratings for this user
        EloModel.delete_for_user(user_id)
        # Delete the thumbnails of the user's picture. The picture itself
        # is in the user entity: see User.delete_account()
        ImageModel.delete_for_user(user_id)
        # Intentionally, we do not delete blocks, neither issued nor received
        # Same goes for reports, both of and by this user
        # We also do not delete stats, since other users will want to see them
        # in relation to previously played games

    @classmethod
    def delete(cls, user_id: str) -> None:
        """Delete a user entity"""
        if not user_id:
            return
        # Delete related entities first
        cls.delete_related_entities(user_id)
        # Delete the user entity itself
        k: Key[UserModel] = Key(UserModel, user_id)
        k.delete()


class EloModelFuture(Future["EloModel"]):
    pass


# Optional locale string, defaulting to the project default locale
# in the case of Netskrafl, but otherwise a required string
def OptionalLocaleString():
    return Model.OptionalStr(default=DEFAULT_LOCALE) if NETSKRAFL else Model.Str()


class EloModel(Model["EloModel"]):
    """Models the current Elo ratings for a user, by locale"""

    # The associated UserModel entity is an ancestor of this entity
    locale = OptionalLocaleString()
    timestamp = Model.Datetime(auto_now_add=True)
    elo = Model.Int(indexed=True)
    human_elo = Model.Int(indexed=True)
    manual_elo = Model.Int(indexed=True)

    @staticmethod
    def id(locale: str, uid: str) -> str:
        """Return the id of an EloModel entity"""
        return f"{uid}:{locale}"

    @classmethod
    def user_elo(cls, locale: str, uid: str) -> Optional[EloModel]:
        """Retrieve the EloModel entity for a user, in the given locale"""
        if not locale or not uid:
            return None
        key: Key[EloModel] = Key(UserModel, uid, EloModel, EloModel.id(locale, uid))
        return key.get()

    @classmethod
    def create(cls, locale: str, uid: str, ratings: EloDict) -> Optional[EloModel]:
        """Create a new EloModel entity and return it"""
        if not locale or not uid:
            return None
        key: Key[UserModel] = Key(UserModel, uid)
        return cls(
            id=EloModel.id(locale, uid),
            parent=key,
            locale=locale,
            elo=ratings.elo,
            human_elo=ratings.human_elo,
            manual_elo=ratings.manual_elo,
        )

    @classmethod
    def upsert(
        cls,
        em: Optional[EloModel],
        locale: str,
        uid: str,
        ratings: EloDict,
    ) -> bool:
        """Update the Elo ratings for a user, in the given locale"""
        assert locale
        assert uid
        if em is None:
            # Create a new entity
            if (em := cls.create(locale, uid, ratings)) is None:
                return False
        else:
            # Update existing entity
            # Do a sanity check; the existing entity must be for the same user
            # and locale
            key = em.key
            p = key.parent()
            if p is None or p.id() != uid:
                return False
            if em.locale != locale:
                return False
            if key.id() != EloModel.id(locale, uid):
                return False
            em.elo = ratings.elo
            em.human_elo = ratings.human_elo
            em.manual_elo = ratings.manual_elo
            em.timestamp = datetime.now(UTC)
        em.put()
        return True

    @classmethod
    def delete_for_user(cls, uid: str) -> None:
        """Delete all Elo ratings for a user"""
        if not uid:
            return
        key: Key[UserModel] = Key(UserModel, uid)
        q = cls.query(ancestor=key)
        delete_multi(q.iter(keys_only=True))

    @classmethod
    def list_rating(
        cls, kind: str, locale: str, *, limit: int = 100
    ) -> Iterator[RatingForLocaleDict]:
        """Return the top Elo ratings of a specified kind
        ('all', 'human' or 'manual') in the given locale"""
        q = cls.query(EloModel.locale == locale)
        # Property extractor
        p: Callable[[EloModel], int]
        if kind == "human":
            q = q.order(-EloModel.human_elo)
            p = lambda em: em.human_elo  # noqa: E731
        elif kind == "manual":
            q = q.order(-EloModel.manual_elo)
            p = lambda em: em.manual_elo  # noqa: E731
        else:
            # Default, kind == 'all'
            q = q.order(-EloModel.elo)
            p = lambda em: em.elo  # noqa: E731
        ix = 0
        for em in q.fetch(limit=limit):
            user = em.key.parent()
            if user is None or not (userid := user.id()):
                # Should not happen, but better safe than sorry
                continue
            ix += 1
            yield RatingForLocaleDict(
                rank=ix,
                userid=userid,
                elo=p(em),
            )

    @classmethod
    def list_similar(
        cls,
        locale: str,
        elo: int,
        max_len: int = 40,
    ) -> Iterator[Tuple[str, EloDict]]:
        """Return the ids of users with a similar human Elo rating to
        the one given, in the specified locale"""

        # Start with max_len users with a lower Elo rating
        # Descending order
        q_desc = (
            cls.query(EloModel.locale == locale)
            .filter(EloModel.human_elo < elo)
            .order(-EloModel.human_elo)
        )
        # Add another query for the same or higher rating
        # Ascending order
        q_asc = (
            cls.query(EloModel.locale == locale)
            .filter(EloModel.human_elo >= elo)
            .order(EloModel.human_elo)
        )
        # Issue two queries in parallel
        qf = (q_desc.fetch_async(limit=max_len), q_asc.fetch_async(limit=max_len))
        EloModelFuture.wait_all(qf)
        lower = qf[0].get_result()
        higher = qf[1].get_result()
        lower.reverse()  # Convert the lower part to an ascending list
        # Concatenate the upper part of the lower range with the
        # lower part of the higher range in the most balanced way
        # available (considering that either of the lower or upper
        # ranges may be empty or have fewer than max_len//2 entries)
        len_lower = len(lower)
        len_higher = len(higher)
        # Ideal balanced length from each range
        half_len = max_len // 2
        ix = 0  # Default starting index in the lower range
        if len_lower >= half_len:
            # We have enough entries in the lower range for a balanced result,
            # if the higher range allows
            # Move the start index
            ix = len_lower - half_len
            if len_higher < half_len:
                # We don't have enough entries in the upper range
                # to balance the result: move the beginning index down
                if ix >= half_len - len_higher:
                    # Shift the entire missing balance to the lower range
                    ix -= half_len - len_higher
                else:
                    # Take as much slack as possible
                    ix = 0
        # Concatenate the two slices into one result and return it
        assert max_len >= (len_lower - ix)
        result = lower[ix:] + higher[0 : max_len - (len_lower - ix)]
        # Return the user ids
        for em in result:
            user = em.key.parent()
            if user is not None and (uid := user.id()):
                yield uid, EloDict(em.elo, em.human_elo, em.manual_elo)

    @classmethod
    def load_multi(cls, locale: str, user_ids: Iterable[str]) -> Dict[str, EloDict]:
        """Return the Elo ratings of multiple users as a dictionary"""
        result: Dict[str, EloDict] = {}
        MAX_CHUNK = 250
        keys: List[Key[EloModel]] = []

        def fetch_keys() -> None:
            nonlocal result, keys
            recs = cast(
                List[Optional[EloModel]],
                ndb.get_multi(keys),
            )
            for em in recs:
                if em is not None:
                    if parent := em.key.parent():
                        result[parent.id()] = EloDict(
                            em.elo, em.human_elo, em.manual_elo
                        )

        for uid in user_ids:
            if not uid:
                continue
            key: Key[EloModel] = Key(UserModel, uid, EloModel, EloModel.id(locale, uid))
            keys.append(key)
            if len(keys) >= MAX_CHUNK:
                fetch_keys()
                keys = []
        if keys:
            fetch_keys()
        return result


class RobotModel(Model["RobotModel"]):
    """Models the current Elo ratings for a robot, by locale"""

    elo = Model.Int()  # Not indexed

    @staticmethod
    def id(locale: str, level: int) -> str:
        """Return the key for a robot entity"""
        return f"robot-{level}:{locale}"

    @classmethod
    def robot_elo(cls, locale: str, level: int) -> Optional[RobotModel]:
        """Retrieve the RobotModel entity for a robot, in the given locale"""
        if not locale or level < 0:
            return None
        key: Key[RobotModel] = Key(RobotModel, RobotModel.id(locale, level))
        return key.get()

    @classmethod
    def upsert(
        cls,
        rm: Optional[RobotModel],
        locale: str,
        level: int,
        elo: int,
    ) -> bool:
        """Update the Elo rating for a robot, in the given locale"""
        assert locale
        if rm is None:
            # Insert a new entity
            rm = cls(
                id=RobotModel.id(locale, level),
                elo=elo,
            )
        else:
            # Update existing entity
            # Do a sanity check; the existing entity must be for the same robot
            if rm.key.id() != RobotModel.id(locale, level):
                logging.warning(
                    f"Attempt to update wrong robot entity: "
                    f"{rm.key.id()} vs. {RobotModel.id(locale, level)}"
                )
                return False
            rm.elo = elo
        rm.put()
        return True


class MoveModel(Model["MoveModel"]):
    """Models a single move in a Game"""

    coord = Model.Str()
    tiles = Model.Str()
    score = Model.Int(default=0)
    rack = Model.OptionalStr()
    timestamp = Model.OptionalDatetime()

    def is_resignation(self) -> bool:
        """Is this a resignation move?"""
        return self.coord == "" and self.tiles == "RSGN"


class ImageModel(Model["ImageModel"]):
    """Model for storing user images and thumbnails in the database,
    independently of the user entity"""

    user: Key[UserModel] = UserModel.DbKey(kind=UserModel)
    # Formats include:
    # 'jpeg': original full-size JPEG
    # 'thumb384': 384x384 thumbnail, always JPEG
    # 'thumb512': 512x512 thumbnail, always JPEG
    fmt = Model.Str()
    image = Model.Blob()

    @classmethod
    def get_thumbnail(
        cls, uid: str, size: int = DEFAULT_THUMBNAIL_SIZE
    ) -> Optional[bytes]:
        """Fetch the thumbnail image for a user"""
        if not uid:
            return None
        fmt = f"thumb{size}"
        k: Key[UserModel] = Key(UserModel, uid)
        q = cls.query(
            ndb.AND(
                ImageModel.user == k,  # type: ignore
                ImageModel.fmt == fmt,
            )
        )
        if (im := q.get()) is None:
            return None
        return im.image

    @classmethod
    def set_thumbnail(
        cls, uid: str, image: bytes, size: int = DEFAULT_THUMBNAIL_SIZE
    ) -> None:
        """Store a thumbnail image for a user"""
        # Enclose the following in an NDB transaction
        k: Key[UserModel] = Key(UserModel, uid)
        fmt = f"thumb{size}"
        # If a thumbnail already exists, update it
        q = cls.query(
            ndb.AND(
                ImageModel.user == k,  # type: ignore
                ImageModel.fmt == fmt,
            )
        )
        if (im := q.get()) is not None:
            im.image = image
            im.put()
            return
        # Otherwise, create a new thumbnail entity
        im = cls(user=k, fmt=fmt, image=image)
        im.put()

    @classmethod
    def delete_for_user(cls, uid: str) -> None:
        """Delete all stored images (thumbnails) of a user"""
        if not uid:
            return
        k: Key[UserModel] = Key(UserModel, uid)
        q = cls.query(ImageModel.user == k)  # type: ignore
        delete_multi(q.iter(keys_only=True))


class GameModelFuture(Future["GameModel"]):
    pass


class GameModel(Model["GameModel"]):
    """Models a game between two users"""

    # The players
    player0 = UserModel.OptionalDbKey(kind=UserModel)
    player1 = UserModel.OptionalDbKey(kind=UserModel)

    # The locale in which the game takes place
    locale = Model.OptionalStr()

    # The racks
    rack0 = Model.Str()  # Must be indexed
    rack1 = Model.Str()  # Must be indexed

    # The scores
    score0 = Model.Int(indexed=False)
    score1 = Model.Int(indexed=False)

    # Whose turn is it next, 0 or 1?
    to_move = Model.Int(indexed=False)

    # How difficult should the robot player be (if the opponent is a robot)?
    # None or 0 = most difficult
    robot_level = Model.Int(indexed=False, default=0)

    # Is this game over?
    over = Model.Bool()

    # When was the game started?
    timestamp = Model.Datetime(auto_now_add=True, indexed=False)

    # The timestamp of the last move in the game
    ts_last_move = Model.OptionalDatetime(indexed=True)

    # The moves so far
    moves = cast(
        List[MoveModel],
        ndb.LocalStructuredProperty(MoveModel, repeated=True, indexed=False),
    )

    # The initial racks
    irack0 = Model.OptionalStr()  # Must be indexed
    irack1 = Model.OptionalStr()  # Must be indexed

    # Game preferences, such as duration, alternative bags or boards, etc.
    prefs = cast(Optional[PrefsDict], ndb.JsonProperty(required=False, default=None))

    # Count of tiles that have been laid on the board
    tile_count = Model.OptionalInt()

    # Elo statistics properties - only defined for finished games
    # Elo points of both players when game finished, before adjustment
    elo0 = Model.OptionalInt()
    elo1 = Model.OptionalInt()
    # Adjustment of Elo points of both players as a result of this game
    elo0_adj = Model.OptionalInt()
    elo1_adj = Model.OptionalInt()
    # Human-only Elo points of both players when game finished
    # (not defined if robot game)
    human_elo0 = Model.OptionalInt()
    human_elo1 = Model.OptionalInt()
    # Human-only Elo point adjustment as a result of this game
    human_elo0_adj = Model.OptionalInt()
    human_elo1_adj = Model.OptionalInt()
    # Manual-only Elo points of both players when game finished
    # (not defined unless this is a manual (competition) game)
    manual_elo0 = Model.OptionalInt()
    manual_elo1 = Model.OptionalInt()
    # Manual-only Elo point adjustment as a result of this game
    manual_elo0_adj = Model.OptionalInt()
    manual_elo1_adj = Model.OptionalInt()
    # Whether each player was a beginner (provisional player) when the
    # Elo points were calculated; None in games finished before this was stored
    beginner0 = Model.OptionalBool(indexed=False)
    beginner1 = Model.OptionalBool(indexed=False)

    def set_player(self, ix: int, user_id: Optional[str]) -> None:
        """Set a player key property to point to a given user, or None"""
        k: Optional[Key[UserModel]] = (
            None if user_id is None else Key(UserModel, user_id)
        )
        if ix == 0:
            self.player0 = k
        elif ix == 1:
            self.player1 = k

    def player0_id(self) -> Optional[str]:
        """Return the user id of player 0, if any"""
        if (p := self.player0) is None:
            return None
        return p.id()

    def player1_id(self) -> Optional[str]:
        """Return the user id of player 1, if any"""
        if (p := self.player1) is None:
            return None
        return p.id()

    @classmethod
    def fetch(
        cls, game_uuid: str, use_cache: bool = True, for_update: bool = False
    ) -> Optional[GameModel]:
        """Fetch a game entity given its uuid. The for_update flag is
        ignored here: under NDB, concurrent game modifications are
        serialized by the @ndb.transactional decorator on the calling
        code (see logic.submit_move) instead of row locking."""
        if not use_cache:
            return cls.get_by_id(game_uuid, use_cache=False, use_global_cache=False)
        # Default caching policy if caching is not explictly prohibited
        return cls.get_by_id(game_uuid)

    @classmethod
    def list_finished_games(
        cls, user_id: str, versus: Optional[str] = None, max_len: int = 10
    ) -> List[FinishedGameDict]:
        """Query for a list of recently finished games for the given user"""
        if not user_id:
            return []

        def game_callback(gm: GameModel) -> FinishedGameDict:
            """Map a game entity to a result dictionary with useful info about the game"""
            game_uuid = gm.key.id()
            u0: Optional[str] = None if gm.player0 is None else gm.player0.id()
            u1: Optional[str] = None if gm.player1 is None else gm.player1.id()
            if u0 == user_id:
                # Player 0 is the source player, 1 is the opponent
                opp = u1
                sc0, sc1 = gm.score0, gm.score1
                elo_adj = gm.elo0_adj
                human_elo_adj = gm.human_elo0_adj
                manual_elo_adj = gm.manual_elo0_adj
                opp_beginner = gm.beginner1
            else:
                # Player 1 is the source player, 0 is the opponent
                assert u1 == user_id
                opp = u0
                sc1, sc0 = gm.score0, gm.score1
                elo_adj = gm.elo1_adj
                human_elo_adj = gm.human_elo1_adj
                manual_elo_adj = gm.manual_elo1_adj
                opp_beginner = gm.beginner0
            prefs = gm.prefs or {}
            locale = gm.locale or prefs.get("locale") or DEFAULT_LOCALE
            return FinishedGameDict(
                uuid=game_uuid,
                ts=gm.timestamp,
                ts_last_move=gm.ts_last_move or gm.timestamp,
                opp=opp,
                robot_level=gm.robot_level,
                sc0=sc0,
                sc1=sc1,
                elo_adj=elo_adj,
                human_elo_adj=human_elo_adj,
                manual_elo_adj=manual_elo_adj,
                opp_beginner=opp_beginner,
                prefs=gm.prefs,
                locale=locale,
            )

        k: Key[UserModel] = Key(UserModel, user_id)

        if versus:
            # Add a filter on the opponent
            v: Key[UserModel] = Key(UserModel, versus)
            q0 = cls.query(ndb.AND(GameModel.player1 == k, GameModel.player0 == v))
            q1 = cls.query(ndb.AND(GameModel.player0 == k, GameModel.player1 == v))
        else:
            # Plain filter on the player
            q0 = cls.query(GameModel.player0 == k)
            q1 = cls.query(GameModel.player1 == k)

        # pylint: disable=singleton-comparison
        # The cast to int below is a hack for type checking
        # (it has no effect at run-time)
        q0 = q0.filter(GameModel.over == True).order(-cast(int, GameModel.ts_last_move))  # noqa: E712
        q1 = q1.filter(GameModel.over == True).order(-cast(int, GameModel.ts_last_move))  # noqa: E712

        # Issue two asynchronous queries in parallel
        qf = (q0.fetch_async(limit=max_len), q1.fetch_async(limit=max_len))
        # Wait for both of them to finish
        GameModelFuture.wait_all(qf)

        # Combine the two query result lists and call game_callback() on each item
        rlist = map(game_callback, qf[0].get_result() + qf[1].get_result())

        # Return the newest max_len games
        return sorted(rlist, key=lambda x: x["ts_last_move"], reverse=True)[0:max_len]

    @classmethod
    def iter_live_games(
        cls, user_id: Optional[str], max_len: int = 10
    ) -> Iterator[LiveGameDict]:
        """Query for a list of active games for the given user"""
        if not user_id:
            return
        k: Key[UserModel] = Key(UserModel, user_id)
        # Amazingly enough, the query executes much faster (O(10x))
        # with the .order() clause than without it! Apparently, the
        # query spec must closely follow the index definition
        # (see index.yaml).
        q0 = (
            cls.query(GameModel.player0 == k)
            .filter(GameModel.over == False)  # noqa: E712
            .order(-cast(int, GameModel.ts_last_move))
        )
        q1 = (
            cls.query(GameModel.player1 == k)
            .filter(GameModel.over == False)  # noqa: E712
            .order(-cast(int, GameModel.ts_last_move))
        )

        def game_callback(gm: GameModel) -> LiveGameDict:
            """Map a game entity to a result tuple with useful info about the game"""
            game_uuid = gm.key.id()
            u0: Optional[str] = None if gm.player0 is None else gm.player0.id()
            u1: Optional[str] = None if gm.player1 is None else gm.player1.id()
            if u0 == user_id:
                # Player 0 is the source player, 1 is the opponent
                opp = u1
                sc0, sc1 = gm.score0, gm.score1
                my_turn = gm.to_move == 0
            else:
                # Player 1 is the source player, 0 is the opponent
                assert u1 == user_id
                opp = u0
                sc1, sc0 = gm.score0, gm.score1
                my_turn = gm.to_move == 1
            # Obtain a count of the tiles that have been laid down
            tc = gm.tile_count
            if tc is None:
                # Not stored: we must count the tiles manually
                # This will not be 100% accurate as tiles will be double-counted
                # if they are a part of two words
                tc = 0
                for m in gm.moves:
                    if m.coord:
                        # Normal tile move
                        tc += len(m.tiles.replace("?", ""))
            # Fetch the game's locale
            prefs = gm.prefs or {}
            locale = gm.locale or cast(str, prefs.get("locale")) or DEFAULT_LOCALE
            return LiveGameDict(
                uuid=game_uuid,
                ts=gm.ts_last_move or gm.timestamp,
                opp=opp,
                robot_level=gm.robot_level,
                my_turn=my_turn,
                sc0=sc0,
                sc1=sc1,
                prefs=gm.prefs,
                tile_count=tc,
                locale=locale,
            )

        # Issue two asynchronous queries in parallel
        q0_future = q0.fetch_async(limit=max_len)
        q1_future = q1.fetch_async(limit=max_len)
        GameModelFuture.wait_all([q0_future, q1_future])

        # Get results from both queries
        q0_results = q0_future.get_result()
        q1_results = q1_future.get_result()

        # Interleave results using itertools
        count = 0
        for game in interleave(q0_results, q1_results):
            yield game_callback(game)
            count += 1
            if count >= max_len:
                break

    def manual_wordcheck(self) -> bool:
        """Returns true if the game preferences specify a manual wordcheck"""
        return self.prefs is not None and self.prefs.get("manual", False)

    @classmethod
    def count_live_games(cls, user_id: str, max_count: int = 0) -> int:
        """Return the number of live (active) games for a user.
        If max_count > 0, stop counting once that threshold is reached."""
        if not user_id:
            return 0
        k: Key[UserModel] = Key(UserModel, user_id)
        # The queries must be ordered, although the order itself is of no
        # interest here: that makes them match the composite indexes
        # (over, player0/player1, ts_last_move desc) in index.yaml. Without
        # the order, Datastore merge-joins the single-property indexes, which
        # took 12-30 seconds for a user with thousands of finished games,
        # against 0.2-0.5 seconds with the index (measured 2026-09-21).
        # For the same reason the keys are fetched and counted here instead
        # of calling Query.count(), which drops the order and is just as slow.
        # This runs on every /initgame by a non-paying user.
        # See also iter_live_games().
        q0 = (
            cls.query(GameModel.player0 == k)
            .filter(GameModel.over == False)  # noqa: E712
            .order(-cast(int, GameModel.ts_last_move))
        )
        q1 = (
            cls.query(GameModel.player1 == k)
            .filter(GameModel.over == False)  # noqa: E712
            .order(-cast(int, GameModel.ts_last_move))
        )

        def count(q: Query[GameModel], limit: Optional[int]) -> int:
            return len(q.fetch(limit=limit, keys_only=True))

        if max_count > 0:
            c0 = count(q0, max_count)
            if c0 >= max_count:
                return c0
            return c0 + count(q1, max_count - c0)
        return count(q0, None) + count(q1, None)

    @classmethod
    def delete_for_user(cls, uid: str) -> None:
        """Delete all game entities for a particular user"""
        if not uid:
            return
        k: Key[UserModel] = Key(UserModel, uid)

        def keys_to_delete() -> Iterator[Key[GameModel]]:
            yield from cls.query(GameModel.player0 == k).iter(keys_only=True)
            yield from cls.query(GameModel.player1 == k).iter(keys_only=True)

        delete_multi(keys_to_delete())


class FavoriteModel(Model["FavoriteModel"]):
    """Models the fact that a user has marked another user as a favorite"""

    MAX_FAVORITES = 100  # The maximum number of favorites that a user can have

    # The originating (source) user is the parent/ancestor of the relation
    destuser = UserModel.OptionalDbKey(kind=UserModel)

    def set_dest(self, user_id: str) -> None:
        """Set a destination user key property"""
        k: Optional[Key[UserModel]] = None if not user_id else Key(UserModel, user_id)
        self.destuser = k

    @classmethod
    def list_favorites(
        cls, user_id: str, max_len: int = MAX_FAVORITES
    ) -> Iterator[str]:
        """Query for a list of favorite users for the given user"""
        if not user_id:
            return
        k: Key[UserModel] = Key(UserModel, user_id)
        q = cls.query(ancestor=k)
        for fm in q.fetch(max_len):
            if fm.destuser is not None:
                yield fm.destuser.id()

    @classmethod
    def delete_user(cls, user_id: str) -> None:
        """Delete all favorite relations for the given user"""
        if not user_id:
            return
        k: Key[UserModel] = Key(UserModel, user_id)

        def keys_to_delete() -> Iterator[Key[FavoriteModel]]:
            yield from cls.query(ancestor=k).iter(keys_only=True)
            yield from cls.query(FavoriteModel.destuser == k).iter(keys_only=True)

        delete_multi(keys_to_delete())

    @classmethod
    def has_relation(
        cls, srcuser_id: Optional[str], destuser_id: Optional[str]
    ) -> bool:
        """Return True if destuser is a favorite of user"""
        if not srcuser_id or not destuser_id:
            return False
        ks: Key[UserModel] = Key(UserModel, srcuser_id)
        kd: Key[UserModel] = Key(UserModel, destuser_id)
        q = cls.query(ancestor=ks).filter(FavoriteModel.destuser == kd)
        return q.get(keys_only=True) is not None

    @classmethod
    def add_relation(cls, src_id: str, dest_id: str) -> None:
        """Add a favorite relation between the two users"""
        fm = cls(parent=Key(UserModel, src_id))
        fm.set_dest(dest_id)
        fm.put()

    @classmethod
    def del_relation(cls, src_id: str, dest_id: str) -> None:
        """Delete a favorite relation between a source user and a destination user"""
        ks: Key[UserModel] = Key(UserModel, src_id)
        kd: Key[UserModel] = Key(UserModel, dest_id)
        while True:
            # There might conceivably be more than one relation,
            # so repeat the query/delete cycle until we don't find any more
            q = cls.query(ancestor=ks).filter(FavoriteModel.destuser == kd)
            fmk = q.get(keys_only=True)
            if fmk is None:
                return
            fmk.delete()


class ChallengeModel(Model["ChallengeModel"]):
    """Models a challenge issued by a user to another user"""

    # The challenging (source) user is the parent/ancestor of the relation

    # The challenged user
    destuser = UserModel.OptionalDbKey(kind=UserModel)

    # The parameters of the challenge (time, bag type, etc.)
    prefs = cast(PrefsDict, ndb.JsonProperty())

    # The time of issuance
    timestamp = Model.Datetime(auto_now_add=True, indexed=True)

    def set_dest(self, user_id: Optional[str]) -> None:
        """Set a destination user key property"""
        k: Optional[Key[UserModel]] = (
            None if user_id is None else Key(UserModel, user_id)
        )
        self.destuser = k

    @classmethod
    def has_relation(
        cls, srcuser_id: Optional[str], destuser_id: Optional[str]
    ) -> bool:
        """Return True if srcuser has issued a challenge to destuser"""
        if srcuser_id is None or destuser_id is None:
            return False
        ks: Key[UserModel] = Key(UserModel, srcuser_id)
        kd: Key[UserModel] = Key(UserModel, destuser_id)
        q = cls.query(ancestor=ks).filter(ChallengeModel.destuser == kd)
        return q.get(keys_only=True) is not None

    @classmethod
    def find_relation(
        cls, srcuser_id: Optional[str], destuser_id: Optional[str], key: Optional[str]
    ) -> Tuple[bool, Optional[PrefsDict]]:
        """Return (found, prefs) where found is True if srcuser has challenged destuser"""
        if srcuser_id is None or destuser_id is None:
            # noinspection PyRedundantParentheses
            return (False, None)
        if key:
            # We have the key of a particular challenge: see if it exists and is valid
            try:
                k: Key[ChallengeModel] = Key(
                    UserModel, srcuser_id, ChallengeModel, int(key)
                )
                cm: Optional[ChallengeModel] = k.get()
                if (
                    cm is not None
                    and cm.destuser is not None
                    and cm.destuser.id() == destuser_id
                ):
                    return (True, cm.prefs)
            except ValueError:
                # The key is probably not a valid integer
                pass
            return (False, None)
        # Find the challenge by the (source user, destination user) key tuple
        ks: Key[UserModel] = Key(UserModel, srcuser_id)
        kd: Key[UserModel] = Key(UserModel, destuser_id)
        q = cls.query(ancestor=ks).filter(ChallengeModel.destuser == kd)
        cm = q.get()
        if cm is None:
            # Not found
            # noinspection PyRedundantParentheses
            return (False, None)
        # Found: return the preferences associated with the challenge (if any)
        return (True, cm.prefs)

    @classmethod
    def add_relation(
        cls, src_id: str, dest_id: str, prefs: Optional[PrefsDict]
    ) -> None:
        """Add a challenge relation between the two users"""
        cm = cls(parent=Key(UserModel, src_id))
        cm.set_dest(dest_id)
        cm.prefs = PrefsDict() if prefs is None else prefs
        cm.put()

    @classmethod
    def add_unique_relation(
        cls,
        src_id: str,
        dest_id: str,
        prefs: Optional[PrefsDict],
        replace_after: Optional[timedelta] = None,
    ) -> bool:
        """Add a challenge relation between the two users, unless the
        source user already has a challenge of the same type (see
        challenge_type()) pending to the destination user. Returns True
        if the challenge was added. If replace_after is given, pending
        challenges of that type that are all older than that are not in
        the way: they are deleted and the new one takes their place."""
        ks: Key[UserModel] = Key(UserModel, src_id)
        kd: Key[UserModel] = Key(UserModel, dest_id)
        new_type = challenge_type(prefs)
        # An ancestor query, so it sees every challenge already written
        q = cls.query(ancestor=ks).filter(ChallengeModel.destuser == kd)
        same = [cm for cm in q.fetch() if challenge_type(cm.prefs) == new_type]
        if same:
            if replace_after is None:
                return False
            cutoff = datetime.now(UTC) - replace_after
            if any(cm.timestamp > cutoff for cm in same):
                return False
            delete_multi(cm.key for cm in same)
        cls.add_relation(src_id, dest_id, prefs)
        return True

    @classmethod
    def del_relation(
        cls, src_id: str, dest_id: str, key: Optional[str]
    ) -> Tuple[bool, Optional[PrefsDict]]:
        """Delete a challenge relation between a source user and a destination user"""
        ks: Key[UserModel] = Key(UserModel, src_id)
        kd: Key[UserModel] = Key(UserModel, dest_id)
        if key:
            # We have the key of a particular challenge: operate on it directly
            try:
                k: Key[ChallengeModel] = Key(
                    UserModel, src_id, ChallengeModel, int(key)
                )
                cm: Optional[ChallengeModel] = k.get()
                if cm is not None and cm.destuser == kd:
                    k.delete()
                    return (True, cm.prefs)
            except ValueError:
                # The key is probably not a valid integer
                pass
            return (False, None)
        # We don't have a key: query by source and destination user
        prefs: Optional[PrefsDict] = None
        found = False
        while True:
            # There might conceivably be more than one relation,
            # so repeat the query/delete cycle until we don't find any more
            q = cls.query(ancestor=ks).filter(ChallengeModel.destuser == kd)
            cm = q.get()
            if cm is None:
                # Return the preferences of the challenge, if any
                return (found, prefs)
            # Found the relation in question: store the associated preferences
            found = True
            if prefs is None:
                prefs = cm.prefs
            cm.key.delete()

    @classmethod
    def delete_user(cls, user_id: str) -> None:
        """Delete all challenges involving a particular user"""
        if not user_id:
            return
        k: Key[UserModel] = Key(UserModel, user_id)

        # Delete all challenges issued by this user
        def keys_to_delete() -> Iterator[Key[ChallengeModel]]:
            yield from cls.query(ancestor=k).iter(keys_only=True)
            yield from cls.query(ChallengeModel.destuser == k).iter(keys_only=True)

        delete_multi(keys_to_delete())

    @classmethod
    def list_issued(
        cls, user_id: Optional[str], max_len: int = 20
    ) -> Iterator[ChallengeTuple]:
        """Query for a list of challenges issued by a particular user"""
        if not user_id:
            return
        k: Key[UserModel] = Key(UserModel, user_id)
        # We want the newest max_len challenges, in newest-first order, because
        # the list is capped: showing the newest ensures recent challenges are
        # visible rather than buried behind an old, never-cleaned-up backlog.
        # We deliberately reuse the existing ascending (ancestor, timestamp)
        # index and reverse in memory, rather than adding a descending-timestamp
        # index (which would require a disruptive production index rebuild).
        # The number of challenges per user is small in practice.
        # (The PostgreSQL backend orders by timestamp DESC directly.)
        q = cls.query(ancestor=k).order(ChallengeModel.timestamp)

        def ch_callback(cm: ChallengeModel) -> ChallengeTuple:
            """Map an issued challenge to a tuple of useful info"""
            id0: Optional[str] = None if cm.destuser is None else cm.destuser.id()
            # Note that the native key is an int, but we convert it
            # to str for internal use
            return ChallengeTuple(id0, cm.prefs, cm.timestamp, str(cm.key.id()))

        # Fetch all matching challenges (oldest-first) in a single query and
        # yield the newest max_len, newest-first. ChallengeModel entities are
        # small and the count per user is bounded (typically <5, rarely ~100),
        # so one query/roundtrip is cheaper than a keys-only fetch followed by
        # a get_multi (two roundtrips).
        for cm in reversed(q.fetch()[-max_len:]):
            yield ch_callback(cm)

    @classmethod
    def list_received(
        cls, user_id: Optional[str], max_len: int = 20
    ) -> Iterator[ChallengeTuple]:
        """Query for a list of challenges issued to a particular user"""
        if not user_id:
            return
        k: Key[UserModel] = Key(UserModel, user_id)
        # We want the newest max_len challenges, in newest-first order, because
        # the list is capped: showing the newest ensures recent challenges are
        # visible rather than buried behind an old, never-cleaned-up backlog.
        # We deliberately reuse the existing ascending (destuser, timestamp)
        # index and reverse in memory, rather than adding a descending-timestamp
        # index (which would require a disruptive production index rebuild).
        # The number of challenges per user is small in practice.
        # (The PostgreSQL backend orders by timestamp DESC directly.)
        q = cls.query(ChallengeModel.destuser == k).order(ChallengeModel.timestamp)

        def ch_callback(cm: ChallengeModel) -> ChallengeTuple:
            """Map a received challenge to a tuple of useful info"""
            p0 = cm.key.parent()
            id0: Optional[str] = None if p0 is None else p0.id()
            # Note that the native key is an int, but we convert it
            # to str for internal use
            return ChallengeTuple(id0, cm.prefs, cm.timestamp, str(cm.key.id()))

        # Fetch all matching challenges (oldest-first) in a single query and
        # yield the newest max_len, newest-first. ChallengeModel entities are
        # small and the count per user is bounded (typically <5, rarely ~100),
        # so one query/roundtrip is cheaper than a keys-only fetch followed by
        # a get_multi (two roundtrips).
        for cm in reversed(q.fetch()[-max_len:]):
            yield ch_callback(cm)


class StatsModel(Model["StatsModel"]):
    """Models statistics about users"""

    # The user associated with this statistic or None if robot
    user = UserModel.OptionalDbKey(kind=UserModel)
    robot_level = Model.Int(default=0, indexed=True)

    # The timestamp of this statistic
    timestamp = Model.Datetime(indexed=True, auto_now_add=True)

    games = Model.Int()
    human_games = Model.Int()
    manual_games = Model.Int(default=0)

    elo = Model.Int(indexed=True, default=1200)
    human_elo = Model.Int(indexed=True, default=1200)
    manual_elo = Model.Int(indexed=True, default=1200)

    score = Model.Int()
    human_score = Model.Int()
    manual_score = Model.Int(default=0)

    score_against = Model.Int()
    human_score_against = Model.Int()
    manual_score_against = Model.Int(default=0)

    wins = Model.Int()
    losses = Model.Int()

    human_wins = Model.Int()
    human_losses = Model.Int()

    manual_wins = Model.Int(default=0)
    manual_losses = Model.Int(default=0)

    MAX_STATS = 100

    def set_user(self, user_id: Optional[str], robot_level: int = 0) -> None:
        """Set the user key property"""
        k: Optional[Key[UserModel]] = (
            None if user_id is None else Key(UserModel, user_id)
        )
        self.user = k
        self.robot_level = robot_level

    @classmethod
    def create(cls, user_id: Optional[str], robot_level: int = 0) -> StatsModel:
        """Create a fresh instance with default values"""
        sm = cls()
        sm.set_user(user_id, robot_level)
        sm.timestamp = datetime.now(UTC)
        sm.elo = 1200
        sm.human_elo = 1200
        sm.manual_elo = 1200
        sm.games = 0
        sm.human_games = 0
        sm.manual_games = 0
        sm.score = 0
        sm.human_score = 0
        sm.manual_score = 0
        sm.score_against = 0
        sm.human_score_against = 0
        sm.manual_score_against = 0
        sm.wins = 0
        sm.losses = 0
        sm.human_wins = 0
        sm.human_losses = 0
        sm.manual_wins = 0
        sm.manual_losses = 0
        return sm

    def copy_from(self, src: StatsModel) -> None:
        """Copy data from the src instance"""
        # user and robot_level are assumed to be in place already
        assert hasattr(self, "user")
        assert hasattr(self, "robot_level")
        self.timestamp = src.timestamp
        self.elo = src.elo
        self.human_elo = src.human_elo
        self.manual_elo = src.manual_elo
        self.games = src.games
        self.human_games = src.human_games
        self.manual_games = src.manual_games
        self.score = src.score
        self.human_score = src.human_score
        self.manual_score = src.manual_score
        self.score_against = src.score_against
        self.human_score_against = src.human_score_against
        self.manual_score_against = src.manual_score_against
        self.wins = src.wins
        self.losses = src.losses
        self.human_wins = src.human_wins
        self.human_losses = src.human_losses
        self.manual_wins = src.manual_wins
        self.manual_losses = src.manual_losses

    def populate_dict(self, d: Dict[str, Any]) -> None:
        """Copy statistics data to the given dict"""
        d["elo"] = self.elo
        d["human_elo"] = self.human_elo
        d["manual_elo"] = self.manual_elo
        d["games"] = self.games
        d["human_games"] = self.human_games
        # Is the player an established player?
        d["established"] = self.human_games > ESTABLISHED_MARK
        d["manual_games"] = self.manual_games
        d["score"] = self.score
        d["human_score"] = self.human_score
        d["manual_score"] = self.manual_score
        d["score_against"] = self.score_against
        d["human_score_against"] = self.human_score_against
        d["manual_score_against"] = self.manual_score_against
        d["wins"] = self.wins
        d["losses"] = self.losses
        d["human_wins"] = self.human_wins
        d["human_losses"] = self.human_losses
        d["manual_wins"] = self.manual_wins
        d["manual_losses"] = self.manual_losses

    @staticmethod
    def dict_key(d: StatsDict) -> str:
        """Return a dictionary key that works for human users and robots"""
        d_user = d.get("user")
        if d_user is None:
            return f"robot-{d.get('robot_level', 0)}"
        return d_user

    @staticmethod
    def user_id_from_key(k: Optional[str]) -> Tuple[Optional[str], int]:
        """Decompose a dictionary key into a (user_id, robot_level) tuple"""
        if k is not None and k.startswith("robot-"):
            return (None, int(k[6:]))
        return (k, 0)

    def fetch_user(self) -> Optional[UserModel]:
        """Fetch the UserModel instance associated with this StatsModel instance"""
        if (user := self.user) is None:
            # Probably a robot
            return None
        return UserModel.fetch(user.id())

    @classmethod
    def _list_by(
        cls,
        prop: ndb.Property,
        makedict: Callable[[StatsModel], StatsDict],
        timestamp: Optional[datetime] = None,
        max_len: int = MAX_STATS,
    ) -> StatsResults:
        """Returns the Elo ratings at the indicated time point (None = now),
        in descending order"""

        SAFETY_BUFFER_FACTOR = 2.8  # This means a safety_buffer of 180
        max_fetch = int(max_len * SAFETY_BUFFER_FACTOR)
        safety_buffer = max_fetch - max_len
        check_false_positives = True

        if timestamp is None:
            timestamp = datetime.now(UTC)
            max_fetch = max_len
            # No need to check false positives if querying newest records
            check_false_positives = False

        # Use descending Elo order
        # Ndb doesn't allow us to put an inequality filter on the timestamp here
        # so we need to fetch irrespective of timestamp and manually filter
        q = cls.query().order(-prop)

        result: Dict[str, StatsDict] = dict()
        CHUNK_SIZE = 100
        lowest_elo: Optional[int] = None

        # The following loop may yield an incorrect result since there may
        # be newer stats records for individual users with lower Elo scores
        # than those scanned to create the list. In other words, there may
        # be false positives on the list (but not false negatives, i.e.
        # there can't be higher Elo scores somewhere that didn't make it to the
        # list). We attempt to address this by fetching SAFETY_BUFFER_FACTOR times
        # the number of requested users, then separately checking each of them for
        # false positives. If we have too many false positives, we don't return
        # the full requested number of result records.

        for sm in iter_q(q, CHUNK_SIZE):
            if sm.timestamp <= timestamp:
                # Within our time range
                d = makedict(sm)
                ukey = cls.dict_key(d)
                if (ukey not in result) or (d["timestamp"] > result[ukey]["timestamp"]):
                    # Fresh entry or newer (and also lower) than the previous one
                    result[ukey] = d
                    if (lowest_elo is None) or d["elo"] < lowest_elo:
                        lowest_elo = d["elo"]
                    if len(result) >= max_fetch:
                        # We have all the requested entries: done
                        break  # From for loop

        false_pos = 0
        # Do another loop through the result to check for false positives
        if check_false_positives:
            for ukey, d in result.items():
                sm = cls.newest_before(timestamp, d["user"], d["robot_level"])
                assert sm is not None  # We should always have an entity here
                nd = makedict(sm)
                # This may be None if a default record was created
                nd_ts = nd["timestamp"]
                if nd_ts > d["timestamp"]:
                    # This is a newer one than we have already
                    # It must be a lower Elo score, or we would already have it
                    assert nd["elo"] <= d["elo"]
                    assert lowest_elo is not None
                    if nd["elo"] < lowest_elo:
                        # The entry didn't belong on the list at all
                        false_pos += 1
                    # Replace the entry with the newer one (which will lower it)
                    result[ukey] = nd
            logging.info(
                "False positives are {0}, safety buffer is {1}".format(
                    false_pos, safety_buffer
                )
            )

        if false_pos > safety_buffer:
            # Houston, we have a problem: the original list was way off
            # and the corrections are not sufficient;
            # truncate the result accordingly
            logging.error("False positives caused ratings list to be truncated")
            max_len -= false_pos - safety_buffer
            if max_len < 0:
                max_len = 0

        # Sort in descending order by Elo, and finally rank and return the result
        result_list = sorted(result.values(), key=lambda x: -x["elo"])[0:max_len]
        for ix, d in enumerate(result_list):
            d["rank"] = ix + 1

        return result_list

    @classmethod
    def list_elo(
        cls, timestamp: Optional[datetime] = None, max_len: int = MAX_STATS
    ) -> StatsResults:
        """Return the top Elo-rated users for all games (including robots)"""

        def _makedict(sm: StatsModel) -> StatsDict:
            return StatsDict(
                user=None if sm.user is None else sm.user.id(),
                robot_level=sm.robot_level or 0,
                timestamp=sm.timestamp,
                games=sm.games,
                elo=sm.elo,
                score=sm.score,
                score_against=sm.score_against,
                wins=sm.wins,
                losses=sm.losses,
                rank=0,
            )

        return cls._list_by(
            cast(ndb.Property, StatsModel.elo), _makedict, timestamp, max_len
        )

    @classmethod
    def list_human_elo(
        cls, timestamp: Optional[datetime] = None, max_len: int = MAX_STATS
    ) -> StatsResults:
        """Return the top Elo-rated users for human-only games"""

        def _makedict(sm: StatsModel) -> StatsDict:
            return StatsDict(
                user=None if sm.user is None else sm.user.id(),
                robot_level=sm.robot_level or 0,
                timestamp=sm.timestamp,
                games=sm.human_games,
                elo=sm.human_elo,
                score=sm.human_score,
                score_against=sm.human_score_against,
                wins=sm.human_wins,
                losses=sm.human_losses,
                rank=0,
            )

        return cls._list_by(
            cast(ndb.Property, StatsModel.human_elo), _makedict, timestamp, max_len
        )

    @classmethod
    def list_manual_elo(
        cls, timestamp: Optional[datetime] = None, max_len: int = MAX_STATS
    ) -> StatsResults:
        """Return the top Elo-rated users for manual-only games"""

        def _makedict(sm: StatsModel) -> StatsDict:
            return StatsDict(
                user=None if sm.user is None else sm.user.id(),
                robot_level=sm.robot_level or 0,
                timestamp=sm.timestamp,
                games=sm.manual_games,
                elo=sm.manual_elo,
                score=sm.manual_score,
                score_against=sm.manual_score_against,
                wins=sm.manual_wins,
                losses=sm.manual_losses,
                rank=0,
            )

        return cls._list_by(
            cast(ndb.Property, StatsModel.manual_elo), _makedict, timestamp, max_len
        )

    _NB_CACHE: Dict[Tuple[Optional[str], int], Dict[datetime, StatsModel]] = dict()
    _NB_CACHE_STATS: Dict[str, int] = dict(hits=0, misses=0)

    @classmethod
    def clear_cache(cls) -> None:
        """Reset the cache"""
        cls._NB_CACHE = dict()
        cls._NB_CACHE_STATS = dict(hits=0, misses=0)

    @classmethod
    def log_cache_stats(cls) -> None:
        """Show cache statistics in the log"""
        hits = cls._NB_CACHE_STATS["hits"]
        misses = cls._NB_CACHE_STATS["misses"]
        total = hits + misses
        logging.info(
            "Cache hits {0} or {1:.2f}%".format(
                hits, 100.0 * hits / total if total != 0 else 0.0
            )
        )
        logging.info(
            "Cache misses {0} or {1:.2f}%".format(
                misses, 100.0 * misses / total if total != 0 else 0.0
            )
        )

    @classmethod
    def newest_before(
        cls, ts: datetime, user_id: Optional[str], robot_level: int = 0
    ) -> StatsModel:
        """Returns the newest available stats record for the user
        at or before the given time"""
        cache = cls._NB_CACHE
        key = (user_id, robot_level)
        if ts:
            if key in cache:
                for c_ts, c_val in cache[key].items():
                    if c_ts >= ts >= c_val.timestamp:
                        cls._NB_CACHE_STATS["hits"] += 1
                        sm = cls.create(user_id, robot_level)
                        sm.copy_from(c_val)
                        return sm
            else:
                d: Dict[datetime, StatsModel] = dict()
                cache[key] = d
        cls._NB_CACHE_STATS["misses"] += 1
        sm = cls.create(user_id, robot_level)
        if ts:
            # Try to query using the timestamp
            k: Optional[Key[UserModel]] = (
                None if user_id is None else Key(UserModel, user_id)
            )
            # Use a common query structure and index for humans and robots
            q = cls.query(
                ndb.AND(StatsModel.robot_level == robot_level, StatsModel.user == k)  # type: ignore
            )
            q = q.filter(StatsModel.timestamp <= ts).order(
                -cast(int, StatsModel.timestamp)
            )
            sm_before = q.get()
            if sm_before is not None:
                # Found: copy the stats
                sm.copy_from(sm_before)
            cache[key][ts] = sm
        return sm

    @classmethod
    def newest_before_multi(
        cls, ts: datetime, keys: Sequence[Tuple[Optional[str], int]]
    ) -> List[StatsModel]:
        """Returns the newest available stats records at or before the
        given time, for multiple (user_id, robot_level) keys at once.
        The result list is aligned with the keys sequence. Queries are
        issued asynchronously and in parallel, which makes this much
        faster than repeated newest_before() calls."""
        futures: List[Future[StatsModel]] = []
        for user_id, robot_level in keys:
            k: Optional[Key[UserModel]] = (
                None if user_id is None else Key(UserModel, user_id)
            )
            # Use a common query structure and index for humans and robots
            q = cls.query(
                ndb.AND(StatsModel.robot_level == robot_level, StatsModel.user == k)  # type: ignore
            )
            q = q.filter(StatsModel.timestamp <= ts).order(
                -cast(int, StatsModel.timestamp)
            )
            futures.append(q.fetch_async(limit=1))
        Future.wait_all(futures)
        result: List[StatsModel] = []
        for (user_id, robot_level), fut in zip(keys, futures):
            sm = cls.create(user_id, robot_level)
            sm_list = fut.get_result()
            if sm_list:
                # Found: copy the stats
                sm.copy_from(sm_list[0])
            result.append(sm)
        return result

    @classmethod
    def newest_for_user(cls, user_id: str) -> Optional[StatsModel]:
        """Returns the newest available stats record for the user"""
        # This does not work for robots
        if not user_id:
            return None
        k: Key[UserModel] = Key(UserModel, user_id)
        # Use a common query structure and index for humans and robots
        q = cls.query(ndb.AND(StatsModel.robot_level == 0, StatsModel.user == k)).order(  # type: ignore
            -cast(int, StatsModel.timestamp)
        )
        sm = q.get()
        if sm is None:
            # No record in the database: return a default entity
            sm = cls.create(user_id)
        return sm

    @classmethod
    def last_for_user(cls, user_id: str, days: int) -> List[StatsModel]:
        """Returns stats for the last N days for a given user"""
        if not user_id or days <= 0:
            return []
        k: Key[UserModel] = Key(UserModel, user_id)
        now = datetime.now(UTC)
        q = (
            cls.query(ndb.AND(StatsModel.robot_level == 0, StatsModel.user == k))  # type: ignore
            .filter(StatsModel.timestamp <= now)
            .order(-cast(int, StatsModel.timestamp))
        )
        # Return the StatsModel entries in ascending order by timestamp
        return list(q.fetch(limit=days))

    @classmethod
    def delete_ts(cls, timestamp: datetime) -> None:
        """Delete all stats records at a particular timestamp"""
        delete_multi(cls.query(StatsModel.timestamp == timestamp).iter(keys_only=True))

    @classmethod
    def delete_user(cls, user_id: str) -> None:
        """Delete all stats records for a particular user"""
        # This is only used for testing, and never called for robots
        if not user_id:
            return
        k: Key[UserModel] = Key(UserModel, user_id)
        delete_multi(
            cls.query(ndb.AND(StatsModel.robot_level == 0, StatsModel.user == k)).iter(  # type: ignore
                keys_only=True
            )
        )


class RatingModel(Model["RatingModel"]):
    """Models tables of user ratings"""

    # Typically "all", "human" or "manual"
    kind = Model.Str()  # Indexed by default

    # The ordinal rank
    rank = Model.Int(indexed=True)

    user = UserModel.OptionalDbKey(kind=UserModel, indexed=False)

    robot_level = Model.Int(default=0, indexed=False)

    games = Model.Int(default=0)
    elo = Model.Int(default=1200)
    score = Model.Int(default=0)
    score_against = Model.Int(default=0)
    wins = Model.Int(default=0)
    losses = Model.Int(default=0)

    rank_yesterday = Model.Int(default=0)
    games_yesterday = Model.Int(default=0)
    elo_yesterday = Model.Int(default=1200)
    score_yesterday = Model.Int(default=0)
    score_against_yesterday = Model.Int(default=0)
    wins_yesterday = Model.Int(default=0)
    losses_yesterday = Model.Int(default=0)

    rank_week_ago = Model.Int(default=0)
    games_week_ago = Model.Int(default=0)
    elo_week_ago = Model.Int(default=1200)
    score_week_ago = Model.Int(default=0)
    score_against_week_ago = Model.Int(default=0)
    wins_week_ago = Model.Int(default=0)
    losses_week_ago = Model.Int(default=0)

    rank_month_ago = Model.Int(default=0)
    games_month_ago = Model.Int(default=0)
    elo_month_ago = Model.Int(default=1200)
    score_month_ago = Model.Int(default=0)
    score_against_month_ago = Model.Int(default=0)
    wins_month_ago = Model.Int(default=0)
    losses_month_ago = Model.Int(default=0)

    @classmethod
    def get_or_create(cls, kind: str, rank: int) -> RatingModel:
        """Get an existing entity or create a new one if it doesn't exist"""
        k: Key[RatingModel] = Key(cls, kind + ":" + str(rank))
        rm: Optional[RatingModel] = k.get()
        if rm is None:
            # Did not already exist in the database:
            # create a fresh instance
            rm = cls(id=kind + ":" + str(rank))
        rm.kind = kind
        rm.rank = rank
        return rm

    def assign(self, dict_args: StatsDict) -> None:
        """Populate attributes from a dict"""
        for key, val in dict_args.items():
            if key == "user":
                # Re-pack the user id into a key
                setattr(self, key, None if val is None else Key(UserModel, val))
            else:
                setattr(self, key, val)

    @classmethod
    def list_rating(cls, kind: str) -> Iterator[RatingDict]:
        """Iterate through the rating table of a given kind, in ascending order by rank"""
        CHUNK_SIZE = 100
        q = cls.query(RatingModel.kind == kind).order(RatingModel.rank)
        for rm in iter_q(q, CHUNK_SIZE, limit=100):
            v = RatingDict(
                rank=rm.rank,
                userid="",
                games=rm.games,
                elo=rm.elo,
                score=rm.score,
                score_against=rm.score_against,
                wins=rm.wins,
                losses=rm.losses,
                rank_yesterday=rm.rank_yesterday,
                games_yesterday=rm.games_yesterday,
                elo_yesterday=rm.elo_yesterday,
                score_yesterday=rm.score_yesterday,
                score_against_yesterday=rm.score_against_yesterday,
                wins_yesterday=rm.wins_yesterday,
                losses_yesterday=rm.losses_yesterday,
                rank_week_ago=rm.rank_week_ago,
                games_week_ago=rm.games_week_ago,
                elo_week_ago=rm.elo_week_ago,
                score_week_ago=rm.score_week_ago,
                score_against_week_ago=rm.score_against_week_ago,
                wins_week_ago=rm.wins_week_ago,
                losses_week_ago=rm.losses_week_ago,
                rank_month_ago=rm.rank_month_ago,
                games_month_ago=rm.games_month_ago,
                elo_month_ago=rm.elo_month_ago,
                score_month_ago=rm.score_month_ago,
                score_against_month_ago=rm.score_against_month_ago,
                wins_month_ago=rm.wins_month_ago,
                losses_month_ago=rm.losses_month_ago,
            )

            # Stringify a user id
            if rm.user is None:
                if rm.robot_level < 0:
                    v["userid"] = ""
                else:
                    v["userid"] = f"robot-{rm.robot_level}"
            else:
                v["userid"] = rm.user.id()

            yield v

    @classmethod
    def delete_all(cls) -> None:
        """Delete all ratings records"""
        delete_multi(cls.query().iter(keys_only=True))


class RatingArchiveModel(Model["RatingArchiveModel"]):
    """Stores an archived daily top-ratings table as a JSON text blob.
    One entity is written per (kind, date) each time the ratings task
    runs; historical comparisons (yesterday/week/month ago) are then
    simple keyed lookups instead of expensive recomputations over the
    entire StatsModel history. Entities are only accessed by key, so
    no composite indexes are required."""

    # Typically "all", "human" or "manual"
    kind = Model.Str()

    # The date that the table was (or would have been) computed,
    # in ISO format (YYYY-MM-DD). The table reflects games finished
    # before 00:00 UTC on this date.
    key_date = Model.Str()

    # The rating table rows as a JSON document
    table_json = Model.Text()

    # The time at which this entity was actually written
    timestamp = Model.Datetime(auto_now_add=True)

    @staticmethod
    def _id(kind: str, key_date: str) -> str:
        """Return the entity id for a (kind, date) combination"""
        return f"{kind}:{key_date}"

    @classmethod
    def store(cls, kind: str, key_date: str, table_json: str) -> None:
        """Store or overwrite the archived table for the given kind and date"""
        cls(
            id=cls._id(kind, key_date),
            kind=kind,
            key_date=key_date,
            table_json=table_json,
        ).put()

    @classmethod
    def fetch_json(cls, kind: str, key_date: str) -> Optional[str]:
        """Fetch the archived table for the given kind and date,
        or None if it does not exist"""
        k: Key[RatingArchiveModel] = Key(cls, cls._id(kind, key_date))
        ra = k.get()
        return None if ra is None else ra.table_json

    @classmethod
    def delete(cls, kind: str, key_date: str) -> None:
        """Delete the archived table for the given kind and date, if present"""
        k: Key[RatingArchiveModel] = Key(cls, cls._id(kind, key_date))
        k.delete()


class ChatModelFuture(Future["ChatModel"]):
    pass


class ChatModel(Model["ChatModel"]):
    """Models chat communications between users"""

    # The channel (conversation) identifier
    # This is a string, either of the form 'game:' + uuid for an in-game chat,
    # or of the form 'user:' + user_id_1 + ':' + user_id_2
    # where user_id_1 < user_id_2.
    channel = Model.Str()

    # The user originating this chat message
    user: Key[UserModel] = UserModel.DbKey(kind=UserModel)

    # The recipient of the message
    recipient: Optional[Key[UserModel]] = UserModel.OptionalDbKey(kind=UserModel)

    # The timestamp of this chat message
    timestamp = Model.Datetime(indexed=True, auto_now_add=True)

    # The actual message - by convention, an empty msg from a user means that
    # the user has seen all older messages
    msg = Model.Text()

    def get_recipient(self) -> Optional[str]:
        """Return the user id of the message recipient"""
        return None if self.recipient is None else self.recipient.id()

    @classmethod
    def list_conversation(
        cls, channel: str, maxlen: int = 250
    ) -> Iterator[Dict[str, Any]]:
        """Return the newest items in a conversation"""
        CHUNK_SIZE = 250
        q = cls.query(ChatModel.channel == channel).order(
            -cast(int, ChatModel.timestamp)
        )
        count = 0
        for cm in iter_q(q, chunk_size=CHUNK_SIZE):
            # Note: this also returns empty messages (read markers)
            yield dict(
                user=cm.user.id(),
                recipient=cm.get_recipient(),
                ts=cm.timestamp,
                msg=cm.msg,
            )
            if cm.msg:
                # We don't count read markers when comparing to maxlen
                count += 1
                if count >= maxlen:
                    break

    @classmethod
    def check_conversation(cls, channel: str, userid: Optional[str]) -> bool:
        """Returns True if there are unseen messages in the conversation"""
        CHUNK_SIZE = 40
        q = cls.query(ChatModel.channel == channel).order(
            -cast(int, ChatModel.timestamp)
        )
        for cm in iter_q(q, CHUNK_SIZE):
            uid = cm.user.id()
            if (uid != userid) and cm.msg:
                # Found a message originated by the other user
                return True
            if (uid == userid) and not cm.msg:
                # Found an 'already seen' indicator (empty message) from the querying user
                return False
        # Gone through the whole thread without finding an unseen message
        return False

    @classmethod
    def add_msg(
        cls,
        channel: str,
        from_user: str,
        to_user: str,
        msg: str,
        timestamp: Optional[datetime] = None,
    ) -> datetime:
        """Adds a message to a chat conversation on a channel"""
        cm = cls()
        cm.channel = channel
        cm.user = Key(UserModel, from_user)
        cm.recipient = Key(UserModel, to_user)
        cm.msg = msg
        cm.timestamp = timestamp or datetime.now(UTC)
        cm.put()
        # Return the message timestamp
        return cm.timestamp

    @classmethod
    def add_msg_in_game(
        cls,
        game_uuid: str,
        from_user: str,
        to_user: str,
        msg: str,
        timestamp: Optional[datetime] = None,
    ) -> datetime:
        """Adds a message to an in-game conversation"""
        channel = f"game:{game_uuid}"
        return cls.add_msg(channel, from_user, to_user, msg, timestamp)

    @classmethod
    def add_msg_between_users(
        cls,
        from_user: str,
        to_user: str,
        msg: str,
        timestamp: Optional[datetime] = None,
    ) -> datetime:
        """Adds a message to a chat conversation between two users"""
        # By convention, the lower user id comes before
        # the higher one in the channel string
        if from_user < to_user:
            channel = f"user:{from_user}:{to_user}"
        else:
            channel = f"user:{to_user}:{from_user}"
        return cls.add_msg(channel, from_user, to_user, msg, timestamp)

    @classmethod
    def chat_history(
        cls,
        for_user: str,
        *,
        maxlen: int = 20,
        blocked_users: Set[str] = set(),
    ) -> Sequence[ChatModelHistoryDict]:
        """Return the chat history for a user, excluding counterparties
        from the blocked_users set"""
        # Going too far back in the chat history is quite expensive
        # in terms of NDB operations, so a limit is advisable
        HISTORY_LIMIT = 500  # For a prolific chatter, this is about 5 months

        # Create two queries, on the user and recipient fields,
        # and interleave their results by timestamp
        user: Key[UserModel] = Key(UserModel, for_user)
        # Messages where this user is the originator
        q1 = cls.query(ChatModel.user == user).order(-cast(int, ChatModel.timestamp))
        # Messages where this user is the recipient
        q2 = cls.query(ChatModel.recipient == user).order(
            -cast(int, ChatModel.timestamp)
        )
        # Count of unique counterparties that we have already returned
        count = 0
        # Dictionary of counterparties that we've encountered so far
        result: Dict[str, ChatModelHistoryDict] = dict()

        # Use async futures to issue the two queries in parallel and
        # then create two iterators to iterate through the results
        qf = (
            q1.fetch_async(limit=HISTORY_LIMIT),
            q2.fetch_async(limit=HISTORY_LIMIT),
        )
        ChatModelFuture.wait_all(qf)

        def iterable(f: Future[ChatModel]) -> Iterator[ChatModel]:
            """Iterate through a query, yielding the results"""
            yield from f.get_result()

        i1 = iterable(qf[0])
        i2 = iterable(qf[1])
        c1 = next(i1, None)
        c2 = next(i2, None)

        def consider(cm: ChatModel, counterparty: str) -> Literal[0, 1]:
            """Potentially add a new history entry for a message
            exchanged with the given counterparty. Returns 1 if
            a proper history entry was added, or 0 otherwise."""
            nonlocal result
            if (ch := result.get(counterparty)) is None:
                # We have not seen this counterparty before:
                # create a history entry for it, assuming the
                # message is unread (for the time being)
                if counterparty in blocked_users:
                    # Don't include blocked users in the chat history
                    return 0
                result[counterparty] = ChatModelHistoryDict(
                    user=counterparty,
                    ts=cm.timestamp,
                    last_msg=cm.msg,
                    # Messages originated by this user
                    # are never unread
                    unread=cm.user.id() != for_user,
                )
                # If the message is empty, it is a read marker
                # and we don't count it for now
                return 1 if cm.msg else 0
            # The counterparty was already in the result.
            # In that case, we are only interested if the previously
            # seen message was empty (=a read marker). If so, we
            # replace it with the new message, if not also empty.
            if not ch["last_msg"] and cm.msg:
                # Upgrade the read marker to a 'proper' history entry
                ch["last_msg"] = cm.msg
                ch["ts"] = cm.timestamp
                # There was a read marker, so we can set unread to False
                ch["unread"] = False
                # Now we can add this to the result count
                return 1
            # Already seen a proper message for this counterparty;
            # no need to add this one
            return 0

        # We loop until both iterators are exhausted, or we have
        # collected maxlen unique history entries
        while (c1 or c2) and (count < maxlen):
            if c1 and c2:
                if c1.timestamp > c2.timestamp:
                    # The first iterator has a newer message than the second
                    pick = 1
                else:
                    # The second iterator has a newer message than the first
                    pick = 2
            elif c1:
                pick = 1
            elif c2:
                pick = 2
            else:
                assert False
            if pick == 1:
                assert c1 is not None
                if c1.recipient is not None:
                    # This user is the originator,
                    # so the counterparty is the recipient
                    count += consider(c1, c1.recipient.id())
                c1 = next(i1, None)
            elif pick == 2:
                assert c2 is not None
                # This user is the recipient,
                # so the counterparty is the originator
                count += consider(c2, c2.user.id())
                c2 = next(i2, None)

        # Compose a result list from all entries that actually
        # have a message text
        rlist = [r for r in result.values() if r["last_msg"]]
        # Make sure that the newest entries occur first
        rlist.sort(key=lambda r: r["ts"], reverse=True)
        return rlist

    @classmethod
    def delete_for_user(cls, user_id: str) -> None:
        """Delete all ChatModel entries for a particular user"""
        if not user_id:
            return
        user: Key[UserModel] = Key(UserModel, user_id)

        def keys_to_delete() -> Iterator[Key[ChatModel]]:
            for key in cls.query(ChatModel.user == user).iter(keys_only=True):
                yield key
            for key in cls.query(ChatModel.recipient == user).iter(keys_only=True):
                yield key

        delete_multi(keys_to_delete())


class ZombieModel(Model["ZombieModel"]):
    """Models finished games that have not been seen by one of the players"""

    # The zombie game
    game: Key[GameModel] = GameModel.DbKey(kind=GameModel)
    # The player that has not seen the result
    player: Key[UserModel] = UserModel.DbKey(kind=UserModel)

    def set_player(self, user_id: Optional[str]) -> None:
        """Set the player's user id"""
        self.player = (
            cast(Key[UserModel], None) if user_id is None else Key(UserModel, user_id)
        )

    def set_game(self, game_id: Optional[str]) -> None:
        """Set the game id"""
        self.game = (
            cast(Key[GameModel], None) if game_id is None else Key(GameModel, game_id)
        )

    @classmethod
    def add_game(cls, game_id: Optional[str], user_id: Optional[str]) -> None:
        """Add a zombie game that has not been seen by the player in question"""
        zm = cls()
        zm.set_game(game_id)
        zm.set_player(user_id)
        zm.put()

    @classmethod
    def del_game(cls, game_id: Optional[str], user_id: Optional[str]) -> None:
        """Delete a zombie game after the player has seen it"""
        kg: Key[GameModel] = Key(GameModel, game_id)
        kp: Key[UserModel] = Key(UserModel, user_id)
        q = cls.query(ZombieModel.game == kg).filter(ZombieModel.player == kp)
        zmk = q.get(keys_only=True)
        if not zmk:
            # No such game in the zombie list
            return
        zmk.delete()

    @classmethod
    def delete_for_user(cls, user_id: str) -> None:
        """Delete all ZombieModel entries for a particular user"""
        if not user_id:
            return
        user: Key[UserModel] = Key(UserModel, user_id)

        def keys_to_delete() -> Iterator[Key[ZombieModel]]:
            for key in cls.query(ZombieModel.player == user).iter(keys_only=True):
                yield key

        delete_multi(keys_to_delete())

    @classmethod
    def list_games(cls, user_id: Optional[str]) -> Iterator[ZombieGameDict]:
        """List all zombie games for the given player"""
        if not user_id:
            return
        k: Key[UserModel] = Key(UserModel, user_id)
        q = cls.query(ZombieModel.player == k)

        def z_callback(zm: ZombieModel) -> Optional[ZombieGameDict]:
            """Map a ZombieModel entity to a game descriptor"""
            if not zm.game:
                return None
            gm = GameModel.fetch(zm.game.id())
            if gm is None:
                return None
            u0 = None if gm.player0 is None else gm.player0.id()
            u1 = None if gm.player1 is None else gm.player1.id()
            if u0 == user_id:
                # Player 0 is the source player, 1 is the opponent
                opp = u1
                sc0, sc1 = gm.score0, gm.score1
            else:
                # Player 1 is the source player, 0 is the opponent
                assert u1 == user_id
                opp = u0
                sc1, sc0 = gm.score0, gm.score1
            prefs = gm.prefs or {}
            locale = gm.locale or cast(str, prefs.get("locale")) or DEFAULT_LOCALE
            return ZombieGameDict(
                uuid=zm.game.id(),
                ts=gm.ts_last_move or gm.timestamp,
                opp=opp,
                robot_level=gm.robot_level,
                sc0=sc0,
                sc1=sc1,
                locale=locale,
            )

        for zm in list(q.fetch()):
            if (zd := z_callback(zm)) is not None:
                yield zd


class PromoModel(Model["PromoModel"]):
    """Models promotions displayed to players"""

    # The player that saw the promotion
    player: Key[UserModel] = UserModel.DbKey(kind=UserModel)
    # The promotion id
    promotion = Model.Str()
    # The timestamp
    timestamp = Model.Datetime(auto_now_add=True, indexed=True)

    def set_player(self, user_id: str) -> None:
        """Set the player's user id"""
        assert user_id is not None
        self.player = Key(UserModel, user_id)

    @classmethod
    def add_promotion(cls, user_id: str, promotion: str) -> None:
        """Record that a promotion has been seen by a user"""
        pm = cls()
        pm.set_player(user_id)
        pm.promotion = promotion
        pm.put()

    @classmethod
    def list_promotions(
        cls, user_id: Optional[str], promotion: str
    ) -> Iterator[datetime]:
        """Return a list of timestamps for when the given promotion has been displayed"""
        if not user_id:
            return
        k: Key[UserModel] = Key(UserModel, user_id)
        q = cls.query(PromoModel.player == k).filter(PromoModel.promotion == promotion)

        for pm in q.fetch(projection=["timestamp"]):
            yield pm.timestamp


class CompletionModel(Model["CompletionModel"]):
    """Models the successful completion of stats or ratings runs"""

    # The type of process that was completed, usually 'stats' or 'ratings'
    proctype = Model.Str()

    # The timestamp of the successful run
    timestamp = Model.Datetime(auto_now_add=True, indexed=True)

    # The from-to range of the successful process
    ts_from = Model.Datetime()
    ts_to = Model.Datetime()

    # True if successful completion (the default); included for future expansion
    success = Model.Bool()

    # The reason for failure, if any
    reason = Model.Str()

    @classmethod
    def add_completion(cls, proctype: str, ts_from: datetime, ts_to: datetime) -> None:
        """Add a zombie game that has not been seen by the player in question"""
        cm = cls()
        cm.proctype = proctype
        cm.ts_from = ts_from
        cm.ts_to = ts_to
        cm.success = True
        cm.reason = ""
        cm.put()

    @classmethod
    def add_failure(
        cls, proctype: str, ts_from: datetime, ts_to: datetime, reason: str
    ) -> None:
        """Add a zombie game that has not been seen by the player in question"""
        cm = cls()
        cm.proctype = proctype
        cm.ts_from = ts_from
        cm.ts_to = ts_to
        cm.success = False
        cm.reason = reason
        cm.put()


class BlockModel(Model["BlockModel"]):
    """Models the fact that a user has blocked another user"""

    MAX_BLOCKS = 100  # The maximum number of blocked users per user

    # The user who has blocked another user
    blocker: Key[UserModel] = UserModel.DbKey(kind=UserModel)
    # The blocked user
    blocked: Key[UserModel] = UserModel.DbKey(kind=UserModel)
    # Timestamp
    timestamp = Model.Datetime(auto_now_add=True)

    @classmethod
    def list_blocked_users(
        cls, user_id: str, max_len: int = MAX_BLOCKS
    ) -> Iterator[str]:
        """Query for a list of blocked users for the given user"""
        if not user_id:
            return
        k: Key[UserModel] = Key(UserModel, user_id)
        q = cls.query(BlockModel.blocker == k)
        for bm in q.fetch(limit=max_len):
            yield bm.blocked.id()

    @classmethod
    def list_blocked_by(cls, user_id: str, max_len: int = MAX_BLOCKS) -> Iterator[str]:
        """Query for a list of users blocking the given user"""
        if not user_id:
            return
        k: Key[UserModel] = Key(UserModel, user_id)
        q = cls.query(BlockModel.blocked == k)
        for bm in q.fetch(limit=max_len):
            yield bm.blocker.id()

    @classmethod
    def block_user(cls, blocker_id: str, blocked_id: str) -> bool:
        """Add a block"""
        if blocker_id and blocked_id:
            bm = cls()
            bm.blocker = Key(UserModel, blocker_id)
            bm.blocked = Key(UserModel, blocked_id)
            bm.put()
            return True
        return False

    @classmethod
    def unblock_user(cls, blocker_id: str, blocked_id: str) -> bool:
        """Remove a block"""
        blocker: Key[UserModel] = Key(UserModel, blocker_id)
        blocked: Key[UserModel] = Key(UserModel, blocked_id)
        q = cls.query(
            ndb.AND(BlockModel.blocker == blocker, BlockModel.blocked == blocked)  # type: ignore
        )
        unblocked = False
        # There might conceivably be more than one BlockModel entity
        # for the same user pair; we delete them all
        for bmk in q.fetch(keys_only=True, limit=cls.MAX_BLOCKS):
            bmk.delete()
            unblocked = True
        return unblocked

    @classmethod
    def is_blocking(cls, blocker_id: str, blocked_id: str) -> bool:
        """Return True if the user blocker_id has blocked blocked_id"""
        blocker: Key[UserModel] = Key(UserModel, blocker_id)
        blocked: Key[UserModel] = Key(UserModel, blocked_id)
        q = cls.query(
            ndb.AND(BlockModel.blocker == blocker, BlockModel.blocked == blocked)  # type: ignore
        )
        return q.get(keys_only=True) is not None


class ReportModel(Model["ReportModel"]):
    """Models the fact that a user has reported another user"""

    # The user who is reporting another user
    reporter = UserModel.DbKey(kind=UserModel)
    # The reported user
    reported = UserModel.DbKey(kind=UserModel)
    # The reason code (0: Free format text explanation; >= 1: fixed reasons)
    code = Model.Int()
    # Free format text, if any
    text = Model.Text()
    # Timestamp
    timestamp = Model.Datetime(auto_now_add=True)

    MAX_REPORTS = 100  # The maximum number of reported users per user

    @classmethod
    def report_user(
        cls, reporter_id: str, reported_id: str, code: int, text: str
    ) -> bool:
        """Add a block"""
        if reporter_id and reported_id:
            rm = cls()
            rm.reporter = cast(Key[UserModel], Key(UserModel, reporter_id))
            # No idea why the following cast is needed; probably a Pylance bug
            rm.reported = cast(Key[UserModel], Key(UserModel, reported_id))
            if rm.reported.get() is None:
                # The reported user does not exist
                return False
            rm.code = code
            rm.text = text
            rm.put()
            return True
        return False

    @classmethod
    def list_reported_by(
        cls, user_id: str, max_len: int = MAX_REPORTS
    ) -> Iterator[str]:
        """Query for a list of users who have reported the given user"""
        if not user_id:
            return
        k: Key[UserModel] = Key(UserModel, user_id)
        q = cls.query(ReportModel.reported == k)
        # De-duplicate reporters and return at most max_len distinct ones,
        # matching the PostgreSQL backend (SELECT DISTINCT ... LIMIT).
        seen: Set[str] = set()
        for bm in iter_q(q, chunk_size=max_len):
            rid = bm.reporter.id()
            if rid not in seen:
                seen.add(rid)
                yield rid
                if len(seen) >= max_len:
                    return


class TransactionModel(Model["TransactionModel"]):
    """Models subscription transactions"""

    # User
    user: Key[UserModel] = UserModel.DbKey(kind=UserModel)
    # Timestamp
    ts = Model.Datetime(auto_now_add=True, indexed=True)
    # Subscription plan, or empty string if none
    plan = Model.Str()
    # Subscription kind, or empty string if none
    kind = Model.Str()
    # Operation performed
    op = Model.Str()

    @classmethod
    def add_transaction(cls, user_id: str, plan: str, kind: str, op: str) -> None:
        """Add a transaction"""
        tm = cls(id=Unique.id())
        tm.user = Key(UserModel, user_id)
        tm.ts = datetime.now(UTC)
        tm.plan = plan
        tm.kind = kind
        tm.op = op
        tm.put()


class SubmissionModel(Model["SubmissionModel"]):
    """Models a submission for a missing word"""

    # The user who submitted the word
    user: Key[UserModel] = UserModel.DbKey(kind=UserModel)
    # Timestamp
    ts = Model.Datetime(auto_now_add=True, indexed=True)
    # The locale in which the word is submitted
    locale = Model.Str()
    # Submitted word
    word = Model.Str()
    # Comment (can be an empty string)
    comment = Model.Text()  # Not indexed

    @classmethod
    def submit_word(cls, user_id: str, locale: str, word: str, comment: str) -> None:
        """Add a new word submission for a given user"""
        sm = cls()
        sm.user = Key(UserModel, user_id)
        sm.locale = locale
        sm.word = word
        sm.comment = comment
        sm.put()


class RiddleModel(Model["RiddleModel"]):
    """Riddle entity ('Gáta dagsins') compatible with Go-generated data."""

    date = Model.Text()
    locale = Model.Text()
    riddle_json = Model.Text()
    created = Model.Datetime(indexed=False)
    version = Model.Int(indexed=False, default=1)

    @classmethod
    def get_riddle(cls, date_str: str, locale: str) -> Optional[RiddleModel]:
        """Get a riddle for a specific date and locale."""
        key = f"{date_str}:{locale}"
        return cls.get_by_id(key)

    @classmethod
    def get_riddles_for_date(cls, date_str: str) -> Sequence[RiddleModel]:
        """Get all riddles for a specific date (all locales)."""
        # Query by key prefix using key range query.
        # In google-cloud-ndb, key comparisons require FilterNode with '__key__'.
        query = cls.query(
            ndb.query.FilterNode("__key__", ">=", ndb.Key(cls, f"{date_str}:")),  # type: ignore[attr-defined]
            ndb.query.FilterNode("__key__", "<", ndb.Key(cls, f"{date_str}:\xff")),  # type: ignore[attr-defined]
        )
        return query.fetch()

    @property
    def riddle(self) -> Any:
        """Parse and return the riddle data."""
        if not self.riddle_json:
            return None
        return json.loads(self.riddle_json)


class ConfigModel(Model["ConfigModel"]):
    """Models a configuration document (JSON), keyed by id. Used for
    singleton records such as the app version / client configuration
    (id APP_VERSION_ID). The document content is validated in the
    application layer, so that new fields do not require schema changes."""

    doc = cast(Dict[str, Any], ndb.JsonProperty(required=True))

    @classmethod
    def get_doc(cls, id: str) -> Optional[Dict[str, Any]]:
        """Retrieve the configuration document with the given id"""
        c = cls.get_by_id(id)
        return None if c is None else c.doc

    @classmethod
    def set_doc(cls, id: str, doc: Dict[str, Any]) -> None:
        """Create or replace the configuration document with the given id"""
        c = cls(id=id)
        c.doc = dict(doc)
        c.put()

    @classmethod
    def delete_doc(cls, id: str) -> None:
        """Delete the configuration document with the given id, if it exists"""
        c = cls.get_by_id(id)
        if c is not None:
            c.key.delete()

