"""Backfill at-rest encryption for chat text in Postgres.

Wraps plaintext rows into ``enc:v1:<kid>:<token>`` with the FIRST key in
``MESSAGE_ENCRYPTION_KEYS``, and re-wraps rows encrypted under an older key
(rotation). Idempotent: already-current rows are skipped.

Run where the database is reachable, e.g. inside the API container:

    docker compose exec api python -m ai_api.scripts.backfill_encryption
    docker compose exec api python -m ai_api.scripts.backfill_encryption --dry-run
    docker compose exec api python -m ai_api.scripts.backfill_encryption --limit 1000

Covers ``conversation_messages.content`` plus the verbatim chat copies in
``bug_reports`` (``context`` message contents, ``error_detail``). Column types
and indexes are unchanged, so no SQL migration file is needed.
"""

from __future__ import annotations

import argparse
import base64
import logging

from ..database import BugReport, ConversationMessage, SessionLocal
from ..message_crypto import (
    _parse_keys,
    _secrets_by_kid,
    decrypt_text,
    encrypt_text,
    is_encrypted,
)

logger = logging.getLogger("ai-api")


def _active_kid() -> str | None:
    from ..message_crypto import _parse_keys

    keys = _parse_keys(None)
    return keys[0][0] if keys else None


def _split_envelope(stored: str) -> tuple[str | None, str]:
    """Split an ``enc:v1:`` value into (kid, token); ("", token) if no kid."""
    _, _, rest = stored.partition("enc:v1:")
    kid, _, token = rest.partition(":")
    return kid or None, token


def _row_kid(stored: str | None) -> str | None:
    if not is_encrypted(stored):
        return None
    assert stored is not None
    kid, _ = _split_envelope(stored)
    return kid


def _looks_like_fernet_token(token: str) -> bool:
    """Heuristic: a real Fernet token decodes to bytes starting with 0x80."""
    try:
        padded = token + "=" * (-len(token) % 4)
        raw = base64.urlsafe_b64decode(padded)
    except Exception:
        return False
    return len(raw) > 1 and raw[0] == 0x80


def _encrypt_value(stored: str | None) -> tuple[str | None, bool]:
    """Return (new value, changed). Plaintext -> encrypt; old kid -> re-wrap."""
    if stored is None:
        return None, False
    active = _active_kid()
    if not active:
        return stored, False
    if not is_encrypted(stored):
        return encrypt_text(stored), True
    kid, token = _split_envelope(stored)
    if kid == active:
        return stored, False
    known = _secrets_by_kid(_parse_keys(None))
    if kid is not None and kid in known:
        plaintext = decrypt_text(stored)
        if plaintext is None or plaintext == "[undecryptable message]":
            return stored, False
        return encrypt_text(plaintext), True
    if _looks_like_fernet_token(token):
        # Ciphertext under an unknown (retired/lost) key: leave it alone.
        return stored, False
    # Legacy plaintext that happens to start with the prefix: encrypt as-is
    # (encrypt_text always encrypts, so the read-back is the original text).
    return encrypt_text(stored), True


BATCH_SIZE = 500


def _backfill_messages(db, *, dry_run: bool, limit: int) -> tuple[int, int, int]:
    """Wrap message rows in batches; commits every batch to bound memory/locks.

    Each write is conditional on the value that was read (``WHERE id AND
    content``), so a concurrent edit landing mid-backfill is never silently
    overwritten: a rowcount of 0 counts as skipped. Pagination is by keyset on
    (timestamp, id): unlike OFFSET, a concurrent delete shifting later rows
    down cannot make a row skipped silently (a rerun still heals, but one pass
    covers the table). Returns (changed, scanned, skipped).
    """
    from sqlalchemy import and_, or_, update

    messages_changed = 0
    messages_scanned = 0
    skipped = 0
    last_ts = None
    last_id = None
    while True:
        q = db.query(
            ConversationMessage.id,
            ConversationMessage.content,
            ConversationMessage.timestamp,
        ).order_by(ConversationMessage.timestamp, ConversationMessage.id)
        if last_ts is not None:
            q = q.filter(
                or_(
                    ConversationMessage.timestamp > last_ts,
                    and_(
                        ConversationMessage.timestamp == last_ts,
                        ConversationMessage.id > last_id,
                    ),
                )
            )
        rows = q.limit(BATCH_SIZE).all()
        if not rows:
            break
        for row_id, content, row_ts in rows:
            last_ts, last_id = row_ts, row_id
            messages_scanned += 1
            new_value, changed = _encrypt_value(content)
            if changed:
                messages_changed += 1
                if not dry_run:
                    res = db.execute(
                        update(ConversationMessage)
                        .where(
                            ConversationMessage.id == row_id,
                            ConversationMessage.content == content,
                        )
                        .values(content=new_value)
                    )
                    if res.rowcount != 1:
                        skipped += 1
                        logger.warning(
                            "backfill: message %s changed concurrently, skipping", row_id
                        )
            if limit and messages_scanned >= limit:
                break
        if not dry_run:
            db.commit()
        if limit and messages_scanned >= limit:
            break
    return messages_changed, messages_scanned, skipped


def _backfill_reports(db, *, dry_run: bool, limit: int = 0) -> tuple[int, int, int]:
    """Wrap report copies in batches; writes are conditional (see above).

    Keyset pagination on (created_at, id), same rationale as messages.
    ``limit`` caps report rows scanned, like messages (0 = all).
    """
    from sqlalchemy import and_, or_, update

    reports_changed = 0
    reports_scanned = 0
    skipped = 0
    last_ts = None
    last_id = None
    while True:
        q = db.query(
            BugReport.id,
            BugReport.error_detail,
            BugReport.context,
            BugReport.title,
            BugReport.description,
            BugReport.created_at,
        ).order_by(BugReport.created_at, BugReport.id)
        if last_ts is not None:
            q = q.filter(
                or_(
                    BugReport.created_at > last_ts,
                    and_(
                        BugReport.created_at == last_ts,
                        BugReport.id > last_id,
                    ),
                )
            )
        rows = q.limit(BATCH_SIZE).all()
        if not rows:
            break
        for report_id, error_detail, context, title, description, row_ts in rows:
            if limit and reports_scanned >= limit:
                break
            last_ts, last_id = row_ts, report_id
            reports_scanned += 1
            changed = False
            # Title and description are chat content on newer rows; older rows
            # hold them in plaintext, so wrap them here too.
            conflicted = False
            for column, stored in (("title", title), ("description", description)):
                if not stored:
                    continue
                new_value, column_changed = _encrypt_value(stored)
                if not column_changed:
                    continue
                changed = True
                if not dry_run:
                    res = db.execute(
                        update(BugReport)
                        .where(BugReport.id == report_id, getattr(BugReport, column) == stored)
                        .values({column: new_value})
                    )
                    if res.rowcount != 1:
                        skipped += 1
                        reports_changed += 1
                        logger.warning(
                            "backfill: bug report %s changed concurrently, skipping",
                            report_id,
                        )
                        conflicted = True
                        break
            if conflicted:
                continue
            new_detail, detail_changed = _encrypt_value(error_detail)
            if detail_changed:
                changed = True
                if not dry_run:
                    res = db.execute(
                        update(BugReport)
                        .where(
                            BugReport.id == report_id,
                            BugReport.error_detail == error_detail,
                        )
                        .values(error_detail=new_detail)
                    )
                    if res.rowcount != 1:
                        skipped += 1
                        reports_changed += 1
                        logger.warning(
                            "backfill: bug report %s changed concurrently, skipping",
                            report_id,
                        )
                        continue
            if isinstance(context, list) and context:
                new_context = []
                ctx_changed = False
                for entry in context:
                    if isinstance(entry, dict) and isinstance(entry.get("content"), str):
                        new_c, c_changed = _encrypt_value(entry["content"])
                        if c_changed:
                            entry = {**entry, "content": new_c}
                            ctx_changed = True
                    new_context.append(entry)
                if ctx_changed:
                    changed = True
                    if not dry_run:
                        res = db.execute(
                            update(BugReport)
                            .where(
                                BugReport.id == report_id,
                                BugReport.context == context,
                            )
                            .values(context=new_context)
                        )
                        if res.rowcount != 1:
                            skipped += 1
                            reports_changed += 1
                            logger.warning(
                                "backfill: bug report %s changed concurrently, skipping",
                                report_id,
                            )
                            continue
            if changed:
                reports_changed += 1
            if limit and reports_scanned >= limit:
                break
        if not dry_run:
            db.commit()
        if limit and reports_scanned >= limit:
            break
    return reports_changed, reports_scanned, skipped


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m ai_api.scripts.backfill_encryption")
    parser.add_argument("--dry-run", action="store_true", help="count only, change nothing")
    parser.add_argument("--limit", type=int, default=0, help="max rows to scan per table (0 = all)")
    args = parser.parse_args(argv)

    active = _active_kid()
    if not active:
        print("MESSAGE_ENCRYPTION_KEYS is not set: nothing to backfill.")
        return 1

    db = SessionLocal()
    try:
        messages_changed, messages_scanned, messages_skipped = _backfill_messages(
            db, dry_run=args.dry_run, limit=args.limit
        )
        reports_changed, reports_scanned, reports_skipped = _backfill_reports(
            db, dry_run=args.dry_run, limit=args.limit
        )
        print(
            f"active kid: {active} | "
            f"messages: {messages_changed}/{messages_scanned} to (re-)wrap "
            f"({messages_skipped} skipped) | "
            f"bug_reports: {reports_changed}/{reports_scanned} to (re-)wrap "
            f"({reports_skipped} skipped)" + (" (dry run)" if args.dry_run else "")
        )
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
