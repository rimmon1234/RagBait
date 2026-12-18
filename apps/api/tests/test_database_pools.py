"""Tests for centralized asyncpg production connection factory & Supavisor TLS compatibility (Workstream B)."""

import ssl
from unittest.mock import AsyncMock, patch

import asyncpg
import pytest

from app.core.database import (
    build_asyncpg_pool_kwargs,
    create_postgres_pool,
    redact_url_credentials,
    resolve_pool_mode,
    resolve_ssl_context,
)
from app.modules.credentials.errors import VaultDatabaseError
from app.modules.credentials.vault import close_vault_pool, init_vault_pool
from app.modules.knowledge_base.embeddings.worker import KnowledgeBaseEmbeddingWorker
from app.modules.knowledge_base.indexing_worker import KnowledgeBaseIndexingWorker
from app.modules.knowledge_base.worker import KnowledgeBaseExtractionWorker
from app.modules.knowledge_base.worker_config import WorkerSettings


def test_resolve_pool_mode_and_statement_cache_for_supavisor() -> None:
    tx_dsn = "postgresql://postgres.ref:supersecret@aws-0-us-east-1.pooler.supabase.com:6543/postgres?pgbouncer=true"
    sess_dsn = (
        "postgresql://postgres.ref:supersecret@aws-0-us-east-1.pooler.supabase.com:5432/postgres"
    )
    local_dsn = "postgresql://postgres:postgres@127.0.0.1:54322/postgres"

    assert resolve_pool_mode(tx_dsn) == "transaction"
    assert resolve_pool_mode(sess_dsn) == "session"
    assert resolve_pool_mode(local_dsn) == "direct"

    tx_kwargs = build_asyncpg_pool_kwargs(tx_dsn, environment="production")
    assert tx_kwargs["statement_cache_size"] == 0
    assert "pgbouncer" not in tx_kwargs["dsn"]
    assert isinstance(tx_kwargs["ssl"], ssl.SSLContext)
    assert tx_kwargs["ssl"].verify_mode == ssl.CERT_REQUIRED
    assert tx_kwargs["ssl"].check_hostname is True

    sess_kwargs = build_asyncpg_pool_kwargs(sess_dsn, environment="production")
    assert "statement_cache_size" not in sess_kwargs
    assert isinstance(sess_kwargs["ssl"], ssl.SSLContext)

    local_kwargs = build_asyncpg_pool_kwargs(local_dsn, environment="development")
    assert "ssl" not in local_kwargs
    assert "statement_cache_size" not in local_kwargs


def test_production_tls_cannot_be_disabled() -> None:
    prod_dsn = "postgresql://user:SecretPass123@aws-0-us-east-1.pooler.supabase.com:6543/postgres"
    for mode in ("disable", "allow", "prefer"):
        with pytest.raises(ValueError, match="prohibited in production"):
            resolve_ssl_context(prod_dsn, environment="production", ssl_mode=mode)

    with pytest.raises(ValueError, match="prohibited in production"):
        resolve_ssl_context(
            f"{prod_dsn}?sslmode=disable", environment="production", ssl_mode="auto"
        )

    ctx_ca = resolve_ssl_context(prod_dsn, environment="production", ssl_mode="verify-ca")
    assert ctx_ca is not None
    assert ctx_ca.verify_mode == ssl.CERT_REQUIRED
    assert ctx_ca.check_hostname is False


def test_redact_url_credentials_and_sanitized_pool_errors() -> None:
    secret_pw = "UltraSecretPassword!99"
    dsn = f"postgresql://ragbait_vault_user:{secret_pw}@db.example.supabase.co:5432/postgres"
    redacted = redact_url_credentials(dsn)
    assert secret_pw not in redacted
    assert "ragbait_vault_user:**@db.example.supabase.co:5432/postgres" in redacted


@pytest.mark.asyncio
async def test_create_postgres_pool_sanitizes_auth_timeout_and_exhaustion_errors() -> None:
    secret_pw = "DoNotLeakThisPassword"
    dsn = f"postgresql://postgres:{secret_pw}@db.example.supabase.co:6543/postgres"

    for exc in (
        asyncpg.InvalidPasswordError(f"password auth failed for {secret_pw}"),
        TimeoutError("connection timed out"),
        asyncpg.TooManyConnectionsError("remaining connection slots are reserved"),
    ):
        with patch("app.core.database.asyncpg.create_pool", side_effect=exc):
            with pytest.raises(RuntimeError) as raised:
                await create_postgres_pool(dsn, min_size=1, max_size=2, purpose="test")
            assert secret_pw not in str(raised.value)


@pytest.mark.asyncio
async def test_vault_pool_uses_shared_factory_and_cleans_up_on_error() -> None:
    secret_pw = "VaultSecretPass99"
    dsn = f"postgresql://ragbait_vault_user:{secret_pw}@aws-0-us-east-1.pooler.supabase.com:6543/postgres"
    with patch(
        "app.modules.credentials.vault.create_postgres_pool",
        new_callable=AsyncMock,
        side_effect=RuntimeError("conn refused"),
    ) as mock_factory:
        with pytest.raises(VaultDatabaseError):
            await init_vault_pool(dsn=dsn)
        mock_factory.assert_awaited_once()
        await close_vault_pool()


@pytest.mark.asyncio
async def test_workers_initialize_and_close_pools_via_shared_factory() -> None:
    fake_pool = AsyncMock()
    fake_pool.close = AsyncMock()
    tx_dsn = "postgresql://postgres:strong@aws-0-us-east-1.pooler.supabase.com:6543/postgres"

    with patch(
        "app.modules.knowledge_base.worker.create_postgres_pool", return_value=fake_pool
    ) as m_ext:
        w = KnowledgeBaseExtractionWorker(settings=WorkerSettings(DATABASE_URL=tx_dsn), once=True)
        await w.start()
        assert w.is_running is True
        await w.stop()
        assert w.pool is None
        assert w.is_running is False
        m_ext.assert_awaited_once()

    with patch(
        "app.modules.knowledge_base.indexing_worker.create_postgres_pool", return_value=fake_pool
    ) as m_idx:
        idx_w = KnowledgeBaseIndexingWorker(dsn=tx_dsn, once=True)
        await idx_w.start()
        assert idx_w.is_running is True
        await idx_w.stop()
        assert idx_w.pool is None
        assert idx_w.is_running is False
        m_idx.assert_awaited_once()

    with patch(
        "app.modules.knowledge_base.embeddings.worker.create_postgres_pool", return_value=fake_pool
    ) as m_emb:
        emb_w = KnowledgeBaseEmbeddingWorker(dsn=tx_dsn, once=True)
        await emb_w.start()
        assert emb_w.is_running is True
        await emb_w.stop()
        assert emb_w.pool is None
        assert emb_w.is_running is False
        m_emb.assert_awaited_once()
