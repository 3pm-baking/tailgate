"""Core model tests — state machine, totals, unit lookups."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from tailgate.models import (
    ALLOWED_TRANSITIONS,
    Order,
    OrderLine,
    OrderStatus,
    transition,
)

from .conftest import make_item, make_lines, slice_unit, whole_unit


def make_order(status: OrderStatus = OrderStatus.PENDING) -> Order:
    return Order(
        id="abc123",
        drop_id="d1",
        fulfillment_type="pickup",
        pickup_point_slug="downtown-market",
        lines=(
            OrderLine(item_slug="cheesecake", unit_name="slice", quantity=2, unit_price_cents=600),
        ),
        customer_name="Jane",
        customer_contact="jane@example.com",
        status=status,
        total_cents=1200,
    )


class TestStateMachine:
    @pytest.mark.parametrize(
        ("frm", "to"),
        [
            (OrderStatus.PENDING, OrderStatus.PAID),
            (OrderStatus.PENDING, OrderStatus.CANCELED),
            (OrderStatus.PENDING, OrderStatus.EXPIRED),
            (OrderStatus.PAID, OrderStatus.FULFILLED),
            (OrderStatus.PAID, OrderStatus.NO_SHOW),
            (OrderStatus.PAID, OrderStatus.CANCELED),
        ],
    )
    def test_legal_transitions(self, frm: OrderStatus, to: OrderStatus) -> None:
        order = make_order(frm)
        moved = transition(order, to, at=datetime.now(UTC))
        assert moved.status is to

    @pytest.mark.parametrize(
        ("frm", "to"),
        [
            (OrderStatus.FULFILLED, OrderStatus.CANCELED),
            (OrderStatus.CANCELED, OrderStatus.PAID),
            (OrderStatus.NO_SHOW, OrderStatus.FULFILLED),
            (OrderStatus.PENDING, OrderStatus.FULFILLED),  # must be paid first
        ],
    )
    def test_illegal_transitions_raise(self, frm: OrderStatus, to: OrderStatus) -> None:
        order = make_order(frm)
        with pytest.raises(ValueError, match="illegal transition"):
            transition(order, to)

    def test_transition_records_timestamp(self) -> None:
        at = datetime.now(UTC)
        moved = transition(make_order(), OrderStatus.PAID, at=at)
        assert moved.paid_at == at

    def test_terminal_statuses_have_no_exits(self) -> None:
        # EXPIRED is deliberately not terminal: a stale checkout link may yet
        # deliver a payment, and collected money must reach PAID. See the
        # ALLOWED_TRANSITIONS comment and test_pending_expiry.py.
        for status in (OrderStatus.FULFILLED, OrderStatus.NO_SHOW, OrderStatus.CANCELED):
            assert ALLOWED_TRANSITIONS[status] == frozenset()

    def test_expired_has_one_exit(self) -> None:
        assert ALLOWED_TRANSITIONS[OrderStatus.EXPIRED] == frozenset({OrderStatus.PAID})


class TestTotals:
    def test_item_total(self) -> None:
        order = make_order()
        assert order.item_total_cents == 1200

    def test_total_with_fee(self) -> None:
        order = make_order().model_copy(update={"fee_cents": 500})
        assert order.total_with_fee_cents == 1700


class TestItems:
    def test_unit_lookup(self) -> None:
        item = make_item()
        assert item.unit("slice").price_cents == 600
        assert item.unit("whole").price_source == "wholesale"

    def test_unit_lookup_missing_raises(self) -> None:
        with pytest.raises(KeyError, match="half"):
            make_item().unit("half")

    def test_units_for_filters_by_fulfillment(self) -> None:
        item = make_item(units=(slice_unit(), whole_unit()))
        pickup = item.units_for("pickup")
        delivery = item.units_for("delivery")
        assert [u.name for u in pickup] == ["slice", "whole"]
        assert [u.name for u in delivery] == ["whole"]  # slices are pickup-only

    def test_frozen_models_reject_mutation(self) -> None:
        item = make_item()
        with pytest.raises(ValidationError):
            item.slug = "other"


class TestOrderLines:
    def test_make_lines_helper(self) -> None:
        lines = make_lines(("cheesecake", "slice", 2), ("strudel", "whole", 1))
        assert len(lines) == 2
        assert lines[0].quantity == 2
