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

from ..database import BugReport, ConversationMessage, SessionLocal
from ..message_crypto import (
    decrypt_text,
    encrypt_text,
    is_encrypted,
)


def _active_kid() -> str | None:
    from ..message_crypto import _parse_keys

    keys = _parse_keys(None)
    return keys[0][0] if keys else None


def _row_kid(stored: str | None) -> str | None:
    if not is_encrypted(stored):
        return None
    _, _, rest = stored.partition("enc:v1:")
    kid, _, _ = rest.partition(":")
    return kid or None


def _encrypt_value(stored: str | None) -> tuple[str | None, bool]:
    """Return (new value, changed). Plaintext -> encrypt; old kid -> re-wrap."""
    if stored is None:
        return None, False
    active = _active_kid()
    if not active:
        return stored, False
    kid = _row_kid(stored)
    if kid == active:
        return stored, False
    plaintext = decrypt_text(stored) if kid else stored
    if plaintext is None or plaintext == "[undecryptable message]":
        return stored, False
    return encrypt_text(plaintext), True


BATCH_SIZE = 500


def _backfill_messages(db, *, dry_run: bool, limit: int) -> tuple[int, int]:
    """Wrap message rows in batches; commits every batch to bound memory/locks."""
    messages_changed = 0
    messages_scanned = 0
    offset = 0
    while True:
        rows = (
            db.query(ConversationMessage)
            .order_by(ConversationMessage.timestamp, ConversationMessage.id)
            .limit(BATCH_SIZE)
            .offset(offset)
            .all()
        )
        if not rows:
            break
        offset += len(rows)
        batch_changed = False
        for row in rows:
            messages_scanned += 1
            new_value, changed = _encrypt_value(row.content)
            if changed:
                messages_changed += 1
                if not dry_run:
                    row.content = new_value
                    batch_changed = True
            if limit and messages_scanned >= limit:
                break
        if not dry_run and batch_changed:
            db.commit()
        else:
            db.expunge_all()
        if limit and messages_scanned >= limit:
            break
    return messages_changed, messages_scanned


def _backfill_reports(db, *, dry_run: bool) -> tuple[int, int]:
    from sqlalchemy.orm.attributes import flag_modified

    reports_changed = 0
    reports_scanned = 0
    offset = 0
    while True:
        rows = db.query(BugReport).order_by(BugReport.id).limit(BATCH_SIZE).offset(offset).all()
        if not rows:
            break
        offset += len(rows)
        batch_changed = False
        for report in rows:
            reports_scanned += 1
            changed = False
            new_detail, detail_changed = _encrypt_value(report.error_detail)
            if detail_changed:
                if not dry_run:
                    report.error_detail = new_detail
                    batch_changed = True
                changed = True
            context = report.context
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
                    if not dry_run:
                        report.context = new_context
                        flag_modified(report, "context")
                        batch_changed = True
                    changed = True
            if changed:
                reports_changed += 1
        if not dry_run and batch_changed:
            db.commit()
        else:
            db.expunge_all()
    return reports_changed, reports_scanned


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m ai_api.scripts.backfill_encryption")
    parser.add_argument("--dry-run", action="store_true", help="count only, change nothing")
    parser.add_argument("--limit", type=int, default=0, help="max message rows to scan (0 = all)")
    args = parser.parse_args(argv)

    active = _active_kid()
    if not active:
        print("MESSAGE_ENCRYPTION_KEYS is not set: nothing to backfill.")
        return 1

    db = SessionLocal()
    try:
        messages_changed, messages_scanned = _backfill_messages(
            db, dry_run=args.dry_run, limit=args.limit
        )
        reports_changed, reports_scanned = _backfill_reports(db, dry_run=args.dry_run)
        print(
            f"active kid: {active} | "
            f"messages: {messages_changed}/{messages_scanned} to (re-)wrap | "
            f"bug_reports: {reports_changed}/{reports_scanned} to (re-)wrap"
            + (" (dry run)" if args.dry_run else "")
        )
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
