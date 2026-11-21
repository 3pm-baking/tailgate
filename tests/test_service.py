"""Service layer tests — order creation, validation, cancellation, webhooks."""

from __future__ import annotations

from datetime import timedelta

import pytest

from tailgate.config import load_config
from tailgate.models import FulfillmentOption, FulfillmentType, OrderStatus, PickupPoint
from tailgate.service import OrderError

from .conftest import NOW, make_drop, make_square_webhook_body


def lines_spec(item: str = "cheesecake", unit: str = "slice", qty: int = 2) -> list[dict]:
    return [{"item": item, "unit": unit, "quantity": qty}]


def seed_drop(service, **kwargs) -> None:
    service.storage.upsert_drop(make_drop("d1", **kwargs))


class TestCreateOrder:
    async def test_happy_path(self, service) -> None:
        seed_drop(service)
        result = await service.create_order(
            drop_id="d1",
            fulfillment_type="pickup",
            pickup_point_slug="downtown-market",
            lines_spec=lines_spec(),
            customer_name="Jane",
            customer_contact="jane@example.com",
            now=NOW,
        )
        assert result.order.status is OrderStatus.PENDING
        assert result.order.total_cents == 1200
        assert result.payment.redirect_url == "https://square.link/u/TESTCHECKOUT"
        stored = service.storage.get_order(result.order.id)
        assert stored is not None

    async def test_unknown_drop(self, service) -> None:
        with pytest.raises(OrderError, match="unknown_drop"):
            await service.create_order(
                drop_id="ghost",
                fulfillment_type="pickup",
                pickup_point_slug="downtown-market",
                lines_spec=lines_spec(),
                customer_name="J",
                customer_contact="j@x.com",
            )

    async def test_past_cutoff_rejected(self, service) -> None:
        seed_drop(service, pickup_cutoff=NOW)
        with pytest.raises(OrderError, match="past_cutoff"):
            await service.create_order(
                drop_id="d1",
                fulfillment_type="pickup",
                pickup_point_slug="downtown-market",
                lines_spec=lines_spec(),
                customer_name="J",
                customer_contact="j@x.com",
                now=NOW + timedelta(hours=1),
            )

    async def test_slice_not_deliverable(self, service) -> None:
        seed_drop(service, delivery=True)
        with pytest.raises(OrderError, match="unit_not_fulfillable"):
            await service.create_order(
                drop_id="d1",
                fulfillment_type="delivery",
                pickup_point_slug=None,
                lines_spec=lines_spec(unit="slice"),  # slices are pickup-only
                customer_name="J",
                customer_contact="j@x.com",
            )

    async def test_whole_unit_deliverable(self, service) -> None:
        seed_drop(service, delivery=True)
        result = await service.create_order(
            drop_id="d1",
            fulfillment_type="delivery",
            pickup_point_slug=None,
            lines_spec=[
                {"item": "cheesecake", "unit": "whole", "quantity": 1, "zone": "city-center"}
            ],
            customer_name="J",
            customer_contact="j@x.com",
        )
        assert result.order.fee_cents == 500  # tiered zone fee
        assert result.order.total_cents == 4500  # wholesale unit price

    async def test_min_order_enforced_items_only(self, service) -> None:
        seed_drop(service, delivery=True, min_order_cents=5000)
        with pytest.raises(OrderError, match="min_order"):
            await service.create_order(
                drop_id="d1",
                fulfillment_type="delivery",
                pickup_point_slug=None,
                lines_spec=[
                    {"item": "cheesecake", "unit": "whole", "quantity": 1, "zone": "city-center"}
                ],
                customer_name="J",
                customer_contact="j@x.com",
            )  # 4500 < 5000 minimum

    async def test_sold_out_rejected(self, service) -> None:
        seed_drop(service, item_caps={"cheesecake": 2})
        with pytest.raises(OrderError, match="item_cap"):
            await service.create_order(
                drop_id="d1",
                fulfillment_type="pickup",
                pickup_point_slug="downtown-market",
                lines_spec=lines_spec(qty=3),
                customer_name="J",
                customer_contact="j@x.com",
            )

    async def test_unknown_pickup_point(self, service) -> None:
        seed_drop(service)
        with pytest.raises(OrderError, match="unknown_pickup_point"):
            await service.create_order(
                drop_id="d1",
                fulfillment_type="pickup",
                pickup_point_slug="ghost",
                lines_spec=lines_spec(),
                customer_name="J",
                customer_contact="j@x.com",
            )

    async def test_disabled_cash_rail(self, service) -> None:
        cfg = service.config.model_copy(
            update={
                "rails": service.config.rails.model_copy(
                    update={"cash": service.config.rails.cash.model_copy(update={"enabled": False})}
                )
            }
        )
        service.config = cfg
        seed_drop(service)
        with pytest.raises(OrderError, match="rail_disabled"):
            await service.create_order(
                drop_id="d1",
                fulfillment_type="pickup",
                pickup_point_slug="downtown-market",
                lines_spec=lines_spec(),
                customer_name="J",
                customer_contact="j@x.com",
                rail_slug="cash",
            )

    async def test_rail_failure_releases_reservation(self, service) -> None:
        """If the rail fails after reservation, the order is released — no
        orphaned pending orders consuming capacity or the customer's limit."""
        from tailgate.rails import RailError

        seed_drop(service)

        class FailingRail:
            slug = "square"

            async def create_payment(
                self, order, *, redirect_url=None, note=None, item_names=None, manage_note=None
            ):
                raise RailError("square down")

        service.rails["square"] = FailingRail()
        with pytest.raises(RailError):
            await service.create_order(
                drop_id="d1",
                fulfillment_type="pickup",
                pickup_point_slug="downtown-market",
                lines_spec=lines_spec(),
                customer_name="Jane",
                customer_contact="jane@example.com",
                now=NOW,
            )
        # no pending orders left: capacity and customer limit are free
        assert service.storage.committed_units("d1") == {}
        orders = service.storage.list_orders(drop_id="d1")
        assert all(o.status is not OrderStatus.PENDING for o in orders)

    async def test_empty_order(self, service) -> None:
        seed_drop(service)
        with pytest.raises(OrderError, match="empty_order"):
            await service.create_order(
                drop_id="d1",
                fulfillment_type="pickup",
                pickup_point_slug="downtown-market",
                lines_spec=[],
                customer_name="J",
                customer_contact="j@x.com",
            )


class TestAvailability:
    async def test_open_drop_snapshot(self, service) -> None:
        seed_drop(service)
        data = service.availability(now=NOW)
        drop = data["drops"][0]
        assert drop["drop_id"] == "d1"
        item = drop["items"][0]
        assert item["remaining"] == 6
        assert item["sold_out"] is False
        assert item["units"][0]["price"] == "6.00"

    async def test_sold_out_reflected(self, service) -> None:
        seed_drop(service, item_caps={"cheesecake": 2})
        from tailgate.models import Order, OrderLine

        order = Order(
            id="o1",
            drop_id="d1",
            fulfillment_type="pickup",
            pickup_point_slug="downtown-market",
            lines=(
                OrderLine(
                    item_slug="cheesecake", unit_name="slice", quantity=2, unit_price_cents=600
                ),
            ),
            customer_name="J",
            customer_contact="j@x.com",
            status=OrderStatus.PAID,
        )
        service.storage.create_order(order)
        data = service.availability(now=NOW)
        assert data["drops"][0]["items"][0]["sold_out"] is True

    async def test_closed_market_reports_next_open(self, service) -> None:
        service.storage.upsert_drop(make_drop("d1", pickup_cutoff=NOW))
        service.storage.upsert_drop(make_drop("d2", pickup_cutoff=NOW + timedelta(days=7)))
        data = service.availability(now=NOW + timedelta(hours=1))
        opt = data["drops"][0]["fulfillment_options"][0]
        assert opt["status"] == "closed"
        assert opt["next_open_drop_id"] == "d2"  # the next open drop

    async def test_tax_and_newsletter_flags_published(self, service) -> None:
        """A static front end cannot know the tax rate or whether opt-in is on
        unless the API publishes both, so it would render its pre-tax sum as
        "Total" and silently hide the newsletter checkbox. Both keys must
        always be present (never omitted) so clients can branch on them."""
        seed_drop(service)
        data = service.availability(now=NOW)
        assert "tax_percent" in data
        assert data["tax_percent"] is None  # fixture config sets no tax
        assert "newsletter_enabled" in data
        assert data["newsletter_enabled"] is True  # fixture config enables it

    async def test_tax_percent_reflects_config(self, storage, square_rail) -> None:
        from tailgate.rails.cash import CashRail
        from tailgate.service import TailgateService

        taxed = load_config(
            data={
                "schema_version": 1,
                "server": {
                    "db_path": str(storage.path),
                    "base_url": "https://preorder.example.com",
                    "site_origin": "https://shop.example.com",
                    "admin": {"password": "p", "session_secret": "s"},
                },
                "rails": {
                    "square": {
                        "enabled": True,
                        "access_token": "t",
                        "location_id": "L",
                        "webhook_signature_key": "k",
                        "tax_percent": 2.0,
                    }
                },
            }
        )
        service = TailgateService(taxed, storage, {"square": square_rail, "cash": CashRail()})
        service.storage.upsert_drop(make_drop("d1", pickup_cutoff=NOW + timedelta(days=2)))
        assert service.availability(now=NOW)["tax_percent"] == 2.0

    async def test_pickup_at_and_windows_exposed(self, service) -> None:
        pickup_at = NOW + timedelta(days=2, hours=6)
        point = PickupPoint(
            slug="downtown-market",
            label="Downtown Farmers Market",
            window_start="15:30",
            window_end="18:30",
        )
        drop = make_drop("d1", pickup_cutoff=NOW + timedelta(days=2))
        drop = drop.model_copy(
            update={
                "fulfillment_options": (
                    FulfillmentOption(
                        type=FulfillmentType.PICKUP,
                        cutoff=NOW + timedelta(days=2),
                        pickup_at=pickup_at,
                        pickup_points=(point,),
                    ),
                )
            }
        )
        service.storage.upsert_drop(drop)
        opt = service.availability(now=NOW)["drops"][0]["fulfillment_options"][0]
        assert opt["pickup_at"] == pickup_at.isoformat()
        assert opt["pickup_points"][0]["window_start"] == "15:30"
        assert opt["pickup_points"][0]["window_end"] == "18:30"

    async def test_pickup_at_none_when_unset(self, service) -> None:
        seed_drop(service)
        opt = service.availability(now=NOW)["drops"][0]["fulfillment_options"][0]
        assert opt["pickup_at"] is None
        assert opt["pickup_points"][0]["window_start"] is None
        assert opt["pickup_points"][0]["window_end"] is None


class TestRecoveryTokens:
    async def test_recovery_token_roundtrip(self, service) -> None:
        token = service.recovery_token("o1")
        assert service.resolve_status_token(token) == "o1"

    async def test_recovery_token_accepted_by_cancel(self, service) -> None:
        seed_drop(service)
        created = await service.create_order(
            drop_id="d1",
            fulfillment_type="pickup",
            pickup_point_slug="downtown-market",
            lines_spec=[{"item": "cheesecake", "unit": "slice", "quantity": 1}],
            customer_name="J",
            customer_contact="j@x.com",
        )
        order_ref = created.order.id
        token = service.recovery_token(order_ref)
        order = await service.cancel_order(order_ref, token=token)
        assert order.status is OrderStatus.CANCELED

    async def test_recovery_token_expiry(self, service) -> None:
        from itsdangerous import BadSignature

        token = service.recovery_token("o1")
        with pytest.raises(BadSignature):
            service._recovery_signer().loads(token, max_age=-1)
        assert service.verify_recovery_token(token) == "o1"  # sanity: valid now


class TestLookupOrders:
    async def test_sends_email_with_fresh_link(self, service, storage) -> None:
        from tailgate.config import NotifierConfig
        from tailgate.notifier import EmailNotifier

        seed_drop(service)
        await service.create_order(
            drop_id="d1",
            fulfillment_type="pickup",
            pickup_point_slug="downtown-market",
            lines_spec=[{"item": "cheesecake", "unit": "slice", "quantity": 1}],
            customer_name="J",
            customer_contact="jane@example.com",
        )
        import tempfile

        outbox = tempfile.mkdtemp()
        service.notifier = EmailNotifier(
            NotifierConfig(enabled=True, backend="file", outbox_dir=outbox)
        )
        summaries = await service.lookup_orders("Jane@example.com")  # case-insensitive
        assert len(summaries) == 1
        assert summaries[0]["items"] == ["cheesecake (slice) ×1"]
        assert summaries[0]["contact_masked"].startswith("j")
        files = list(__import__("pathlib").Path(outbox).glob("*.txt"))
        assert len(files) == 1
        content = files[0].read_text()
        assert "jane@example.com" in content
        assert "/order-status/?ref=" in content

    async def test_no_email_for_unknown_contact(self, service) -> None:
        import tempfile

        from tailgate.config import NotifierConfig
        from tailgate.notifier import EmailNotifier

        outbox = tempfile.mkdtemp()
        service.notifier = EmailNotifier(
            NotifierConfig(enabled=True, backend="file", outbox_dir=outbox)
        )
        assert await service.lookup_orders("nobody@example.com") == []
        assert not list(__import__("pathlib").Path(outbox).iterdir())

    async def test_disabled_notifier_noop(self, service) -> None:
        assert await service.lookup_orders("jane@example.com") == []

    async def test_phone_contact_skipped(self, service) -> None:
        import tempfile

        from tailgate.config import NotifierConfig
        from tailgate.notifier import EmailNotifier

        outbox = tempfile.mkdtemp()
        service.notifier = EmailNotifier(
            NotifierConfig(enabled=True, backend="file", outbox_dir=outbox)
        )
        assert await service.lookup_orders("555-1234") == []


class TestWebhook:
    async def test_payment_webhook_marks_paid(self, service) -> None:
        seed_drop(service)
        result = await service.create_order(
            drop_id="d1",
            fulfillment_type="pickup",
            pickup_point_slug="downtown-market",
            lines_spec=lines_spec(),
            customer_name="J",
            customer_contact="j@x.com",
        )
        import json

        payload = json.loads(make_square_webhook_body(result.order.id))
        updated = await service.handle_webhook("square", payload, result.order.id)
        assert updated.status is OrderStatus.PAID

    async def test_webhook_idempotent(self, service) -> None:
        seed_drop(service)
        result = await service.create_order(
            drop_id="d1",
            fulfillment_type="pickup",
            pickup_point_slug="downtown-market",
            lines_spec=lines_spec(),
            customer_name="J",
            customer_contact="j@x.com",
        )
        import json

        payload = json.loads(make_square_webhook_body(result.order.id))
        first = await service.handle_webhook("square", payload, result.order.id)
        second = await service.handle_webhook("square", payload, result.order.id)
        assert first.paid_at == second.paid_at

    async def test_webhook_unknown_order_ignored(self, service) -> None:
        import json

        payload = json.loads(make_square_webhook_body("ghost"))
        assert await service.handle_webhook("square", payload, "ghost") is None


class TestCancellation:
    async def test_cancel_pending_releases(self, service) -> None:
        seed_drop(service)
        result = await service.create_order(
            drop_id="d1",
            fulfillment_type="pickup",
            pickup_point_slug="downtown-market",
            lines_spec=lines_spec(),
            customer_name="J",
            customer_contact="j@x.com",
        )
        token = service.status_token(result.order.id)
        canceled = await service.cancel_order(result.order.id, token=token, now=NOW)
        assert canceled.status is OrderStatus.CANCELED
        assert service.storage.committed_units("d1") == {}

    async def test_cancel_paid_refunds(self, service) -> None:
        seed_drop(service)
        result = await service.create_order(
            drop_id="d1",
            fulfillment_type="pickup",
            pickup_point_slug="downtown-market",
            lines_spec=lines_spec(),
            customer_name="J",
            customer_contact="j@x.com",
        )
        service.storage.update_order_status(result.order.id, OrderStatus.PAID, rail_ref="PAY1")
        token = service.status_token(result.order.id)
        canceled = await service.cancel_order(result.order.id, token=token, now=NOW)
        assert canceled.status is OrderStatus.CANCELED
        assert canceled.refund_ref == "R123"

    async def test_cancel_after_cutoff_blocked(self, service) -> None:
        seed_drop(service, pickup_cutoff=NOW)
        result = await service.create_order(
            drop_id="d1",
            fulfillment_type="pickup",
            pickup_point_slug="downtown-market",
            lines_spec=lines_spec(),
            customer_name="J",
            customer_contact="j@x.com",
            now=NOW,
        )
        service.storage.update_order_status(result.order.id, OrderStatus.PAID)
        token = service.status_token(result.order.id)
        with pytest.raises(OrderError, match="past_cutoff"):
            await service.cancel_order(result.order.id, token=token, now=NOW + timedelta(hours=2))

    async def test_owner_bypasses_window(self, service) -> None:
        seed_drop(service, pickup_cutoff=NOW)
        result = await service.create_order(
            drop_id="d1",
            fulfillment_type="pickup",
            pickup_point_slug="downtown-market",
            lines_spec=lines_spec(),
            customer_name="J",
            customer_contact="j@x.com",
            now=NOW,
        )
        service.storage.update_order_status(result.order.id, OrderStatus.PAID)
        canceled = await service.cancel_order(
            result.order.id, owner=True, now=NOW + timedelta(hours=2)
        )
        assert canceled.status is OrderStatus.CANCELED

    async def test_bad_token_rejected(self, service) -> None:
        seed_drop(service)
        result = await service.create_order(
            drop_id="d1",
            fulfillment_type="pickup",
            pickup_point_slug="downtown-market",
            lines_spec=lines_spec(),
            customer_name="J",
            customer_contact="j@x.com",
        )
        with pytest.raises(OrderError, match="bad_token"):
            await service.cancel_order(result.order.id, token="forged", now=NOW)

    async def test_cancel_fulfilled_rejected(self, service) -> None:
        seed_drop(service)
        result = await service.create_order(
            drop_id="d1",
            fulfillment_type="pickup",
            pickup_point_slug="downtown-market",
            lines_spec=lines_spec(),
            customer_name="J",
            customer_contact="j@x.com",
        )
        service.storage.update_order_status(result.order.id, OrderStatus.PAID)
        service.fulfill_order(result.order.id)
        token = service.status_token(result.order.id)
        with pytest.raises(OrderError, match="already_fulfilled"):
            await service.cancel_order(result.order.id, token=token, now=NOW)


class TestFulfillment:
    async def test_fulfill_marks_paid_order(self, service) -> None:
        seed_drop(service)
        result = await service.create_order(
            drop_id="d1",
            fulfillment_type="pickup",
            pickup_point_slug="downtown-market",
            lines_spec=lines_spec(),
            customer_name="J",
            customer_contact="j@x.com",
        )
        service.storage.update_order_status(result.order.id, OrderStatus.PAID)
        fulfilled = service.fulfill_order(result.order.id)
        assert fulfilled.status is OrderStatus.FULFILLED

    async def test_no_show(self, service) -> None:
        seed_drop(service)
        result = await service.create_order(
            drop_id="d1",
            fulfillment_type="pickup",
            pickup_point_slug="downtown-market",
            lines_spec=lines_spec(),
            customer_name="J",
            customer_contact="j@x.com",
        )
        service.storage.update_order_status(result.order.id, OrderStatus.PAID)
        marked = service.fulfill_order(result.order.id, no_show=True)
        assert marked.status is OrderStatus.NO_SHOW


class TestStatusTokens:
    async def test_roundtrip(self, service) -> None:
        seed_drop(service)
        result = await service.create_order(
            drop_id="d1",
            fulfillment_type="pickup",
            pickup_point_slug="downtown-market",
            lines_spec=lines_spec(),
            customer_name="J",
            customer_contact="j@x.com",
        )
        token = service.status_token(result.order.id)
        assert service.verify_status_token(token) == result.order.id

    async def test_tampered_token_rejected(self, service) -> None:
        assert service.verify_status_token("tampered.token.here") is None
