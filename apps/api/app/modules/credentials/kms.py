"""Key Encryption Key (KEK) Provider and Cloud KMS Abstraction."""

import asyncio
import hashlib
import hmac
import logging
import os
import re
import threading
from abc import ABC, abstractmethod
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any, TypeVar, cast
from weakref import WeakKeyDictionary

import boto3
from botocore.config import Config as BotoConfig
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    ConnectTimeoutError,
    EndpointConnectionError,
    NoCredentialsError,
    PartialCredentialsError,
    ReadTimeoutError,
)
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from app.modules.credentials.errors import (
    VaultConfigurationError,
    VaultKeyError,
    VaultKMSUnavailableError,
    VaultTamperError,
)

if TYPE_CHECKING:
    from app.core.config import Settings

logger = logging.getLogger("ragbait.vault.kms")
_T = TypeVar("_T")

# Distinct non-12-byte envelope marker stored in dek_nonce for AWS KMS-wrapped DEKs
# so AWS KMS ciphertexts are never silently reinterpreted as local AES-GCM envelopes.
AWS_KMS_DEK_NONCE_MARKER: bytes = b"kms:aws:v1"

_AWS_KMS_KEY_ARN_RE = re.compile(
    r"^arn:aws[a-z-]*:kms:(?P<region>[a-z0-9-]+):(?P<account>[0-9]{12}):key/(?P<key_id>[A-Za-z0-9-]+)$"
)
_WRAPPING_AAD_RE = re.compile(
    r"^wrap:owner:(?P<owner_id>[^:]+):cred:(?P<credential_id>[^:]+):prov:(?P<provider_id>[^:]+)"
    r":kek_v:(?P<kek_version>[^:]+):ctx_v:(?P<ctx_version>[^:]+)$"
)
_KMS_STATE_LOCK = threading.Lock()
_KMS_EXECUTOR: ThreadPoolExecutor | None = None
_KMS_CLIENT_CACHE: dict[tuple[str, str | None, float, int], Any] = {}


def _get_kms_executor(max_concurrency: int) -> ThreadPoolExecutor:
    """Return a shared bounded ThreadPoolExecutor for non-blocking KMS calls."""
    global _KMS_EXECUTOR
    with _KMS_STATE_LOCK:
        if _KMS_EXECUTOR is None:
            _KMS_EXECUTOR = ThreadPoolExecutor(
                max_workers=max_concurrency,
                thread_name_prefix="ragbait-aws-kms",
            )
        return _KMS_EXECUTOR


def _get_kms_client(
    region_name: str,
    endpoint_url: str | None,
    timeout_seconds: float,
    max_attempts: int,
) -> Any:
    """Return a cached boto3 KMS client for the configured endpoint/timeouts."""
    cache_key = (region_name, endpoint_url, timeout_seconds, max_attempts)
    with _KMS_STATE_LOCK:
        client = _KMS_CLIENT_CACHE.get(cache_key)
        if client is None:
            boto_config = BotoConfig(
                region_name=region_name,
                connect_timeout=timeout_seconds,
                read_timeout=timeout_seconds,
                retries={"max_attempts": max_attempts, "mode": "standard"},
            )
            client_kwargs: dict[str, Any] = {
                "region_name": region_name,
                "config": boto_config,
            }
            if endpoint_url:
                client_kwargs["endpoint_url"] = endpoint_url
            client = boto3.client("kms", **client_kwargs)
            _KMS_CLIENT_CACHE[cache_key] = client
        return client


def _zero_bytearray(buf: bytearray) -> None:
    """Best-effort overwrite of mutable key material buffer in memory."""
    for i in range(len(buf)):
        buf[i] = 0


def build_kms_encryption_context(wrapping_aad: bytes, kek_version: int) -> dict[str, str]:
    """Build non-PII AWS KMS EncryptionContext deterministically from wrapping AAD.

    Because AWS KMS EncryptionContext keys/values can appear in AWS CloudTrail logs,
    only opaque identifiers (UUIDs, provider slugs, versions) and SHA-256 digests are included.
    """
    aad_digest = hashlib.sha256(wrapping_aad).hexdigest()
    context: dict[str, str] = {
        "application": "ragbait-vault",
        "aad_sha256": aad_digest,
        "kek_version": str(kek_version),
    }
    try:
        decoded = wrapping_aad.decode("utf-8")
    except UnicodeDecodeError:
        return context

    match = _WRAPPING_AAD_RE.match(decoded)
    if match:
        context["owner_id"] = match.group("owner_id")
        context["credential_id"] = match.group("credential_id")
        context["provider_id"] = match.group("provider_id")
        context["wrapping_context_version"] = match.group("ctx_version")
    return context


class KEKProvider(ABC):
    """Abstract interface for Key Encryption Key (KEK) management.

    Supports replaceable implementations: Local HKDF-derived KEK for development/tests,
    and AWS KMS customer-managed envelope encryption for production deployments.
    """

    provider_name: str = "abstract"

    @property
    def key_identifier(self) -> str:
        """Stable non-secret identifier for the active KEK backend."""
        return self.provider_name

    @abstractmethod
    def wrap_dek(
        self,
        dek: bytes,
        wrapping_aad: bytes,
        kek_version: int,
    ) -> tuple[bytes, bytes, bytes]:
        """Wrap an ephemeral DEK with the master KEK.

        Returns:
            tuple of (encrypted_dek, dek_nonce, dek_auth_tag)
        """
        ...

    @abstractmethod
    def unwrap_dek(
        self,
        encrypted_dek: bytes,
        dek_nonce: bytes,
        dek_auth_tag: bytes,
        wrapping_aad: bytes,
        kek_version: int,
    ) -> bytes:
        """Unwrap an encrypted DEK using the master KEK.

        Returns:
            Raw 256-bit DEK
        """
        ...

    def generate_data_key(
        self,
        wrapping_aad: bytes,
        kek_version: int,
    ) -> tuple[bytes, bytes, bytes, bytes]:
        """Generate a fresh 256-bit DEK and return (plaintext_dek, encrypted_dek, nonce, tag)."""
        dek = os.urandom(32)
        encrypted_dek, dek_nonce, dek_auth_tag = self.wrap_dek(dek, wrapping_aad, kek_version)
        return dek, encrypted_dek, dek_nonce, dek_auth_tag

    def validate_connection(self) -> dict[str, str]:
        """Verify provider configuration and remote KMS reachability when applicable."""
        return {"provider": self.provider_name, "status": "ok"}

    async def agenerate_data_key(
        self,
        wrapping_aad: bytes,
        kek_version: int,
    ) -> tuple[bytes, bytes, bytes, bytes]:
        """Non-blocking async data key generation."""
        return self.generate_data_key(wrapping_aad, kek_version)

    async def awrap_dek(
        self,
        dek: bytes,
        wrapping_aad: bytes,
        kek_version: int,
    ) -> tuple[bytes, bytes, bytes]:
        """Non-blocking async DEK wrap."""
        return self.wrap_dek(dek, wrapping_aad, kek_version)

    async def aunwrap_dek(
        self,
        encrypted_dek: bytes,
        dek_nonce: bytes,
        dek_auth_tag: bytes,
        wrapping_aad: bytes,
        kek_version: int,
    ) -> bytes:
        """Non-blocking async DEK unwrap."""
        return self.unwrap_dek(encrypted_dek, dek_nonce, dek_auth_tag, wrapping_aad, kek_version)

    async def avalidate_connection(self) -> dict[str, str]:
        """Non-blocking async provider readiness validation."""
        return self.validate_connection()


class LocalHKDFKEKProvider(KEKProvider):
    """Local development KEK provider using HKDF-SHA256 and authenticated AES-256-GCM.

    Derives a distinct 256-bit KEK per KEK version from the master secret and
    authenticates the wrapped DEK with its own fresh 96-bit nonce, 128-bit tag, and wrapping AAD.
    Strictly prohibited in production.
    """

    provider_name: str = "local_hkdf"
    SALT: bytes = b"ragbait-m2-vault-salt"

    def __init__(self, master_key: str, allow_in_production: bool = False):
        from app.core.config import settings

        if settings.ENVIRONMENT == "production" and not allow_in_production:
            raise VaultConfigurationError(
                "LocalHKDFKEKProvider is strictly prohibited in production. "
                "A production Cloud KMS provider (e.g. Google Cloud KMS or AWS KMS) must be used.",
                code="LOCAL_KMS_IN_PRODUCTION",
            )

        master_bytes = master_key.strip().encode("utf-8")
        if len(master_bytes) < 32:
            raise VaultConfigurationError(
                f"VAULT_MASTER_KEY must contain at least 32 bytes, got {len(master_bytes)}",
                code="INVALID_MASTER_KEY",
            )
        self._master_key_bytes: bytes = master_bytes

    def _derive_kek(self, kek_version: int) -> bytes:
        """Derive an authenticated 256-bit KEK for a specific KEK version."""
        if kek_version < 1:
            raise VaultKeyError(
                f"Invalid KEK version: {kek_version}. Version must be >= 1",
                code="INVALID_KEY_VERSION",
            )
        info = f"ragbait-m2-vault-kek-v{kek_version}".encode()
        hkdf = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=self.SALT,
            info=info,
        )
        return hkdf.derive(self._master_key_bytes)

    def wrap_dek(
        self,
        dek: bytes,
        wrapping_aad: bytes,
        kek_version: int,
    ) -> tuple[bytes, bytes, bytes]:
        """Wrap an ephemeral 256-bit DEK using AES-256-GCM bound to wrapping context AAD."""
        if len(dek) != 32:
            raise VaultKeyError(
                f"DEK must be exactly 32 bytes (256 bits), got {len(dek)}",
                code="INVALID_DEK_LENGTH",
            )

        kek = self._derive_kek(kek_version)
        dek_nonce = os.urandom(12)  # 96-bit fresh nonce
        aesgcm = AESGCM(kek)
        wrapped = aesgcm.encrypt(dek_nonce, dek, wrapping_aad)

        # In AESGCM, the 16-byte authentication tag is appended to the ciphertext
        encrypted_dek = wrapped[:-16]
        dek_auth_tag = wrapped[-16:]

        return encrypted_dek, dek_nonce, dek_auth_tag

    def unwrap_dek(
        self,
        encrypted_dek: bytes,
        dek_nonce: bytes,
        dek_auth_tag: bytes,
        wrapping_aad: bytes,
        kek_version: int,
    ) -> bytes:
        """Unwrap an encrypted DEK, verifying the GCM tag and wrapping context AAD."""
        if dek_nonce == AWS_KMS_DEK_NONCE_MARKER:
            raise VaultTamperError(
                "Credential DEK was wrapped by AWS KMS and cannot be unwrapped by LocalHKDFKEKProvider",
                code="INCOMPATIBLE_KEK_PROVIDER",
            )
        if len(encrypted_dek) != 32:
            raise VaultTamperError(
                f"Encrypted DEK must be 32 bytes, got {len(encrypted_dek)}",
                code="CORRUPT_ENCRYPTED_DEK",
            )
        if len(dek_nonce) != 12:
            raise VaultTamperError(
                f"DEK nonce must be 12 bytes, got {len(dek_nonce)}",
                code="CORRUPT_DEK_NONCE",
            )
        if len(dek_auth_tag) != 16:
            raise VaultTamperError(
                f"DEK auth tag must be 16 bytes, got {len(dek_auth_tag)}",
                code="CORRUPT_DEK_AUTH_TAG",
            )

        kek = self._derive_kek(kek_version)
        aesgcm = AESGCM(kek)
        wrapped = encrypted_dek + dek_auth_tag

        try:
            return aesgcm.decrypt(dek_nonce, wrapped, wrapping_aad)
        except InvalidTag as err:
            raise VaultTamperError(
                "DEK authentication failed: auth tag or wrapping AAD invalid",
                code="DEK_TAMPER_DETECTED",
            ) from err


class AWSKMSKEKProvider(KEKProvider):
    """Production AWS KMS KEK provider using envelope encryption with customer-managed CMKs.

    - GenerateDataKey creates 256-bit DEKs inside KMS bound to non-PII EncryptionContext.
    - Encrypt / Decrypt wrap & unwrap DEKs with explicit KeyId + EncryptionContext checks.
    - Synchronous boto3 operations execute in a bounded thread pool + async semaphore so the
      FastAPI event loop is never blocked and thread growth remains strictly capped.
    """

    provider_name: str = "aws_kms"

    def __init__(
        self,
        key_arn: str,
        region_name: str,
        endpoint_url: str | None = None,
        timeout_seconds: float = 5.0,
        max_attempts: int = 2,
        max_concurrency: int = 16,
        kms_client: Any = None,
    ) -> None:
        normalized_arn = key_arn.strip()
        normalized_region = region_name.strip()

        if not normalized_region:
            raise VaultConfigurationError(
                "AWS_REGION must be configured for AWSKMSKEKProvider",
                code="KMS_REGION_REQUIRED",
            )
        if not normalized_arn:
            raise VaultConfigurationError(
                "AWS_KMS_KEY_ARN must be configured for AWSKMSKEKProvider",
                code="KMS_KEY_ARN_REQUIRED",
            )

        arn_match = _AWS_KMS_KEY_ARN_RE.match(normalized_arn)
        if not arn_match:
            raise VaultConfigurationError(
                "AWS_KMS_KEY_ARN must be a valid explicit AWS KMS key ARN",
                code="KMS_INVALID_KEY_ARN",
            )
        arn_region = arn_match.group("region")
        if arn_region != normalized_region:
            raise VaultConfigurationError(
                f"AWS_REGION '{normalized_region}' does not match AWS_KMS_KEY_ARN region '{arn_region}'",
                code="KMS_REGION_MISMATCH",
            )
        if timeout_seconds <= 0:
            raise VaultConfigurationError(
                "AWS_KMS_TIMEOUT_SECONDS must be positive",
                code="KMS_INVALID_TIMEOUT",
            )
        if max_concurrency < 1:
            raise VaultConfigurationError(
                "AWS_KMS_MAX_CONCURRENCY must be >= 1",
                code="KMS_INVALID_CONCURRENCY",
            )

        self._key_arn = normalized_arn
        self._region_name = normalized_region
        self._key_binding_tag = hashlib.sha256(f"aws_kms:{self._key_arn}".encode()).digest()
        self._max_concurrency = max_concurrency
        self._timeout_seconds = timeout_seconds
        self._loop_semaphores: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
            WeakKeyDictionary()
        )
        self._executor = _get_kms_executor(max_concurrency)

        if kms_client is not None:
            self._client = kms_client
        else:
            clean_endpoint = endpoint_url.strip() if endpoint_url and endpoint_url.strip() else None
            self._client = _get_kms_client(
                region_name=normalized_region,
                endpoint_url=clean_endpoint,
                timeout_seconds=timeout_seconds,
                max_attempts=max_attempts,
            )

    @property
    def key_identifier(self) -> str:
        """Return configured KMS key ARN."""
        return self._key_arn

    @classmethod
    def from_settings(cls, app_settings: "Settings") -> "AWSKMSKEKProvider":
        """Construct AWSKMSKEKProvider from validated application Settings."""
        return cls(
            key_arn=app_settings.AWS_KMS_KEY_ARN,
            region_name=app_settings.AWS_REGION,
            endpoint_url=app_settings.AWS_KMS_ENDPOINT_URL or None,
            timeout_seconds=app_settings.AWS_KMS_TIMEOUT_SECONDS,
            max_attempts=app_settings.AWS_KMS_MAX_ATTEMPTS,
            max_concurrency=app_settings.AWS_KMS_MAX_CONCURRENCY,
        )

    def _get_loop_semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        sem = self._loop_semaphores.get(loop)
        if sem is None:
            sem = asyncio.Semaphore(self._max_concurrency)
            self._loop_semaphores[loop] = sem
        return sem

    def _translate_boto_error(
        self, err: Exception, operation: str
    ) -> VaultConfigurationError | VaultKeyError | VaultKMSUnavailableError | VaultTamperError:
        """Map AWS SDK errors into sanitized Vault domain exceptions without leaking secrets."""
        if isinstance(err, (NoCredentialsError, PartialCredentialsError)):
            logger.error("AWS KMS authentication credentials unavailable during %s", operation)
            return VaultConfigurationError(
                "AWS KMS credentials are not configured or incomplete",
                code="KMS_AUTH_FAILED",
            )
        if isinstance(
            err, (ConnectTimeoutError, ReadTimeoutError, EndpointConnectionError, ConnectionError)
        ):
            logger.warning(
                "AWS KMS network/endpoint error during %s: %s", operation, type(err).__name__
            )
            return VaultKMSUnavailableError(
                f"Cloud KMS unreachable during {operation}",
                code="KMS_UNAVAILABLE",
            )
        if isinstance(err, ClientError):
            error_info = err.response.get("Error", {})
            aws_code = str(error_info.get("Code", "Unknown"))
            if aws_code in (
                "ThrottlingException",
                "RequestLimitExceeded",
                "ProvisionedThroughputExceededException",
            ):
                logger.warning("AWS KMS throttled request during %s (%s)", operation, aws_code)
                return VaultKMSUnavailableError(
                    "Cloud KMS rate limit exceeded; retry shortly",
                    code="KMS_THROTTLED",
                )
            if aws_code in ("KMSInternalException", "DependencyTimeoutException"):
                logger.warning("AWS KMS internal outage during %s (%s)", operation, aws_code)
                return VaultKMSUnavailableError(
                    "Cloud KMS service temporarily unavailable",
                    code="KMS_UNAVAILABLE",
                )
            if aws_code in (
                "AccessDeniedException",
                "UnauthorizedOperation",
                "UnrecognizedClientException",
                "InvalidSignatureException",
                "ExpiredTokenException",
            ):
                logger.error(
                    "AWS KMS authorization/auth failure during %s (%s)", operation, aws_code
                )
                return VaultConfigurationError(
                    f"AWS KMS access or authentication denied ({aws_code})",
                    code="KMS_ACCESS_DENIED",
                )
            if aws_code in (
                "DisabledException",
                "KMSInvalidStateException",
                "KeyUnavailableException",
            ):
                logger.error(
                    "AWS KMS key disabled or invalid state during %s (%s)", operation, aws_code
                )
                return VaultKeyError(
                    f"Configured AWS KMS key is disabled or in invalid state ({aws_code})",
                    code="KMS_KEY_DISABLED",
                )
            if aws_code in ("NotFoundException", "InvalidArnException", "InvalidKeyUsageException"):
                logger.error(
                    "AWS KMS invalid key configuration during %s (%s)", operation, aws_code
                )
                return VaultConfigurationError(
                    f"Configured AWS KMS key ARN is invalid or not found ({aws_code})",
                    code="KMS_INVALID_KEY_ARN",
                )
            if aws_code == "IncorrectKeyException":
                logger.warning("AWS KMS wrong key ARN rejected during %s", operation)
                return VaultKeyError(
                    "Credential DEK does not match configured AWS KMS key ARN",
                    code="KMS_WRONG_KEY_ARN",
                )
            if aws_code == "InvalidCiphertextException":
                logger.warning(
                    "AWS KMS ciphertext or EncryptionContext mismatch during %s", operation
                )
                return VaultTamperError(
                    "AWS KMS decryption failed: ciphertext or encryption context mismatch",
                    code="DEK_TAMPER_DETECTED",
                )
            logger.error("Unhandled AWS KMS client error during %s (%s)", operation, aws_code)
            return VaultKMSUnavailableError(
                f"Cloud KMS error during {operation} ({aws_code})",
                code="KMS_ERROR",
            )
        if isinstance(err, BotoCoreError):
            logger.warning("AWS SDK error during %s: %s", operation, type(err).__name__)
            return VaultKMSUnavailableError(
                f"Cloud KMS transport error during {operation}",
                code="KMS_UNAVAILABLE",
            )
        logger.error("Unexpected KMS failure during %s: %s", operation, type(err).__name__)
        return VaultKMSUnavailableError(
            f"Unexpected Cloud KMS failure during {operation}",
            code="KMS_UNAVAILABLE",
        )

    def _run_sync(self, operation: str, fn: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except Exception as err:
            raise self._translate_boto_error(err, operation) from err

    async def _run_async(self, fn: Callable[..., _T], *args: Any, **kwargs: Any) -> _T:
        sem = self._get_loop_semaphore()
        loop = asyncio.get_running_loop()
        async with sem:
            return cast(_T, await loop.run_in_executor(self._executor, lambda: fn(*args, **kwargs)))

    def generate_data_key(
        self,
        wrapping_aad: bytes,
        kek_version: int,
    ) -> tuple[bytes, bytes, bytes, bytes]:
        """Call AWS KMS GenerateDataKey for a fresh 256-bit DEK and its CiphertextBlob."""
        if kek_version < 1:
            raise VaultKeyError(
                f"Invalid KEK version: {kek_version}. Version must be >= 1",
                code="INVALID_KEY_VERSION",
            )
        context = build_kms_encryption_context(wrapping_aad, kek_version)
        response = self._run_sync(
            "generate_data_key",
            self._client.generate_data_key,
            KeyId=self._key_arn,
            KeySpec="AES_256",
            EncryptionContext=context,
        )
        plaintext = response.get("Plaintext")
        ciphertext_blob = response.get("CiphertextBlob")
        returned_key_id = response.get("KeyId")
        if returned_key_id and returned_key_id != self._key_arn:
            raise VaultKeyError(
                "AWS KMS returned unexpected KeyId for GenerateDataKey",
                code="KMS_WRONG_KEY_ARN",
            )
        if not isinstance(plaintext, (bytes, bytearray)) or len(plaintext) != 32:
            raise VaultKMSUnavailableError(
                "AWS KMS GenerateDataKey returned invalid plaintext DEK length",
                code="INVALID_DEK_LENGTH",
            )
        if not isinstance(ciphertext_blob, (bytes, bytearray)) or not ciphertext_blob:
            raise VaultKMSUnavailableError(
                "AWS KMS GenerateDataKey returned empty ciphertext blob",
                code="CORRUPT_ENCRYPTED_DEK",
            )
        dek_buf = bytearray(plaintext)
        try:
            dek_bytes = bytes(dek_buf)
            return (
                dek_bytes,
                bytes(ciphertext_blob),
                AWS_KMS_DEK_NONCE_MARKER,
                self._key_binding_tag,
            )
        finally:
            _zero_bytearray(dek_buf)

    def wrap_dek(
        self,
        dek: bytes,
        wrapping_aad: bytes,
        kek_version: int,
    ) -> tuple[bytes, bytes, bytes]:
        """Wrap/re-encrypt an existing 256-bit DEK under the active AWS KMS key + context."""
        if len(dek) != 32:
            raise VaultKeyError(
                f"DEK must be exactly 32 bytes (256 bits), got {len(dek)}",
                code="INVALID_DEK_LENGTH",
            )
        if kek_version < 1:
            raise VaultKeyError(
                f"Invalid KEK version: {kek_version}. Version must be >= 1",
                code="INVALID_KEY_VERSION",
            )
        context = build_kms_encryption_context(wrapping_aad, kek_version)
        response = self._run_sync(
            "encrypt",
            self._client.encrypt,
            KeyId=self._key_arn,
            Plaintext=dek,
            EncryptionContext=context,
        )
        ciphertext_blob = response.get("CiphertextBlob")
        returned_key_id = response.get("KeyId")
        if returned_key_id and returned_key_id != self._key_arn:
            raise VaultKeyError(
                "AWS KMS returned unexpected KeyId during Encrypt",
                code="KMS_WRONG_KEY_ARN",
            )
        if not isinstance(ciphertext_blob, (bytes, bytearray)) or not ciphertext_blob:
            raise VaultKMSUnavailableError(
                "AWS KMS Encrypt returned empty ciphertext blob",
                code="CORRUPT_ENCRYPTED_DEK",
            )
        return bytes(ciphertext_blob), AWS_KMS_DEK_NONCE_MARKER, self._key_binding_tag

    def unwrap_dek(
        self,
        encrypted_dek: bytes,
        dek_nonce: bytes,
        dek_auth_tag: bytes,
        wrapping_aad: bytes,
        kek_version: int,
    ) -> bytes:
        """Unwrap an AWS KMS CiphertextBlob after validating envelope markers and context."""
        if kek_version < 1:
            raise VaultKeyError(
                f"Invalid KEK version: {kek_version}. Version must be >= 1",
                code="INVALID_KEY_VERSION",
            )
        if dek_nonce != AWS_KMS_DEK_NONCE_MARKER:
            if len(dek_nonce) == 12 and len(dek_auth_tag) == 16 and len(encrypted_dek) == 32:
                raise VaultTamperError(
                    "Credential DEK was wrapped using local_hkdf format and requires explicit "
                    "migration/rewrap before decryption with AWS KMS",
                    code="INCOMPATIBLE_KEK_PROVIDER",
                )
            raise VaultTamperError(
                "Invalid AWS KMS DEK envelope marker",
                code="CORRUPT_DEK_NONCE",
            )
        if not encrypted_dek:
            raise VaultTamperError(
                "Encrypted DEK cannot be empty",
                code="CORRUPT_ENCRYPTED_DEK",
            )
        if len(dek_auth_tag) != 32:
            raise VaultTamperError(
                "Invalid AWS KMS DEK key binding tag length",
                code="CORRUPT_DEK_AUTH_TAG",
            )
        if not hmac.compare_digest(dek_auth_tag, self._key_binding_tag):
            raise VaultKeyError(
                "Encrypted DEK key binding does not match configured AWS KMS key ARN",
                code="KMS_WRONG_KEY_ARN",
            )

        context = build_kms_encryption_context(wrapping_aad, kek_version)
        response = self._run_sync(
            "decrypt",
            self._client.decrypt,
            KeyId=self._key_arn,
            CiphertextBlob=encrypted_dek,
            EncryptionContext=context,
        )
        returned_key_id = response.get("KeyId")
        if returned_key_id and returned_key_id != self._key_arn:
            raise VaultKeyError(
                "AWS KMS Decrypt KeyId mismatch",
                code="KMS_WRONG_KEY_ARN",
            )
        plaintext = response.get("Plaintext")
        if not isinstance(plaintext, (bytes, bytearray)) or len(plaintext) != 32:
            raise VaultTamperError(
                "AWS KMS Decrypt returned invalid DEK length",
                code="CORRUPT_ENCRYPTED_DEK",
            )
        return bytes(plaintext)

    def validate_connection(self) -> dict[str, str]:
        """Verify KMS key accessibility, state, and key usage via DescribeKey."""
        response = self._run_sync(
            "describe_key",
            self._client.describe_key,
            KeyId=self._key_arn,
        )
        meta = response.get("KeyMetadata") or {}
        key_state = str(meta.get("KeyState", "Unknown"))
        key_usage = str(meta.get("KeyUsage", "Unknown"))
        if key_state != "Enabled":
            raise VaultKeyError(
                f"Configured AWS KMS key is not enabled (KeyState={key_state})",
                code="KMS_KEY_DISABLED",
            )
        if key_usage != "ENCRYPT_DECRYPT":
            raise VaultConfigurationError(
                f"Configured AWS KMS key must have ENCRYPT_DECRYPT usage (got {key_usage})",
                code="KMS_INVALID_KEY_USAGE",
            )
        return {
            "provider": self.provider_name,
            "key_state": key_state,
            "key_usage": key_usage,
        }

    async def agenerate_data_key(
        self,
        wrapping_aad: bytes,
        kek_version: int,
    ) -> tuple[bytes, bytes, bytes, bytes]:
        return await self._run_async(self.generate_data_key, wrapping_aad, kek_version)

    async def awrap_dek(
        self,
        dek: bytes,
        wrapping_aad: bytes,
        kek_version: int,
    ) -> tuple[bytes, bytes, bytes]:
        return await self._run_async(self.wrap_dek, dek, wrapping_aad, kek_version)

    async def aunwrap_dek(
        self,
        encrypted_dek: bytes,
        dek_nonce: bytes,
        dek_auth_tag: bytes,
        wrapping_aad: bytes,
        kek_version: int,
    ) -> bytes:
        return await self._run_async(
            self.unwrap_dek,
            encrypted_dek,
            dek_nonce,
            dek_auth_tag,
            wrapping_aad,
            kek_version,
        )

    async def avalidate_connection(self) -> dict[str, str]:
        return await self._run_async(self.validate_connection)

    def close(self) -> None:
        """Close method preserved as no-op for shared bounded executor."""
        return None


def get_kek_provider(app_settings: "Settings | None" = None) -> KEKProvider:
    """Resolve the active KEKProvider from application configuration.

    Fails closed in production if KMS_TYPE is local_hkdf, unknown, or misconfigured.
    """
    if app_settings is None:
        from app.core.config import settings as current_settings

        cfg = current_settings
    else:
        cfg = app_settings

    kms_type = cfg.KMS_TYPE
    if cfg.ENVIRONMENT == "production":
        if kms_type == "local_hkdf":
            raise VaultConfigurationError(
                "LocalHKDFKEKProvider is strictly prohibited in production. "
                "Configure KMS_TYPE='aws_kms' with AWS_REGION and AWS_KMS_KEY_ARN.",
                code="LOCAL_KMS_IN_PRODUCTION",
            )
        if kms_type in ("aws_kms", "cloud_kms"):
            return AWSKMSKEKProvider.from_settings(cfg)
        raise VaultConfigurationError(
            f"Unsupported KMS provider '{kms_type}' in production",
            code="UNKNOWN_KMS_PROVIDER",
        )

    if kms_type == "local_hkdf":
        return LocalHKDFKEKProvider(cfg.VAULT_MASTER_KEY)
    if kms_type in ("aws_kms", "cloud_kms"):
        return AWSKMSKEKProvider.from_settings(cfg)
    raise VaultConfigurationError(
        f"Unsupported KMS provider '{kms_type}'",
        code="UNKNOWN_KMS_PROVIDER",
    )
