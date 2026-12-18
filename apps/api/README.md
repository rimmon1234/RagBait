# RagBait API Service

FastAPI backend, encrypted credential vault (`AWS KMS` / `LocalHKDF`), hybrid RAG retrieval, and durable background workers for RagBait.

## Local Development

```bash
uv sync --dev
uv run python -m app.cli.provision_embedding_model
uv run uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

## Background Workers

```bash
uv run python -m app.modules.knowledge_base.worker          # Sandboxed PDF/TXT extraction
uv run python -m app.workers.indexing_worker                # Token-aware chunking
uv run python -m app.workers.embedding_worker               # INT8 ONNX E5 embeddings
uv run python -m app.modules.chat.context.compaction_worker # Chat summary compaction
```

## Production Container

Built via [Dockerfile](Dockerfile) (`context: apps/api`, baked `intfloat/multilingual-e5-small` artifacts + `tokenizer.json`, non-root user `appuser`). See [../../docs/deployment/D1_PRODUCTION_DEPLOYMENT_GUIDE.md](../../docs/deployment/D1_PRODUCTION_DEPLOYMENT_GUIDE.md) for deployment setup.
