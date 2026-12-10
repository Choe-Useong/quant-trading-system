"""Remove secrets and account details from text before it leaves the machine (LLM requests).

The free Gemini tier may use requests for training, so text sent there keeps only states,
counts, market names and error wording. Two layers:

1. Callers build the text from chosen fields (system, status, counts, names, error lines).
2. redact_text() removes what may still hide in error lines and log excerpts; find_leftovers()
   flags anything that still looks sensitive so the caller can refuse to send.
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from live_common.env import ENV_PATH

# Values shorter than this are not matched literally (KIS product codes like "01" would
# otherwise wipe digits everywhere); longer ones (keys, tokens, account numbers) are.
MIN_SECRET_LENGTH = 8

_RULES: list[tuple[re.Pattern[str], Any]] = [
    # Telegram bot token: digits:secret
    (re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{20,}"), "[TOKEN]"),
    (re.compile(r"\b[\w.+-]+@[\w-]+(\.[\w-]+)+\b"), "[EMAIL]"),
    (re.compile(r"(https?://[^\s?\"']+)\?[^\s\"']+"), r"\1?[QUERY]"),
    (re.compile(r"(?i)\b([A-Z]:[\\/]+Users[\\/]+)[^\\/\s\"']+"), r"\1[USER]"),
    (re.compile(r"\b0x[0-9a-fA-F]{16,}\b"), "[ADDR]"),
    (re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"), "[ID]"),
    # Order / account identifiers given as key=value or "key": value
    (
        re.compile(
            r"(?i)((?:order_?no|order_?id|orig_?order_?no|client_?order_?id|odno|uuid|account(?:_?no)?|acnt\w*|cano)"
            r"[\"']?\s*[:=]\s*[\"']?)(?=[\w-]*\d)[\w-]+"
        ),
        r"\1[ID]",
    ),
    # Amounts given as key=value or "key": value
    (
        re.compile(
            r"(?i)((?:\w*(?:balance|cash|equity|eval|value|amount|amt|krw|usdt|usd|price|qty|quantity|margin|pnl|"
            r"profit|fee|notional|deposit|asset))[\"']?\s*[:=]\s*[\"']?)-?[\d,]*\.?\d+(?:e-?\d+)?"
        ),
        r"\1[NUM]",
    ),
    # Dashed account numbers; dates (yyyy-mm-dd, 8 digits) are kept.
    (
        re.compile(r"\b\d{3,6}-\d{2,6}-\d{2,8}\b"),
        lambda match: "[ACCOUNT]" if sum(char.isdigit() for char in match.group(0)) >= 10 else match.group(0),
    ),
    (re.compile(r"\b\d{8}-\d{2}\b"), "[ACCOUNT]"),
    (re.compile(r"[$₩]\s?-?[\d,]+(?:\.\d+)?"), "[AMOUNT]"),
    (re.compile(r"-?\b[\d,]+(?:\.\d+)?\s*(?:KRW|USDT|USD|원|달러)"), "[AMOUNT]"),
    # API keys, secrets, signatures: long letter+digit runs without underscores or dots
    (re.compile(r"(?=[A-Za-z0-9+/=-]*\d)(?=[A-Za-z0-9+/=-]*[A-Za-z])[A-Za-z0-9+/=-]{20,}"), "[TOKEN]"),
    # Any remaining decimal number or digit run of 6+ (prices, balances, ids, file stamps).
    # Same patterns as _LEFTOVER_RULES, so nothing they flag survives redaction.
    (re.compile(r"-?\d+\.\d+(?:e-?\d+)?"), "[NUM]"),
    (re.compile(r"\d{6,}"), "[NUM]"),
]

_LEFTOVER_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("long_digits", re.compile(r"\d{6,}")),
    ("email", re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")),
    ("token", re.compile(r"(?=[A-Za-z0-9+/=-]*\d)(?=[A-Za-z0-9+/=-]*[A-Za-z])[A-Za-z0-9+/=-]{20,}")),
    ("decimal", re.compile(r"\d+\.\d+")),
]


def env_secret_values(path: Path = ENV_PATH) -> list[str]:
    """Every value in .env at least MIN_SECRET_LENGTH long (keys, tokens, account numbers, addresses)."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    values = []
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        value = line.split("=", 1)[1].strip().strip('"').strip("'")
        if len(value) >= MIN_SECRET_LENGTH:
            values.append(value)
    return sorted(set(values), key=len, reverse=True)


def redact_text(text: str, secrets: Iterable[str] | None = None) -> str:
    """text with secrets and account details replaced by [TOKEN], [ID], [NUM], [AMOUNT] ... markers."""
    result = str(text)
    for secret in env_secret_values() if secrets is None else secrets:
        if secret and len(secret) >= MIN_SECRET_LENGTH:
            result = result.replace(secret, "[SECRET]")
    for pattern, replacement in _RULES:
        result = pattern.sub(replacement, result)
    return result


def find_leftovers(text: str, secrets: Iterable[str] | None = None) -> list[str]:
    """Names of sensitive-looking patterns still in text (empty = safe to send)."""
    found = []
    for secret in env_secret_values() if secrets is None else secrets:
        if secret and len(secret) >= MIN_SECRET_LENGTH and secret in text:
            found.append("env_value")
            break
    for name, pattern in _LEFTOVER_RULES:
        if pattern.search(text):
            found.append(name)
    return found
