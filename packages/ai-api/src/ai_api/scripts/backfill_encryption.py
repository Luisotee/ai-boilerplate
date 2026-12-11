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
        msg_q = db.query(ConversationMessage).order_by(ConversationMessage.id)
        if args.limit:
            msg_q = msg_q.limit(args.limit)
        messages_changed = 0
        messages_scanned = 0
        for row in msg_q.yield_per(500):
            messages_scanned += 1
            new_value, changed = _encrypt_value(row.content)
            if changed:
                if not args.dry_run:
                    row.content = new_value
                messages_changed += 1

        reports_changed = 0
        reports_scanned = 0
        for report in db.query(BugReport).order_by(BugReport.id).yield_per(200):
            reports_scanned += 1
            changed = False
            new_detail, detail_changed = _encrypt_value(report.error_detail)
            if detail_changed:
                if not args.dry_run:
                    report.error_detail = new_detail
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
                    if not args.dry_run:
                        from sqlalchemy.orm.attributes import flag_modified

                        report.context = new_context
                        flag_modified(report, "context")
                    changed = True
            if changed:
                reports_changed += 1

        if not args.dry_run:
            db.commit()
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
