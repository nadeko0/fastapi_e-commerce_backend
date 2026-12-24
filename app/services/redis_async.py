"""Async Redis access for code that runs on the event loop.

app/services/redis.py (RedisService) is synchronous: every call blocks the
thread it runs on until Redis answers. That is fine in Celery tasks and in
scripts, but the rate limiter runs on every request and the auth dependency
on every authenticated one, both directly on the event loop, so each of
their round trips stopped the whole worker for its duration. This module is
the path for every caller on the event loop. Both clients talk to the same
Redis database and use the same key formats, so a value written through one
is visible through the other.

Lifecycle
---------
A redis.asyncio connection belongs to the event loop that opened it (its
stream reader/writer are bound to that loop) and cannot be used from
another one. There is therefore no module-level client: get_async_redis()
hands out one client per running event loop, created on first use from
inside that loop.

- Under uvicorn each worker process runs one loop for its whole life, so
  this is one client and one connection pool per worker. Nothing is created
  at import time, so nothing is shared across a fork or a spawn either.
- The test suite runs requests on more than one loop (each TestClient
  context, each asyncio.run()). Every loop gets its own client; the entry
  of a loop that has since been closed is dropped the next time a client is
  created, because nothing can be awaited on a closed loop any more.
- close_async_redis() closes the client of the loop it is awaited on and is
  called from the application's shutdown handler, which uvicorn runs on the
  worker's loop after in-flight requests have finished.
"""

import asyncio
import json
import logging
import threading
from datetime import timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Optional, cast

from redis.asyncio import BlockingConnectionPool, Redis
from redis.exceptions import RedisError

from app.core.config import settings
from app.schemas.cart import CartOwner, CartOwnerRef, as_cart_owner
from app.schemas.common import Cart
from app.services import redis_codec as codec
from app.services.redis_codec import CartNotFoundError, ItemNotInCartError

if TYPE_CHECKING:
    from app.schemas.category import CategoryTreeResponse

logger = logging.getLogger(__name__)

# Key formats written by AsyncRedisService.add_to_blacklist, .revoke_refresh_family
# and .setex (invalidate_tokens_issued_before_now). The readers below must stay in
# step with them.
BLACKLIST_KEY_PREFIX = "blacklist:"
FAMILY_REVOKED_KEY_PREFIX = "refresh_revoked:"
PASSWORD_CHANGED_KEY_PREFIX = "pwd_changed:"

# Carts stop growing at this share of Redis's maxmemory. Anyone can fill carts,
# and they share the instance (noeviction) with the failed-login count, the
# refresh tokens and the Celery queue: when nothing at all could be written,
# every login was a 503. The rest is kept for those.
CART_MEMORY_SHARE = 0.8

class TokenStateUnavailable(Exception):
    """Whether a token has been revoked could not be found out: Redis did not
    answer. Not "revoked" and not "not revoked" - the caller decides what to do
    with a token it cannot check (app/core/security.py refuses the request
    with a 503, never a 401)."""


_clients: dict[asyncio.AbstractEventLoop, Redis] = {}
# Each loop only ever touches its own entry, but loops can live in different
# threads (the test client runs the app in a worker thread), and the stale
# entry sweep below walks the whole dict.
_clients_lock = threading.Lock()


def _create_client() -> Redis:
    """Build a client with the same connection settings as RedisService's
    pool. Tests replace this function to hand out fakeredis clients.

    BlockingConnectionPool rather than the plain ConnectionPool: when every
    connection is in use the plain pool raises immediately, and with many
    requests in flight on one loop that is an ordinary moment, not a fault.
    The rate limiter would fail open and auth would fail closed on it. The
    blocking pool makes the request wait (yielding to the loop) for up to
    REDIS_POOL_TIMEOUT seconds instead.
    """
    # redis-py connection pools are configured with decode_responses=True throughout,
    # so string and set commands return decoded str (or set[str]) at runtime.
    # Because redis-py stubs declare Redis without type arguments and annotate outputs
    # as bytes | str, callers narrow reads via typing.cast at read sites.
    pool = BlockingConnectionPool(
        host=settings.REDIS_HOST,
        port=settings.REDIS_PORT,
        db=settings.REDIS_DB,
        password=(
            settings.REDIS_PASSWORD.get_secret_value() if settings.REDIS_PASSWORD is not None else None
        ),
        decode_responses=True,
        max_connections=settings.REDIS_POOL_SIZE,
        timeout=settings.REDIS_POOL_TIMEOUT,
        socket_timeout=settings.REDIS_SOCKET_TIMEOUT,
        socket_connect_timeout=settings.REDIS_SOCKET_CONNECT_TIMEOUT,
    )
    # from_pool: the client owns the pool, so aclose() also disconnects it.
    return Redis.from_pool(pool)


def get_async_redis() -> Redis:
    """The async Redis client of the running event loop.

    Must be called from a coroutine (raises RuntimeError otherwise). Creating
    the client opens no connection; that happens on its first command.
    """
    loop = asyncio.get_running_loop()
    client = _clients.get(loop)
    if client is None:
        with _clients_lock:
            client = _clients.get(loop)
            if client is None:
                for stale_loop in [known for known in _clients if known.is_closed()]:
                    del _clients[stale_loop]
                client = _create_client()
                _clients[loop] = client
    return client


async def close_async_redis() -> None:
    """Close the running loop's client and its connection pool, if it has
    one. Safe to call when no client was ever created on this loop."""
    loop = asyncio.get_running_loop()
    with _clients_lock:
        client = _clients.pop(loop, None)
    if client is not None:
        await client.aclose()


async def is_token_blacklisted(token_id: str, session: str | None = None) -> bool:
    """Whether the token (`token_id`, from app.core.security._blacklist_id)
    has been logged out, itself or with its `session` (the refresh token
    family it was issued with): True or False. One round trip for both.

    If Redis cannot be asked it is neither, and TokenStateUnavailable is
    raised. This used to answer True ("safer to assume blacklisted"), which
    kept the fail-closed refusal but made it indistinguishable from a
    revoked token, so the caller answered 401 and a client with a good token
    dropped it during a Redis blip. The caller still refuses the request;
    it now says why (503, see get_current_user)."""
    keys = [f"{BLACKLIST_KEY_PREFIX}{token_id}"]
    if session is not None:
        keys.append(f"{FAMILY_REVOKED_KEY_PREFIX}{session}")
    try:
        return bool(await get_async_redis().exists(*keys))
    except RedisError as e:
        logger.error("Redis operation failed: is_token_blacklisted: %s", e)
        raise TokenStateUnavailable from e


async def is_token_superseded(user_id: str | int, issued_at: Any | None) -> bool:
    """Whether a token of this user issued at `issued_at` (its `iat`) predates
    the user's "password changed at" watermark, written by
    invalidate_tokens_issued_before_now in app/core/security.py on a
    password change and on signing out everywhere.

    Fails closed, like is_token_blacklisted: both ask whether a token has
    been revoked. When Redis cannot be asked, TokenStateUnavailable is
    raised (never "not superseded": this used to read the watermark the way
    RedisService.get does, as None on any error, so a token issued before a
    password reset was accepted again whenever the read failed). A
    watermark that is there but unreadable is a stored value that is wrong,
    not an outage: the token is treated as superseded. A token without an
    `iat` predates every watermark."""
    try:
        data = await get_async_redis().get(f"{PASSWORD_CHANGED_KEY_PREFIX}{user_id}")
    except RedisError as e:
        logger.error("Redis operation failed: is_token_superseded: %s", e)
        raise TokenStateUnavailable from e
    if not data:
        return False
    try:
        # Stored by AsyncRedisService.setex, which JSON-encodes every value.
        changed_at = json.loads(data)
    except (json.JSONDecodeError, TypeError) as e:
        logger.error("Unreadable password-change watermark, token refused: %s", e)
        return True
    if isinstance(changed_at, bool) or not isinstance(changed_at, (int, float)):
        logger.error("Unreadable password-change watermark, token refused: not a timestamp")
        return True
    return not isinstance(issued_at, (int, float)) or issued_at < changed_at


class AsyncRedisService:
    """RedisService for coroutines: the same operations, key formats and
    failure mapping (RedisError -> False/None), awaiting redis.asyncio
    instead of blocking. Reading whether a token is revoked is not a method
    of it but the module functions is_token_blacklisted and
    is_token_superseded, which raise TokenStateUnavailable. So does
    consume_refresh_token: "cannot tell" must not read as "replay".

    What gets stored, and the rules for changing a cart, are not here but in
    app/services/redis_codec.py, shared with the sync RedisService; this
    class only does the I/O. It holds no connection of its own: each call
    uses the client of the running event loop (get_async_redis), so an
    instance is cheap and may be created per request (get_cache_service).

    See RedisService for the reasoning behind each operation.
    """

    def __init__(self, client: Redis | None = None):
        self._client = client

    @property
    def _redis(self) -> Redis:
        return self._client if self._client is not None else get_async_redis()

    @staticmethod
    def _handle_redis_error(operation: str) -> None:
        codec.log_redis_error(operation)

    def empty_cart(self, user_id: CartOwnerRef) -> Cart:
        return codec.empty_cart(user_id)

    # -- Carts -------------------------------------------------------------

    async def get_cart(self, user_id: CartOwnerRef) -> Cart | None:
        owner = as_cart_owner(user_id)
        if owner.key is None:
            # A guest without an identifier: there is nothing to look up.
            return None
        try:
            return codec.load_cart(owner, cast(str | None, await self._redis.get(owner.key)))
        except RedisError as e:
            self._handle_redis_error(f"get_cart: {str(e)}")
            raise

    async def _atomic_mutate_cart(
        self, user_id: CartOwnerRef, mutator, must_exist: bool = False
    ) -> Cart | None:
        """Async twin of RedisService._atomic_mutate_cart: WATCH, read,
        decide (codec.plan_cart_mutation), MULTI, SET or DELETE, EXEC,
        retried by Redis.transaction on a WatchError. `mutator` must be safe
        to call more than once. Returns None on a Redis error (nothing
        written)."""
        owner = as_cart_owner(user_id)
        cart_key = owner.key
        if cart_key is None:
            raise CartNotFoundError()
        outcome: dict[str, Cart] = {}

        async def _txn(pipe):
            cart_data = await pipe.get(cart_key)
            write, cart = codec.plan_cart_mutation(owner, cart_data, mutator, must_exist)
            pipe.multi()
            if write.cart is None:
                pipe.delete(cart_key)
            else:
                pipe.set(cart_key, codec.serialize(write.cart), ex=write.ttl)
                if write.unreadable is not None:
                    assert write.ttl is not None
                    pipe.set(
                        codec.unreadable_cart_key(cart_key), write.unreadable, ex=write.ttl
                    )
            outcome["cart"] = cart

        try:
            await self._redis.transaction(_txn, cart_key)
            return outcome.get("cart")
        except RedisError as e:
            self._handle_redis_error(f"_atomic_mutate_cart: {str(e)}")
            return None

    async def _carts_used_their_memory(self) -> bool:
        try:
            memory = await self._redis.info("memory")
        except RedisError:
            # Not known. If Redis is down, the write that follows says so.
            return False
        limit = memory.get("maxmemory", 0)  # 0: no limit is set
        if not limit or memory["used_memory"] < limit * CART_MEMORY_SHARE:
            return False
        logger.error(
            "Redis memory is over %d%% of maxmemory (%d of %d bytes): nothing is added to carts",
            CART_MEMORY_SHARE * 100, memory["used_memory"], limit,
        )
        return True

    async def add_to_cart_atomic(
        self,
        user_id: CartOwnerRef,
        product_id: int,
        quantity: int,
        price: Decimal | None,
        name: str | None,
        image: str | None,
        stock_quantity: int,
        variant_id: int | None = None,
        must_exist: bool = False,
    ) -> Cart | None:
        if await self._carts_used_their_memory():
            return None
        mutator = codec.add_mutator(
            product_id, quantity, price, name, image, stock_quantity, variant_id
        )
        return await self._atomic_mutate_cart(user_id, mutator, must_exist=must_exist)

    async def update_cart_quantity_atomic(
        self,
        user_id: CartOwnerRef,
        product_id: int,
        quantity: int,
        stock_quantity: int,
        variant_id: int | None = None,
    ) -> Cart | None:
        mutator = codec.update_quantity_mutator(product_id, quantity, stock_quantity, variant_id)
        try:
            return await self._atomic_mutate_cart(user_id, mutator, must_exist=True)
        except CartNotFoundError:
            raise ItemNotInCartError(product_id) from None

    async def remove_from_cart_atomic(
        self, user_id: CartOwnerRef, product_id: int, variant_id: int | None = None
    ) -> Cart | None:
        try:
            return await self._atomic_mutate_cart(
                user_id, codec.remove_item_mutator(product_id, variant_id), must_exist=True
            )
        except CartNotFoundError:
            raise ItemNotInCartError(product_id) from None

    async def clear_cart_atomic(self, user_id: CartOwnerRef) -> Cart | None:
        try:
            return await self._atomic_mutate_cart(user_id, codec.clear_mutator, must_exist=True)
        except CartNotFoundError:
            return self.empty_cart(user_id)

    async def merge_guest_cart(self, guest_id: str, user_id: int) -> bool:
        """Async twin of RedisService.merge_guest_cart (both keys WATCHed,
        one MULTI/EXEC). True when no guest cart is left to merge, False on
        a Redis error with both carts untouched."""
        guest = CartOwner.guest(guest_id)
        account = CartOwner.account(user_id)
        guest_key, account_key = guest.key, account.key
        assert guest_key is not None, "guest_id ensures guest_key is not None"
        assert account_key is not None, "user_id ensures account_key is not None"
        guest_left = [False]

        async def _txn(pipe):
            action, guest_cart = codec.plan_guest_merge_read(guest, await pipe.get(guest_key))
            if action == "nothing":
                pipe.multi()
                return
            if action == "delete_guest":
                pipe.multi()
                pipe.delete(guest_key)
                return
            assert guest_cart is not None, "merge action requires a non-empty guest cart"
            write, guest_write = codec.plan_merge_into_account(
                account, user_id, guest_cart, await pipe.get(account_key), guest=guest
            )
            pipe.multi()
            pipe.set(account_key, codec.serialize(write.cart), ex=write.ttl)
            guest_left[0] = guest_write is not None
            if guest_write is not None:
                pipe.set(guest_key, codec.serialize(guest_write.cart), ex=guest_write.ttl)
            else:
                pipe.delete(guest_key)

        try:
            await self._redis.transaction(_txn, guest_key, account_key)
            return not guest_left[0]
        except RedisError as e:
            self._handle_redis_error(f"merge_guest_cart: {str(e)}")
            return False

    async def remove_ordered_items_atomic(self, user_id: CartOwnerRef, ordered: Cart) -> bool:
        """Async twin of RedisService.remove_ordered_items_atomic. False
        (stored cart untouched) on a Redis error."""
        owner = as_cart_owner(user_id)
        cart_key = owner.key
        assert cart_key is not None, "cart owner must have a key"

        async def _txn(pipe):
            write = codec.plan_remove_ordered(owner, await pipe.get(cart_key), ordered)
            pipe.multi()
            if write.cart is None:
                pipe.delete(cart_key)
                return
            pipe.set(cart_key, codec.serialize(write.cart), ex=write.ttl)

        try:
            await self._redis.transaction(_txn, cart_key)
            return True
        except RedisError as e:
            self._handle_redis_error(f"remove_ordered_items_atomic: {str(e)}")
            return False

    # -- Tokens ------------------------------------------------------------

    async def add_to_blacklist(self, token_id: str, expires_in: int) -> bool:
        try:
            return bool(await self._redis.set(f"{BLACKLIST_KEY_PREFIX}{token_id}", "1", ex=expires_in))
        except RedisError as e:
            self._handle_redis_error(f"add_to_blacklist: {str(e)}")
            return False

    async def mark_once(self, key: str, ttl_seconds: int) -> bool:
        """SET NX EX; fails open (True) on a Redis error, like the sync one."""
        try:
            return bool(await self._redis.set(key, "1", nx=True, ex=ttl_seconds))
        except RedisError as e:
            self._handle_redis_error(f"mark_once: {str(e)}")
            return True

    async def register_refresh_token(
        self, jti: str, user_id: int, family_id: str, ttl_seconds: int
    ) -> bool:
        try:
            value = json.dumps({"user_id": user_id, "family": family_id})
            family_key = f"refresh_family:{family_id}"
            user_key = f"refresh_user:{user_id}"
            async with self._redis.pipeline(transaction=True) as pipe:
                pipe.set(f"refresh_active:{jti}", value, ex=ttl_seconds)
                pipe.sadd(family_key, jti)
                pipe.expire(family_key, ttl_seconds)
                # See RedisService.register_refresh_token for this TTL.
                pipe.sadd(user_key, family_id)
                pipe.expire(user_key, settings.REFRESH_TOKEN_EXPIRE_DAYS * 86400)
                await pipe.execute()
            return True
        except RedisError as e:
            self._handle_redis_error(f"register_refresh_token: {str(e)}")
            return False

    async def consume_refresh_token(self, jti: str) -> dict[str, Any] | None:
        """Atomically redeem a refresh token jti (GET + DELETE in one
        MULTI/EXEC): its {"user_id", "family"} for the first caller, None
        for a replay, an unknown or expired jti. A Redis error is neither a
        replay nor an unknown jti: TokenStateUnavailable, so that the caller
        neither burns the token's family nor reports it as invalid."""
        try:
            key = f"refresh_active:{jti}"
            async with self._redis.pipeline() as pipe:
                pipe.get(key)
                pipe.delete(key)
                data, deleted = await pipe.execute()
            if not data or not deleted:
                return None
            payload: dict[str, Any] = json.loads(data)
            # A family revoked while this token was being rotated: the
            # revocation may have read the family's members before the new
            # jti was added to it (revoke_refresh_family). Refused, so the
            # caller revokes the family again, new jti included.
            if await self._redis.exists(f"{FAMILY_REVOKED_KEY_PREFIX}{payload.get('family')}"):
                return None
            return payload
        except RedisError as e:
            self._handle_redis_error(f"consume_refresh_token: {str(e)}")
            raise TokenStateUnavailable from e

    async def revoke_refresh_family(self, family_id: str, user_id: int | None) -> bool:
        try:
            # Marked first: a rotation that adds a jti to the family after
            # the SMEMBERS below cannot then redeem its old token
            # (consume_refresh_token), so no token outlives the revocation. The
            # mark also ends the access tokens of the family (is_token_blacklisted).
            await self._redis.set(
                f"{FAMILY_REVOKED_KEY_PREFIX}{family_id}", "1",
                ex=settings.REFRESH_TOKEN_EXPIRE_DAYS * 86400,
            )
            family_key = f"refresh_family:{family_id}"
            members = cast(set[str], await self._redis.smembers(family_key))
            if members:
                await self._redis.delete(*[f"refresh_active:{jti}" for jti in members])
            await self._redis.delete(family_key)
            await self._redis.srem(f"refresh_user:{user_id}", family_id)
            return True
        except RedisError as e:
            self._handle_redis_error(f"revoke_refresh_family: {str(e)}")
            return False

    async def revoke_user_refresh_families(self, user_id: int) -> bool:
        try:
            user_key = f"refresh_user:{user_id}"
            for family_id in cast(set[str], await self._redis.smembers(user_key)):
                if not await self.revoke_refresh_family(family_id, user_id):
                    return False
            await self._redis.delete(user_key)
            return True
        except RedisError as e:
            self._handle_redis_error(f"revoke_user_refresh_families: {str(e)}")
            return False

    # -- Cache -------------------------------------------------------------

    async def cache_product(self, product_id: int, data: dict[str, Any]) -> bool:
        try:
            return bool(await self._redis.set(
                f"product:{product_id}", codec.serialize(data), ex=codec.PRODUCT_CACHE_TTL
            ))
        except RedisError as e:
            self._handle_redis_error(f"cache_product: {str(e)}")
            return False

    async def cache_category_tree(self, tree_data: "CategoryTreeResponse") -> bool:
        try:
            result = await self._redis.set(
                codec.CATEGORY_TREE_KEY,
                codec.serialize(tree_data),
                ex=timedelta(hours=settings.REDIS_PRODUCT_CACHE_TTL_HOURS),
            )
            if not result:
                await self._redis.delete(codec.CATEGORY_TREE_KEY)
            return bool(result)
        except RedisError as e:
            self._handle_redis_error(f"cache_category_tree: {str(e)}")
            return False

    async def get_cached_category_tree(self) -> Optional["CategoryTreeResponse"]:
        try:
            from app.schemas.category import CategoryTreeResponse

            data = cast(str | None, await self._redis.get(codec.CATEGORY_TREE_KEY))
            if not data:
                return None
            if not codec.is_category_tree_payload_valid(data):
                await self._redis.delete(codec.CATEGORY_TREE_KEY)
                return None
            tree: CategoryTreeResponse | None = codec.deserialize(data, CategoryTreeResponse)
            return tree
        except RedisError as e:
            self._handle_redis_error(f"get_cached_category_tree: {str(e)}")
            return None

    async def get_cached_product(self, product_id: int) -> dict[str, Any] | None:
        try:
            data = cast(str | None, await self._redis.get(f"product:{product_id}"))
            return codec.deserialize(data) if data else None
        except RedisError as e:
            self._handle_redis_error(f"get_cached_product: {str(e)}")
            return None

    async def delete(self, key: str) -> bool:
        try:
            return bool(await self._redis.delete(key))
        except RedisError as e:
            self._handle_redis_error(f"delete: {str(e)}")
            return False

    async def invalidate_category_cache(self) -> bool:
        return await self.delete(codec.CATEGORY_TREE_KEY)

    async def invalidate_product_cache(self, product_id: int) -> bool:
        return await self.delete(f"product:{product_id}")

    async def get(self, key: str) -> Any | None:
        try:
            data = cast(str | None, await self._redis.get(key))
            return codec.deserialize(data) if data else None
        except RedisError as e:
            self._handle_redis_error(f"get: {str(e)}")
            return None

    async def setex(self, key: str, seconds: int, value: Any) -> bool:
        try:
            return bool(await self._redis.set(key, codec.serialize(value), ex=seconds))
        except RedisError as e:
            self._handle_redis_error(f"setex: {str(e)}")
            return False


async def get_cache_service() -> AsyncRedisService:
    """FastAPI dependency: the async counterpart of the sync
    `Depends(RedisService)`. A coroutine so that get_async_redis() (which
    needs a running loop) is only ever reached from one."""
    return AsyncRedisService()
