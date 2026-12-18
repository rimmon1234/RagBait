# RagBait

RagBait is a collaborative, multi-user, RAG-based academic study platform designed for college study groups and classrooms.

It combines an encrypted **Give-to-Get Cloud Credential Vault**, **Hybrid Grounded RAG Chat** (with KaTeX mathematical notation, Mermaid diagrams, and inspectable page citations), an **OS-Sandboxed Knowledge Base ingestion pipeline**, and **Private Local Ollama** inference.

> **Mandatory AI Chat Contribution Gate & Privacy Policy:**
> - *Every approved user must contribute at least one validated, provider-approved, free-tier cloud API credential (Gemini, Groq, or OpenRouter) to the RagBait shared pool before accessing AI Chat. This requirement applies even when using Private Local Ollama. Paid API credentials and local models do not count toward the contribution gate.*
> - *RagBait allows students to run their own locally installed Ollama models privately from their browser (`http://127.0.0.1:11434`). Local model weights and compute are never shared with other students.*

---

## 1. Core Capabilities

1. **Give-to-Get Encrypted API Key Vault (`apps/api/app/modules/credentials`)**:
   - Envelope encryption (`AES-256-GCM` payload encryption + `AWS KMS` in production / `HKDF-SHA256` in development) stored inside an isolated `private` PostgreSQL schema accessed solely by `ragbait_vault_service` (`NOBYPASSRLS`).
   - Permanent cross-account `HMAC-SHA256` key-fingerprint claim ledger prevents key reuse across accounts or after deletion.
2. **Unified AI Inference Workspace (`apps/web/src/components/chat`)**:
   - **Automatic (Recommended)** (`eligible_pool`): Routes requests across the user's keys and shared free-tier pool using Redis Lua RPM/concurrency semaphores, two-phase reservations, and pre-first-token SSE provider failover.
   - **My API Keys Only** (`owner_only`): Restricts inference strictly to the user's personal cloud credentials.
   - **Private Local (This Computer)**: Loopback-only browser-to-Ollama inference keeping prompts off external cloud APIs.
   - **Rich Study Rendering**: SSE token streaming with `[S1]`/`[W1]` source drawers, KaTeX inline & display LaTeX notation (`$...$`, `$$...$$`, `\(...\)`, `\[...\]`), `mermaid` SVG diagrams, copyable code/ASCII blocks, tables, and automatic map-reduce conversation compaction.
3. **Knowledge Base & Durable RAG Pipeline (`apps/api/app/modules/knowledge_base`, `app/workers`)**:
   - Subject -> Topic -> Document catalog with PDF/TXT ingestion, private Supabase Storage signed URLs, paginated extracted pages, and owner-scoped deletion (admins can moderate/delete any material; approved students can only delete materials they uploaded).
   - **4 decoupled durable workers** (`FOR UPDATE SKIP LOCKED` + lease heartbeats + retries):
     - **Extraction Worker** (`app.modules.knowledge_base.worker`): Runs untrusted parsing inside an ephemeral non-root Docker sandbox (`ragbait-parser-sandbox`, `--network=none`, `--read-only`, `--cap-drop=ALL`, zero DB/API secrets).
     - **Indexing Worker** (`app.workers.indexing_worker`): Token-budgeted hierarchical chunking via Hugging Face `tokenizers`.
     - **Embedding Worker** (`app.workers.embedding_worker`): Offline SHA-256 manifest-verified INT8 ONNX embeddings (`intfloat/multilingual-e5-small` via FastEmbed + `pgvector`).
     - **Compaction Worker** (`app.modules.chat.context.compaction_worker`): Background map-reduce conversation summarization.
   - **Upload Authorization Policy**: Controlled via `KB_ALLOW_STUDENT_UPLOADS` (and `KB_PARSER_HOST_ISOLATED` in production). Student uploads fail closed in production unless a dedicated isolated Docker parser host is configured.
4. **Auth, Moderation & Administration (`apps/api/app/modules/admin`)**:
   - Supabase JWT authentication with enforced `24h` maximum session lifetime (`SESSION_MAX_AGE_HOURS`), pending-account approval gates, immutable admin audit logs, taxonomy management, and extraction job retry controls.

---

## 2. Tech Stack

- **Frontend (`apps/web`)**: Next.js 15 (App Router), React 19, TypeScript, Tailwind CSS, `@supabase/ssr`, KaTeX, Mermaid, Lucide Icons, Vitest + Testing Library.
- **Backend API & Workers (`apps/api`)**: Python 3.12, FastAPI, Uvicorn, Pydantic v2, `asyncpg`, `redis.asyncio` + `hiredis` (Lua scripts), `boto3` (AWS KMS), `cryptography`, `FastEmbed` + `onnxruntime`, `tokenizers`, `pypdf` / `PyMuPDF` / `pdfplumber` / `Tesseract OCR`.
- **Database, Vector Store & Storage**: Supabase (`PostgreSQL 17`, `pgvector`, Row-Level Security with transaction-local `SET LOCAL ROLE`, GoTrue Auth, private Supabase Storage).
- **Container & Testing Tooling**: Docker / Docker Compose, `uv`, `pnpm`, Ruff, Mypy, Pytest, pgTAP.

---

## 3. Monorepo Structure

```text
RagBait/
├── apps/
│   ├── web/                       # Next.js 15 App Router frontend
│   └── api/
│       ├── app/                   # FastAPI application, workers & CLI tools
│       ├── docker/parser-sandbox/ # Isolated non-root PDF/OCR sandbox Dockerfile
│       ├── scripts/               # Local/prod setup helpers (storage, admin, seeding)
│       ├── Dockerfile             # Production FastAPI & worker image (with baked E5 model)
│       └── .dockerignore
├── docs/
│   └── deployment/
│       ├── D1_PRODUCTION_DEPLOYMENT_GUIDE.md
│       └── D1_IMPLEMENTATION_REPORT.md
├── scripts/
│   └── provision_vault_user.py    # Out-of-band least-privilege vault DB user setup
├── supabase/
│   ├── migrations/                # 31 PostgreSQL & RLS migrations
│   └── config.toml                # Supabase local CLI configuration
├── docker-compose.yml             # Local Redis services
├── render.yaml                    # Render Blueprint (API + non-parser workers; no secrets)
├── .env.example                   # Redacted environment variable template
└── README.md
```

---

## 4. Local Development Quickstart

### Prerequisites
- Node.js v20+ & `pnpm`
- Python 3.12 & `uv`
- Docker Desktop / Docker Engine & Docker Compose
- Supabase CLI (`npx --yes supabase@3.7.0`)

### Step 1: Environment & Parser Sandbox Setup
1. Copy the template environment files and configure local values (`KB_ALLOW_STUDENT_UPLOADS=true` for local student upload testing alongside Docker):
   ```bash
   cp .env.example .env
   ```
2. Build the isolated PDF parser sandbox image (context: `apps/api`):
   ```bash
   docker build -f apps/api/docker/parser-sandbox/Dockerfile -t ragbait-parser-sandbox:latest apps/api
   ```

### Step 2: Start Local Infrastructure & Database
```bash
# 1. Start local Redis
docker compose up -d redis

# 2. Start local Supabase stack (PostgreSQL 17, Auth, Storage)
npx --yes supabase@3.7.0 start

# 3. Apply all 31 local migrations cleanly (WARNING: wipes local DB data)
npx --yes supabase@3.7.0 db reset --local

# 4. Create the private 'study-materials' Supabase Storage bucket
uv run --directory apps/api python scripts/setup_storage.py
```

### Step 3: Run Backend API & Frontend
1. **Backend API** (`http://127.0.0.1:8000`, docs at `/docs`):
   ```bash
   uv run --directory apps/api uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
   ```
2. **Frontend Web** (`http://127.0.0.1:3000`):
   ```bash
   pnpm --dir apps/web install
   pnpm --dir apps/web dev
   ```

### Step 4: Run Background Workers (for Document Ingestion & Chat Compaction)
Run these in separate terminals when testing PDF uploads, indexing, embeddings, or long-chat compaction locally:
```bash
uv run --directory apps/api python -m app.modules.knowledge_base.worker
uv run --directory apps/api python -m app.workers.indexing_worker
uv run --directory apps/api python -m app.workers.embedding_worker
uv run --directory apps/api python -m app.modules.chat.context.compaction_worker
```

*(Need to provision local embedding assets first? Run `uv run --directory apps/api python -m app.cli.provision_embedding_model`.)*

---

## 5. Production Deployment & Provisioning

- Production deployment architecture, AWS KMS envelope encryption setup, Supavisor transaction pooling (`:6543`, `statement_cache_size=0`), Render services (`render.yaml`), and external Linux parser VM instructions are documented in [docs/deployment/D1_PRODUCTION_DEPLOYMENT_GUIDE.md](docs/deployment/D1_PRODUCTION_DEPLOYMENT_GUIDE.md) and [docs/deployment/D1_IMPLEMENTATION_REPORT.md](docs/deployment/D1_IMPLEMENTATION_REPORT.md).
- To provision the isolated `ragbait_vault_user` login role against a target PostgreSQL instance:
  ```bash
  python scripts/provision_vault_user.py --admin-dsn "$ADMIN_DATABASE_URL"
  python scripts/provision_vault_user.py --verify-only --vault-dsn "$VAULT_DATABASE_URL"
  ```

---

## 6. Verification Commands

### Backend
```bash
cd apps/api
uv run ruff check .
uv run ruff format --check .
uv run mypy app
uv run pytest -q
```

### Frontend
```bash
cd apps/web
pnpm lint
pnpm typecheck
pnpm test
pnpm build
```

### Database & RLS Tests
```bash
npx --yes supabase@3.7.0 test db
```
