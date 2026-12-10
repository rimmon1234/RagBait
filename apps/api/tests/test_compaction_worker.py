"""Lifecycle, resilience, and resource-cleanup tests for ConversationCompactionWorker (Workstream D)."""

import signal
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from app.modules.chat.context.compaction_worker import ConversationCompactionWorker
from app.modules.credentials.errors import VaultConfigurationError


class _MockPool:
    def __init__(self) -> None:
        self._closed = False
        self._loop = MagicMock(is_closed=lambda: False)
        self.close = AsyncMock(side_effect=self._mark_closed)
        self.terminate = MagicMock()
        self.conn = MagicMock()

    async def _mark_closed(self) -> None:
        self._closed = True

    @asynccontextmanager
    async def acquire(self):
        yield self.conn


@pytest.mark.asyncio
async def test_compaction_worker_normal_startup_and_reverse_order_shutdown() -> None:
    events: list[str] = []
    fake_pool = _MockPool()

    async def _init_db():
        events.append("init_db")
        return fake_pool

    async def _close_db():
        events.append("close_db")

    async def _init_vault():
        events.append("init_vault")
        return fake_pool

    async def _close_vault():
        events.append("close_vault")

    async def _init_redis():
        events.append("init_redis")
        return MagicMock()

    async def _close_redis():
        events.append("close_redis")

    async def _init_http():
        events.append("init_http")

    async def _close_http():
        events.append("close_http")

    worker = ConversationCompactionWorker(worker_id="cw-normal", once=True)
    with (
        patch(
            "app.modules.chat.context.compaction_worker.get_pool",
            side_effect=RuntimeError("uninit"),
        ),
        patch(
            "app.modules.chat.context.compaction_worker.get_vault_pool",
            side_effect=RuntimeError("uninit"),
        ),
        patch("app.modules.chat.context.compaction_worker.get_redis", return_value=None),
        patch("app.modules.chat.context.compaction_worker.init_db_pool", side_effect=_init_db),
        patch("app.modules.chat.context.compaction_worker.close_db_pool", side_effect=_close_db),
        patch(
            "app.modules.chat.context.compaction_worker.init_vault_pool", side_effect=_init_vault
        ),
        patch(
            "app.modules.chat.context.compaction_worker.close_vault_pool", side_effect=_close_vault
        ),
        patch("app.modules.chat.context.compaction_worker.init_redis", side_effect=_init_redis),
        patch("app.modules.chat.context.compaction_worker.close_redis", side_effect=_close_redis),
        patch(
            "app.modules.chat.context.compaction_worker.init_http_client", side_effect=_init_http
        ),
        patch(
            "app.modules.chat.context.compaction_worker.close_http_client", side_effect=_close_http
        ),
    ):
        await worker.start()
        assert worker.is_running is True
        assert worker.redis_available is True

        # Duplicate start() is idempotent and does not re-initialize pools
        await worker.start()
        assert events == ["init_db", "init_vault", "init_redis", "init_http"]

        await worker.stop()
        assert worker.is_running is False
        assert worker.pool is None
        assert events == [
            "init_db",
            "init_vault",
            "init_redis",
            "init_http",
            "close_http",
            "close_redis",
            "close_vault",
            "close_db",
        ]


@pytest.mark.asyncio
async def test_compaction_worker_missing_database_fails_cleanly() -> None:
    worker = ConversationCompactionWorker(worker_id="cw-nodb")
    with (
        patch(
            "app.modules.chat.context.compaction_worker.get_pool",
            side_effect=RuntimeError("uninit"),
        ),
        patch(
            "app.modules.chat.context.compaction_worker.init_db_pool",
            side_effect=RuntimeError("db down"),
        ),
        patch("app.modules.chat.context.compaction_worker.init_vault_pool") as mock_vault,
    ):
        with pytest.raises(RuntimeError, match="db down"):
            await worker.start()
        mock_vault.assert_not_called()
        assert worker.is_running is False
        assert worker.pool is None
        assert await worker.step() is False


@pytest.mark.asyncio
async def test_compaction_worker_missing_vault_cleans_up_partial_db_pool() -> None:
    events: list[str] = []
    fake_pool = _MockPool()

    async def _init_db():
        events.append("init_db")
        return fake_pool

    async def _close_db():
        events.append("close_db")

    worker = ConversationCompactionWorker(worker_id="cw-novault")
    with (
        patch(
            "app.modules.chat.context.compaction_worker.get_pool",
            side_effect=RuntimeError("uninit"),
        ),
        patch(
            "app.modules.chat.context.compaction_worker.get_vault_pool",
            side_effect=RuntimeError("uninit"),
        ),
        patch("app.modules.chat.context.compaction_worker.init_db_pool", side_effect=_init_db),
        patch("app.modules.chat.context.compaction_worker.close_db_pool", side_effect=_close_db),
        patch(
            "app.modules.chat.context.compaction_worker.init_vault_pool",
            side_effect=VaultConfigurationError(
                "KMS misconfigured", code="LOCAL_KMS_IN_PRODUCTION"
            ),
        ),
    ):
        with pytest.raises(VaultConfigurationError):
            await worker.start()
        assert worker.is_running is False
        assert worker.pool is None
        assert events == ["init_db", "close_db"]


@pytest.mark.asyncio
async def test_compaction_worker_redis_unavailable_degrades_gracefully() -> None:
    fake_pool = _MockPool()
    worker = ConversationCompactionWorker(worker_id="cw-noredis")

    with (
        patch(
            "app.modules.chat.context.compaction_worker.get_pool",
            side_effect=RuntimeError("uninit"),
        ),
        patch(
            "app.modules.chat.context.compaction_worker.get_vault_pool",
            side_effect=RuntimeError("uninit"),
        ),
        patch("app.modules.chat.context.compaction_worker.get_redis", return_value=None),
        patch("app.modules.chat.context.compaction_worker.init_db_pool", return_value=fake_pool),
        patch("app.modules.chat.context.compaction_worker.close_db_pool", new_callable=AsyncMock),
        patch("app.modules.chat.context.compaction_worker.init_vault_pool", return_value=fake_pool),
        patch(
            "app.modules.chat.context.compaction_worker.close_vault_pool", new_callable=AsyncMock
        ),
        patch(
            "app.modules.chat.context.compaction_worker.init_redis",
            side_effect=RuntimeError("redis offline"),
        ),
        patch(
            "app.modules.chat.context.compaction_worker.close_redis", new_callable=AsyncMock
        ) as m_close_r,
        patch(
            "app.modules.chat.context.compaction_worker.init_http_client", new_callable=AsyncMock
        ),
        patch(
            "app.modules.chat.context.compaction_worker.close_http_client", new_callable=AsyncMock
        ),
    ):
        await worker.start()
        assert worker.is_running is True
        assert worker.redis_available is False
        await worker.stop()
        m_close_r.assert_not_awaited()


@pytest.mark.asyncio
async def test_compaction_worker_summarizer_execution_and_lease_forwarding() -> None:
    fake_pool = _MockPool()
    conv_id = uuid4()
    lease_tok = uuid4()
    summarizer = AsyncMock(return_value=("Summary text", "gemini-3.1-flash-lite", "gemini"))
    worker = ConversationCompactionWorker(
        worker_id="cw-exec",
        lease_ttl_seconds=90,
        once=True,
        summarizer=summarizer,
    )

    with (
        patch(
            "app.modules.chat.context.compaction_worker.get_pool",
            side_effect=RuntimeError("uninit"),
        ),
        patch(
            "app.modules.chat.context.compaction_worker.get_vault_pool",
            side_effect=RuntimeError("uninit"),
        ),
        patch("app.modules.chat.context.compaction_worker.get_redis", return_value=None),
        patch("app.modules.chat.context.compaction_worker.init_db_pool", return_value=fake_pool),
        patch("app.modules.chat.context.compaction_worker.close_db_pool", new_callable=AsyncMock),
        patch("app.modules.chat.context.compaction_worker.init_vault_pool", return_value=fake_pool),
        patch(
            "app.modules.chat.context.compaction_worker.close_vault_pool", new_callable=AsyncMock
        ),
        patch("app.modules.chat.context.compaction_worker.init_redis", return_value=None),
        patch(
            "app.modules.chat.context.compaction_worker.init_http_client", new_callable=AsyncMock
        ),
        patch(
            "app.modules.chat.context.compaction_worker.close_http_client", new_callable=AsyncMock
        ),
        patch(
            "app.modules.chat.context.compaction_worker.claim_next_compaction_job",
            new_callable=AsyncMock,
            side_effect=[{"conversation_id": conv_id, "lease_token": lease_tok}, None],
        ) as m_claim,
        patch(
            "app.modules.chat.context.compaction_worker.compact_conversation",
            new_callable=AsyncMock,
        ) as m_compact,
    ):
        await worker.run()

    m_claim.assert_awaited()
    m_compact.assert_awaited_once_with(
        conv_id,
        is_private_local=False,
        summarizer=summarizer,
        force=True,
        worker_id="cw-exec",
        lease_ttl_seconds=90,
        claimed_lease_token=lease_tok,
        conn=fake_pool.conn,
    )
    assert worker.is_running is False
    assert worker.pool is None


@pytest.mark.asyncio
async def test_compaction_worker_graceful_shutdown_on_signal_callback() -> None:
    worker = ConversationCompactionWorker(worker_id="cw-sig", poll_interval=10.0)
    registered_handlers: dict[int, object] = {}

    class _FakeLoop:
        def add_signal_handler(self, sig, cb, *args):
            registered_handlers[sig] = (cb, args)

    with patch("asyncio.get_running_loop", return_value=_FakeLoop()):
        worker._setup_signals()

    assert signal.SIGTERM in registered_handlers
    worker.is_running = True
    cb, args = registered_handlers[signal.SIGTERM]  # type: ignore[misc]
    cb(*args)  # type: ignore[operator]
    assert worker._shutdown_event.is_set() is True
    assert worker.is_running is False
