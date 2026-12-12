"""Masking of common secret formats in the text sent to the consolidation model (ADR-0020).

Episodes hold whatever was said, including pasted keys, tokens and passwords. Every Dream pass sends
its items to a model that may be hosted by a third party, so ``mask_secrets`` replaces what looks like a
secret with ``[MASKED]`` in the copy that is sent. The stored episode is never changed. This is a
best-effort filter over well-known formats, not a guarantee: a secret in an unusual format passes.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

MASK = "[MASKED]"

# Whole-match patterns: the entire match is replaced.
_WHOLE = (
    # PEM private key blocks; an unterminated block is masked to the end of the text.
    re.compile(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----|\Z)",
        re.S,
    ),
    # JSON web tokens.
    re.compile(r"\beyJ[A-Za-z0-9_-]{6,}\.eyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}"),
    # Well-known key prefixes (OpenAI/Anthropic, GitHub, Slack, GitLab, Hugging Face, AWS, Google, Stripe).
    re.compile(
        r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
        r"|xox[abprs]-[A-Za-z0-9-]{10,}|glpat-[A-Za-z0-9_-]{16,}|hf_[A-Za-z0-9]{20,}"
        r"|(?:AKIA|ASIA)[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{30,}|[sr]k_(?:live|test)_[0-9A-Za-z]{16,})"
    ),
)

_LABEL = (
    r"(\b[\w.-]*(?:password|passwd|pwd|passphrase|secret|api[_-]?key|apikey|access[_-]?key|auth[_-]?token|token"
    r"|secret[_-]?key|private[_-]?key|credentials?)[\"']?\s*(?:[:=]|\bis\b)\s*"
)

# Patterns that keep a leading label and mask the value after it.
_LABELLED = (
    # Authorization: Bearer <token>, Basic <base64>, Token <token>
    re.compile(r"(?i)(\b(?:bearer|basic)\s+)(?!\[MASKED\])[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?i)(\bauthorization\s*[:=]\s*[\"']?token\s+)(?!\[MASKED\])[A-Za-z0-9._~+/=-]{8,}"),
    # password: "a quoted value, with spaces"
    re.compile(r"(?i)" + _LABEL + r"[\"'])(?!\[MASKED\])[^\"'\r\n]{1,200}"),
    # password = x, api_key: x, secret=x, token: x, "my password is x"
    re.compile(r"(?i)" + _LABEL + r"[\"']?)(?!\[MASKED\])[^\s\"';]{3,}"),
    # Credentials in a URL: scheme://user:password@host
    re.compile(r"(\b[a-z][a-z0-9+.-]*://[^\s/:@\"']+:)(?!\[MASKED\])[^\s/@\"']+(?=@)"),
)


def mask_secrets(text: str) -> tuple[str, int]:
    """Return ``text`` with secrets replaced by ``[MASKED]`` and the number of replacements."""
    count = 0
    for pattern in _WHOLE:
        text, n = pattern.subn(MASK, text)
        count += n
    for pattern in _LABELLED:
        text, n = pattern.subn(lambda m: m.group(1) + MASK, text)
        count += n
    return text, count


def mask_items(items: Iterable[Mapping[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Mask the ``text`` of each item. Return the masked copies and how many items had a secret."""
    out: list[dict[str, Any]] = []
    masked_items = 0
    for item in items:
        copy = dict(item)
        text = copy.get("text")
        if isinstance(text, str):
            copy["text"], n = mask_secrets(text)
            masked_items += 1 if n else 0
        out.append(copy)
    return out, masked_items
