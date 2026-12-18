"""Database connection pool and RLS-aware transaction context management."""

import json
import logging
import ssl
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any, Literal
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
from uuid import UUID

import asyncpg

from app.core.config import settings

logger = logging.getLogger("ragbait.database")

_pool: asyncpg.Pool | None = None
_LOCAL_DB_HOSTS = {"127.0.0.1", "localhost", "::1", "postgres", "host.docker.internal"}


def redact_url_credentials(raw_url: str) -> str:
    """Return a URL string with any embedded password replaced by '***' for safe logging."""
    try:
        parsed = urlparse(raw_url)
    except Exception:
        return "<invalid-url>"
    if not parsed.scheme or not parsed.netloc:
        return "<redacted-dsn>"
    if parsed.password is None:
        return raw_url
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port_part = f":{parsed.port}" if parsed.port is not None else ""
    user_part = f"{parsed.username}:**@" if parsed.username is not None else ""
    safe_netloc = f"{user_part}{host}{port_part}"
    return urlunparse(parsed._replace(netloc=safe_netloc))


def _sanitize_db_error(exc: Exception, dsn: str) -> str:
    """Redact any credentials or raw DSN fragments from database exception text."""
    msg = str(exc) or type(exc).__name__
    try:
        parsed = urlparse(dsn)
        if parsed.password:
            msg = msg.replace(parsed.password, "***")
    except Exception:
        pass
    return f"{type(exc).__name__}: {msg}"


def resolve_pool_mode(
    dsn: str,
    configured_mode: str = "auto",
) -> Literal["transaction", "session", "direct"]:
    """Resolve effective PostgreSQL connection pooler mode from config and DSN."""
    if configured_mode in ("transaction", "session", "direct"):
        return configured_mode  # type: ignore[return-value]
    parsed = urlparse(dsn)
    host = (parsed.hostname or "").lower()
    if parsed.port == 6543:
        return "transaction"
    if ".pooler.supabase.com" in host:
        return "session"
    return "direct"


def resolve_ssl_context(
    dsn: str,
    environment: str | None = None,
    ssl_mode: str | None = None,
) -> ssl.SSLContext | None:
    """Build a verified TLS context for PostgreSQL connections according to environment and DSN."""
    env = environment or settings.ENVIRONMENT
    mode = (ssl_mode or settings.DATABASE_SSL_MODE or "auto").lower()

    parsed = urlparse(dsn)
    query_params = dict(parse_qsl(parsed.query, keep_blank_values=True))
    url_sslmode = query_params.get("sslmode", "").lower()

    effective_mode = mode if mode != "auto" else (url_sslmode or "auto")
    host = (parsed.hostname or "").lower()
    is_local = host in _LOCAL_DB_HOSTS

    if env == "production":
        if effective_mode in ("disable", "allow", "prefer"):
            raise ValueError(
                f"PostgreSQL TLS mode '{effective_mode}' is prohibited in production; verified TLS is required."
            )
        ctx = ssl.create_default_context()
        if effective_mode == "verify-ca":
            ctx.check_hostname = False
        else:
            ctx.check_hostname = True
        ctx.verify_mode = ssl.CERT_REQUIRED
        return ctx

    if effective_mode == "disable" or (effective_mode == "auto" and is_local):
        return None

    ctx = ssl.create_default_context()
    if effective_mode == "verify-ca":
        ctx.check_hostname = False
    else:
        ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


def _strip_driver_query_params(dsn: str) -> str:
    """Remove driver-incompatible query args (e.g. Prisma/SQLAlchemy pgbouncer=true, sslmode)."""
    parsed = urlparse(dsn)
    if not parsed.query:
        return dsn
    filtered = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if k.lower() not in ("pgbouncer", "sslmode")
    ]
    return urlunparse(parsed._replace(query=urlencode(filtered)))


def build_asyncpg_pool_kwargs(
    dsn: str,
    *,
    min_size: int | None = None,
    max_size: int | None = None,
    command_timeout: float | None = None,
    connect_timeout: float | None = None,
    pool_mode: str | None = None,
    ssl_mode: str | None = None,
    environment: str | None = None,
) -> dict[str, Any]:
    """Construct validated asyncpg.create_pool kwargs with TLS and Supavisor safety."""
    if not dsn or not dsn.strip():
        raise ValueError("PostgreSQL DSN cannot be empty")

    resolved_min = max(1, min_size if min_size is not None else settings.DATABASE_POOL_MIN)
    resolved_max = max(
        resolved_min, max_size if max_size is not None else settings.DATABASE_POOL_MAX
    )
    resolved_cmd_timeout = (
        command_timeout if command_timeout is not None else settings.DATABASE_COMMAND_TIMEOUT
    )
    resolved_conn_timeout = (
        connect_timeout if connect_timeout is not None else settings.DATABASE_CONNECT_TIMEOUT
    )

    effective_pool_mode = resolve_pool_mode(dsn, pool_mode or settings.DB_POOL_MODE)
    ssl_ctx = resolve_ssl_context(dsn, environment=environment, ssl_mode=ssl_mode)
    clean_dsn = _strip_driver_query_params(dsn)

    kwargs: dict[str, Any] = {
        "dsn": clean_dsn,
        "min_size": resolved_min,
        "max_size": resolved_max,
        "command_timeout": resolved_cmd_timeout,
        "timeout": resolved_conn_timeout,
    }
    if ssl_ctx is not None:
        kwargs["ssl"] = ssl_ctx
    if effective_pool_mode == "transaction":
        kwargs["statement_cache_size"] = 0
    return kwargs


async def create_postgres_pool(
    dsn: str,
    *,
    min_size: int | None = None,
    max_size: int | None = None,
    command_timeout: float | None = None,
    connect_timeout: float | None = None,
    pool_mode: str | None = None,
    ssl_mode: str | None = None,
    purpose: str = "database",
) -> asyncpg.Pool:
    """Create a production-safe asyncpg connection pool using shared TLS and Supavisor policy."""
    kwargs = build_asyncpg_pool_kwargs(
        dsn,
        min_size=min_size,
        max_size=max_size,
        command_timeout=command_timeout,
        connect_timeout=connect_timeout,
        pool_mode=pool_mode,
        ssl_mode=ssl_mode,
    )
    effective_mode = resolve_pool_mode(dsn, pool_mode or settings.DB_POOL_MODE)
    logger.info(
        "Initializing asyncpg %s pool (target=%s, mode=%s, tls=%s, min=%s, max=%s)",
        purpose,
        redact_url_credentials(dsn),
        effective_mode,
        "verified" if "ssl" in kwargs else "disabled",
        kwargs["min_size"],
        kwargs["max_size"],
    )
    try:
        return await asyncpg.create_pool(**kwargs)
    except Exception as exc:
        sanitized = _sanitize_db_error(exc, dsn)
        logger.error("Failed to create asyncpg %s pool: %s", purpose, sanitized)
        raise RuntimeError(f"Failed to initialize {purpose} connection pool ({sanitized})") from exc


async def init_db_pool() -> asyncpg.Pool:
    """Initialize the global asyncpg connection pool."""
    global _pool
    if _pool is not None and (
        _pool._closed or getattr(_pool, "_loop", None) is None or _pool._loop.is_closed()
    ):
        _pool = None
    if _pool is None:
        _pool = await create_postgres_pool(
            settings.DATABASE_URL,
            min_size=settings.DATABASE_POOL_MIN,
            max_size=settings.DATABASE_POOL_MAX,
            command_timeout=settings.DATABASE_COMMAND_TIMEOUT,
            connect_timeout=settings.DATABASE_CONNECT_TIMEOUT,
            purpose="primary",
        )
    return _pool


async def close_db_pool() -> None:
    """Close the global asyncpg connection pool."""
    global _pool
    if _pool is not None:
        logger.info("Closing asyncpg connection pool...")
        try:
            await _pool.close()
        except Exception:
            try:
                _pool.terminate()
            except Exception:
                pass
        finally:
            _pool = None


def get_pool() -> asyncpg.Pool:
    """Retrieve the initialized connection pool or raise RuntimeError."""
    if _pool is None:
        raise RuntimeError("Database connection pool is not initialized")
    return _pool


async def check_db_health() -> bool:
    """Ping database to confirm health for readiness check."""
    if _pool is None:
        return False
    try:
        async with _pool.acquire() as conn:
            val = await conn.fetchval("SELECT 1")
            return bool(val == 1)
    except Exception as e:
        logger.warning(f"Database readiness ping failed: {e}")
        return False


@asynccontextmanager
async def get_user_db_session(
    user_id: UUID, full_claims: dict[str, Any]
) -> AsyncGenerator[asyncpg.Connection, None]:
    """Execute user-scoped database operations with transaction-local RLS claims.

    Guarantees:
    1. Executed inside an explicit transaction.
    2. Role is set to 'authenticated'.
    3. Parameterized set_config() sets request.jwt.claims, request.jwt.claim.sub,
       and request.jwt.claim.role with is_local=true.
    4. Upon commit/rollback, all claims and local settings are wiped by PostgreSQL.
    """
    pool = get_pool()
    claims_json = json.dumps(full_claims)

    async with pool.acquire() as conn:
        async with conn.transaction():
            # Constant SET LOCAL ROLE authenticated
            await conn.execute("SET LOCAL ROLE authenticated;")
            # Parameterized set_config calls to prevent SQL injection & ensure transaction locality
            await conn.execute("SELECT set_config('request.jwt.claims', $1, true);", claims_json)
            await conn.execute(
                "SELECT set_config('request.jwt.claim.sub', $1, true);", str(user_id)
            )
            await conn.execute(
                "SELECT set_config('request.jwt.claim.role', $1, true);", "authenticated"
            )
            yield conn


@asynccontextmanager
async def get_admin_db_session() -> AsyncGenerator[asyncpg.Connection, None]:
    """Execute administrative / system database operations inside a transaction.

    Used by administrative endpoints to perform authorized mutations and atomic audit logging.
    """
    pool = get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            yield conn


async def acquire_super_admin_advisory_lock(conn: asyncpg.Connection) -> None:
    """Acquire a transaction-level advisory lock protecting super-admin role changes."""
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext('ragbait_super_admin_role_lock'));")
