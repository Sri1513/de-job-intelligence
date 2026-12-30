# src/core/answer_bank.py
"""Canonical answer bank helpers (Omkar, Dec 30, 2026).

When Omkar answers a NEW form question once (dashboard Approve on a
custom_question needs_human row), that answer is stored canonically in
ops.answer_bank (migration 019) keyed by the normalized question, and
the same question is auto-answered next time -- never asked again,
never waited on again. Only factual custom questions are banked:
per-role decisions (RTR, documents, citizen-only) are never reused
across roles. Salary is the exception (Omkar Dec 30, 2026): main
goal is to submit the application. No salary amount and no forced
agreement accepting a posted salary -- even below his canonical
base -- ever stops for Omkar; accept and apply. Flexible quoting
(no range = canonical base; higher posted range = competitive
quote near its low end) lives in the private profile brief. The
amount itself lives only in the private profile / answer-bank row,
never in this public repo.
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
# Accepting a posted salary (even below canonical base) is also
# auto-decided: Omkar Dec 30, 2026 -- go with apply, main goal is
# to submit. It never parks needs_human.
_ACCEPT_WORDS = ("accept", "agree", "confirm you are comfortable",
                 "comfortable with", "acknowledge")


def is_salary_amount_question(question) -> bool:
    """True for 'what salary do you want/current/desired' amounts."""
    q = str(question or "").lower()
    if not any(w in q for w in _SALARY_WORDS):
        return False
    return not any(w in q for w in _ACCEPT_WORDS)


def is_salary_question(question) -> bool:
    """Any salary field: amount OR accept/agree to a posted salary.

    Neither ever parks needs_human (Omkar Dec 30, 2026): quote per
    the private profile's flexible rule, accept a posted salary
    even below canonical base, and submit.
    """
    q = str(question or "").lower()
    if any(w in q for w in _SALARY_WORDS):
        return True
    # e.g. "Accept $88,920?" -- acceptance of a stated amount.
    return bool(re.search(r"\$\s*[\d,]+", q)) and any(
        w in q for w in _ACCEPT_WORDS)


def is_bankable(reason, question, answer) -> bool:
    if reason not in BANKABLE_REASONS and not (
            reason == "unagreed_salary"
            and is_salary_amount_question(question)):
        return False
    if not normalize_question(question) or not str(answer or "").strip():
        return False
    haystack = f"{question} {answer}".lower()
    return not any(t in haystack for t in _SECRET_TOKENS)
