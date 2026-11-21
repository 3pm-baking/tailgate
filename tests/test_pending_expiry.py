"""Pending-order expiry — abandoned checkouts don't sit pending forever."""

from __future__ import annotations

import json
from datetime import timedelta

from tailgate.models import OrderStatus

from .conftest import NOW, make_square_webhook_body
from .test_service import lines_spec, seed_drop


async def _new_pending(service):
    seed_drop(service)
    return await service.create_order(
        drop_id="d1",
        fulfillment_type="pickup",
        pickup_point_slug="downtown-market",
        lines_spec=lines_spec(),
        customer_name="J",
        customer_contact="j@x.com",
        now=NOW,
    )


async def test_stale_pending_flips_to_expired(service) -> None:
    result = await _new_pending(service)
    drop = service.storage.get_drop("d1")
    cutoff = drop.option(result.order.fulfillment_type).cutoff
    sweep_at = cutoff + timedelta(hours=service.config.orders.pending_expiry_grace_hours + 1)
    expired = service.expire_stale_pending(now=sweep_at)
    assert [o.id for o in expired] == [result.order.id]
    assert service.storage.get_order(result.order.id).status is OrderStatus.EXPIRED


async def test_within_grace_stays_pending(service) -> None:
    result = await _new_pending(service)
    drop = service.storage.get_drop("d1")
    cutoff = drop.option(result.order.fulfillment_type).cutoff
    sweep_at = cutoff + timedelta(hours=service.config.orders.pending_expiry_grace_hours - 1)
    assert service.expire_stale_pending(now=sweep_at) == []
    assert service.storage.get_order(result.order.id).status is OrderStatus.PENDING


async def test_paid_order_never_expire(service) -> None:
    result = await _new_pending(service)
    service.storage.update_order_status(result.order.id, OrderStatus.PAID)
    drop = service.storage.get_drop("d1")
    cutoff = drop.option(result.order.fulfillment_type).cutoff
    sweep_at = cutoff + timedelta(hours=service.config.orders.pending_expiry_grace_hours + 1)
    assert all(o.id != result.order.id for o in service.expire_stale_pending(now=sweep_at))
    assert service.storage.get_order(result.order.id).status is OrderStatus.PAID


async def test_late_payment_beats_expiry(service) -> None:
    """A webhook for an expired abandoned checkout still lands as PAID —
    money is honored over expiry (operator refunds manually if mistaken)."""
    result = await _new_pending(service)
    drop = service.storage.get_drop("d1")
    cutoff = drop.option(result.order.fulfillment_type).cutoff
    sweep_at = cutoff + timedelta(hours=service.config.orders.pending_expiry_grace_hours + 1)
    service.expire_stale_pending(now=sweep_at)
    assert service.storage.get_order(result.order.id).status is OrderStatus.EXPIRED
    payload = json.loads(make_square_webhook_body(result.order.id))
    updated = await service.handle_webhook("square", payload, result.order.id)
    assert updated.status is OrderStatus.PAID
