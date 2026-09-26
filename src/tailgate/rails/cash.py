"""Cash-at-pickup rail — built but disabled by default (the ghost rule).

No processor. Orders stay PENDING until the owner marks them paid at the
booth (owner console / CLI). ``confirm`` here is the owner action path.
"""

from __future__ import annotations

from typing import Any

from ..models import Order, OrderStatus, transition
from . import PaymentInstructions, Rail, RailError


class CashRail(Rail):
    slug = "cash"

    async def create_payment(
        self,
        order: Order,
        *,
        redirect_url: str | None = None,
        note: str | None = None,
        item_names: dict[str, str] | None = None,
        manage_note: str | None = None,
    ) -> PaymentInstructions:
        return PaymentInstructions(
            rail=self.slug,
            instructions=("Pay at pickup. Your order is reserved — bring payment to the booth."),
        )

    async def confirm(self, payload: dict[str, Any], order: Order) -> Order:
        # Owner marks cash paid at the booth. Idempotent: already-paid returns unchanged.
        if order.status is OrderStatus.PAID:
            return order
        if order.status is not OrderStatus.PENDING:
            raise RailError(f"cannot confirm cash payment for order in status {order.status}")
        return transition(order, OrderStatus.PAID)

    async def refund(self, order: Order) -> str:
        # Cash refunds happen in person; record a local reference only.
        return f"cash-refund-{order.id}"
