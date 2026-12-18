"""Lifecycle & side-effect verification tests for trusted KB upload & parser boundary (Workstream C)."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx
import pytest
from httpx import ASGITransport

from app.core.config import Settings, settings
from app.core.dependencies import get_current_profile, get_current_user
from app.core.errors import BadRequestError
from app.core.security import AuthenticatedUser
from app.main import app
from app.modules.knowledge_base.admin_schemas import JobRetryRequest
from app.modules.knowledge_base.admin_service import KBAdminService
from app.modules.knowledge_base.worker import KnowledgeBaseExtractionWorker
from app.modules.knowledge_base.worker_config import WorkerSettings
from app.modules.users.schemas import UserProfile


def _make_profile(role: str, approval_status: str) -> UserProfile:
    return UserProfile(
        id=uuid4(),
        email=f"{role}-{approval_status}@university.edu",
        display_name="Test Principal",
        role=role,  # type: ignore[arg-type]
        approval_status=approval_status,  # type: ignore[arg-type]
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("role", "approval_status", "expected_code"),
    [
        ("user", "approved", "ADMIN_REQUIRED"),
        ("user", "pending", "ADMIN_REQUIRED"),
        ("user", "rejected", "ADMIN_REQUIRED"),
        ("user", "suspended", "ACCOUNT_SUSPENDED"),
        ("admin", "pending", "ADMIN_NOT_APPROVED"),
        ("admin", "rejected", "ADMIN_NOT_APPROVED"),
        ("admin", "suspended", "ACCOUNT_SUSPENDED"),
    ],
)
async def test_untrusted_principals_cannot_create_upload_intent_or_confirm_with_zero_side_effects(
    role: str,
    approval_status: str,
    expected_code: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "KB_ALLOW_STUDENT_UPLOADS", False)
    profile = _make_profile(role=role, approval_status=approval_status)
    app.dependency_overrides[get_current_profile] = lambda: profile
    try:
        with (
            patch(
                "app.modules.knowledge_base.service.repository.create_pending_document",
                new_callable=AsyncMock,
            ) as m_create_doc,
            patch(
                "app.modules.knowledge_base.service.storage.create_signed_upload",
                new_callable=AsyncMock,
            ) as m_signed_url,
            patch(
                "app.modules.knowledge_base.service.repository.confirm_uploaded_document",
                new_callable=AsyncMock,
            ) as m_confirm_doc,
        ):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                r1 = await client.post(
                    "/api/v1/kb/documents/upload-intent",
                    json={
                        "subject_id": str(uuid4()),
                        "topic_id": str(uuid4()),
                        "title": "Blocked Upload",
                        "original_filename": "blocked.pdf",
                        "mime_type": "application/pdf",
                        "file_size_bytes": 512,
                    },
                )
                assert r1.status_code == 403
                assert r1.json()["error"]["code"] == expected_code

                r2 = await client.post(f"/api/v1/kb/documents/{uuid4()}/confirm-upload")
                assert r2.status_code == 403
                assert r2.json()["error"]["code"] == expected_code

            m_create_doc.assert_not_awaited()
            m_signed_url.assert_not_awaited()
            m_confirm_doc.assert_not_awaited()
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_extraction_worker_blocks_non_admin_job_before_storage_or_parser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "KB_ALLOW_STUDENT_UPLOADS", False)
    worker = KnowledgeBaseExtractionWorker(
        settings=WorkerSettings(
            DATABASE_URL="postgresql://postgres:postgres@127.0.0.1:54322/postgres"
        ),
        once=True,
    )
    fake_conn = MagicMock()

    @asynccontextmanager
    async def _acquire():
        yield fake_conn

    worker.pool = MagicMock(acquire=_acquire)

    untrusted_job = {
        "job_id": uuid4(),
        "document_id": uuid4(),
        "lease_token": uuid4(),
        "storage_path": "documents/untrusted/source.pdf",
        "mime_type": "application/pdf",
        "file_size_bytes": 100,
        "sha256_checksum": None,
        "attempts": 1,
        "max_attempts": 3,
        "uploader_role": "user",
    }

    with (
        patch(
            "app.modules.knowledge_base.worker.fail_job_permanent", new_callable=AsyncMock
        ) as m_fail,
        patch("app.modules.knowledge_base.worker.open_storage_stream") as m_storage,
        patch(
            "app.modules.knowledge_base.worker.run_parser_isolated", new_callable=AsyncMock
        ) as m_parser,
    ):
        await worker._execute_job(untrusted_job)
        m_fail.assert_awaited_once()
        assert m_fail.await_args.kwargs["error_code"] == "UNTRUSTED_DOCUMENT_PARSER_BLOCKED"
        m_storage.assert_not_called()
        m_parser.assert_not_awaited()


@pytest.mark.asyncio
async def test_retry_job_blocks_non_admin_uploaded_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "KB_ALLOW_STUDENT_UPLOADS", False)
    admin_user = _make_profile(role="admin", approval_status="approved")

    @asynccontextmanager
    async def _tx():
        yield

    fake_conn = AsyncMock()
    fake_conn.transaction = MagicMock(side_effect=_tx)
    fake_conn.fetchrow = AsyncMock(
        side_effect=[
            {
                "document_id": uuid4(),
                "status": "failed",
            },
            {
                "id": uuid4(),
                "topic_id": uuid4(),
                "subject_id": uuid4(),
                "upload_status": "uploaded",
                "is_archived": False,
                "storage_path": "documents/x/source.pdf",
                "uploader_role": "user",
                "uploader_status": "approved",
            },
        ]
    )

    @asynccontextmanager
    async def _admin_session():
        yield fake_conn

    with patch(
        "app.modules.knowledge_base.admin_service.get_admin_db_session", side_effect=_admin_session
    ):
        with pytest.raises(BadRequestError) as err:
            await KBAdminService.retry_job(
                admin_user, uuid4(), JobRetryRequest(reason="retry blocked check")
            )
        assert err.value.code == "UNTRUSTED_DOCUMENT_PARSER_BLOCKED"


@pytest.mark.asyncio
async def test_local_dev_student_uploads_allowed_when_enabled_and_blocked_in_production(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When KB_ALLOW_STUDENT_UPLOADS=True in dev, approved students get upload permission and /me exposes can_upload_kb."""
    monkeypatch.setattr(settings, "ENVIRONMENT", "development")
    monkeypatch.setattr(settings, "KB_ALLOW_STUDENT_UPLOADS", True)

    student = _make_profile(role="user", approval_status="approved")
    app.dependency_overrides[get_current_profile] = lambda: student
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(
        user_id=student.id,
        email=student.email,
        role="authenticated",
        session_id=str(uuid4()),
        claims={},
    )
    try:
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            me_resp = await client.get("/api/v1/me")
            assert me_resp.status_code == 200
            assert me_resp.json()["can_upload_kb"] is True

        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        signing_hex = "11" * 32
        verifying_hex = (
            Ed25519PrivateKey.from_private_bytes(bytes.fromhex(signing_hex))
            .public_key()
            .public_bytes_raw()
            .hex()
        )
        with pytest.raises(ValueError, match="KB_PARSER_HOST_ISOLATED"):
            Settings(
                ENVIRONMENT="production",
                DEBUG=False,
                KMS_TYPE="aws_kms",
                AWS_REGION="us-east-1",
                AWS_KMS_KEY_ARN="arn:aws:kms:us-east-1:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab",
                CORS_ORIGINS=["https://app.ragbait.example"],
                DATABASE_URL="postgresql://postgres:strongpass@aws-0-us-east-1.pooler.supabase.com:6543/postgres",
                VAULT_DATABASE_URL="postgresql://ragbait_vault_user:strongpass@aws-0-us-east-1.pooler.supabase.com:6543/postgres",
                REDIS_URL="rediss://default:secret@red-xyz.render.com:6379",
                SUPABASE_URL="https://ndncfjcvxhkneozjxokr.supabase.co",
                SUPABASE_ANON_KEY="prod-anon-key-at-least-32-chars-long-value",
                SUPABASE_SERVICE_ROLE_KEY="prod-service-key-at-least-32-chars-long-value",
                SUPABASE_JWT_SECRET="prod-jwt-secret-at-least-32-chars-long-value",
                VAULT_MASTER_KEY="secure-prod-master-key-32-characters!",
                VAULT_PEPPER_SECRET="secure-prod-pepper-secret-32-chars-long!",
                COMMUNITY_SERVER_SIGNING_KEY_HEX=signing_hex,
                COMMUNITY_SERVER_VERIFYING_KEY_HEX=verifying_hex,
                KB_ALLOW_STUDENT_UPLOADS=True,
                KB_PARSER_HOST_ISOLATED=False,
            )
    finally:
        app.dependency_overrides.clear()
