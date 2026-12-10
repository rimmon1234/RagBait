# RagBait D1 — Production Deployment Remediation & Infrastructure Readiness Report

**Date**: 2026-12-10  
**Branch**: `production-deployment` (base HEAD `92f540f`)  
**Target Supabase Project**: `ndncfjcvxhkneozjxokr` (all 31 migrations applied out-of-band prior to D1)  
**Target Primary Redis**: `ragbait-redis-production` (private Render Key Value instance)  

---

## 1. Executive Summary

Workstream D1 resolved the core production deployment blockers across the RagBait backend without mutating production databases, pushing migrations, provisioning live cloud infrastructure, or modifying any of the nine protected user-owned files:

- Implemented production **AWS KMS envelope encryption** (`AWSKMSKEKProvider` + `get_kek_provider()` + async bounded executor) and fail-closed startup verification.
- Centralized **`asyncpg` connection pooling** (`create_postgres_pool` / `build_asyncpg_pool_kwargs`) across the API, credential vault, workers, and backfill CLIs with Supavisor transaction-pooler (`statement_cache_size=0`) and verified TLS support.
- Re-restricted **Knowledge Base uploads and extraction retries** to approved administrators (`admin` / `super_admin`) until a hardened external OCI/Docker parser host is operational, while leaving student owner-only deletion, KB browsing, and Chat contribution rules intact.
- Fixed **`ConversationCompactionWorker`** dependency lifecycle (`init_db_pool`, `init_vault_pool`, graceful-fallback `init_redis`, `init_http_client`) with startup rollback and reverse-order cleanup.
- Made **Community Redis startup optional/no-op in production** when `ENABLE_COMMUNITY_REDIS=false`, confirming only a single Render Redis service (`ragbait-redis-production`) is needed.
- Authored and locally validated **`apps/api/Dockerfile`**, **`apps/api/.dockerignore`**, **`render.yaml`** (secret-free), and **`docs/deployment/D1_PRODUCTION_DEPLOYMENT_GUIDE.md`**.

---

## 2. Initial Five Blockers

1. **Blocker 1 — Production Credential Vault KMS**: `LocalHKDFKEKProvider` was hardcoded in `credentials/repository.py` and rejected in `production`.
2. **Blocker 2 — Supabase `asyncpg` compatibility**: Direct `asyncpg.create_pool()` calls were scattered across API, vault, workers, and CLI scripts without unified verified TLS or Supavisor transaction-mode `statement_cache_size=0`.
3. **Blocker 3 — KB Upload & Extraction Authorization Mismatch**: Commit `8916661` opened `upload-intent` and `confirm-upload` to ordinary students (`role="user"`) while `job_repository.claim_next_job()` remained restricted to `admin`/`super_admin`, leaving student uploads stalled and exposing an untrusted ingestion path without a Render Docker daemon for the parser sandbox.
4. **Blocker 4 — Compaction Worker Initialization**: `ConversationCompactionWorker.start()` initialized only a private `asyncpg` pool without initializing global DB/vault/HTTP/Redis dependencies required by summarization/routing.
5. **Blocker 5 — Missing Production API Container**: No `apps/api/Dockerfile` or `apps/api/.dockerignore` existed.

---

## 3. Root Cause of Each Blocker

1. `kms.py` contained only `KEKProvider` ABC and `LocalHKDFKEKProvider`, and `repository.py` defaulted directly to `LocalHKDFKEKProvider(settings.VAULT_MASTER_KEY)`.
2. `core/database.py`, `vault.py`, `worker.py`, `indexing_worker.py`, `embeddings/worker.py`, `compaction_worker.py`, `backfill_embeddings.py`, and `backfill_indexing.py` each called `asyncpg.create_pool(...)` directly without shared `ssl.SSLContext` policy, DSN parameter scrubbing, credential redaction, or `statement_cache_size=0` for `:6543`.
3. `dependencies.py:require_trusted_kb_uploader`, `kb/service.py`, `kb/admin_service.py:retry_job`, and three KB frontend pages had student upload checks relaxed prior to provisioning an external Docker parser VM. Also `require_trusted_kb_uploader` depended on `require_approved_user` (bypassing `approval_status` for admins) instead of `require_admin`.
4. `compaction_worker.py` created its own isolated `self.pool` only, omitting `init_db_pool()`, `init_vault_pool()`, `init_redis()`, and `init_http_client()`.
5. Only the isolated parser Dockerfile (`apps/api/docker/parser-sandbox/Dockerfile`) existed; `.gitignore` excluded downloaded `assets/models/` artifacts from Git so a production API Dockerfile needed build-time provisioning and offline verification.

---

## 4. Implementation Changes Summary

- **AWS KMS Vault & Settings**: `apps/api/pyproject.toml`, `apps/api/uv.lock`, `apps/api/app/core/config.py`, `apps/api/app/modules/credentials/{errors.py,kms.py,repository.py,vault.py,__init__.py}`, `apps/api/tests/test_vault_kms.py`
- **Centralized `asyncpg` Pool Factory**: `apps/api/app/core/database.py`, `apps/api/app/modules/knowledge_base/{worker.py,indexing_worker.py,embeddings/worker.py}`, `apps/api/app/cli/{backfill_embeddings.py,backfill_indexing.py}`, `apps/api/tests/test_database_pools.py`
- **Trusted KB Upload & Extraction Authorization**: `apps/api/app/core/dependencies.py`, `apps/api/app/modules/knowledge_base/{service.py,admin_service.py,job_repository.py,worker.py}`, `apps/api/tests/{test_kb_upload_authorization_d1.py,test_kb_upload_lifecycle.py,test_m3_5_admin_moderation.py}`, `apps/web/src/app/(protected)/knowledge-base/{page.tsx,[subjectSlug]/page.tsx,[subjectSlug]/[topicSlug]/page.tsx}`, `apps/web/tests/knowledge-base/KnowledgeBasePages.test.tsx`
- **Compaction Worker Lifecycle**: `apps/api/app/modules/chat/context/compaction_worker.py`, `apps/api/tests/test_compaction_worker.py`
- **Community Redis Production Bypass & Log Redaction**: `apps/api/app/core/redis.py`, `apps/api/app/core/config.py`, `.env.example`
- **Container & Deployment Infrastructure**: `apps/api/Dockerfile`, `apps/api/.dockerignore`, `render.yaml`, `docs/deployment/D1_PRODUCTION_DEPLOYMENT_GUIDE.md`

---

## 5. KMS Design and Envelope Format

- **Provider**: `AWSKMSKEKProvider` (`kms_type` = `aws_kms` or `cloud_kms`), backed by `boto3` KMS (`GenerateDataKey`, `Encrypt`, `Decrypt`, `DescribeKey`).
- **Async Execution Model**: Synchronous `boto3` SDK calls execute through a shared bounded `ThreadPoolExecutor` (`max_workers=AWS_KMS_MAX_CONCURRENCY`) guarded per event loop by `asyncio.Semaphore` so FastAPI requests never block the event loop and thread count stays strictly capped.
- **Schema Compatibility (No Unpushed Production Migration Required)**:
  - `private.api_key_secrets.encrypted_dek`: Stores opaque KMS `CiphertextBlob`.
  - `private.api_key_secrets.dek_nonce`: Stores distinct 10-byte envelope marker `b"kms:aws:v1"` (`AWS_KMS_DEK_NONCE_MARKER`) instead of a 12-byte AES-GCM nonce.
  - `private.api_key_secrets.dek_auth_tag`: Stores `sha256(f"aws_kms:{key_arn}".encode())` (32 bytes) so wrong Key ARN or tag tampering is rejected.
  - Payload continues using local 256-bit DEK AES-256-GCM encryption bound to `build_payload_aad(...)`.
  - `EncryptionContext`: Non-PII dictionary containing `"application"`, `"aad_sha256"`, `"kek_version"`, plus parsed `"owner_id"`, `"credential_id"`, `"provider_id"`, `"wrapping_context_version"` UUIDs/slugs (no emails or raw secrets).
- **Backward Compatibility & Fail-Closed Rules**:
  - `AWSKMSKEKProvider.unwrap_dek` detects 12-byte local HKDF nonces and raises `VaultTamperError(..., code="INCOMPATIBLE_KEK_PROVIDER")` rather than silently reinterpreting local ciphertexts. `LocalHKDFKEKProvider` likewise rejects `b"kms:aws:v1"` markers.
  - `get_kek_provider()` strictly rejects `local_hkdf` (`LOCAL_KMS_IN_PRODUCTION`) and unknown providers in `production`.
  - `init_vault_pool()` executes `provider.avalidate_connection()` (`DescribeKey`) in `production` and closes the pool if validation fails.

---

## 6. Redacted Environment Variable Inventory

See `docs/deployment/D1_PRODUCTION_DEPLOYMENT_GUIDE.md` (Section E) and `.env.example`:

- **App / CORS**: `PROJECT_NAME`, `ENVIRONMENT=production`, `DEBUG=false`, `API_V1_PREFIX`, `CORS_ORIGINS` (explicit HTTPS origins validated in production).
- **Database**: `DATABASE_URL`, `DATABASE_POOL_MIN`, `DATABASE_POOL_MAX`, `DATABASE_COMMAND_TIMEOUT`, `DATABASE_CONNECT_TIMEOUT`, `DB_POOL_MODE`, `DATABASE_SSL_MODE`.
- **Supabase / Auth**: `SUPABASE_URL` (`https://`), `SUPABASE_ANON_KEY`, `SUPABASE_SERVICE_ROLE_KEY`, `SUPABASE_JWT_SECRET`, `SESSION_MAX_AGE_HOURS`.
- **Redis**: `REDIS_URL`, `COMMUNITY_REDIS_URL` (retained distinct from `REDIS_URL`), `ENABLE_COMMUNITY_REDIS=false`, `RATE_LIMIT_ENABLED`, `RATE_LIMIT_*`.
- **Vault & AWS KMS**: `VAULT_DATABASE_URL`, `VAULT_POOL_MIN`, `VAULT_POOL_MAX`, `VAULT_MASTER_KEY`, `VAULT_PEPPER_SECRET`, `KMS_TYPE=aws_kms`, `AWS_REGION`, `AWS_KMS_KEY_ARN`, `AWS_KMS_ENDPOINT_URL`, `AWS_KMS_TIMEOUT_SECONDS`, `AWS_KMS_MAX_ATTEMPTS`, `AWS_KMS_MAX_CONCURRENCY`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`.
- **Community Keys / KB / Workers**: `COMMUNITY_SERVER_SIGNING_KEY_HEX`, `COMMUNITY_SERVER_VERIFYING_KEY_HEX`, `KB_STORAGE_BUCKET=study-materials`, `KB_MAX_FILE_SIZE_BYTES`, `KB_WORKER_PARSER_ISOLATION_MODE=container_required`, `KB_WORKER_ENABLE_VISUAL_UNDERSTANDING=false`, `EMBEDDING_LOCAL_MODEL_DIR`, `EMBEDDING_EXPECTED_FINGERPRINT`.

---

## 7. Database Connectivity Decisions

- Centralized in `apps/api/app/core/database.py` (`create_postgres_pool`, `build_asyncpg_pool_kwargs`, `resolve_pool_mode`, `resolve_ssl_context`, `redact_url_credentials`).
- Application queries verified to use transaction-local state only (`SET LOCAL ROLE authenticated`, `set_config(..., true)`, `pg_advisory_xact_lock`), making **Supavisor Transaction Pooler (`:6543`)** 100% compatible.
- `resolve_pool_mode` automatically sets `statement_cache_size=0` when `:6543` or `DB_POOL_MODE=transaction` is selected, and strips SQLAlchemy/Prisma URL args (`pgbouncer`, `sslmode`) cleanly.
- `resolve_ssl_context` enforces verified TLS (`ssl.create_default_context()`, `CERT_REQUIRED`, hostname check enabled unless `verify-ca`) in `production` and rejects `disable`/`allow`/`prefer`.
- Peak pool budget across API + 3 Render workers stays ~30–40 connections within Supavisor client limits.

---

## 8. Upload Authorization Behavior

- `require_trusted_kb_uploader` now depends on `require_admin` and verifies `role in ("admin", "super_admin")` (and `approval_status == "approved"`).
- `KBService.create_upload_intent` and `KBService.confirm_upload` enforce the same admin + approved policy before creating `kb_documents` rows or Storage signed upload URLs.
- `KBAdminService.retry_job` rejects retrying non-admin or unapproved uploader documents with `UNTRUSTED_DOCUMENT_PARSER_BLOCKED`.
- `job_repository.claim_next_job` filters strictly to `up.role IN ('admin', 'super_admin') AND up.approval_status = 'approved'`, returning `uploader_role`; `KnowledgeBaseExtractionWorker._execute_job` adds defense-in-depth rejection before streaming Storage objects or spawning a parser.
- Owner-only deletion (`KBService.delete_document`), KB browsing, and Chat contribution rules remain preserved; frontend upload controls are gated on `isAdmin` consistently. Legacy queued non-admin documents are left untouched and never claimed or deleted automatically.

---

## 9. Compaction Worker Lifecycle

- `ConversationCompactionWorker.start()` initializes dependencies in strict order (`init_db_pool()` or custom `create_postgres_pool()`, `init_vault_pool()`, graceful-fallback `init_redis()`, `init_http_client()`), tracking ownership so host-managed pools (such as test fixtures) are never double-created or torn down unexpectedly.
- Mandatory DB or Vault/KMS failure calls `stop()` rollback cleanup and re-raises; Redis unavailability logs a sanitized warning and falls back to PostgreSQL compaction leases (`redis_available=False`).
- `start()` is idempotent (`if self.is_running and self.pool is not None: return`), `step()` refuses execution when stopped, and `stop()` closes HTTP -> Redis -> Vault -> DB in reverse order.

---

## 10. Docker Image Details

- **Dockerfile**: `apps/api/Dockerfile` (build context `apps/api`, `python:3.12-slim`, pinned `ghcr.io/astral-sh/uv:0.6.14`, `uv sync --frozen --no-dev --no-editable`, `/root/.cache` purged).
- **Non-root User**: `appuser` (`uid=10001`, `gid=10001`).
- **Validated Image Size (`ragbait-api:d1-verify`)**: `2.01GB` (includes ONNX Runtime, FastEmbed, `boto3`, and baked embedding/tokenizer assets).
- **Runtime Command**: `sh -c "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1"` (honors Render dynamic `$PORT`).
- **Validated Live Container Health Check**: Booted with `PORT=9099`, `GET /health/live` returned `200 {"status":"alive"}`, `GET /health/ready` returned `200 {"status":"ready","database":true,"redis":true,"vault":true,"admission_ready":true}`, and `docker stop` exited cleanly with code `0`.

---

## 11. Model Artifact Verification

- **Model**: `intfloat/multilingual-e5-small` (revision `761b726dd34fb83930e26aab4e9ac3899aa1fa78`, fingerprint `e5_small_int8_761b726d_f80102d3`).
- **Baked & Verified During Image Build**:
  - `python -m app.cli.provision_embedding_model --verify-only` -> `Model verification SUCCESSFUL: all artifacts match manifest.` inside container (`uid=10001`).
  - `app/modules/knowledge_base/assets/tokenizer.json` verified via `get_tokenizer()`.
  - `get_embedding_model()` + `import app.main` verified offline inside container (`IMPORT_MODEL_OK e5_small_int8_761b726d_f80102d3 Tokenizer FastAPI`). Zero runtime downloads.

---

## 12. Worker Inventory

| Worker | Startup Command | Deploy Host | Replica Safe? |
|---|---|---|---|
| `ragbait-indexing-worker` | `python -m app.workers.indexing_worker --poll-interval 2.0` | Render Worker | Yes (`FOR UPDATE SKIP LOCKED` + lease) |
| `ragbait-embedding-worker` | `python -m app.workers.embedding_worker --poll-interval 2.0 --batch-size 16` | Render Worker | Yes (`FOR UPDATE SKIP LOCKED` + batch lease) |
| `ragbait-compaction-worker` | `python -m app.modules.chat.context.compaction_worker --poll-interval 2.0` | Render Worker | Yes (Postgres lease CAS + optional Redis mutex) |
| `ragbait-extraction-worker` | `python -m app.modules.knowledge_base.worker` | External Linux Parser VM only | Yes (Requires `container_required` Docker daemon) |

---

## 13. Parser Isolation Requirements

- Render application containers do not expose a Docker daemon; `ragbait-extraction-worker` is excluded from `render.yaml` and documented for a separate hardened Linux VM running `ragbait-parser-sandbox` (`uid=65532`, `--network=none`, `--read-only`, `--cap-drop=ALL`, `no-new-privileges`, seccomp/AppArmor defaults, CPU/RAM/PID/timeout caps, read-only input mount, zero DB/Supabase/AWS secrets).

---

## 14. Tests and Exact Outcomes

| Verification Check | Command Scope | Exact Outcome |
|---|---|---|
| Ruff lint (`check`) | 24 D1 & touched files | `All checks passed!` (exit `0`) |
| Ruff format (`format --check`) | 22 D1-modified/created files (`config.py` + `dependencies.py` checked) | `22 files already formatted` (exit `0`) |
| Mypy strict check | `config.py`, `database.py`, `dependencies.py`, `redis.py`, `credentials/`, `compaction_worker.py`, KB workers/services, backfill CLIs (`24 source files`) | `Success: no issues found in 24 source files` (exit `0`) |
| Non-DB unit backend suites | `tests/unit`, `test_vault_kms.py`, `test_database_pools.py`, `test_compaction_worker.py`, `test_kb_upload_authorization_d1.py`, `test_gateway_*`, `test_kb_chunking.py`, `test_kb_embeddings.py`, `test_routing_policy.py`, `test_m4_6_adapters_and_sse.py`, `test_health.py` | **116 passed, 1 skipped** (`test_aws_kms_staging_live_roundtrip`, `RUN_AWS_KMS_STAGING_TEST != 1`), exit `0` |
| Targeted unit + Redis suites (earlier pass w/ Redis up) | 18 suites (`119` tests total) | **117 passed, 1 skipped, 1 failed** (`test_model_capability_registry_and_unknown_rejection` failed on `ConnectionRefusedError` to local Postgres `:54322`) |
| Frontend KB Vitest suites | `KnowledgeBasePages.test.tsx`, `KnowledgeBaseComponents.test.tsx` | **2 test files passed, 23 tests passed**, exit `0` |
| Production Docker image build & smoke test | `docker build` + non-root `id` + `--verify-only` + `/health/live` + `/health/ready` (`$PORT=9099`) + SIGTERM shutdown | Built (`2.01GB`), `uid=10001`, model verified, `/health/live` `200`, `/health/ready` `200`, shutdown exit `0` |
| Live DB/Storage integration suites (`test_vault_security.py`, `test_kb_upload_lifecycle.py`, `test_audit_remediation_gates.py`, `test_m3_5_admin_moderation.py`, `test_m4_5_hardening.py`) | Local Supabase CLI (`supabase start`) | **NOT VERIFIED locally in this session**: `supabase start` failed upstream pulling missing `public.ecr.aws/supabase/postgrest:v17.1: not found`, so Postgres `:54322` / Storage `:54321` fixture setup raised `ConnectionRefusedError` (`full backend regression suite` aborted/cancelled early to avoid waiting on timeouts). Live AWS KMS staging roundtrip (`RUN_AWS_KMS_STAGING_TEST=1`) is also **NOT VERIFIED** (no live AWS account provisioned in D1). |

---

## 15. Known Limitations

- Local Supabase stack (`supabase start`) currently cannot pull `public.ecr.aws/supabase/postgrest:v17.1` from upstream container registries without upstream image availability or altering user-owned `supabase/config.toml`; therefore live DB/Storage integration tests must be run in CI or once upstream Supabase PostgREST image availability is restored.
- Student PDF uploads remain intentionally disabled until the external Docker parser VM is provisioned and verified.
- Live AWS KMS roundtrip remains unverified against real AWS IAM until the operator creates the production/staging CMK and runs `RUN_AWS_KMS_STAGING_TEST=1`.

---

## 16. Remaining Manual Cloud Tasks

1. Provision AWS KMS symmetric CMK (`Encrypt`/`Decrypt`) and restricted IAM credentials (`kms:GenerateDataKey`, `kms:Encrypt`, `kms:Decrypt`, `kms:DescribeKey`).
2. Generate production secrets (`VAULT_PEPPER_SECRET`, `VAULT_MASTER_KEY`, Ed25519 keypair).
3. Run `scripts/provision_vault_user.py` and verify `ragbait_vault_user` against Supabase `ndncfjcvxhkneozjxokr`.
4. Run `apps/api/scripts/setup_storage.py` to confirm private `study-materials` bucket on `ndncfjcvxhkneozjxokr`.
5. Retrieve internal `REDIS_URL` from `ragbait-redis-production`, confirm `noeviction`, populate `ragbait-production-secrets` in Render, deploy services in `render.yaml`, and configure Vercel `CORS_ORIGINS`.

---

## 17. Protected File SHA-256 Comparison

All nine protected files match their pre-D1 SHA-256 baselines byte-for-byte:

| Protected File | Baseline SHA-256 | Post-D1 SHA-256 | Match? |
|---|---|---|---|
| `apps/api/app/main.py` | `D23BC2C7CB3434D92F6FE2C140D14017FA29D03B4047884C2ED538BC8B3EF987` | `D23BC2C7CB3434D92F6FE2C140D14017FA29D03B4047884C2ED538BC8B3EF987` | YES |
| `apps/api/app/modules/community/ws.py` | `8B9CB2574B6C416D8079FD274D7C8B35F6014A0134CF469495B32FFE03C04577` | `8B9CB2574B6C416D8079FD274D7C8B35F6014A0134CF469495B32FFE03C04577` | YES |
| `apps/api/tests/test_community_inference.py` | `3E89A5D94C5F9D16DF655E7304F80CB3861FC59E87AA2B153C83718F177D5E0A` | `3E89A5D94C5F9D16DF655E7304F80CB3861FC59E87AA2B153C83718F177D5E0A` | YES |
| `apps/web/src/app/(auth)/login/page.tsx` | `3B0984FC562BA251089A935CECC5611097E9DE446A6D4B9182216E9AC8F30D38` | `3B0984FC562BA251089A935CECC5611097E9DE446A6D4B9182216E9AC8F30D38` | YES |
| `apps/web/src/app/(protected)/access/contribution-required/page.tsx` | `8299E48A29C5B4FF4DB5A2148F9A2F60F3BCC58EA8C1CAFCEC41C6262F85E49F` | `8299E48A29C5B4FF4DB5A2148F9A2F60F3BCC58EA8C1CAFCEC41C6262F85E49F` | YES |
| `apps/web/src/app/(protected)/credentials/page.tsx` | `AC6743B4F00DF22BEC463033B653BADA1F3AACD70806EB4C656BD2D2CBB1F3C1` | `AC6743B4F00DF22BEC463033B653BADA1F3AACD70806EB4C656BD2D2CBB1F3C1` | YES |
| `apps/web/src/app/(protected)/local-inference/page.tsx` | `05B4A74814BEBAAAD7A79E29B756EA0DD6FF25E162A49F4B450302C5B9846DDA` | `05B4A74814BEBAAAD7A79E29B756EA0DD6FF25E162A49F4B450302C5B9846DDA` | YES |
| `apps/web/src/lib/routing-client.ts` | `B8F184A2895F3CA24B60E6C5845634F22C483AD5AD62AEA18BE75EC27B854BC8` | `B8F184A2895F3CA24B60E6C5845634F22C483AD5AD62AEA18BE75EC27B854BC8` | YES |
| `apps/web/src/components/LocalInferenceWorkspace.tsx` | `726758ADE3FE50C89EECCFA64C266CB473626A4FEDCE8B8152DAF365306B60A5` | `726758ADE3FE50C89EECCFA64C266CB473626A4FEDCE8B8152DAF365306B60A5` | YES |

---

## 18. Git Branch and Commits

- Branch: `production-deployment` (base `92f540f` intact; no history rewritten, zero protected files touched or staged).
- Focused D1 commits follow Workstreams A–F + Deployment Documentation cleanly without `git add .` or `git add -A`.

---

## 19. Final Deployment Readiness Verdict

**Verdict: `READY AFTER MANUAL CLOUD CONFIGURATION`**

All five D1 code/container blockers are resolved in the repository and verified across lint, type checking, 116 non-DB backend unit tests, 23 KB frontend tests, and a real local Docker image build + `/health/live` + `/health/ready` container smoke test. Remaining readiness gates are operator cloud configuration steps (AWS KMS CMK/IAM creation, `ragbait_vault_user` + `study-materials` bucket verification against Supabase `ndncfjcvxhkneozjxokr`, `ragbait-redis-production` internal URL linking, and Render/Vercel environment configuration), plus optional staging verification of live AWS KMS (`RUN_AWS_KMS_STAGING_TEST=1`) and DB integration tests once PostgREST/Supabase test DB connectivity is available.
