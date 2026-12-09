"""Accent- and case-insensitive matching for user text.

Portuguese names and commands arrive both accented ("São Paulo") and not
("sao paulo"), in any case. ``fold`` maps both forms to the same string so a
plugin can compare a token from the chat with a stored name. It is deliberately
small and side-effect free: no locale tables, no database, no I/O.
"""

from __future__ import annotations

import re
import unicodedata

_WHITESPACE = re.compile(r"\s+")


def fold(text: str) -> str:
    """Return ``text`` lowercased, without combining accents, one-space separated.

    ``fold("  São   PAULO ")`` is ``"sao paulo"``.
    """
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return _WHITESPACE.sub(" ", stripped.casefold()).strip()


def matches(text: str, needle: str) -> bool:
    """True when ``needle`` occurs in ``text`` ignoring accents, case and extra spaces."""
    return fold(needle) in fold(text)
