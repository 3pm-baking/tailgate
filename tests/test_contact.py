"""Contact classification: free-text "email or phone" into typed pieces."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from tailgate.contact import looks_like_email, parse_buyer_contact, validate_email


class TestValidateEmail:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("wd6022@gmail.com", "wd6022@gmail.com"),
            ("  Jess@Example.COM ", "Jess@example.com"),  # domain normalized
            ("jess+sullivan@example.co.uk", "jess+sullivan@example.co.uk"),
        ],
    )
    def test_accepts(self, raw: str, expected: str) -> None:
        assert validate_email(raw) == expected

    @pytest.mark.parametrize(
        "raw",
        [
            "(845) 721-0350",  # phone
            "8457210350",
            "not-an-email",
            "jess@",
            "@example.com",
            "jess example.com",  # space: neither email nor phone digits
            "",
        ],
    )
    def test_rejects(self, raw: str) -> None:
        assert validate_email(raw) is None

    def test_emailstr_raises_on_garbage(self) -> None:
        adapter = __import__("tailgate.contact", fromlist=["_email_adapter"])._email_adapter
        with pytest.raises(ValidationError):
            adapter.validate_python("not-an-email")


class TestLooksLikeEmail:
    def test_gate_matches_validate(self) -> None:
        assert looks_like_email(" jess@example.com ") is True
        assert looks_like_email("(845) 721-0350") is False


class TestParseBuyerContact:
    def test_email(self) -> None:
        assert parse_buyer_contact("Jess@Example.com") == {"buyer_email": "Jess@example.com"}

    @pytest.mark.parametrize(
        ("raw", "e164"),
        [
            ("(845) 721-0350", "+18457210350"),
            ("845-721-0350", "+18457210350"),
            ("8457210350", "+18457210350"),
            ("1 845 721 0350", "+18457210350"),
        ],
    )
    def test_us_phone_normalizes_to_e164(self, raw: str, e164: str) -> None:
        assert parse_buyer_contact(raw) == {"buyer_phone_number": e164}

    def test_unclassifiable_degrades_to_empty(self) -> None:
        # Square then collects the contact itself; never an error
        assert parse_buyer_contact("find me at the stand") == {}

    def test_international_number_not_guessable(self) -> None:
        # 12 digits: not a 10-digit US number, not 11-with-1; Square asks
        assert parse_buyer_contact("+44 20 7946 0958") == {}
