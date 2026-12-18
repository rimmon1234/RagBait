"""Tests for Production AWS KMS Envelope Encryption and KEK Factory (Workstream A)."""

import os
from uuid import uuid4

import pytest
from botocore.exceptions import (  # type: ignore[import-untyped]
    ClientError,
    ConnectTimeoutError,
    EndpointConnectionError,
    NoCredentialsError,
)

from app.core.config import Settings
from app.modules.credentials.crypto import (
    build_payload_aad,
    build_wrapping_aad,
    decrypt_payload,
    encrypt_payload,
)
from app.modules.credentials.errors import (
    VaultConfigurationError,
    VaultKeyError,
    VaultKMSUnavailableError,
    VaultTamperError,
)
from app.modules.credentials.kms import (
    AWS_KMS_DEK_NONCE_MARKER,
    AWSKMSKEKProvider,
    LocalHKDFKEKProvider,
    build_kms_encryption_context,
    get_kek_provider,
)

VALID_ARN = "arn:aws:kms:us-east-1:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab"
OTHER_ARN = "arn:aws:kms:us-east-1:123456789012:key/ffffffff-12ab-34cd-56ef-1234567890ab"


def _boto_client_error(code: str, operation: str = "GenerateDataKey") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": "sanitized"}}, operation)


class _FakeKMSClient:
    """In-memory deterministic stand-in for boto3 KMS simulating KeyId + EncryptionContext."""

    def __init__(self, key_arn: str = VALID_ARN, key_state: str = "Enabled") -> None:
        self.key_arn = key_arn
        self.key_state = key_state
        self.records: dict[bytes, tuple[str, dict[str, str], bytes]] = {}
        self.last_context: dict[str, str] | None = None
        self.fail_with: Exception | None = None

    def _maybe_fail(self) -> None:
        if self.fail_with is not None:
            raise self.fail_with

    def generate_data_key(
        self, KeyId: str, KeySpec: str, EncryptionContext: dict[str, str]
    ) -> dict[str, object]:
        self._maybe_fail()
        assert KeySpec == "AES_256"
        if KeyId != self.key_arn:
            raise _boto_client_error("NotFoundException", "GenerateDataKey")
        self.last_context = dict(EncryptionContext)
        dek = os.urandom(32)
        blob = b"kms-blob-" + os.urandom(16)
        self.records[blob] = (KeyId, dict(EncryptionContext), dek)
        return {"Plaintext": dek, "CiphertextBlob": blob, "KeyId": self.key_arn}

    def encrypt(
        self, KeyId: str, Plaintext: bytes, EncryptionContext: dict[str, str]
    ) -> dict[str, object]:
        self._maybe_fail()
        if KeyId != self.key_arn:
            raise _boto_client_error("NotFoundException", "Encrypt")
        self.last_context = dict(EncryptionContext)
        blob = b"kms-rewrap-" + os.urandom(16)
        self.records[blob] = (KeyId, dict(EncryptionContext), bytes(Plaintext))
        return {"CiphertextBlob": blob, "KeyId": self.key_arn}

    def decrypt(
        self, KeyId: str, CiphertextBlob: bytes, EncryptionContext: dict[str, str]
    ) -> dict[str, object]:
        self._maybe_fail()
        entry = self.records.get(CiphertextBlob)
        if entry is None:
            raise _boto_client_error("InvalidCiphertextException", "Decrypt")
        stored_key_id, stored_ctx, dek = entry
        if stored_key_id != KeyId:
            raise _boto_client_error("IncorrectKeyException", "Decrypt")
        if stored_ctx != EncryptionContext:
            raise _boto_client_error("InvalidCiphertextException", "Decrypt")
        return {"Plaintext": dek, "KeyId": stored_key_id}

    def describe_key(self, KeyId: str) -> dict[str, object]:
        self._maybe_fail()
        if KeyId != self.key_arn:
            raise _boto_client_error("NotFoundException", "DescribeKey")
        return {
            "KeyMetadata": {
                "Arn": self.key_arn,
                "KeyState": self.key_state,
                "KeyUsage": "ENCRYPT_DECRYPT",
            }
        }


def test_aws_kms_arn_and_region_validation() -> None:
    with pytest.raises(VaultConfigurationError) as exc:
        AWSKMSKEKProvider(
            key_arn="alias/not-an-explicit-arn",
            region_name="us-east-1",
            kms_client=_FakeKMSClient(),
        )
    assert exc.value.code == "KMS_INVALID_KEY_ARN"

    with pytest.raises(VaultConfigurationError) as exc:
        AWSKMSKEKProvider(key_arn=VALID_ARN, region_name="eu-west-1", kms_client=_FakeKMSClient())
    assert exc.value.code == "KMS_REGION_MISMATCH"

    with pytest.raises(VaultConfigurationError) as exc:
        AWSKMSKEKProvider(key_arn=VALID_ARN, region_name="", kms_client=_FakeKMSClient())
    assert exc.value.code == "KMS_REGION_REQUIRED"


@pytest.mark.asyncio
async def test_aws_kms_envelope_roundtrip_and_non_pii_context() -> None:
    client = _FakeKMSClient()
    provider = AWSKMSKEKProvider(key_arn=VALID_ARN, region_name="us-east-1", kms_client=client)

    owner_id = uuid4()
    cred_id = uuid4()
    wrapping_aad = build_wrapping_aad(
        owner_id, cred_id, "gemini", kek_version=1, wrapping_context_version=1
    )
    payload_aad = build_payload_aad(owner_id, cred_id, "gemini", data_encryption_version=1)
    secret_api_key = "AIzaSyMockUnitTestSecretKey123456"

    dek, encrypted_dek, dek_nonce, dek_tag = await provider.agenerate_data_key(
        wrapping_aad, kek_version=1
    )
    assert len(dek) == 32
    assert dek_nonce == AWS_KMS_DEK_NONCE_MARKER
    assert len(dek_tag) == 32
    assert encrypted_dek != dek

    # Verify non-PII EncryptionContext bindings
    assert client.last_context is not None
    assert client.last_context["application"] == "ragbait-vault"
    assert client.last_context["owner_id"] == str(owner_id)
    assert client.last_context["credential_id"] == str(cred_id)
    assert client.last_context["provider_id"] == "gemini"
    assert "@" not in repr(client.last_context)
    assert secret_api_key not in repr(client.last_context)

    ciphertext, nonce = encrypt_payload(secret_api_key, dek, payload_aad)
    del dek

    unwrapped_dek = await provider.aunwrap_dek(
        encrypted_dek, dek_nonce, dek_tag, wrapping_aad, kek_version=1
    )
    recovered = decrypt_payload(ciphertext, nonce, unwrapped_dek, payload_aad)
    assert recovered == secret_api_key


@pytest.mark.asyncio
async def test_aws_kms_rejects_wrong_context_tampered_ciphertext_missing_dek_and_wrong_key() -> (
    None
):
    client = _FakeKMSClient()
    provider = AWSKMSKEKProvider(key_arn=VALID_ARN, region_name="us-east-1", kms_client=client)
    other_provider = AWSKMSKEKProvider(
        key_arn=OTHER_ARN, region_name="us-east-1", kms_client=_FakeKMSClient(key_arn=OTHER_ARN)
    )

    owner_id = uuid4()
    cred_id = uuid4()
    wrapping_aad = build_wrapping_aad(
        owner_id, cred_id, "groq", kek_version=1, wrapping_context_version=1
    )
    wrong_aad = build_wrapping_aad(
        uuid4(), cred_id, "groq", kek_version=1, wrapping_context_version=1
    )

    _, encrypted_dek, dek_nonce, dek_tag = await provider.agenerate_data_key(
        wrapping_aad, kek_version=1
    )

    # Wrong context rejected
    with pytest.raises(VaultTamperError) as ctx_err:
        await provider.aunwrap_dek(encrypted_dek, dek_nonce, dek_tag, wrong_aad, kek_version=1)
    assert ctx_err.value.code == "DEK_TAMPER_DETECTED"

    # Tampered ciphertext blob rejected
    tampered_blob = bytes([encrypted_dek[0] ^ 0xFF]) + encrypted_dek[1:]
    with pytest.raises(VaultTamperError) as tamper_err:
        await provider.aunwrap_dek(tampered_blob, dek_nonce, dek_tag, wrapping_aad, kek_version=1)
    assert tamper_err.value.code == "DEK_TAMPER_DETECTED"

    # Missing encrypted DEK rejected
    with pytest.raises(VaultTamperError) as missing_err:
        await provider.aunwrap_dek(b"", dek_nonce, dek_tag, wrapping_aad, kek_version=1)
    assert missing_err.value.code == "CORRUPT_ENCRYPTED_DEK"

    # Wrong key ARN rejected
    with pytest.raises(VaultKeyError) as key_err:
        await other_provider.aunwrap_dek(
            encrypted_dek, dek_nonce, dek_tag, wrapping_aad, kek_version=1
        )
    assert key_err.value.code == "KMS_WRONG_KEY_ARN"


@pytest.mark.asyncio
async def test_aws_kms_rotation_and_envelope_format_compatibility() -> None:
    client = _FakeKMSClient()
    provider = AWSKMSKEKProvider(key_arn=VALID_ARN, region_name="us-east-1", kms_client=client)
    local_provider = LocalHKDFKEKProvider("dev-master-vault-kek-secret-key-32chars!")

    owner_id = uuid4()
    cred_id = uuid4()
    aad_v1 = build_wrapping_aad(
        owner_id, cred_id, "openrouter", kek_version=1, wrapping_context_version=1
    )
    aad_v2 = build_wrapping_aad(
        owner_id, cred_id, "openrouter", kek_version=2, wrapping_context_version=2
    )

    dek, enc_v1, nonce_v1, tag_v1 = await provider.agenerate_data_key(aad_v1, kek_version=1)
    enc_v2, nonce_v2, tag_v2 = await provider.awrap_dek(dek, aad_v2, kek_version=2)

    assert await provider.aunwrap_dek(enc_v2, nonce_v2, tag_v2, aad_v2, kek_version=2) == dek
    with pytest.raises(VaultTamperError):
        await provider.aunwrap_dek(enc_v2, nonce_v2, tag_v2, aad_v1, kek_version=1)

    # Local HKDF envelope must never be silently reinterpreted by AWS KMS, and vice versa
    local_enc, local_nonce, local_tag = local_provider.wrap_dek(dek, aad_v1, kek_version=1)
    assert (
        local_provider.unwrap_dek(local_enc, local_nonce, local_tag, aad_v1, kek_version=1) == dek
    )

    with pytest.raises(VaultTamperError) as compat_err:
        await provider.aunwrap_dek(local_enc, local_nonce, local_tag, aad_v1, kek_version=1)
    assert compat_err.value.code == "INCOMPATIBLE_KEK_PROVIDER"

    with pytest.raises(VaultTamperError) as local_compat_err:
        local_provider.unwrap_dek(enc_v1, nonce_v1, tag_v1, aad_v1, kek_version=1)
    assert local_compat_err.value.code == "INCOMPATIBLE_KEK_PROVIDER"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc_to_raise", "expected_cls", "expected_code"),
    [
        (_boto_client_error("AccessDeniedException"), VaultConfigurationError, "KMS_ACCESS_DENIED"),
        (NoCredentialsError(), VaultConfigurationError, "KMS_AUTH_FAILED"),
        (_boto_client_error("ThrottlingException"), VaultKMSUnavailableError, "KMS_THROTTLED"),
        (
            EndpointConnectionError(endpoint_url="https://kms.us-east-1.amazonaws.com"),
            VaultKMSUnavailableError,
            "KMS_UNAVAILABLE",
        ),
        (
            ConnectTimeoutError(endpoint_url="https://kms.us-east-1.amazonaws.com"),
            VaultKMSUnavailableError,
            "KMS_UNAVAILABLE",
        ),
        (_boto_client_error("DisabledException"), VaultKeyError, "KMS_KEY_DISABLED"),
        (_boto_client_error("IncorrectKeyException"), VaultKeyError, "KMS_WRONG_KEY_ARN"),
    ],
)
async def test_aws_kms_failure_modes(exc_to_raise, expected_cls, expected_code) -> None:
    client = _FakeKMSClient()
    client.fail_with = exc_to_raise
    provider = AWSKMSKEKProvider(key_arn=VALID_ARN, region_name="us-east-1", kms_client=client)

    with pytest.raises(expected_cls) as err:
        await provider.agenerate_data_key(b"wrap:aad", kek_version=1)
    assert err.value.code == expected_code


@pytest.mark.asyncio
async def test_aws_kms_describe_key_validation() -> None:
    enabled_client = _FakeKMSClient(key_state="Enabled")
    provider = AWSKMSKEKProvider(
        key_arn=VALID_ARN, region_name="us-east-1", kms_client=enabled_client
    )
    res = await provider.avalidate_connection()
    assert res["key_state"] == "Enabled"

    disabled_client = _FakeKMSClient(key_state="Disabled")
    bad_provider = AWSKMSKEKProvider(
        key_arn=VALID_ARN, region_name="us-east-1", kms_client=disabled_client
    )
    with pytest.raises(VaultKeyError) as err:
        await bad_provider.avalidate_connection()
    assert err.value.code == "KMS_KEY_DISABLED"


def test_get_kek_provider_and_production_startup_validation() -> None:
    dev_settings = Settings(
        ENVIRONMENT="development",
        KMS_TYPE="local_hkdf",
    )
    assert isinstance(get_kek_provider(dev_settings), LocalHKDFKEKProvider)

    with pytest.raises(
        ValueError, match="LocalHKDFKEKProvider is strictly prohibited in production"
    ):
        Settings(
            ENVIRONMENT="production",
            KMS_TYPE="local_hkdf",
            VAULT_MASTER_KEY="secure-prod-master-key-32-characters!",
            VAULT_PEPPER_SECRET="secure-prod-pepper-secret-32-chars-long!",
        )

    with pytest.raises(ValueError, match="AWS_REGION"):
        Settings(
            ENVIRONMENT="production",
            DEBUG=False,
            KMS_TYPE="aws_kms",
            AWS_REGION="",
            AWS_KMS_KEY_ARN=VALID_ARN,
            VAULT_MASTER_KEY="secure-prod-master-key-32-characters!",
            VAULT_PEPPER_SECRET="secure-prod-pepper-secret-32-chars-long!",
        )

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    signing_hex = "11" * 32
    verifying_hex = (
        Ed25519PrivateKey.from_private_bytes(bytes.fromhex(signing_hex))
        .public_key()
        .public_bytes_raw()
        .hex()
    )

    prod_settings = Settings(
        ENVIRONMENT="production",
        DEBUG=False,
        KMS_TYPE="aws_kms",
        AWS_REGION="us-east-1",
        AWS_KMS_KEY_ARN=VALID_ARN,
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
    )
    assert prod_settings.ENVIRONMENT == "production"
    assert isinstance(get_kek_provider(prod_settings), AWSKMSKEKProvider)


def test_get_kek_provider_rejects_local_bypass_via_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.config import settings

    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "KMS_TYPE", "local_hkdf")
    with pytest.raises(VaultConfigurationError) as err:
        get_kek_provider()
    assert err.value.code == "LOCAL_KMS_IN_PRODUCTION"


def test_build_kms_encryption_context_arbitrary_bytes() -> None:
    ctx = build_kms_encryption_context(b"arbitrary-bytes", kek_version=3)
    assert ctx["application"] == "ragbait-vault"
    assert ctx["kek_version"] == "3"
    assert len(ctx["aad_sha256"]) == 64


@pytest.mark.skipif(
    os.getenv("RUN_AWS_KMS_STAGING_TEST") != "1",
    reason="Optional staging AWS KMS integration test (set RUN_AWS_KMS_STAGING_TEST=1)",
)
@pytest.mark.asyncio
async def test_aws_kms_staging_live_roundtrip() -> None:
    provider = AWSKMSKEKProvider(
        key_arn=os.environ["AWS_KMS_KEY_ARN"],
        region_name=os.environ["AWS_REGION"],
    )
    info = await provider.avalidate_connection()
    assert info["key_state"] == "Enabled"
    aad = build_wrapping_aad(uuid4(), uuid4(), "gemini", 1, 1)
    dek, enc, nonce, tag = await provider.agenerate_data_key(aad, 1)
    unwrapped = await provider.aunwrap_dek(enc, nonce, tag, aad, 1)
    assert unwrapped == dek
