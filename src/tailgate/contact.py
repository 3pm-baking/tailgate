"""Classify the free-text order contact field.

`customer_contact` is deliberately uninterpreted by the core ("email or
phone"), but two integrations need to know which it is: Square checkout
pre-population (E.164 phone or raw email) and the Listmonk newsletter
subscribe (email only). This module is the single interpreter, so both
stay consistent.

Email validation is Pydantic's EmailStr (the codebase's own idiom), not a
hand-rolled regex; the client-side preorder.js regex is only the UI hint.
"""

from __future__ import annotations

import re

from pydantic import EmailStr, TypeAdapter

_email_adapter: TypeAdapter[EmailStr] = TypeAdapter(EmailStr)


def validate_email(contact: str) -> str | None:
    """The contact as a validated, normalized email, or None."""
    try:
        return _email_adapter.validate_python(contact.strip())
    except ValueError:
        return None


def looks_like_email(contact: str) -> bool:
    """True when the contact is a bare email address (the newsletter gate)."""
    return validate_email(contact) is not None


def parse_buyer_contact(contact: str) -> dict[str, str]:
    """Split the contact field into Square ``pre_populated_data`` keys.

    - email address -> ``{"buyer_email": ...}`` (normalized by EmailStr)
    - 10-digit US number (any punctuation) -> ``{"buyer_phone_number": "+1..."}``
    - 11 digits starting with 1 -> ``{"buyer_phone_number": "+..."}``
    - anything else -> ``{}`` — Square then collects the contact itself.

    Pre-population is best-effort: Square owns its checkout form and an
    unparseable contact must degrade to "Square asks", never to an error.
    """
    c = contact.strip()
    email = validate_email(c)
    if email is not None:
        return {"buyer_email": email}
    digits = re.sub(r"\D", "", c)
    if len(digits) == 10:
        return {"buyer_phone_number": f"+1{digits}"}
    if len(digits) == 11 and digits.startswith("1"):
        return {"buyer_phone_number": f"+{digits}"}
    return {}
