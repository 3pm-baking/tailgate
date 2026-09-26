"""Tests for tailgate.ics — RFC 5545 event generation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from tailgate.ics import _ics_escape, _ics_fold, order_event_ics
from tailgate.models import FulfillmentOption, FulfillmentType

from .conftest import make_lines, make_order, make_pickup_point

PICKUP_AT = datetime(2026, 10, 3, 13, 0, tzinfo=UTC)  # 9 AM ET


def make_option(window: tuple[str, str] | None = None) -> FulfillmentOption:
    point = make_pickup_point()
    if window:
        point = point.model_copy(
            update={"window_start": window[0], "window_end": window[1], "address": "718 Haywood"}
        )
    return FulfillmentOption(
        type=FulfillmentType.PICKUP,
        cutoff=PICKUP_AT - timedelta(days=2),
        pickup_at=PICKUP_AT,
        pickup_points=(point,),
    )


def make_ics(**overrides) -> str:
    order = make_order()
    option = overrides.pop("option", make_option(("09:00", "12:00")))
    kwargs = {
        "merchant_name": "Example Bakery",
        "contact_email": "orders@example.com",
        "point_label": "West Asheville Tailgate Market",
        "point_address": "718 Haywood Rd., Asheville, NC 28806",
        "window_start": "09:00",
        "window_end": "12:00",
        "tz_name": "America/New_York",
        "domain": "shop.example.com",
    }
    kwargs.update(overrides)
    return order_event_ics(order, option, **kwargs)


class TestEscape:
    def test_escapes_specials(self) -> None:
        assert _ics_escape("a;b,c\nd") == "a\\;b\\,c\\nd"

    def test_backslash_first(self) -> None:
        assert _ics_escape("a\\b;c") == "a\\\\b\\;c"


class TestFold:
    def test_short_line_untouched(self) -> None:
        assert _ics_fold("SUMMARY:hi") == ["SUMMARY:hi"]

    def test_ascii_folds_at_75(self) -> None:
        line = "DESCRIPTION:" + "x" * 100
        folded = _ics_fold(line)
        assert all(len(part.encode()) <= 75 for part in folded)
        assert "".join(p[1:] if i else p for i, p in enumerate(folded)) == line

    def test_multibyte_never_split(self) -> None:
        line = "DESCRIPTION:" + "ü" * 100
        folded = _ics_fold(line)
        assert all(len(part.encode()) <= 75 for part in folded)
        # reassembly must reproduce the original exactly
        assert "".join(p[1:] if i else p for i, p in enumerate(folded)) == line
        # and every ü survives intact
        assert "".join(folded).count("ü") == 100


class TestEventTimes:
    def test_window_interpreted_in_drop_tz(self) -> None:
        # pickup_at is 13:00 UTC = 9 AM ET; the 09:00–12:00 window is local
        # wall clock, so the event must run 13:00–16:00 UTC.
        ics = make_ics()
        assert "DTSTART:20261003T130000Z" in ics
        assert "DTEND:20261003T160000Z" in ics

    def test_no_window_defaults_two_hours(self) -> None:
        ics = make_ics(window_start=None, window_end=None)
        assert "DTSTART:20261003T130000Z" in ics
        assert "DTEND:20261003T150000Z" in ics

    def test_no_pickup_at_raises(self) -> None:
        option = FulfillmentOption(
            type=FulfillmentType.PICKUP,
            cutoff=PICKUP_AT - timedelta(days=2),
            pickup_at=None,
            pickup_points=(make_pickup_point(),),
        )
        with pytest.raises(ValueError, match="pickup_at"):
            make_ics(option=option)


class TestOrderEventIcs:
    def test_structure_and_uid(self) -> None:
        ics = make_ics()
        assert ics.startswith("BEGIN:VCALENDAR\r\n")
        assert ics.endswith("END:VCALENDAR\r\n")
        assert "UID:" in ics
        assert "VERSION:2.0" in ics
        assert "PRODID:" in ics

    def test_summary_location_description(self) -> None:
        ics = make_ics()
        assert "SUMMARY:Example Bakery — pickup at West Asheville Tailgate Market" in ics
        assert "LOCATION:718 Haywood Rd.\\, Asheville\\, NC 28806" in ics
        assert "DESCRIPTION:Order" in ics

    def test_uid_domain_from_site_origin(self) -> None:
        ics = make_ics(domain="example.com")
        assert "UID:abc123@example.com" in ics

    def test_lines_in_description(self) -> None:
        order = make_order()
        order = order.model_copy(
            update={"lines": make_lines(("cheesecake", "slice", 2), ("brownie", "whole", 1))}
        )
        ics = order_event_ics(
            order,
            make_option(("09:00", "12:00")),
            merchant_name="B",
            point_label="L",
            domain="d.example",
        )
        assert "cheesecake (slice) x2\\; brownie (whole) x1" in ics

    def test_fulfillment_word_delivery(self) -> None:
        ics = make_ics(fulfillment_word="delivery")
        assert "SUMMARY:Example Bakery — delivery at" in ics
