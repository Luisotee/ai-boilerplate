"""Content checks for scheduled-send prompts and the texts their agent runs write.

Ported from castanha's weekly-recap guardrails (``find_disallowed_content``),
without the Pix check (curupira takes no payments). A prompt send goes to many
chats at once, so the text carries no links, e-mail addresses or phone/CPF/CNPJ
numbers the model may have picked up from a web search, and the operator's saved
prompt may not plant one for the agent to repeat.
"""

from __future__ import annotations

import re
import unicodedata

from ..locale import t


def strip_format_chars(text: str) -> str:
    """Drop Unicode format characters (zero-width space/joiner, BOM, bidi marks).

    Otherwise a link split by a zero-width space reads as one in WhatsApp while
    slipping past a regex that sees two words.
    """
    return "".join(ch for ch in text if unicodedata.category(ch) != "Cf")


# Links: a scheme or "www.", or any host.tld with an alphabetic TLD. Not a fixed
# TLD list ("golpe.site/x" must be caught). The TLD is lowercase-only and the
# host label 2+ characters, so "p.ex." and "R$ 7.50" pass.
_URL_RE = re.compile(
    r"(https?://|www\.)\S+"
    r"|(?<![\w@.])[A-Za-z0-9][\w-]+(?:\.[\w-]+)*\.[a-z]{2,24}(?![\w@])(?:/\S*)?"
)
_EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.]+\b")
# Shaped patterns, not "any 10 digits with separators": that reads date ranges
# like "08/09 - 15/09/2026" as a phone number.
_PHONE_OR_DOCUMENT_RES = (
    # Brazilian phone: (11) 98765-4321, 11 98765 4321, +55 11 987654321
    re.compile(r"(?<![\d/])(\+?55\s?)?\(?\d{2}\)?\s?9?\d{4}[-\s]?\d{4}(?![\d/])"),
    re.compile(r"(?<!\d)\d{3}\.\d{3}\.\d{3}-\d{2}(?!\d)"),  # CPF
    re.compile(r"(?<!\d)\d{2}\.\d{3}\.\d{3}/\d{4}-\d{2}(?!\d)"),  # CNPJ
    re.compile(r"(?<![\d.,/])\d{10,14}(?![\d.,/])"),  # bare phone/CPF/CNPJ digits
)


def find_disallowed_content(text: str) -> list[str]:
    """Reasons ``text`` may not be saved as a prompt or sent as a scheduled send."""
    cleaned = strip_format_chars(text)
    reasons = []
    if _URL_RE.search(cleaned):
        reasons.append(t("guardrail.link"))
    if _EMAIL_RE.search(cleaned):
        reasons.append(t("guardrail.email"))
    if any(pattern.search(cleaned) for pattern in _PHONE_OR_DOCUMENT_RES):
        reasons.append(t("guardrail.phone_or_document"))
    return reasons
