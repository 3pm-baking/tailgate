"""Cash rail tests — the built-but-disabled manual rail."""

from __future__ import annotations

import pytest

from tailgate.models import OrderStatus, transition
from tailgate.rails import RailError
from tailgate.rails.cash import CashRail

from .conftest import make_order


class TestCashRail:
    async def test_instructions_no_redirect(self) -> None:
        result = await CashRail().create_payment(make_order())
        assert result.redirect_url is None
        assert "Pay at pickup" in result.instructions

    async def test_confirm_marks_pending_paid(self) -> None:
        rail = CashRail()
        updated = await rail.confirm({}, make_order())
        assert updated.status is OrderStatus.PAID

    async def test_confirm_idempotent(self) -> None:
        rail = CashRail()
        paid = await rail.confirm({}, make_order())
        again = await rail.confirm({}, paid)
        assert again.status is OrderStatus.PAID

    async def test_confirm_illegal_state_raises(self) -> None:
        rail = CashRail()
        fulfilled = transition(make_order(), OrderStatus.PAID)
        fulfilled = transition(fulfilled, OrderStatus.FULFILLED)
        with pytest.raises(RailError, match="cannot confirm"):
            await rail.confirm({}, fulfilled)

    async def test_refund_is_local_reference(self) -> None:
        ref = await CashRail().refund(make_order())
        assert ref.startswith("cash-refund-")
