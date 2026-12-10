"""Durable background worker daemon for conversation summary compaction and crash recovery."""

import argparse
import asyncio
import logging
import signal
from uuid import uuid4

import asyncpg

from app.core.config import settings
from app.core.database import (
    close_db_pool,
    create_postgres_pool,
    get_pool,
    init_db_pool,
)
from app.core.redis import close_redis, get_redis, init_redis
from app.modules.chat.context.compaction import (
    SummaryGenerator,
    claim_next_compaction_job,
    compact_conversation,
)
from app.modules.credentials.vault import close_vault_pool, get_vault_pool, init_vault_pool
from app.modules.llm_gateway import http_client as llm_http_client
from app.modules.llm_gateway.http_client import close_http_client, init_http_client

logger = logging.getLogger("ragbait.chat.context.compaction_worker")


class ConversationCompactionWorker:
    """Durable PostgreSQL-leased worker recovering pending and interrupted chat compactions."""

    def __init__(
        self,
        worker_id: str | None = None,
        poll_interval: float = 2.0,
        lease_ttl_seconds: int = 60,
        once: bool = False,
        respect_backoff: bool = True,
        summarizer: SummaryGenerator | None = None,
        dsn: str | None = None,
    ) -> None:
        self.worker_id = worker_id or f"chat-compact-{uuid4().hex[:8]}"
        self.poll_interval = poll_interval
        self.lease_ttl_seconds = lease_ttl_seconds
        self.once = once
        self.respect_backoff = respect_backoff
        self.summarizer = summarizer
        self._custom_dsn = dsn
        self.dsn = dsn or settings.DATABASE_URL
        self.pool: asyncpg.Pool | None = None
        self.is_running = False
        self.redis_available = False
        self._shutdown_event = asyncio.Event()
        self._owns_global_db = False
        self._owns_vault = False
        self._owns_redis = False
        self._owns_http = False

    async def start(self) -> None:
        """Initialize application dependencies in strict startup order with rollback on failure.

        Order:
        1. Primary PostgreSQL pool (`init_db_pool` or dedicated pool for custom DSN).
        2. Credential vault pool (`init_vault_pool`, which also validates Cloud KMS in production).
        3. Primary Redis (`init_redis`, degrading gracefully if unavailable since Postgres leases protect state).
        4. Shared LLM Gateway HTTP client (`init_http_client`).
        """
        if self.is_running and self.pool is not None:
            logger.debug(
                "Compaction worker '%s' already started; skipping duplicate start.", self.worker_id
            )
            return

        self._shutdown_event.clear()

        try:
            # 1. Primary database pool
            if self.pool is None:
                if self._custom_dsn is not None:
                    self.pool = await create_postgres_pool(
                        self._custom_dsn,
                        min_size=1,
                        max_size=4,
                        command_timeout=30.0,
                        purpose="chat_compaction_worker",
                    )
                else:
                    had_db_pool = False
                    try:
                        existing_pool = get_pool()
                        had_db_pool = not (
                            existing_pool._closed
                            or getattr(existing_pool, "_loop", None) is None
                            or existing_pool._loop.is_closed()
                        )
                    except RuntimeError:
                        had_db_pool = False
                    self.pool = await init_db_pool()
                    self._owns_global_db = not had_db_pool

            # 2. Credential vault pool (+ Cloud KMS validation in production)
            had_vault_pool = False
            try:
                existing_vault = get_vault_pool()
                had_vault_pool = not (
                    existing_vault._closed
                    or getattr(existing_vault, "_loop", None) is None
                    or existing_vault._loop.is_closed()
                )
            except Exception:
                had_vault_pool = False
            await init_vault_pool()
            self._owns_vault = not had_vault_pool

            # 3. Primary Redis (graceful fallback if unavailable)
            had_redis = get_redis() is not None
            try:
                redis_client = await init_redis()
                self.redis_available = redis_client is not None
                self._owns_redis = self.redis_available and not had_redis
                if not self.redis_available:
                    logger.warning(
                        "Primary Redis unavailable during compaction worker '%s' startup; "
                        "continuing with PostgreSQL compaction leases.",
                        self.worker_id,
                    )
            except Exception as redis_exc:
                self.redis_available = False
                self._owns_redis = False
                logger.warning(
                    "Primary Redis unavailable during compaction worker '%s' startup (%s); "
                    "continuing with PostgreSQL compaction leases.",
                    self.worker_id,
                    type(redis_exc).__name__,
                )

            # 4. Shared HTTP client for provider gateway dispatch
            had_http = llm_http_client._client is not None and not llm_http_client._client.is_closed
            await init_http_client()
            self._owns_http = not had_http

            self.is_running = True
            logger.info(
                "Compaction worker '%s' initialized (redis_available=%s, once=%s)",
                self.worker_id,
                self.redis_available,
                self.once,
            )
        except Exception as exc:
            logger.error(
                "Compaction worker '%s' failed initialization (%s); cleaning up partial resources.",
                self.worker_id,
                type(exc).__name__,
            )
            await self.stop()
            raise

    async def stop(self) -> None:
        """Signal shutdown and close initialized resources in reverse dependency order."""
        self.is_running = False
        self._shutdown_event.set()
        self.redis_available = False

        if self._owns_http:
            try:
                await close_http_client()
            except Exception as exc:
                logger.warning(
                    "Error closing HTTP client during worker stop: %s", type(exc).__name__
                )
            finally:
                self._owns_http = False

        if self._owns_redis:
            try:
                await close_redis()
            except Exception as exc:
                logger.warning("Error closing Redis during worker stop: %s", type(exc).__name__)
            finally:
                self._owns_redis = False

        if self._owns_vault:
            try:
                await close_vault_pool()
            except Exception as exc:
                logger.warning(
                    "Error closing vault pool during worker stop: %s", type(exc).__name__
                )
            finally:
                self._owns_vault = False

        if self._owns_global_db:
            try:
                await close_db_pool()
            except Exception as exc:
                logger.warning(
                    "Error closing global DB pool during worker stop: %s", type(exc).__name__
                )
            finally:
                self._owns_global_db = False
                self.pool = None
        elif self._custom_dsn is not None and self.pool is not None:
            try:
                await self.pool.close()
            except Exception:
                try:
                    self.pool.terminate()
                except Exception:
                    pass
            finally:
                self.pool = None
        else:
            self.pool = None

    def _setup_signals(self) -> None:
        loop = asyncio.get_running_loop()

        def _handle_shutdown(sig_name: str) -> None:
            logger.info("Compaction worker '%s' stopping on %s", self.worker_id, sig_name)
            self.is_running = False
            self._shutdown_event.set()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, _handle_shutdown, sig.name)
            except (NotImplementedError, RuntimeError):
                signal.signal(sig, lambda s, f: _handle_shutdown(signal.Signals(s).name))

    async def step(self) -> bool:
        """Attempt to claim and execute one durable compaction job. Returns True if work was processed."""
        if not self.is_running or self.pool is None:
            return False

        async with self.pool.acquire() as conn:
            job = await claim_next_compaction_job(
                conn,
                worker_id=self.worker_id,
                lease_ttl_seconds=self.lease_ttl_seconds,
                respect_backoff=self.respect_backoff,
            )
            if job is None:
                return False

            await compact_conversation(
                job["conversation_id"],
                is_private_local=False,
                summarizer=self.summarizer,
                force=True,
                worker_id=self.worker_id,
                lease_ttl_seconds=self.lease_ttl_seconds,
                claimed_lease_token=job["lease_token"],
                conn=conn,
            )
            return True

    async def run(self) -> None:
        """Run polling compaction loop until stopped or one pass completes (`once=True`)."""
        await self.start()
        self._setup_signals()
        try:
            while not self._shutdown_event.is_set() and self.is_running:
                did_work = await self.step()
                if self.once:
                    if not did_work:
                        break
                    continue
                if not did_work:
                    try:
                        await asyncio.wait_for(
                            self._shutdown_event.wait(), timeout=self.poll_interval
                        )
                    except TimeoutError:
                        pass
        finally:
            await self.stop()


async def _main() -> None:
    parser = argparse.ArgumentParser(description="RagBait conversation compaction worker")
    parser.add_argument("--once", action="store_true", help="Drain ready jobs once and exit")
    parser.add_argument("--poll-interval", type=float, default=2.0)
    args = parser.parse_args()
    worker = ConversationCompactionWorker(once=args.once, poll_interval=args.poll_interval)
    await worker.run()


if __name__ == "__main__":
    asyncio.run(_main())
