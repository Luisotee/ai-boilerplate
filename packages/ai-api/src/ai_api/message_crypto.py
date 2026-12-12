"""At-rest encryption for chat text in Postgres.

Covers ``conversation_messages.content`` plus the verbatim chat copies in
``bug_reports`` (``context`` message contents, ``error_detail``, ``title``,
``description``). Model, clients and FleetView still see plaintext: encryption
happens on write, decryption before serializing or feeding the model.

Envelope: ``enc:v1:<kid>:<fernet-token>`` (Fernet = AES-128-CBC + HMAC-SHA256).
Key env ``MESSAGE_ENCRYPTION_KEYS``: ``kid:base64`` list (comma-separated,
first = active for new writes). Unset = plaintext behavior with a warning.
Rotation: add ``newkid:...`` first, backfill re-wraps old rows to it.
"""

import base64
import logging

logger = logging.getLogger("ai-api")

PREFIX = "enc:v1:"

#: Cache of parsed keys by raw setting value: parsing runs once per distinct
#: value instead of on every encrypt/decrypt call (which also spams the
#: malformed-entry warning once per message).
_PARSE_CACHE: dict[str, list[tuple[str, bytes]]] = {}

_warned_unset = False


def parse_entry_strict(entry: str) -> tuple[str, bytes]:
    """Parse one ``kid:base64`` entry, raising on anything malformed.

    Used by the startup config validator so a typo'd key fails fast instead of
    silently storing plaintext. ``_parse_keys`` stays lenient for robustness.
    """
    entry = entry.strip()
    kid, _, b64 = entry.partition(":")
    kid, b64 = kid.strip(), b64.strip()
    if not kid or not b64:
        raise ValueError(f"malformed entry {entry!r}: want 'kid:base64'")
    try:
        secret = base64.urlsafe_b64decode(b64)
    except Exception as exc:
        raise ValueError(f"entry for kid {kid!r} is not valid base64") from exc
    if len(secret) != 32:
        raise ValueError(f"entry for kid {kid!r} decodes to {len(secret)} bytes, want 32")
    return kid, secret


def _parse_keys(raw: str | None) -> list[tuple[str, bytes]]:
    if raw is None:
        try:
            from .config import settings as _settings

            raw = _settings.message_encryption_keys
        except Exception:
            raw = None
        if not raw:
            import os as _os

            raw = _os.environ.get("MESSAGE_ENCRYPTION_KEYS", "")
    raw = raw or ""
    cached = _PARSE_CACHE.get(raw)
    if cached is not None:
        return cached
    keys: list[tuple[str, bytes]] = []
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        kid, _, b64 = entry.partition(":")
        kid, b64 = kid.strip(), b64.strip()
        if not kid or not b64:
            logger.warning("Ignoring malformed MESSAGE_ENCRYPTION_KEYS entry")
            continue
        try:
            secret = base64.urlsafe_b64decode(b64)
            if len(secret) != 32:
                raise ValueError(f"{len(secret)} bytes")
        except Exception:
            logger.warning("Ignoring MESSAGE_ENCRYPTION_KEYS entry with bad key for kid %r", kid)
            continue
        keys.append((kid, secret))
    _PARSE_CACHE[raw] = keys
    return keys


def _secrets_by_kid(keys: list[tuple[str, bytes]]) -> dict[str, bytes]:
    """First occurrence wins: encryption uses ``keys[0]``, so decryption of a
    reused kid must use the same entry encryption used."""
    out: dict[str, bytes] = {}
    for kid, secret in keys:
        out.setdefault(kid, secret)
    return out


def _fernet_for(secret: bytes):
    from cryptography.fernet import Fernet

    return Fernet(base64.urlsafe_b64encode(secret))


def is_encrypted(value: str | None) -> bool:
    return isinstance(value, str) and value.startswith(PREFIX)


def encrypt_text(plaintext: str | None) -> str | None:
    """Encrypt for storage; plaintext passthrough when no key is configured.

    Always encrypts (even a value starting with the ``enc:v1:`` prefix: that is
    user text, not a wrapped value). The "already wrapped" skip lives only in
    the backfill script, which re-wraps by key id.
    """
    if plaintext is None:
        return None
    keys = _parse_keys(None)
    if not keys:
        global _warned_unset
        if not _warned_unset:
            logger.warning("MESSAGE_ENCRYPTION_KEYS is not set: chat messages stored in plaintext")
            _warned_unset = True
        return plaintext
    kid, secret = keys[0]
    token = _fernet_for(secret).encrypt(plaintext.encode("utf-8")).decode("ascii")
    return f"{PREFIX}{kid}:{token}"


def decrypt_text(stored: str | None) -> str | None:
    """Decrypt for model/API use; unknown kids or corrupt rows never raise."""
    if stored is None or not is_encrypted(stored):
        return stored
    try:
        _, _, rest = stored.partition(PREFIX)
        kid, _, token = rest.partition(":")
        secret = _secrets_by_kid(_parse_keys(None)).get(kid)
        if secret is None:
            logger.warning("No decryption key for kid %r", kid)
            return "[undecryptable message]"
        return _fernet_for(secret).decrypt(token.encode("ascii")).decode("utf-8")
    except Exception:
        logger.warning("Failed to decrypt a stored message", exc_info=True)
        return "[undecryptable message]"


def decrypt_context(context: list[dict] | None) -> list[dict] | None:
    """Decrypt the per-message ``content`` fields of a bug-report context snapshot."""
    if not context:
        return context
    out = []
    for entry in context:
        if isinstance(entry, dict) and isinstance(entry.get("content"), str):
            entry = {**entry, "content": decrypt_text(entry["content"])}
        out.append(entry)
    return out


def encrypt_context(context: list[dict] | None) -> list[dict] | None:
    """Encrypt the per-message ``content`` fields before storing a context snapshot."""
    if not context:
        return context
    out = []
    for entry in context:
        if isinstance(entry, dict) and isinstance(entry.get("content"), str):
            entry = {**entry, "content": encrypt_text(entry["content"])}
        out.append(entry)
    return out
