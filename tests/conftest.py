"""Shared fixtures and builders for the tailgate test suite.

Conventions:
* Pure-core tests (models, cutoff, capacity, config) take ``now`` explicitly —
  no hidden clock.
* Storage tests use a real SQLite file in ``tmp_path``.
* Service/API tests inject a Square rail backed by ``httpx2.MockTransport`` —
  no network, deterministic responses.
* API tests use FastAPI's ``TestClient`` per FastAPI testing best practices.
"""

from __future__ import annotations

import base64
import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx2 as httpx
import pytest

from tailgate.config import TailgateConfig, load_config
from tailgate.models import (
    Capacity,
    DeliveryOption,
    Drop,
    FulfillmentOption,
    FulfillmentType,
    Item,
    Order,
    OrderLine,
    PickupPoint,
    Unit,
)
from tailgate.rails.square import SquareRail
from tailgate.service import TailgateService
from tailgate.storage.sqlite import SQLiteStorage

# ---------------------------------------------------------------------------
# time helpers
# ---------------------------------------------------------------------------

# Floor to the hour so boundary tests are stable within a run; always in the
# past relative to the real clock, so relative offsets stay meaningful.
NOW = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)


def hours_ahead(n: float) -> datetime:
    return NOW + timedelta(hours=n)


# ---------------------------------------------------------------------------
# model builders
# ---------------------------------------------------------------------------


def slice_unit(price_cents: int = 600) -> Unit:
    return Unit(
        name="slice",
        price_cents=price_cents,
        price_source="retail",
        fulfillment_types=frozenset({FulfillmentType.PICKUP}),
    )


def whole_unit(price_cents: int = 4500) -> Unit:
    return Unit(
        name="whole",
        price_cents=price_cents,
        price_source="wholesale",
        fulfillment_types=frozenset({FulfillmentType.PICKUP, FulfillmentType.DELIVERY}),
    )


def make_item(slug: str = "cheesecake", *, units: tuple[Unit, ...] | None = None) -> Item:
    return Item(
        slug=slug, name=slug.replace("-", " ").title(), units=units or (slice_unit(), whole_unit())
    )


def make_pickup_point(slug: str = "west-asheville") -> PickupPoint:
    return PickupPoint(slug=slug, label="West Asheville Tailgate Market")


def make_drop(
    drop_id: str = "2026-09-29",
    *,
    items: tuple[Item, ...] | None = None,
    pickup_cutoff: datetime | None = None,
    pickup_at: datetime | None = None,
    delivery_cutoff: datetime | None = None,
    item_caps: dict[str, int] | None = None,
    total_cap: int | None = None,
    delivery: bool = False,
    min_order_cents: int | None = None,
    fee_tiers: tuple[tuple[str, int], ...] = (),
    origin: str | None = None,
) -> Drop:
    items = items or (make_item(),)
    if item_caps is None:
        item_caps = {i.slug: 6 for i in items}
    pickup_cutoff = pickup_cutoff or NOW + timedelta(days=2)
    options = [
        FulfillmentOption(
            type=FulfillmentType.PICKUP,
            cutoff=pickup_cutoff,
            pickup_at=pickup_at,
            pickup_points=(make_pickup_point(),),
        )
    ]
    if delivery:
        options.append(
            FulfillmentOption(
                type=FulfillmentType.DELIVERY,
                cutoff=delivery_cutoff or (pickup_cutoff or NOW + timedelta(days=2)),
                # seeded drops carry the delivery run date on pickup_at — the
                # two-day notice and the site's date picker read it
                pickup_at=delivery_cutoff or (pickup_cutoff or NOW + timedelta(days=2)),
                delivery=DeliveryOption(
                    zones=("asheville-city",),
                    fee_tiers=fee_tiers or (("asheville-city", 500),),
                    default_fee_cents=1000,
                    origin=origin,
                ),
                min_order_cents=min_order_cents,
            )
        )
    return Drop(
        id=drop_id,
        items=items,
        fulfillment_options=tuple(options),
        capacity=Capacity(item_caps=item_caps, total_cap=total_cap),
    )


def make_lines(*specs: tuple[str, str, int], price_cents: int = 600) -> list[OrderLine]:
    return [
        OrderLine(item_slug=s, unit_name=u, quantity=q, unit_price_cents=price_cents)
        for s, u, q in specs
    ]


def make_order(status: str = "pending") -> Order:
    """A minimal pending pickup order for rail/service tests."""
    from tailgate.models import OrderStatus

    return Order(
        id="abc123",
        drop_id="d1",
        fulfillment_type="pickup",
        pickup_point_slug="west-asheville",
        lines=(
            OrderLine(item_slug="cheesecake", unit_name="slice", quantity=2, unit_price_cents=600),
        ),
        customer_name="Jane",
        customer_contact="jane@example.com",
        status=OrderStatus(status),
        total_cents=1200,
    )


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def config(tmp_path: Path) -> TailgateConfig:
    data = {
        "schema_version": 1,
        "server": {
            "db_path": str(tmp_path / "tailgate.db"),
            "base_url": "https://preorder.example.com",
            "site_origin": "https://shop.example.com",
            "admin": {"password": "test-password", "session_secret": "test-secret"},
        },
        "rails": {
            "square": {
                "enabled": True,
                "access_token": "test-token",
                "location_id": "TESTLOC",
                "environment": "sandbox",
                "webhook_signature_key": "test-signature-key",
            },
            "cash": {"enabled": True},
        },
        "newsletter": {"enabled": True, "list_id": 2},
    }
    return load_config(data=data)


@pytest.fixture()
def storage(config: TailgateConfig) -> SQLiteStorage:
    s = SQLiteStorage(config.server.db_path)
    s.migrate()
    return s


@pytest.fixture()
def square_transport():
    """MockTransport capturing Square API calls; returns canned responses."""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path == "/v2/online-checkout/payment-links":
            return httpx.Response(
                200,
                json={
                    "payment_link": {
                        "id": "PL123",
                        "url": "https://square.link/u/TESTCHECKOUT",
                        "order_id": "sq-order-1",
                    }
                },
            )
        if request.url.path == "/v2/refunds":
            return httpx.Response(200, json={"refund": {"id": "R123"}})
        if request.url.path.startswith("/v2/payments/"):
            # charged total includes Square-applied tax (1250 vs 1200 checkout total)
            return httpx.Response(
                200,
                json={
                    "payment": {
                        "id": request.url.path.split("/")[-1],
                        "total_money": {"amount": 1250, "currency": "USD"},
                    }
                },
            )
        return httpx.Response(404, json={"errors": [{"detail": "not found"}]})

    handler.calls = calls  # type: ignore[attr-defined]
    return handler


@pytest.fixture()
def square_rail(config: TailgateConfig, square_transport) -> SquareRail:
    sq = config.rails.square
    return SquareRail(
        access_token=sq.access_token,
        location_id=sq.location_id,
        api_version=sq.api_version,
        environment=sq.environment,
        webhook_signature_key=sq.webhook_signature_key,
        client=httpx.AsyncClient(
            transport=httpx.MockTransport(square_transport),
            base_url="https://connect.squareupsandbox.com",
        ),
    )


@pytest.fixture()
def service(
    config: TailgateConfig, storage: SQLiteStorage, square_rail: SquareRail
) -> TailgateService:
    from tailgate.rails.cash import CashRail

    return TailgateService(config, storage, {"square": square_rail, "cash": CashRail()})


def make_square_webhook_body(
    order_id: str, status: str = "COMPLETED", payment_id: str = "PAY1"
) -> bytes:
    import json

    return json.dumps(
        {
            "merchant_id": "M1",
            "type": "payment.updated",
            "event_id": "evt-1",
            "data": {
                "type": "payment",
                "object": {
                    "payment": {
                        "id": payment_id,
                        "status": status,
                        "reference_id": order_id,
                    }
                },
            },
        }
    ).encode()


def square_signature(body: bytes, key: str, url: str) -> str:
    digest = hmac_sha256(key.encode(), url.encode() + body)
    return base64.b64encode(digest).decode()


def hmac_sha256(key: bytes, message: bytes) -> bytes:
    import hmac as hmac_mod

    return hmac_mod.new(key, message, hashlib.sha256).digest()
