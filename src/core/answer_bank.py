# src/core/answer_bank.py
"""Canonical answer bank helpers (Omkar, Dec 30, 2026).

When Omkar answers a NEW form question once (dashboard Approve on a
custom_question needs_human row), that answer is stored canonically in
ops.answer_bank (migration 019) keyed by the normalized question, and
the same question is auto-answered next time -- never asked again,
never waited on again. Only factual custom questions are banked:
per-role decisions (salary acceptance, RTR, documents, citizen-only)
are never reused across roles.
"""
import re

# Reasons whose answers are reusable facts, not per-role decisions.
BANKABLE_REASONS = frozenset({"custom_question"})

_SECRET_TOKENS = (
    "password", "passwd", "secret", "token", "ssn",
    "social security", "date of birth", "dob",
)


def normalize_question(question: str) -> str:
    """Stable key: case/punctuation/whitespace differences collapse."""
    return re.sub(r"[^a-z0-9]+", " ", str(question or "").lower()).strip()


def is_bankable(reason, question, answer) -> bool:
    if reason not in BANKABLE_REASONS:
        return False
    if not normalize_question(question) or not str(answer or "").strip():
        return False
    haystack = f"{question} {answer}".lower()
    return not any(t in haystack for t in _SECRET_TOKENS)
