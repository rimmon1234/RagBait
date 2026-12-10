# RagBait D1 Production Deployment Guide

This runbook documents the production infrastructure topology, manual cloud provisioning steps, environment variable requirements, worker commands, and rollout/rollback procedures for RagBait (`Supabase` + `Render` + `AWS KMS` + `Vercel` + dedicated `Parser VM`).

---

## A. Deployment Architecture

- **Frontend (`Vercel`)**: Next.js web application communicating over HTTPS with `ragbait-api` (`NEXT_PUBLIC_API_URL`) and Supabase Auth (`NEXT_PUBLIC_SUPABASE_URL`, `NEXT_PUBLIC_SUPABASE_ANON_KEY`).
- **Backend API (`Render` Web Service — `ragbait-api`)**: Containerized FastAPI application built from `apps/api/Dockerfile` (`context: apps/api`), running single-worker Uvicorn on Render's dynamic `$PORT` with health checks against `GET /health/ready`.
- **Primary Redis (`Render` Private Key Value — `ragbait-redis-production`)**: Existing private Redis/Valkey instance shared across API and workers via Render internal URL (`REDIS_URL`). **Do not create a second Community Redis service**: `init_community_redis()` automatically skips connecting in `production` while `ENABLE_COMMUNITY_REDIS=false`.
- **Database & Object Storage (`Supabase` Project `ndncfjcvxhkneozjxokr`)**: Holds all 31 applied migrations, the least-privilege credential vault login user (`ragbait_vault_user`), and the private `study-materials` Storage bucket.
- **Background Workers (`Render` Background Workers sharing the `apps/api` Docker image)**:
  - `ragbait-indexing-worker` (`python -m app.workers.indexing_worker`)
  - `ragbait-embedding-worker` (`python -m app.workers.embedding_worker`)
  - `ragbait-compaction-worker` (`python -m app.modules.chat.context.compaction_worker`)
- **Isolated PDF Extraction / Parser Host (Dedicated External Linux VM)**:
  - The PDF parser sandbox (`apps/api/docker/parser-sandbox/Dockerfile`) requires an OCI/Docker daemon (`KB_WORKER_PARSER_ISOLATION_MODE=container_required`), which Render application containers do not expose.
  - Deploy `ragbait-extraction-worker` only on an external hardened Linux VM with Docker/OCI support. Until that VM is deployed and verified, untrusted student document uploads remain restricted to approved `admin`/`super_admin` accounts.

---

## B. Cloud KMS Setup (AWS KMS)

Production enforces envelope encryption backed by an explicit AWS KMS customer-managed symmetric key (`KMS_TYPE=aws_kms`). `LocalHKDFKEKProvider` is strictly prohibited in production.

### 1. Create Customer-Managed Key (CMK)

1. Open **AWS KMS -> Customer managed keys -> Create key** in your chosen production region (e.g. `us-east-1`).
2. Select:
   - **Key type**: `Symmetric`
   - **Key usage**: `Encrypt and decrypt`
3. Assign administrative permissions to your AWS admin role only, and enable **Automatic key rotation** (annual rotation keeps the same CMK ARN intact).
4. Record the explicit Key ARN (`arn:aws:kms:<region>:<account-id>:key/<key-uuid>`).

### 2. Create Restricted IAM Principal

Create a dedicated IAM user or workload identity for Render with **only** the permissions required by `AWSKMSKEKProvider`:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "RagBaitVaultEnvelopeKMS",
      "Effect": "Allow",
      "Action": [
        "kms:GenerateDataKey",
        "kms:Encrypt",
        "kms:Decrypt",
        "kms:DescribeKey"
      ],
      "Resource": "arn:aws:kms:<AWS_REGION>:<AWS_ACCOUNT_ID>:key/<KEY_UUID>"
    }
  ]
}
```

- Do **not** grant `kms:*`, `kms:ScheduleKeyDeletion`, `kms:DisableKey`, or wildcards across `*`.
- Never bake AWS credentials into Docker images or `render.yaml`. Inject `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` via the private Render Environment Group.

### 3. Render Environment Variables for KMS

```text
KMS_TYPE=aws_kms
AWS_REGION=<e.g. us-east-1>
AWS_KMS_KEY_ARN=arn:aws:kms:<region>:<account>:key/<key-uuid>
AWS_ACCESS_KEY_ID=<restricted-iam-access-key>
AWS_SECRET_ACCESS_KEY=<restricted-iam-secret-key>
AWS_KMS_TIMEOUT_SECONDS=5.0
AWS_KMS_MAX_ATTEMPTS=2
AWS_KMS_MAX_CONCURRENCY=16
```

### 4. Verify & Test KMS Operations

- At startup (`init_vault_pool()`), production automatically calls `AWSKMSKEKProvider.avalidate_connection()` (`DescribeKey`) and fails closed if the key is missing, disabled, wrong region, or unauthorized.
- Optional live staging smoke test:
  ```bash
  RUN_AWS_KMS_STAGING_TEST=1 AWS_REGION=<region> AWS_KMS_KEY_ARN=<arn> uv run --directory apps/api pytest tests/test_vault_kms.py -k staging -v
  ```
- **Failure / revocation test**: temporarily deny `kms:Decrypt` on the IAM policy -> confirm `GET /health/ready` or vault startup / credential decryption fails closed with `KMS_ACCESS_DENIED` / `503`/`500` sanitized error, then restore policy.
- **Key backup / recovery note**: never schedule CMK deletion without re-wrapping or archiving ciphertexts first; CMK destruction renders all stored `CiphertextBlob` DEKs permanently unrecoverable.

---

## C. Supabase Setup (`ndncfjcvxhkneozjxokr`)

All 31 repository migrations are already applied to Supabase project `ndncfjcvxhkneozjxokr`. **Do not rerun migrations or overwrite existing history.**

### 1. Pooler Selection, TLS & Connection Sizing

Render services typically connect over IPv4. Use Supabase's **Supavisor IPv4 Pooler**:
- **Transaction Pooler (Port `6543`, recommended for API + Workers)**:
  - Host format: `aws-0-<region>.pooler.supabase.com:6543`
  - Set `DB_POOL_MODE=transaction` (or `auto`, which auto-detects port `:6543` and sets `statement_cache_size=0`).
  - Set `DATABASE_SSL_MODE=verify-full` (verified system CA TLS).
- **Session Pooler (Port `5432`)**:
  - Use `DB_POOL_MODE=session` if using port `5432` on `*.pooler.supabase.com` and budget pool sizes carefully within your Supabase tier session limit.

**Connection Budget Across Initial Topology**:

| Process | `min_size` | `max_size` | Setting / Code Source |
|---|---:|---:|---|
| `ragbait-api` (primary) | 2 | 10 | `DATABASE_POOL_MIN=2`, `DATABASE_POOL_MAX=10` |
| `ragbait-api` (vault) | 1 | 3 | `VAULT_POOL_MIN=1`, `VAULT_POOL_MAX=3` |
| `ragbait-indexing-worker` | 1 | 5 | `indexing_worker.py` |
| `ragbait-embedding-worker` | 1 | 5 | `embeddings/worker.py` |
| `ragbait-compaction-worker` | 1 | 4 | `compaction_worker.py` + vault (`VAULT_POOL_MAX=3`) + global (`DATABASE_POOL_MAX=10` if used) |
| **Total worst-case peak** | **~8** | **~30–40** | Fits cleanly inside Supavisor Transaction Pooler (`:6543`) client limits |

Keep `DATABASE_POOL_MAX=10` (or lower per worker, e.g., `DATABASE_POOL_MAX=4` on `ragbait-compaction-worker`) if scaling replicas.

### 2. Provision Least-Privilege `ragbait_vault_user`

Run out-of-band using an operator terminal with direct PostgreSQL admin credentials (`postgres`):

```bash
python scripts/provision_vault_user.py --admin-dsn "postgresql://postgres:<ADMIN_PASS>@aws-0-<region>.pooler.supabase.com:5432/postgres?sslmode=verify-full"
```

Store the generated high-entropy password securely and construct `VAULT_DATABASE_URL`:

```text
VAULT_DATABASE_URL=postgresql://ragbait_vault_user.<project_ref>:<STRONG_PASSWORD>@aws-0-<region>.pooler.supabase.com:6543/postgres
```

*(Note: verify whether Supavisor requires username format `ragbait_vault_user.<project_ref>` for pooled ports `6543`/`5432`.)*

Verify least-privilege isolation without leaking secrets:

```bash
python scripts/provision_vault_user.py --verify-only --vault-dsn "<VAULT_DATABASE_URL>"
```

Confirm:
- `ragbait_vault_user` is a member of `ragbait_vault_service`
- `BYPASSRLS` is `False`
- `SELECT count(*) FROM private.api_key_secrets` succeeds
- Unrelated tables like `public.kb_documents` / `auth.users` are denied

### 3. Private Storage Bucket (`study-materials`)

Run the idempotent Storage provisioning verifier against production Supabase:

```bash
SUPABASE_URL="https://ndncfjcvxhkneozjxokr.supabase.co" \
SUPABASE_SERVICE_ROLE_KEY="<SERVICE_ROLE_KEY>" \
uv run --directory apps/api python scripts/setup_storage.py
```

Verify output confirms:
- Bucket `study-materials` exists
- `public == False` (**must remain private**; downloads always use short-lived signed URLs)
- Allowed MIME types restricted to `["application/pdf", "text/plain"]` and 50 MB limit.

---

## D. Redis Setup (`ragbait-redis-production`)

- Use the already-created private Render Key Value service `ragbait-redis-production`.
- Set `REDIS_URL` inside the private Render Environment Group using the **Internal Redis URL** (`redis://red-...:6379` or `rediss://...` if TLS is enabled; do **not** attach an external allowlist / public exposure).
- Actual Redis features verified in RagBait codebase:
  - Atomic rate-limiting & sliding-window admission semaphores (Lua `EVALSHA`/`EVAL` scripts, Sorted Sets `ZADD`/`ZRANGEBYSCORE`/`ZREMRANGEBYSCORE`, Hash lease records, `SET NX EX`, TTL expiry, heartbeats).
  - Redis Streams / Pub/Sub (`STREAM` / `PUBLISH` / `SUBSCRIBE`) in chat cancellation/streaming lifecycle and gateway.
- Recommended Redis eviction policy: `noeviction` (prevents silent eviction of rate-limit counters, semaphore leases, or reservation locks).
- **No second `COMMUNITY_REDIS_URL` service is required**. Leave `ENABLE_COMMUNITY_REDIS=false` and retain `COMMUNITY_REDIS_URL=redis://127.0.0.1:6380/0` (distinct from `REDIS_URL` so config validation stays satisfied without contacting `:6380`).

---

## E. API Deployment (`ragbait-api`)

- **Render Service Type**: Web Service (`Docker`)
- **Root Directory**: `apps/api`
- **Dockerfile Path**: `./Dockerfile`
- **Docker Build Context**: `apps/api` (`.` when `rootDir: apps/api`)
- **Health Check Path**: `/health/ready`
- **Start Command**: `sh -c "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1"`
- **Recommended Plan**: Standard (`>= 2 GB RAM` recommended for ONNX `multilingual-e5-small` query embedding + FastAPI runtime; benchmark minimum 1 GB+ peak headroom)
- **Model Assets**: Provisioned and verified at build time (`/app/app/modules/knowledge_base/assets/models/multilingual-e5-small` and `/app/app/modules/knowledge_base/assets/tokenizer.json`, fingerprint `e5_small_int8_761b726d_f80102d3`). Zero runtime downloads.

### Redacted Production Environment Variables (`ragbait-production-secrets`)

| Group | Variables | Notes |
|---|---|---|
| Application | `PROJECT_NAME`, `ENVIRONMENT=production`, `DEBUG=false`, `API_V1_PREFIX=/api/v1`, `CORS_ORIGINS=["https://<vercel-domain>"]` | Explicit HTTPS origin(s); no `*` or `localhost` |
| Database | `DATABASE_URL`, `DATABASE_POOL_MIN=2`, `DATABASE_POOL_MAX=10`, `DB_POOL_MODE=transaction`, `DATABASE_SSL_MODE=verify-full`, `DATABASE_COMMAND_TIMEOUT=10.0` | Secret password redacted |
| Supabase | `SUPABASE_URL=https://ndncfjcvxhkneozjxokr.supabase.co`, `SUPABASE_ANON_KEY`, `SUPABASE_SERVICE_ROLE_KEY`, `SUPABASE_JWT_SECRET`, `SESSION_MAX_AGE_HOURS=24` | Must be real non-mock keys |
| Redis | `REDIS_URL=<internal-render-url>`, `ENABLE_COMMUNITY_REDIS=false`, `COMMUNITY_REDIS_URL=redis://127.0.0.1:6380/0`, `RATE_LIMIT_ENABLED=true` | Only one Render Redis instance |
| Vault & KMS | `VAULT_DATABASE_URL`, `VAULT_POOL_MIN=1`, `VAULT_POOL_MAX=3`, `VAULT_PEPPER_SECRET`, `VAULT_MASTER_KEY`, `KMS_TYPE=aws_kms`, `AWS_REGION`, `AWS_KMS_KEY_ARN`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` | Distinct non-dev 32+ byte `VAULT_PEPPER_SECRET` & `VAULT_MASTER_KEY`; prod uses `aws_kms` |
| Community Keys | `COMMUNITY_SERVER_SIGNING_KEY_HEX`, `COMMUNITY_SERVER_VERIFYING_KEY_HEX` | Generate a non-dev 32-byte Ed25519 keypair even though local compute is disabled (`config.py` validates non-dev key in production) |
| KB & Storage | `KB_STORAGE_BUCKET=study-materials`, `KB_MAX_FILE_SIZE_BYTES=52428800`, `KB_WORKER_ENABLE_VISUAL_UNDERSTANDING=false` | Private bucket only |

---

## F. Worker Deployment

All non-parser Render workers reuse the exact `apps/api/Dockerfile` image (`rootDir: apps/api`):

| Service Name | Start Command | Multiple Replicas Safe? | Recommended Memory |
|---|---|---|---|
| `ragbait-indexing-worker` | `python -m app.workers.indexing_worker --poll-interval 2.0` | **Yes** (`FOR UPDATE SKIP LOCKED` + lease TTL + fencing) | 512 MB – 1 GB |
| `ragbait-embedding-worker` | `python -m app.workers.embedding_worker --poll-interval 2.0 --batch-size 16` | **Yes** (`FOR UPDATE SKIP LOCKED` + lease TTL + batch persistence) | 1 – 2 GB (ONNX model + batching) |
| `ragbait-compaction-worker` | `python -m app.modules.chat.context.compaction_worker --poll-interval 2.0` | **Yes** (Postgres `claim_next_compaction_job` + Redis mutex + `lease_token` CAS) | 512 MB |

- Do **not** run a separate reservation-sweeper service; `app/main.py` lifespan already runs the single-leader reservation sweeper loop.
- Do **not** run `app.modules.knowledge_base.worker` with `subprocess_legacy` on Render; deploy it only on the dedicated Parser Host (Section G).

---

## G. Dedicated Parser Host Setup (External Linux VM)

To preserve OS-level container isolation before re-enabling student PDF uploads:

1. **Provision dedicated Linux VM** (isolated VPC/security group, Docker Engine / containerd installed, unprivileged service user belonging to `docker` group or rootless Docker).
2. **Build & Pin Parser Sandbox Image** from `apps/api/docker/parser-sandbox/Dockerfile` (`context: apps/api`):
   ```bash
   docker build -f apps/api/docker/parser-sandbox/Dockerfile -t ragbait-parser-sandbox:<immutable-tag> apps/api
   ```
   Verify runtime hardening enforced by `ContainerSandboxConfig` (`parser_sandbox.py`):
   - Non-root UID/GID (`65532:65532`)
   - `--network=none`
   - `--read-only` root filesystem (`--tmpfs /tmp:rw,noexec,nosuid,size=...`)
   - `--cap-drop=ALL`, `--security-opt=no-new-privileges:true`
   - CPU quota, memory limit, `--pids-limit`, strict timeout (`MAX_EXTRACTION_DURATION_SECONDS`)
   - Read-only input bind (`/sandbox/in`), bounded output bind (`/sandbox/out`)
   - Zero Supabase, Database, Redis, or AWS KMS secrets passed into the parser container.
3. **Run Trusted Extraction Controller** (`ragbait-extraction-worker`) on that VM with `KB_WORKER_PARSER_ISOLATION_MODE=container_required` and `KB_WORKER_PARSER_SANDBOX_IMAGE=ragbait-parser-sandbox:<immutable-tag>`.
4. **Public Upload Prerequisite Gate**: Only after the parser VM is running, tested end-to-end with adversarial PDFs, and monitored should the trusted-uploader restriction in `dependencies.py` / `kb/service.py` / `kb/admin_service.py` / frontend KB pages be relaxed.

---

## H. Rollout & Rollback

### Safe Rollout Sequence

1. **Staging Verification**: Validate AWS KMS IAM permissions (`RUN_AWS_KMS_STAGING_TEST=1`), Supabase Supavisor transaction mode (`?pgbouncer=true` stripped, TLS verified), `ragbait_vault_user` permissions, and `study-materials` private bucket.
2. **Environment Group**: Populate `ragbait-production-secrets` in Render with all verified secrets and internal `REDIS_URL`.
3. **Deploy API (`ragbait-api`)**: Confirm `/health/live` -> `200`, `/health/ready` -> `200` (`database=true`, `redis=true`, `vault=true`), non-root container (`id=10001`), and zero outbound HF downloads in boot logs.
4. **Deploy Render Workers**: Start `ragbait-indexing-worker`, `ragbait-embedding-worker`, and `ragbait-compaction-worker`; verify startup logs show verified TLS pool init and cleanly bounded concurrency.
5. **Configure Vercel Frontend**: Point `NEXT_PUBLIC_API_URL` at `https://<ragbait-api-domain>` and verify `CORS_ORIGINS` matches exact Vercel production origin(s).

### Rollback & Recovery

- **Application Rollback**: Re-deploy prior known-good image/commit tag in Render Dashboard (and Vercel instant rollback for frontend).
- **Database Migration Caution**: Never downgrade/edit applied production migrations directly; resolve issues only with forward-only migrations verified first against disposable local PostgreSQL.
- **KMS Key Recovery**: Never delete or force-disable the production CMK. Keep the AWS KMS CMK enabled; use IAM key rotation or multi-version `rewrap_credential_dek` if rotating wrapping contexts.
- **Queue Recovery**: Interrupted extraction, indexing, embedding, or compaction leases recover automatically once `locked_until` expires (`FOR UPDATE SKIP LOCKED` + lease TTL). Any legacy queued student KB docs remain safely bypassed until the isolated parser host is ready.

---

## I. Manual Operator Checklist

### Completed in Repository by D1
- [x] `apps/api/pyproject.toml` & `uv.lock` updated with `boto3`
- [x] Production `AWSKMSKEKProvider` + fail-closed `get_kek_provider()` + async bounded executor implemented (`apps/api/app/modules/credentials/kms.py`, `repository.py`, `vault.py`)
- [x] Shared `create_postgres_pool` factory with Supavisor transaction pooler + verified TLS (`apps/api/app/core/database.py` + workers/CLI)
- [x] Trusted admin-only upload & extraction enforcement (`dependencies.py`, `kb/service.py`, `kb/admin_service.py`, `kb/worker.py`, `kb/job_repository.py`, web KB pages)
- [x] Full dependency lifecycle + cleanup in `ConversationCompactionWorker` (`apps/api/app/modules/chat/context/compaction_worker.py`)
- [x] Production `init_community_redis()` skip when `ENABLE_COMMUNITY_REDIS=false` + credential-redacted logging (`apps/api/app/core/redis.py`, `config.py`)
- [x] `apps/api/Dockerfile`, `apps/api/.dockerignore`, and secret-free `render.yaml`

### Remaining Manual Cloud Actions (Operator)
- [ ] Create AWS KMS symmetric CMK + restricted IAM user policy (`kms:GenerateDataKey`, `kms:Encrypt`, `kms:Decrypt`, `kms:DescribeKey`)
- [ ] Generate non-dev production `VAULT_PEPPER_SECRET`, `VAULT_MASTER_KEY` (32+ chars), and Ed25519 keypair (`COMMUNITY_SERVER_SIGNING_KEY_HEX` / `COMMUNITY_SERVER_VERIFYING_KEY_HEX`)
- [ ] Run `scripts/provision_vault_user.py` against Supabase `ndncfjcvxhkneozjxokr` to provision `ragbait_vault_user` + save `VAULT_DATABASE_URL`
- [ ] Run `apps/api/scripts/setup_storage.py` to verify private bucket `study-materials` exists on `ndncfjcvxhkneozjxokr`
- [ ] Confirm `ragbait-redis-production` eviction policy (`noeviction`) and copy internal `REDIS_URL`
- [ ] Create Render Environment Group `ragbait-production-secrets` and create services (`ragbait-api`, `ragbait-indexing-worker`, `ragbait-embedding-worker`, `ragbait-compaction-worker`) from `render.yaml` / repo
- [ ] Update Vercel production env vars (`NEXT_PUBLIC_API_URL`, Supabase prod keys) and match `CORS_ORIGINS`
- [ ] (Future milestone) Provision external Linux Parser VM with `ragbait-parser-sandbox` before re-enabling student uploads
