"""The fixed test account the class key signs in as.

The account is deliberately not a real Google identity: its `sub` is not a
numeric Google subject, so no Google sign-in can ever collide with it, and its
address ends in the reserved `.invalid` top-level domain, so no message is sent
there. It has an ordinary account's rights and is never an operator.
"""

from __future__ import annotations

from typing import Any

__all__ = [
    "GRADER_CREDIT_TARGET_CENTS",
    "GRADER_EMAIL",
    "GRADER_NAME",
    "GRADER_SUB",
    "is_grader_identity",
    "is_undeliverable_address",
]

#: Google issues numeric subject ids; this one can never be issued by Google.
GRADER_SUB = "grader-ai-test-account"
GRADER_NAME = "AI Grader"
GRADER_EMAIL = "ai-grader@storybook.invalid"

#: How much test credit the account is kept topped up to at sign-in, in cents.
GRADER_CREDIT_TARGET_CENTS = 10_000


def is_grader_identity(*, sub: str = "", email: str = "") -> bool:
    """Whether a session belongs to the fixed test account."""
    return sub.strip() == GRADER_SUB or email.strip().casefold() == GRADER_EMAIL


def is_undeliverable_address(email: str) -> bool:
    """Whether an address is on the reserved `.invalid` domain and cannot receive mail."""
    domain = email.strip().casefold().rsplit("@", 1)[-1].rstrip(".")
    return domain == "invalid" or domain.endswith(".invalid")


def is_grader_session(session: Any) -> bool:
    """Whether this request's session is the fixed test account."""
    return bool(
        session is not None
        and getattr(session, "is_person", False)
        and is_grader_identity(
            sub=str(getattr(session, "sub", "")),
            email=str(getattr(session, "email", "")),
        )
    )
