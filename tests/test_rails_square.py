"""Square rail tests — mocked HTTP via httpx.MockTransport (no network)."""

from __future__ import annotations

import httpx2 as httpx
import pytest

from tailgate.models import OrderLine, OrderStatus
from tailgate.rails import RailError
from tailgate.rails.square import SquareRail

from .conftest import (
    make_order,
    make_square_webhook_body,
    square_signature,
)


def completed_payload(order_id: str, payment_id: str = "PAY1") -> dict:
    import json

    return json.loads(make_square_webhook_body(order_id, "COMPLETED", payment_id))


class TestCreatePayment:
    async def test_returns_checkout_url(self, square_rail: SquareRail) -> None:
        result = await square_rail.create_payment(make_order())
        assert result.redirect_url == "https://square.link/u/TESTCHECKOUT"
        assert result.rail == "square"

    async def test_line_items_mirror_order(self, square_rail, square_transport) -> None:
        order = make_order().model_copy(
            update={
                "lines": (
                    OrderLine(
                        item_slug="cheesecake", unit_name="slice", quantity=2, unit_price_cents=600
                    ),
                ),
                "fee_cents": 500,
            }
        )
        await square_rail.create_payment(order)
        request = square_transport.calls[0]
        body = json_loads(request.content)
        items = body["order"]["line_items"]
        assert len(items) == 2  # order line + delivery fee
        assert items[0]["quantity"] == "2"
        assert items[0]["base_price_money"]["amount"] == 600
        assert items[1]["name"] == "Delivery fee"
        assert body["order"]["reference_id"] == order.id

    async def test_idempotency_key_stable_per_order(self, square_rail, square_transport) -> None:
        order = make_order()
        await square_rail.create_payment(order)
        await square_rail.create_payment(order)
        k1 = json_loads(square_transport.calls[0].content)["idempotency_key"]
        k2 = json_loads(square_transport.calls[1].content)["idempotency_key"]
        assert k1 == k2  # same order -> same idempotency key

    async def test_note_attached_to_line_items(self, square_rail, square_transport) -> None:
        order = make_order()
        note = "Pickup: Downtown Farmers Market, Tue Sep 29 15:30–18:30"
        await square_rail.create_payment(order, note=note)
        items = json_loads(square_transport.calls[0].content)["order"]["line_items"]
        assert all(item["note"] == note for item in items)

    async def test_no_note_omits_field(self, square_rail, square_transport) -> None:
        await square_rail.create_payment(make_order())
        items = json_loads(square_transport.calls[0].content)["order"]["line_items"]
        assert all("note" not in item for item in items)

    async def test_email_contact_pre_populates_checkout(
        self, square_rail, square_transport
    ) -> None:
        # the buyer typed their contact once in the cart; Square's page
        # should not ask again
        order = make_order().model_copy(update={"customer_contact": "jane@example.com"})
        await square_rail.create_payment(order)
        body = json_loads(square_transport.calls[0].content)
        assert body["pre_populated_data"] == {"buyer_email": "jane@example.com"}

    async def test_phone_contact_pre_populates_e164(self, square_rail, square_transport) -> None:
        order = make_order().model_copy(update={"customer_contact": "(845) 721-0350"})
        await square_rail.create_payment(order)
        body = json_loads(square_transport.calls[0].content)
        assert body["pre_populated_data"] == {"buyer_phone_number": "+18457210350"}

    async def test_unparseable_contact_omits_pre_populated(
        self, square_rail, square_transport
    ) -> None:
        order = make_order().model_copy(update={"customer_contact": "find me at the stand"})
        await square_rail.create_payment(order)
        assert "pre_populated_data" not in json_loads(square_transport.calls[0].content)

    async def test_no_tax_by_default(self, square_rail, square_transport) -> None:
        await square_rail.create_payment(make_order())
        assert "taxes" not in json_loads(square_transport.calls[0].content)["order"]

    async def test_tax_percent_adds_additive_order_tax(self, config, square_transport) -> None:
        sq = config.rails.square
        rail = SquareRail(
            access_token=sq.access_token,
            location_id=sq.location_id,
            api_version=sq.api_version,
            environment=sq.environment,
            webhook_signature_key=sq.webhook_signature_key,
            tax_percent=2.0,
            tax_name="NC Sales Tax",
            client=httpx.AsyncClient(
                transport=httpx.MockTransport(square_transport),
                base_url="https://connect.squareupsandbox.com",
            ),
        )
        await rail.create_payment(make_order())
        taxes = json_loads(square_transport.calls[0].content)["order"]["taxes"]
        assert taxes == [
            {
                "name": "NC Sales Tax",
                "percentage": "2.0",
                "type": "ADDITIVE",
                "scope": "ORDER",
            }
        ]

    async def test_zero_percent_still_sends_tax(self, config, square_transport) -> None:
        """0.0 is an explicit zero-rate tax, distinct from unset (None)."""
        sq = config.rails.square
        rail = SquareRail(
            access_token=sq.access_token,
            location_id=sq.location_id,
            api_version=sq.api_version,
            environment=sq.environment,
            webhook_signature_key=sq.webhook_signature_key,
            tax_percent=0.0,
            client=httpx.AsyncClient(
                transport=httpx.MockTransport(square_transport),
                base_url="https://connect.squareupsandbox.com",
            ),
        )
        await rail.create_payment(make_order())
        taxes = json_loads(square_transport.calls[0].content)["order"]["taxes"]
        assert taxes[0]["percentage"] == "0.0"

    async def test_api_error_raises_rail_error(self, config) -> None:
        def failing_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, json={"errors": [{"detail": "bad request"}]})

        rail = SquareRail(
            access_token="tok",
            location_id="L1",
            client=httpx.AsyncClient(
                transport=httpx.MockTransport(failing_handler),
                base_url="https://connect.squareupsandbox.com",
            ),
        )
        with pytest.raises(RailError, match="create_payment failed"):
            await rail.create_payment(make_order())

    async def test_missing_token_raises(self, config) -> None:
        rail = SquareRail(access_token=None, location_id="L1")
        with pytest.raises(RailError, match="access_token"):
            await rail.create_payment(make_order())


class TestConfirm:
    async def test_completed_marks_paid(self, square_rail) -> None:
        order = make_order()
        updated = await square_rail.confirm(completed_payload(order.id), order)
        assert updated.status is OrderStatus.PAID
        assert updated.paid_at is not None
        assert updated.rail_ref == "PAY1"  # stored for refunds

    async def test_non_completed_leaves_untouched(self, square_rail) -> None:
        order = make_order()
        payload = completed_payload(order.id)
        payload["data"]["object"]["payment"]["status"] = "PENDING"
        updated = await square_rail.confirm(payload, order)
        assert updated.status is OrderStatus.PENDING

    async def test_idempotent_replay(self, square_rail) -> None:
        order = make_order()
        paid = await square_rail.confirm(completed_payload(order.id), order)
        again = await square_rail.confirm(completed_payload(order.id), paid)
        assert again.status is OrderStatus.PAID
        assert again.paid_at == paid.paid_at

    async def test_payment_id_mismatch_raises(self, square_rail) -> None:
        order = make_order().model_copy(update={"rail_ref": "OTHER"})
        with pytest.raises(RailError, match="mismatch"):
            await square_rail.confirm(completed_payload(order.id, payment_id="PAY1"), order)


class TestRefund:
    async def test_refund_returns_reference(self, square_rail, square_transport) -> None:
        order = make_order().model_copy(
            update={"status": OrderStatus.PAID, "rail_ref": "PAY1", "total_cents": 1200}
        )
        ref = await square_rail.refund(order)
        assert ref == "R123"
        lookup, refund = square_transport.calls[0], square_transport.calls[1]
        assert lookup.url.path.startswith("/v2/payments/")  # charged total first
        body = json_loads(refund.content)
        assert body["payment_id"] == order.rail_ref
        # refunds the charged total (1250 incl. Square-applied tax), not the
        # checkout total (1200) — under-refunding leaves the tax with the customer
        assert body["amount_money"]["amount"] == 1250

    async def test_refund_payment_lookup_failure_raises(self, config) -> None:
        def failing(request: httpx.Request) -> httpx.Response:
            if request.url.path.startswith("/v2/payments/"):
                return httpx.Response(404, json={"errors": [{"detail": "no such payment"}]})
            return httpx.Response(200, json={"refund": {"id": "R123"}})

        rail = SquareRail(
            access_token="tok",
            location_id="L1",
            client=httpx.AsyncClient(
                transport=httpx.MockTransport(failing),
                base_url="https://connect.squareupsandbox.com",
            ),
        )
        order = make_order().model_copy(update={"status": OrderStatus.PAID, "rail_ref": "PAY1"})
        with pytest.raises(RailError, match="payment lookup failed"):
            await rail.refund(order)

    async def test_refund_failure_raises(self, config) -> None:
        def failing(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v2/refunds":
                return httpx.Response(400, json={"errors": [{"detail": "already refunded"}]})
            return httpx.Response(
                200,
                json={
                    "payment": {
                        "id": "PAY1",
                        "total_money": {"amount": 1250, "currency": "USD"},
                    }
                },
            )

        rail = SquareRail(
            access_token="tok",
            location_id="L1",
            client=httpx.AsyncClient(
                transport=httpx.MockTransport(failing),
                base_url="https://connect.squareupsandbox.com",
            ),
        )
        order = make_order().model_copy(update={"status": OrderStatus.PAID, "rail_ref": "PAY1"})
        with pytest.raises(RailError, match="refund failed"):
            await rail.refund(order)


class TestWebhookSignature:
    def test_valid_signature(self, config) -> None:
        rail = SquareRail(
            access_token="t", location_id="L", webhook_signature_key="test-signature-key"
        )
        body = make_square_webhook_body("o1")
        url = "https://preorder.example.com/webhooks/square"
        sig = square_signature(body, "test-signature-key", url)
        assert rail.verify_webhook_signature(body=body, signature=sig, url=url) is True

    def test_invalid_signature_rejected(self, config) -> None:
        rail = SquareRail(
            access_token="t", location_id="L", webhook_signature_key="test-signature-key"
        )
        body = make_square_webhook_body("o1")
        assert (
            rail.verify_webhook_signature(
                body=body, signature="bogus", url="https://preorder.example.com/webhooks/square"
            )
            is False
        )

    def test_missing_key_raises(self) -> None:
        rail = SquareRail(access_token="t", location_id="L", webhook_signature_key=None)
        with pytest.raises(RailError, match="not configured"):
            rail.verify_webhook_signature(body=b"x", signature="s", url="u")


# helpers
import json  # noqa: E402


def json_loads(raw: bytes) -> dict:
    return json.loads(raw)
