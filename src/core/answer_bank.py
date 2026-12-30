# src/core/answer_bank.py
"""Canonical answer bank helpers (Omkar, Dec 30, 2026).

When Omkar answers a NEW form question once (dashboard Approve on a
custom_question needs_human row), that answer is stored canonically in
ops.answer_bank (migration 019) keyed by the normalized question, and
the same question is auto-answered next time -- never asked again,
never waited on again. Only factual custom questions are banked:
per-role decisions (RTR, documents, citizen-only) are never reused
across roles. Salary AMOUNT is the exception (Omkar Dec 30, 2026):
his canonical base salary in the private profile brief is always
the answer, auto-used every time, never asked again. Only a forced
agreement accepting a posted salary below that floor is still a
per-role decision. The amount itself lives only in the private
profile / answer-bank row, never in this public repo.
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


_SALARY_WORDS = ("salary", "compensation", "pay rate", "hourly rate",
                 "base pay", "expected pay", "desired pay")
# Accepting a posted (below-floor) salary is a decision, not an amount.
_ACCEPT_WORDS = ("accept", "agree", "confirm you are comfortable",
                 "comfortable with", "acknowledge")


def is_salary_amount_question(question) -> bool:
    """True for 'what salary do you want/current/desired' amount fields.

    False for 'accept/agree to the posted $X' acceptance decisions,
    which still stop for Omkar when below his canonical floor.
    """
    q = str(question or "").lower()
    if not any(w in q for w in _SALARY_WORDS):
        return False
    return not any(w in q for w in _ACCEPT_WORDS)


def is_bankable(reason, question, answer) -> bool:
    if reason not in BANKABLE_REASONS and not (
            reason == "unagreed_salary"
            and is_salary_amount_question(question)):
        return False
    if not normalize_question(question) or not str(answer or "").strip():
        return False
    haystack = f"{question} {answer}".lower()
    return not any(t in haystack for t in _SECRET_TOKENS)
