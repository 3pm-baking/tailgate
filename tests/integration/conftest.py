"""Integration test fixtures — the real deployment topology, in-process.

* ``live_server``: the actual FastAPI app under a real uvicorn server on a
  loopback port (real HTTP: CORS, cookies, redirects, content types).
* ``static_site``: the fixture site (index.html + the packaged widget — the working
  example of a consuming site) served on a second port,
  with ``window.TAILGATE_API_BASE`` substituted to the live server URL.
* Square stays mocked (``httpx2.MockTransport``); the webhook signature is
  verified against the live server's real URL.
"""

from __future__ import annotations

import functools
import json
import socket
import threading
import time
from datetime import UTC, datetime, timedelta
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx2
import pytest

import tailgate.api.app as app_module
from tailgate.api.app import create_app
from tailgate.config import load_config
from tailgate.models import (
    Capacity,
    Drop,
    FulfillmentOption,
    FulfillmentType,
    Item,
    PickupPoint,
    Unit,
)
from tailgate.rails.square import SquareRail
from tailgate.storage.sqlite import SQLiteStorage

STATIC_SITE_DIR = Path(__file__).parent / "static_site"
WIDGET_ASSET = Path(app_module.__file__).parent.parent / "assets" / "tailgate-widget.js"
WEBHOOK_KEY = "test-signature-key"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ---------------------------------------------------------------------------
# model builders (journey-oriented)
# ---------------------------------------------------------------------------


def journey_drop(
    drop_id: str = "2026-09-29",
    *,
    cutoff: datetime | None = None,
    cap: int = 6,
    delivery: bool = False,
) -> Drop:
    """A realistic drop: slices for pickup, whole cakes for pickup+delivery."""
    cutoff = cutoff or datetime.now(UTC) + timedelta(days=2)
    cheesecake = Item(
        slug="cheesecake",
        name="Cheesecake",
        units=(
            Unit(
                name="slice",
                price_cents=600,
                price_source="retail",
                fulfillment_types=frozenset({FulfillmentType.PICKUP}),
            ),
            Unit(
                name="whole",
                price_cents=4500,
                price_source="wholesale",
                fulfillment_types=frozenset({FulfillmentType.PICKUP, FulfillmentType.DELIVERY}),
            ),
        ),
    )
    strudel = Item(
        slug="apple-strudel",
        name="Apple Strudel",
        units=(
            Unit(
                name="slice",
                price_cents=500,
                price_source="retail",
                fulfillment_types=frozenset({FulfillmentType.PICKUP}),
            ),
        ),
    )
    options = [
        FulfillmentOption(
            type=FulfillmentType.PICKUP,
            cutoff=cutoff,
            pickup_points=(
                # Labels must match the site's market names (…Tailgate Market):
                # the status page resolves a pickup point to an address by
                # looking this exact string up in its baked markets map.
                PickupPoint(slug="downtown-market", label="Downtown Farmers Market"),
                PickupPoint(slug="uptown-market", label="Uptown Farmers Market"),
            ),
        )
    ]
    if delivery:
        from tailgate.models import DeliveryOption

        options.append(
            FulfillmentOption(
                type=FulfillmentType.DELIVERY,
                cutoff=cutoff,
                # the delivery run date on pickup_at; the two-day notice
                # reads it when no explicit delivery date was chosen
                pickup_at=cutoff,
                delivery=DeliveryOption(
                    zones=("city-center",),
                    fee_tiers=(("city-center", 500),),
                    default_fee_cents=1000,
                ),
                min_order_cents=4000,
            )
        )
    return Drop(
        id=drop_id,
        items=(cheesecake, strudel),
        fulfillment_options=tuple(options),
        capacity=Capacity(item_caps={"cheesecake": cap, "apple-strudel": cap}, total_cap=100),
    )


def seed_drops(storage: SQLiteStorage, *drops: Drop) -> None:
    for drop in drops:
        storage.upsert_drop(drop)


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def service_config(tmp_path):
    data = {
        "schema_version": 1,
        "server": {
            "db_path": str(tmp_path / "tailgate.db"),
            "base_url": "",  # filled by the live-server fixture
            "site_origin": "http://static-site.test",
            "admin": {"password": "owner-password", "session_secret": "integration-secret"},
            "rate_limit": {
                "requests_per_minute": 240,  # journeys make many calls from one IP
                "orders_per_hour_per_ip": 100,
            },
        },
        "rails": {
            "square": {
                "enabled": True,
                "access_token": "test-token",
                "location_id": "TESTLOC",
                "environment": "sandbox",
                "webhook_signature_key": WEBHOOK_KEY,
            },
            "cash": {"enabled": True},
        },
        "newsletter": {"enabled": True, "list_id": 2, "api_url": "http://listmonk.test"},
    }
    return load_config(data=data)


@pytest.fixture()
def square_calls():
    """Captures Square API calls made through the mocked transport."""
    calls: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append(request)
        if request.url.path == "/v2/online-checkout/payment-links":
            return httpx2.Response(
                200,
                json={
                    "payment_link": {
                        "id": "PL1",
                        "url": "https://square.link/u/TESTCHECKOUT",
                        "order_id": "sq-1",
                    }
                },
            )
        if request.url.path == "/v2/refunds":
            return httpx2.Response(200, json={"refund": {"id": "REFUND1"}})
        if request.url.path.startswith("/v2/payments/"):
            return httpx2.Response(
                200,
                json={
                    "payment": {
                        "id": request.url.path.split("/")[-1],
                        "total_money": {"amount": 1200, "currency": "USD"},
                    }
                },
            )
        return httpx2.Response(404, json={"errors": [{"detail": "not found"}]})

    handler.calls = calls  # type: ignore[attr-defined]
    return handler


@pytest.fixture()
def app_ref() -> dict:
    """Handle to the live app instance (for test-time injection)."""
    return {}


@pytest.fixture()
def live_server(service_config, square_calls, monkeypatch, app_ref):
    """The real app under a real uvicorn server on a loopback port."""
    sq = service_config.rails.square

    def fake_build_rails(cfg):
        from tailgate.rails.cash import CashRail

        rail = SquareRail(
            access_token=sq.access_token,
            location_id=sq.location_id,
            api_version=sq.api_version,
            environment=sq.environment,
            webhook_signature_key=sq.webhook_signature_key,
            client=httpx2.AsyncClient(
                transport=httpx2.MockTransport(square_calls),
                base_url="https://connect.squareupsandbox.com",
            ),
        )
        return {"square": rail, "cash": CashRail()}

    monkeypatch.setattr(app_module, "build_rails", fake_build_rails)

    port = free_port()
    base_url = f"http://127.0.0.1:{port}"
    service_config = service_config.model_copy(
        update={"server": service_config.server.model_copy(update={"base_url": base_url})}
    )
    app = create_app(config=service_config)
    app_ref["app"] = app

    server = uvicorn_server(app, port)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    if not server.started:
        raise RuntimeError("live server failed to start")

    yield f"http://127.0.0.1:{port}"

    server.should_exit = True
    thread.join(timeout=5)
    if hasattr(server, "servers") and server.servers:
        for s in server.servers:
            s.close()


def uvicorn_server(app, port: int):
    import uvicorn

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    return uvicorn.Server(config)


@pytest.fixture()
def storage(service_config) -> SQLiteStorage:
    """Direct handle to the same DB file the live server uses."""
    s = SQLiteStorage(service_config.server.db_path)
    s.migrate()
    return s


@pytest.fixture()
def static_site(live_server, tmp_path):
    """Serve the fixture site with the API base substituted in."""
    dest = tmp_path / "site"
    dest.mkdir()
    index = (STATIC_SITE_DIR / "index.html").read_text()
    (dest / "index.html").write_text(index.replace("__API_BASE__", live_server))
    # the packaged artifact is the single source of truth: the fixture site
    # serves exactly the widget the service ships at /widget/tailgate-widget.js
    (dest / "widget.js").write_text(WIDGET_ASSET.read_text())

    handler = functools.partial(SimpleHTTPRequestHandler, directory=str(dest))
    port = free_port()
    httpd = ThreadingHTTPServer(("127.0.0.1", port), handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{port}"
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture()
def browser():
    """httpx2.Client with cookies (the customer's browser)."""
    with httpx2.Client(follow_redirects=True) as client:
        yield client


@pytest.fixture()
def mocked_newsletter(app_ref):
    """A NewsletterClient with a mocked Listmonk transport, swapped into the
    live service; captures outgoing calls and closes cleanly on teardown."""
    import asyncio

    from tailgate.config import NewsletterConfig
    from tailgate.newsletter import NewsletterClient

    calls: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append(request)
        return httpx2.Response(200, json={"data": {}})

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    mocked = NewsletterClient(
        NewsletterConfig(enabled=True, list_id=2, api_url="http://listmonk.test"),
        client=client,
    )
    previous = app_ref["app"].state.tailgate_service.newsletter
    app_ref["app"].state.tailgate_service.newsletter = mocked
    yield calls
    app_ref["app"].state.tailgate_service.newsletter = previous
    asyncio.run(client.aclose())


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def sign_webhook(body: bytes, url: str) -> str:
    import base64
    import hashlib
    import hmac

    digest = hmac.new(WEBHOOK_KEY.encode(), url.encode() + body, hashlib.sha256).digest()
    return base64.b64encode(digest).decode()


def complete_payment(
    browser: httpx2.Client, live_server: str, order_ref: str, payment_id: str = "PAY1"
) -> None:
    """Simulate Square completing the payment (signed webhook to the live server)."""
    body = json.dumps(
        {
            "type": "payment.updated",
            "data": {
                "object": {
                    "payment": {
                        "id": payment_id,
                        "status": "COMPLETED",
                        "reference_id": order_ref,
                    }
                }
            },
        }
    ).encode()
    url = f"{live_server}/webhooks/square"
    response = browser.post(
        url,
        content=body,
        headers={"x-square-hmacsha256-signature": sign_webhook(body, url)},
    )
    assert response.status_code == 200, response.text


@pytest.fixture()
def owner_client(live_server, browser):
    """An authenticated owner session (logged-in browser)."""
    browser.post(f"{live_server}/admin/login", data={"password": "owner-password"})
    return browser
