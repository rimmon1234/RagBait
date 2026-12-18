"""Database operations for durable extraction job claiming, heartbeating, and atomic completion."""

import json
import logging
from datetime import datetime
from typing import Any
from uuid import UUID

import asyncpg

from app.core.config import settings

logger = logging.getLogger("ragbait.kb.job_repository")


async def claim_next_job(
    conn: asyncpg.Connection,
    worker_id: str,
    lease_ttl_seconds: int = 120,
    allow_student_uploads: bool | None = None,
) -> dict[str, Any] | None:
    """Atomically claim the next eligible extraction job using consistent document-first locking.

    Eligible jobs are:
    1. status = 'queued' AND scheduled_at <= NOW()
       OR status = 'processing' AND locked_until < NOW() (expired worker lease)
    2. Document is uploaded (upload_status = 'uploaded') and not archived.
    3. attempts < max_attempts.

    Lock order guarantees:
    - Locks public.kb_documents (d) first, then public.kb_extraction_jobs (j) via FOR UPDATE OF d, j SKIP LOCKED.
    - Atomically updates document extraction_status to 'processing' and job to 'processing' in a single query.
    - Strictly avoids lock-order inversions with document deletion, heartbeat, and completion transactions.
    """
    allow_students = (
        allow_student_uploads
        if allow_student_uploads is not None
        else settings.kb_student_uploads_enabled
    )
    row = await conn.fetchrow(
        """
        WITH eligible_doc AS (
            SELECT
                d.id AS document_id,
                d.storage_path,
                d.mime_type,
                d.file_size_bytes,
                d.sha256_checksum,
                d.title,
                d.extraction_version,
                up.role AS uploader_role
            FROM public.kb_documents d
            JOIN public.kb_extraction_jobs j ON j.document_id = d.id
            JOIN public.kb_topics t ON t.id = d.topic_id
            JOIN public.kb_subjects s ON s.id = t.subject_id
            JOIN public.profiles up ON up.id = d.uploader_id
            WHERE (
                (j.status = 'queued' AND j.scheduled_at <= timezone('utc'::text, now()))
                OR (j.status = 'processing' AND j.locked_until < timezone('utc'::text, now()))
            )
            AND d.upload_status = 'uploaded'
            AND d.is_archived = false
            AND t.is_active = true
            AND s.is_active = true
            AND ($3::boolean OR up.role IN ('admin', 'super_admin'))
            AND up.approval_status = 'approved'
            AND j.attempts < j.max_attempts
            ORDER BY j.scheduled_at ASC
            LIMIT 1
            FOR UPDATE OF d, j SKIP LOCKED
        ),
        updated_doc AS (
            UPDATE public.kb_documents d
            SET extraction_status = 'processing',
                updated_at = timezone('utc'::text, now())
            FROM eligible_doc ed
            WHERE d.id = ed.document_id
            RETURNING d.id
        )
        UPDATE public.kb_extraction_jobs j
        SET status = 'processing',
            worker_id = $1,
            lease_token = gen_random_uuid(),
            locked_until = timezone('utc'::text, now()) + ($2 || ' seconds')::interval,
            attempts = j.attempts + 1,
            updated_at = timezone('utc'::text, now())
        FROM eligible_doc ed
        JOIN updated_doc ud ON ud.id = ed.document_id
        WHERE j.document_id = ed.document_id
          AND (
              (j.status = 'queued' AND j.scheduled_at <= timezone('utc'::text, now()))
              OR (j.status = 'processing' AND j.locked_until < timezone('utc'::text, now()))
          )
          AND j.attempts < j.max_attempts
        RETURNING j.id AS job_id, j.document_id, j.worker_id, j.lease_token, j.attempts,
                  j.max_attempts, j.locked_until, ed.storage_path, ed.mime_type,
                  ed.file_size_bytes, ed.sha256_checksum, ed.title, ed.extraction_version,
                  ed.uploader_role;
        """,
        worker_id,
        str(lease_ttl_seconds),
        allow_students,
    )

    if not row:
        return None

    return dict(row)


async def renew_job_lease(
    conn: asyncpg.Connection,
    job_id: UUID,
    worker_id: str,
    lease_token: UUID,
    lease_ttl_seconds: int = 120,
) -> bool:
    """Extend the job lease deadline if the worker still holds the valid lease token.

    Also checks that the document is still active and has not been deleted or archived.
    Returns True if lease renewed, False if lost or cancelled.
    """
    row = await conn.fetchrow(
        """
        UPDATE public.kb_extraction_jobs j
        SET locked_until = timezone('utc'::text, now()) + ($4 || ' seconds')::interval,
            updated_at = timezone('utc'::text, now())
        FROM public.kb_documents d
        JOIN public.kb_topics t ON t.id = d.topic_id
        JOIN public.kb_subjects s ON s.id = t.subject_id
        WHERE j.id = $1
          AND j.worker_id = $2
          AND j.lease_token = $3
          AND j.status = 'processing'
          AND j.document_id = d.id
          AND d.upload_status = 'uploaded'
          AND d.is_archived = false
          AND t.is_active = true
          AND s.is_active = true
        RETURNING j.id;
        """,
        job_id,
        worker_id,
        lease_token,
        str(lease_ttl_seconds),
    )
    return row is not None


async def complete_job_success(
    conn: asyncpg.Connection,
    job_id: UUID,
    document_id: UUID,
    worker_id: str,
    lease_token: UUID,
    pages: list[dict[str, Any]],
    has_any_text: bool,
    parser_backend: str = "subprocess_isolated",
    quality_summary: dict[str, Any] | None = None,
) -> bool:
    """Atomically persist extracted pages and mark document and job as completed.

    Guarantees:
    1. Lock ordering: kb_documents locked first, then kb_extraction_jobs.
    2. Lease re-verification prevents stale workers from publishing results.
    3. Re-cleans previous page rows for document_id (safe against retries/crashes).
    4. Batch inserts all page records.
    5. Sets document extraction_status to 'completed' or 'completed_no_text'.
    6. Marks job status = 'completed' and clears lease_token.
    """
    async with conn.transaction():
        # 1. Lock document first to maintain strict lock ordering with deletion
        doc = await conn.fetchrow(
            """
            SELECT d.id, d.upload_status, d.is_archived, d.extraction_version,
                   COALESCE(d.active_chunk_version, 0) AS active_chunk_version,
                   t.is_active AS topic_active, s.is_active AS subject_active,
                   up.role AS uploader_role, up.approval_status AS uploader_status
            FROM public.kb_documents d
            JOIN public.kb_topics t ON t.id = d.topic_id
            JOIN public.kb_subjects s ON s.id = t.subject_id
            JOIN public.profiles up ON up.id = d.uploader_id
            WHERE d.id = $1
            FOR UPDATE OF d;
            """,
            document_id,
        )
        allow_students = settings.kb_student_uploads_enabled
        if (
            not doc
            or doc["upload_status"] != "uploaded"
            or doc["is_archived"]
            or not doc["topic_active"]
            or not doc["subject_active"]
            or (not allow_students and doc["uploader_role"] not in ("admin", "super_admin"))
            or doc["uploader_status"] != "approved"
        ):
            logger.warning(
                f"Document {document_id} was deleted/archived, taxonomy inactive, or uploader untrusted during processing. Aborting completion."
            )
            return False

        # 2. Lock job and verify lease token
        job = await conn.fetchrow(
            """
            SELECT id
            FROM public.kb_extraction_jobs
            WHERE id = $1
              AND lease_token = $2
              AND worker_id = $3
              AND status = 'processing'
              AND locked_until > timezone('utc'::text, now())
            FOR UPDATE;
            """,
            job_id,
            lease_token,
            worker_id,
        )
        if not job:
            logger.warning(f"Worker {worker_id} lost lease on job {job_id}. Aborting completion.")
            return False

        # 3. Clean any existing pages (e.g. from a prior crashed run)
        await conn.execute(
            """
            DELETE FROM public.kb_document_pages
            WHERE document_id = $1;
            """,
            document_id,
        )

        doc_version = doc["extraction_version"] or 1

        # 4. Batch insert extracted pages with untouched raw_text + traceable derived layers
        if pages:

            def _opt_dt(value: Any) -> datetime | None:
                if value is None or isinstance(value, datetime):
                    return value
                if isinstance(value, str) and value.strip():
                    return datetime.fromisoformat(value)
                return None

            records = [
                (
                    document_id,
                    p["page_number"],
                    p["raw_text"],
                    p.get("normalized_text"),
                    p.get("extraction_method", "pypdf_text"),
                    p.get("normalization_version", 0),
                    json.dumps(p.get("quality_diagnostics") or {}),
                    bool(p.get("has_native_text", p["has_text"])),
                    bool(p.get("has_usable_normalized_text", False)),
                    bool(p.get("has_ocr_text", False)),
                    bool(p.get("has_visual_description", False)),
                    p.get("extraction_quality_status", "pending"),
                    p.get("visual_triage_class", "none"),
                    p.get("ocr_text"),
                    p.get("ocr_confidence"),
                    p.get("ocr_model"),
                    p.get("ocr_version"),
                    p.get("ocr_status", "not_needed"),
                    p.get("ocr_error"),
                    _opt_dt(p.get("ocr_processed_at")),
                    p.get("visual_description"),
                    json.dumps(p["visual_metadata"])
                    if p.get("visual_metadata") is not None
                    else None,
                    p.get("visual_model"),
                    p.get("visual_version"),
                    p.get("visual_confidence"),
                    p.get("visual_status", "not_needed"),
                    p.get("visual_error"),
                    _opt_dt(p.get("visual_processed_at")),
                    p["character_count"],
                    p["word_count"],
                    p["has_text"],
                    doc_version,
                )
                for p in pages
            ]
            await conn.executemany(
                """
                INSERT INTO public.kb_document_pages (
                    document_id,
                    page_number,
                    raw_text,
                    normalized_text,
                    extraction_method,
                    normalization_version,
                    quality_diagnostics,
                    has_native_text,
                    has_usable_normalized_text,
                    has_ocr_text,
                    has_visual_description,
                    extraction_quality_status,
                    visual_triage_class,
                    ocr_text,
                    ocr_confidence,
                    ocr_model,
                    ocr_version,
                    ocr_status,
                    ocr_error,
                    ocr_processed_at,
                    visual_description,
                    visual_metadata,
                    visual_model,
                    visual_version,
                    visual_confidence,
                    visual_status,
                    visual_error,
                    visual_processed_at,
                    character_count,
                    word_count,
                    has_text,
                    extraction_version
                ) VALUES (
                    $1, $2, $3, $4, $5, $6, $7::jsonb,
                    $8, $9, $10, $11, $12, $13,
                    $14, $15, $16, $17, $18, $19, $20,
                    $21, $22::jsonb, $23, $24, $25, $26, $27, $28,
                    $29, $30, $31, $32
                );
                """,
                records,
            )

        total_pages = len(pages)
        pages_with_text = sum(
            1
            for p in pages
            if p["has_text"] or p.get("has_ocr_text") or p.get("has_visual_description")
        )
        final_doc_status = "completed" if has_any_text else "completed_no_text"

        # 5. Update document metadata and enqueue background indexing job if text was extracted
        await conn.execute(
            """
            UPDATE public.kb_documents
            SET extraction_status = $2::public.kb_extraction_status,
                total_pages = $3,
                processed_pages = $3,
                pages_with_text = $4,
                extraction_parser_backend = $5,
                extraction_quality_summary = $6::jsonb,
                error_code = NULL,
                error_message = NULL,
                updated_at = timezone('utc'::text, now())
            WHERE id = $1;
            """,
            document_id,
            final_doc_status,
            total_pages,
            pages_with_text,
            parser_backend,
            json.dumps(quality_summary or {}),
        )

        if has_any_text and final_doc_status == "completed":
            next_chunk_version = int(doc["active_chunk_version"]) + 1
            # Decoupled durable indexing queue
            await conn.execute(
                """
                INSERT INTO public.kb_indexing_jobs (
                    document_id,
                    source_version,
                    chunking_version,
                    status,
                    scheduled_at
                ) VALUES ($1, $2, $3, 'queued', timezone('utc'::text, now()))
                ON CONFLICT (document_id) WHERE status IN ('queued', 'processing')
                DO NOTHING;
                """,
                document_id,
                doc_version,
                next_chunk_version,
            )
        else:
            await conn.execute(
                """
                UPDATE public.kb_documents
                SET indexing_status = 'not_indexable',
                    updated_at = timezone('utc'::text, now())
                WHERE id = $1;
                """,
                document_id,
            )

        # 6. Update extraction job to completed
        await conn.execute(
            """
            UPDATE public.kb_extraction_jobs
            SET status = 'completed',
                lease_token = NULL,
                locked_until = NULL,
                error_code = NULL,
                error_message = NULL,
                updated_at = timezone('utc'::text, now())
            WHERE id = $1;
            """,
            job_id,
        )

        return True


async def fail_job_permanent(
    conn: asyncpg.Connection,
    job_id: UUID,
    document_id: UUID,
    worker_id: str,
    lease_token: UUID,
    error_code: str,
    error_message: str,
) -> bool:
    """Record permanent failure for a job and document. Will not be retried."""
    async with conn.transaction():
        # Lock document
        doc = await conn.fetchrow(
            """
            SELECT id FROM public.kb_documents WHERE id = $1 FOR UPDATE;
            """,
            document_id,
        )
        if not doc:
            return False

        # Lock job and verify lease
        job = await conn.fetchrow(
            """
            SELECT id FROM public.kb_extraction_jobs
            WHERE id = $1 AND lease_token = $2 AND worker_id = $3 FOR UPDATE;
            """,
            job_id,
            lease_token,
            worker_id,
        )
        if not job:
            return False

        # Update document
        await conn.execute(
            """
            UPDATE public.kb_documents
            SET extraction_status = 'failed',
                error_code = $2,
                error_message = $3,
                updated_at = timezone('utc'::text, now())
            WHERE id = $1;
            """,
            document_id,
            error_code,
            error_message[:1000],
        )

        # Update job
        await conn.execute(
            """
            UPDATE public.kb_extraction_jobs
            SET status = 'failed',
                lease_token = NULL,
                locked_until = NULL,
                error_code = $2,
                error_message = $3,
                updated_at = timezone('utc'::text, now())
            WHERE id = $1;
            """,
            job_id,
            error_code,
            error_message[:1000],
        )

        return True


async def fail_job_transient(
    conn: asyncpg.Connection,
    job_id: UUID,
    document_id: UUID,
    worker_id: str,
    lease_token: UUID,
    error_code: str,
    error_message: str,
    backoff_base_seconds: int = 10,
    backoff_max_seconds: int = 300,
) -> bool:
    """Handle a transient failure with exponential backoff retry.

    If attempts >= max_attempts, fails permanently.
    """
    async with conn.transaction():
        doc = await conn.fetchrow(
            """
            SELECT id FROM public.kb_documents WHERE id = $1 FOR UPDATE;
            """,
            document_id,
        )
        if not doc:
            return False

        job = await conn.fetchrow(
            """
            SELECT id, attempts, max_attempts FROM public.kb_extraction_jobs
            WHERE id = $1 AND lease_token = $2 AND worker_id = $3 FOR UPDATE;
            """,
            job_id,
            lease_token,
            worker_id,
        )
        if not job:
            return False

        attempts = job["attempts"]
        max_attempts = job["max_attempts"]

        if attempts >= max_attempts:
            # Exhausted retries -> permanent failure
            final_err_code = "MAX_ATTEMPTS_EXCEEDED"
            final_err_msg = (
                f"Extraction failed after {attempts} attempts. Last error: {error_message}"
            )
            await conn.execute(
                """
                UPDATE public.kb_documents
                SET extraction_status = 'failed',
                    error_code = $2,
                    error_message = $3,
                    updated_at = timezone('utc'::text, now())
                WHERE id = $1;
                """,
                document_id,
                final_err_code,
                final_err_msg[:1000],
            )
            await conn.execute(
                """
                UPDATE public.kb_extraction_jobs
                SET status = 'failed',
                    lease_token = NULL,
                    locked_until = NULL,
                    error_code = $2,
                    error_message = $3,
                    updated_at = timezone('utc'::text, now())
                WHERE id = $1;
                """,
                job_id,
                final_err_code,
                final_err_msg[:1000],
            )
            return True

        # Re-queue for next retry with exponential backoff
        backoff_mult = 2 ** max(0, attempts - 1)
        delay_seconds = min(backoff_max_seconds, backoff_base_seconds * backoff_mult)

        await conn.execute(
            """
            UPDATE public.kb_extraction_jobs
            SET status = 'queued',
                scheduled_at = timezone('utc'::text, now()) + ($2 || ' seconds')::interval,
                lease_token = NULL,
                locked_until = NULL,
                error_code = $3,
                error_message = $4,
                updated_at = timezone('utc'::text, now())
            WHERE id = $1;
            """,
            job_id,
            str(delay_seconds),
            error_code,
            error_message[:1000],
        )

        await conn.execute(
            """
            UPDATE public.kb_documents
            SET extraction_status = 'queued',
                error_code = $2,
                error_message = $3,
                updated_at = timezone('utc'::text, now())
            WHERE id = $1;
            """,
            document_id,
            error_code,
            error_message[:1000],
        )

        return True
