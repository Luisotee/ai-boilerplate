"""
Re-process knowledge-base documents with the current PDF parser.

A parser change (for example switching ``PDF_PARSER`` or fixing a parser) only
affects new uploads: the chunks already stored were produced by the old one.
This script parses a document's file again through ``process_pdf_document``,
which deletes the old chunks after the new parse succeeds and stores the new
ones, so a failed parse leaves the existing chunks in place.

- Idempotent and resumable: each document is processed on its own, and the
  script only picks the statuses you ask for (completed by default), so a
  stopped run continues where it left off.
- The file must still be on disk (``KB_UPLOAD_DIR/<document id>.pdf``): the
  upload directory is a volume in Docker. A row with no file is skipped and
  counted, not failed.

Usage (from the checkout):

    docker compose exec api python -m ai_api.scripts.reprocess_kb --dry-run
    docker compose exec api python -m ai_api.scripts.reprocess_kb
    docker compose exec api python -m ai_api.scripts.reprocess_kb --include-failed --limit 10
    # locally: cd packages/ai-api && uv run python -m ai_api.scripts.reprocess_kb
"""

import argparse
import asyncio
import sys
from pathlib import Path

from ..config import settings
from ..database import SessionLocal
from ..kb_models import KnowledgeBaseDocument
from ..logger import logger
from ..processing import process_pdf_document

DEFAULT_STATUSES = ("completed",)


def candidate_documents(db, statuses: tuple[str, ...], limit: int | None):
    """Documents of the chosen statuses, oldest first, optionally capped."""
    query = (
        db.query(KnowledgeBaseDocument)
        .filter(KnowledgeBaseDocument.status.in_(statuses))
        .order_by(KnowledgeBaseDocument.processed_date.asc().nullsfirst())
    )
    if limit is not None:
        query = query.limit(limit)
    return query.all()


async def run(statuses: tuple[str, ...], limit: int | None, dry_run: bool) -> int:
    """Process every matching document. Returns the number that failed."""
    upload_dir = Path(settings.kb_upload_dir)
    db = SessionLocal()
    try:
        documents = candidate_documents(db, statuses, limit)
    finally:
        db.close()

    if not documents:
        logger.info(f"No documents with status {', '.join(statuses)} to reprocess")
        return 0

    logger.info(f"Reprocessing {len(documents)} document(s) (statuses: {', '.join(statuses)})")
    failed = 0
    missing = 0
    for index, document in enumerate(documents, start=1):
        doc_id = str(document.id)
        file_path = upload_dir / f"{doc_id}.pdf"
        if not file_path.exists():
            missing += 1
            logger.warning(f"[{index}/{len(documents)}] {doc_id}: no file at {file_path}, skipped")
            continue
        if dry_run:
            logger.info(
                f"[{index}/{len(documents)}] {doc_id}: would reprocess {document.original_filename}"
            )
            continue
        logger.info(
            f"[{index}/{len(documents)}] {doc_id}: reprocessing {document.original_filename}"
        )
        try:
            status = await process_pdf_document(doc_id, str(file_path))
        except Exception:
            failed += 1
            logger.error(f"[{index}/{len(documents)}] {doc_id}: crashed", exc_info=True)
            continue
        if status not in ("completed", "partial"):
            failed += 1
            logger.error(f"[{index}/{len(documents)}] {doc_id}: finished as {status}")
        else:
            logger.info(f"[{index}/{len(documents)}] {doc_id}: {status}")

    if dry_run:
        logger.info(
            f"Dry run: {len(documents) - missing} document(s) would be reprocessed, {missing} skipped"
        )
        return 0
    logger.info(f"Done: {len(documents) - failed - missing} ok, {failed} failed, {missing} skipped")
    return failed


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--status",
        action="append",
        dest="statuses",
        choices=("completed", "partial", "failed"),
        help="Status to reprocess (repeatable; default: completed).",
    )
    parser.add_argument(
        "--include-failed", action="store_true", help="Also reprocess failed documents."
    )
    parser.add_argument(
        "--limit", type=int, default=None, help="Process at most this many documents."
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="List what would be reprocessed, then exit."
    )
    args = parser.parse_args()

    statuses = tuple(args.statuses) if args.statuses else DEFAULT_STATUSES
    if args.include_failed and "failed" not in statuses:
        statuses = (*statuses, "failed")
    return asyncio.run(run(statuses, args.limit, args.dry_run))


if __name__ == "__main__":
    sys.exit(1 if main() else 0)
