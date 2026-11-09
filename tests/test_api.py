"""API integration tests via FastAPI TestClient.

The Square rail is injected with an ``httpx.MockTransport`` (no network).
Covers: availability, order creation, honeypot, rate limiting, webhook
signature verification + idempotency, cancellation, and the owner console.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from tailgate.api.app import create_app
from tailgate.models import Item

from .conftest import (
    NOW,
    make_drop,
    make_square_webhook_body,
    square_signature,
)


@pytest.fixture()
def app(config, square_rail, monkeypatch):
    """App instance with the Square rail's HTTP transport mocked."""
    import tailgate.api.app as app_module

    def fake_build_rails(cfg):
        from tailgate.rails.cash import CashRail

        return {"square": square_rail, "cash": CashRail()}

    monkeypatch.setattr(app_module, "build_rails", fake_build_rails)
    return create_app(config=config)


@pytest.fixture()
def client(app) -> TestClient:
    # https base: the admin session cookie is always Secure, and httpx only
    # sends Secure cookies to https origins (matches the production tunnel).
    return TestClient(app, base_url="https://testserver")


@pytest.fixture()
def seeded_storage(config, storage):
    """Seed an open drop into the storage the app uses."""
    storage.upsert_drop(make_drop("d1", pickup_cutoff=NOW + timedelta(days=2)))
    return storage


ORDER_BODY = {
    "drop_id": "d1",
    "fulfillment_type": "pickup",
    "pickup_point": "west-asheville",
    "lines": [{"item": "cheesecake", "unit": "slice", "quantity": 2}],
    "name": "Jane Doe",
    "contact": "jane@example.com",
    "newsletter": False,
}


class TestHealth:
    def test_health_ok(self, client: TestClient) -> None:
        response = client.get("/health")
        assert response.status_code == 200
        assert response.json()["status"] == "ok"


class TestAvailability:
    def test_public_availability(self, client: TestClient, seeded_storage) -> None:
        response = client.get("/api/v1/availability")
        assert response.status_code == 200
        data = response.json()
        assert data["drops"][0]["drop_id"] == "d1"
        item = data["drops"][0]["items"][0]
        assert item["remaining"] == 6
        assert item["units"][0]["price"] == "6.00"

    def test_cors_origin_set(self, client: TestClient, seeded_storage) -> None:
        response = client.get(
            "/api/v1/availability", headers={"Origin": "https://shop.example.com"}
        )
        assert response.headers.get("access-control-allow-origin") == "https://shop.example.com"

    def test_other_origins_not_allowed(self, client: TestClient, seeded_storage) -> None:
        response = client.get(
            "/api/v1/availability", headers={"Origin": "https://evil.example.com"}
        )
        assert "access-control-allow-origin" not in response.headers


class TestCreateOrder:
    def test_create_order_success(self, client: TestClient, seeded_storage) -> None:
        response = client.post("/api/v1/orders", json=ORDER_BODY)
        assert response.status_code == 201
        data = response.json()
        assert data["redirect_url"] == "https://square.link/u/TESTCHECKOUT"
        assert data["total_cents"] == 1200
        assert "status_token" in data
        # order persisted
        assert seeded_storage.get_order(data["order_ref"]) is not None

    def test_honeypot_fakes_success_without_storing(
        self, client: TestClient, seeded_storage
    ) -> None:
        body = {**ORDER_BODY, "tg_verify": "spam-bot-fill"}
        response = client.post("/api/v1/orders", json=body)
        assert response.status_code == 200  # pretend success
        assert len(seeded_storage.list_orders()) == 0  # nothing stored

    def test_validation_error_returns_reason(self, client: TestClient, seeded_storage) -> None:
        body = {**ORDER_BODY, "lines": [{"item": "ghost", "unit": "slice", "quantity": 1}]}
        response = client.post("/api/v1/orders", json=body)
        assert response.status_code == 400
        assert response.json()["error"] == "unknown_item"

    def test_past_cutoff_returns_409(self, client: TestClient, storage) -> None:
        storage.upsert_drop(make_drop("d1", pickup_cutoff=NOW))  # already past
        response = client.post("/api/v1/orders", json=ORDER_BODY)
        assert response.status_code == 409
        assert response.json()["error"] == "past_cutoff"

    def test_rate_limited(self, client: TestClient, seeded_storage) -> None:
        for _ in range(30):
            client.get("/api/v1/availability")  # exhaust the per-minute window
        response = client.get("/api/v1/availability")
        assert response.status_code == 429


class TestOrderStatus:
    def test_status_with_valid_token(self, client: TestClient, seeded_storage) -> None:
        created = client.post("/api/v1/orders", json=ORDER_BODY).json()
        response = client.get(
            f"/api/v1/orders/{created['order_ref']}", params={"token": created["status_token"]}
        )
        assert response.status_code == 200
        assert response.json()["status"] == "pending"
        assert response.json()["cancellable"] is True

    def test_status_with_bad_token_forbidden(self, client: TestClient, seeded_storage) -> None:
        created = client.post("/api/v1/orders", json=ORDER_BODY).json()
        response = client.get(f"/api/v1/orders/{created['order_ref']}", params={"token": "forged"})
        assert response.status_code == 403

    def test_status_includes_drop_and_pickup_at(self, client: TestClient, seeded_storage) -> None:
        created = client.post("/api/v1/orders", json=ORDER_BODY).json()
        response = client.get(
            f"/api/v1/orders/{created['order_ref']}", params={"token": created["status_token"]}
        )
        data = response.json()
        assert data["drop_id"] == "d1"
        # conftest drops set no pickup_at
        assert data["pickup_at"] is None

    def test_status_carries_human_names_not_just_slugs(
        self, client: TestClient, seeded_storage
    ) -> None:
        """The status page must never have to print a slug.

        A client that builds display names from /availability degrades to
        `Pickup: west-asheville` and `german-cheesecake` exactly when
        availability is unreachable or the drop has aged out of the publish
        window — which is when a customer opens their receipt. So the pickup
        label and the per-line item names travel with the order itself.
        """
        created = client.post("/api/v1/orders", json=ORDER_BODY).json()
        data = client.get(
            f"/api/v1/orders/{created['order_ref']}", params={"token": created["status_token"]}
        ).json()

        assert data["pickup_point"] == "west-asheville"  # slug still present
        assert data["pickup_label"] == "West Asheville Tailgate Market"  # and the label
        line = data["lines"][0]
        assert line["item_slug"] == "cheesecake"
        assert line["item_name"] == "Cheesecake"

    def test_status_publishes_tax_percent(self, client: TestClient, seeded_storage) -> None:
        """The API has no way to tell a client its pre-tax sum is a subtotal
        without this field, so the cart and status page label it 'Total' and
        under-quote the customer whenever tax is configured."""
        created = client.post("/api/v1/orders", json=ORDER_BODY).json()
        data = client.get(
            f"/api/v1/orders/{created['order_ref']}", params={"token": created["status_token"]}
        ).json()
        assert "tax_percent" in data
        assert data["tax_percent"] is None  # untaxed fixture

    def test_status_names_survive_a_renamed_item(self, client: TestClient, storage) -> None:
        """Names resolve at read time, so a later rename reaches old orders."""
        from .conftest import slice_unit

        renamed = Item(slug="apple-streusel", name="Apfelstreusel", units=(slice_unit(),))
        storage.upsert_drop(
            make_drop("d1", pickup_cutoff=NOW + timedelta(days=2), items=(renamed,))
        )
        body = {
            **ORDER_BODY,
            "lines": [{"item": "apple-streusel", "unit": "slice", "quantity": 1}],
        }
        created = client.post("/api/v1/orders", json=body).json()

        # catalog rename after the order was placed
        storage.upsert_drop(
            make_drop(
                "d1",
                pickup_cutoff=NOW + timedelta(days=2),
                items=(Item(slug="apple-streusel", name="Apfel Streusel", units=(slice_unit(),)),),
            )
        )

        data = client.get(
            f"/api/v1/orders/{created['order_ref']}", params={"token": created["status_token"]}
        ).json()
        assert data["lines"][0]["item_slug"] == "apple-streusel"  # stored slug is stable
        assert data["lines"][0]["item_name"] == "Apfel Streusel"  # name is current


class TestOrderCalendar:
    def test_calendar_with_valid_token(self, client: TestClient, seeded_storage) -> None:
        from datetime import UTC, datetime

        seeded_storage.upsert_drop(
            make_drop(
                "d2",
                pickup_cutoff=NOW + timedelta(days=2),
                pickup_at=datetime(2026, 10, 3, 13, 0, tzinfo=UTC),
            )
        )
        body = {**ORDER_BODY, "drop_id": "d2"}
        created = client.post("/api/v1/orders", json=body).json()
        response = client.get(
            f"/api/v1/orders/{created['order_ref']}/calendar.ics",
            params={"token": created["status_token"]},
        )
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/calendar")
        assert "attachment" in response.headers["content-disposition"]
        text = response.text
        assert text.startswith("BEGIN:VCALENDAR")
        assert f"UID:{created['order_ref']}@shop.example.com" in text
        assert "SUMMARY:" in text

    def test_calendar_bad_token_forbidden(self, client: TestClient, seeded_storage) -> None:
        created = client.post("/api/v1/orders", json=ORDER_BODY).json()
        response = client.get(
            f"/api/v1/orders/{created['order_ref']}/calendar.ics", params={"token": "forged"}
        )
        assert response.status_code == 403

    def test_calendar_no_pickup_at_404(self, client: TestClient, seeded_storage) -> None:
        # conftest drops set no pickup_at — nothing to put on a calendar
        created = client.post("/api/v1/orders", json=ORDER_BODY).json()
        response = client.get(
            f"/api/v1/orders/{created['order_ref']}/calendar.ics",
            params={"token": created["status_token"]},
        )
        assert response.status_code == 404


class TestWebhook:
    def test_valid_signature_marks_paid(self, client: TestClient, seeded_storage) -> None:
        created = client.post("/api/v1/orders", json=ORDER_BODY).json()
        order_ref = created["order_ref"]
        body = make_square_webhook_body(order_ref)
        url = "https://preorder.example.com/webhooks/square"
        sig = square_signature(body, "test-signature-key", url)
        response = client.post(
            "/webhooks/square",
            content=body,
            headers={
                "content-type": "application/json",
                "x-square-hmacsha256-signature": sig,
            },
        )
        assert response.status_code == 200
        assert response.json()["handled"] is True
        order = seeded_storage.get_order(order_ref)
        assert order.status.value == "paid"

    def test_bad_signature_rejected(self, client: TestClient, seeded_storage) -> None:
        created = client.post("/api/v1/orders", json=ORDER_BODY).json()
        body = make_square_webhook_body(created["order_ref"])
        response = client.post(
            "/webhooks/square",
            content=body,
            headers={"x-square-hmacsha256-signature": "bogus"},
        )
        assert response.status_code == 401

    def test_replayed_webhook_idempotent(self, client: TestClient, seeded_storage) -> None:
        created = client.post("/api/v1/orders", json=ORDER_BODY).json()
        order_ref = created["order_ref"]
        body = make_square_webhook_body(order_ref)
        url = "https://preorder.example.com/webhooks/square"
        sig = square_signature(body, "test-signature-key", url)
        headers = {"x-square-hmacsha256-signature": sig}
        client.post("/webhooks/square", content=body, headers=headers)
        first = seeded_storage.get_order(order_ref)
        client.post("/webhooks/square", content=body, headers=headers)  # replay
        second = seeded_storage.get_order(order_ref)
        assert first.paid_at == second.paid_at  # idempotent


class TestCancellation:
    def test_self_service_cancel(self, client: TestClient, seeded_storage) -> None:
        created = client.post("/api/v1/orders", json=ORDER_BODY).json()
        response = client.post(
            f"/api/v1/orders/{created['order_ref']}/cancel",
            json={"token": created["status_token"]},
        )
        assert response.status_code == 200
        assert response.json()["status"] == "canceled"
        assert seeded_storage.committed_units("d1") == {}  # capacity released

    def test_cancel_with_bad_token(self, client: TestClient, seeded_storage) -> None:
        created = client.post("/api/v1/orders", json=ORDER_BODY).json()
        response = client.post(
            f"/api/v1/orders/{created['order_ref']}/cancel", json={"token": "forged"}
        )
        assert response.status_code == 400
        assert response.json()["error"] == "bad_token"


class TestAdminConsole:
    def test_orders_requires_auth(self, client: TestClient) -> None:
        """Signed-out page navigation redirects to the login form (HTML,
        with the intended target preserved), never raw JSON."""
        response = client.get("/admin/orders", follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"] == "/admin/login?next=%2Fadmin%2Forders"

    def test_deep_link_preserves_drop_id(self, client: TestClient) -> None:
        response = client.get(
            "/admin/orders?drop_id=2026-11-14-black-mountain",
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert response.headers["location"] == (
            "/admin/login?next=%2Fadmin%2Forders%3Fdrop_id%3D2026-11-14-black-mountain"
        )

    def test_login_honors_next(self, client: TestClient, storage) -> None:
        """The hidden next field carries the decoded path; land on it."""
        target = "/admin/orders?drop_id=2026-11-14-black-mountain"
        response = client.post(
            "/admin/login",
            data={"password": "test-password", "next": target},
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert response.headers["location"] == target

    def test_login_rejects_outside_next(self, client: TestClient) -> None:
        response = client.post(
            "/admin/login",
            data={"password": "test-password", "next": "https://evil.example.com"},
            follow_redirects=False,
        )
        assert response.headers["location"] == "/admin/orders"

    def test_login_wrong_password(self, client: TestClient) -> None:
        response = client.post("/admin/login", data={"password": "wrong"})
        assert response.status_code == 401

    def test_login_success_sets_cookie(self, client: TestClient) -> None:
        response = client.post(
            "/admin/login", data={"password": "test-password"}, follow_redirects=False
        )
        assert response.status_code == 303
        assert "tg_session" in response.cookies

    def test_orders_page_after_login(self, client: TestClient, seeded_storage) -> None:
        client.post("/api/v1/orders", json=ORDER_BODY)
        client.post("/admin/login", data={"password": "test-password"})
        response = client.get("/admin/orders")
        assert response.status_code == 200
        assert "Jane Doe" in response.text or "cheesecake" in response.text

    def test_fulfill_after_login(self, client: TestClient, seeded_storage) -> None:
        created = client.post("/api/v1/orders", json=ORDER_BODY).json()
        order_ref = created["order_ref"]
        body = make_square_webhook_body(order_ref)
        url = "https://preorder.example.com/webhooks/square"
        client.post(
            "/webhooks/square",
            content=body,
            headers={
                "x-square-hmacsha256-signature": square_signature(body, "test-signature-key", url)
            },
        )
        client.post("/admin/login", data={"password": "test-password"})
        response = client.post(f"/admin/orders/{order_ref}/fulfill")  # follows redirect
        assert response.status_code == 200  # lands back on the orders page
        assert seeded_storage.get_order(order_ref).status.value == "fulfilled"

    def test_upsert_drop_after_login(self, client: TestClient, storage) -> None:
        client.post("/admin/login", data={"password": "test-password"})
        drop = make_drop("d-new", pickup_cutoff=NOW + timedelta(days=3))
        response = client.post("/admin/drops", json=drop.model_dump(mode="json"))
        assert response.status_code == 200
        assert storage.get_drop("d-new") is not None

    def test_upsert_drop_requires_auth(self, client: TestClient) -> None:
        """Mutation POSTs redirect to login the same as page GETs (HTML flow)."""
        drop = make_drop("d-x", pickup_cutoff=NOW + timedelta(days=3))
        response = client.post(
            "/admin/drops", json=drop.model_dump(mode="json"), follow_redirects=False
        )
        assert response.status_code == 303
        assert response.headers["location"].startswith("/admin/login?next=")


class TestHostedForm:
    def test_form_page_renders(self, client: TestClient, seeded_storage) -> None:
        response = client.get("/")
        assert response.status_code == 200
        assert "Pre-Order" in response.text
        assert "Cheesecake" in response.text

    def test_form_submit_redirects_to_square(self, client: TestClient, seeded_storage) -> None:
        response = client.post(
            "/submit",
            data={
                "drop_id": "d1",
                "fulfillment_type": "pickup",
                "pickup_point": "west-asheville",
                "qty:cheesecake:slice": "2",
                "name": "Jane",
                "contact": "jane@example.com",
            },
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert response.headers["location"] == "https://square.link/u/TESTCHECKOUT"

    def test_form_honeypot_redirects_home(self, client: TestClient, seeded_storage) -> None:
        response = client.post(
            "/submit",
            data={
                "drop_id": "d1",
                "fulfillment_type": "pickup",
                "pickup_point": "west-asheville",
                "qty:cheesecake:slice": "2",
                "name": "Bot",
                "contact": "bot@spam.com",
                "tg_verify": "http://spam.example.com",
            },
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert response.headers["location"] == "/"
        assert len(seeded_storage.list_orders()) == 0

    def test_status_page_with_token(self, client: TestClient, seeded_storage) -> None:
        created = client.post("/api/v1/orders", json=ORDER_BODY).json()
        response = client.get(
            f"/order/{created['order_ref']}", params={"token": created["status_token"]}
        )
        assert response.status_code == 200
        assert created["order_ref"] in response.text

    def test_status_page_bad_token(self, client: TestClient, seeded_storage) -> None:
        created = client.post("/api/v1/orders", json=ORDER_BODY).json()
        response = client.get(f"/order/{created['order_ref']}", params={"token": "forged"})
        assert response.status_code == 401

    def test_status_page_labels_total_as_subtotal(
        self, config, square_rail, storage, monkeypatch
    ) -> None:
        """With tax configured the total is a subtotal: Square adds tax on top."""
        import tailgate.api.app as app_module
        from tailgate.rails.cash import CashRail

        monkeypatch.setattr(
            app_module,
            "build_rails",
            lambda cfg: {"square": square_rail, "cash": CashRail()},
        )
        taxed = config.model_copy(
            update={
                "rails": config.rails.model_copy(
                    update={"square": config.rails.square.model_copy(update={"tax_percent": 2.0})}
                )
            }
        )
        client = TestClient(create_app(config=taxed))
        storage.upsert_drop(make_drop("d1", pickup_cutoff=NOW + timedelta(days=2)))

        created = client.post("/api/v1/orders", json=ORDER_BODY).json()
        response = client.get(
            f"/order/{created['order_ref']}", params={"token": created["status_token"]}
        )
        assert response.status_code == 200
        assert "<th>Subtotal</th>" in response.text
        assert "2.0% added at checkout" in response.text
        assert "<th>Total</th>" not in response.text

    def test_status_page_omits_tax_note_when_unconfigured(
        self, client: TestClient, seeded_storage
    ) -> None:
        created = client.post("/api/v1/orders", json=ORDER_BODY).json()
        response = client.get(
            f"/order/{created['order_ref']}", params={"token": created["status_token"]}
        )
        assert response.status_code == 200
        assert "<th>Subtotal</th>" in response.text
        assert "added at checkout" not in response.text


class TestDeliveryQuote:
    """POST /api/v1/quote — address -> fee, with the quoter injected."""

    @pytest.fixture()
    def quote_app(self, app, monkeypatch):
        """App whose service holds a fake routing quoter (15 min one way)."""
        from tailgate.delivery import (
            DeliveryQuoter,
        )

        class FakeProvider:
            def __init__(self) -> None:
                self.minutes = 15
                self.calls = 0

            async def one_way_minutes(self, origin: str, destination: str) -> int:
                self.calls += 1
                return self.minutes

        provider = FakeProvider()
        quoter = DeliveryQuoter(
            provider, cents_per_hour=2000, max_one_way_minutes=30, cache_seconds=3600
        )
        service = app.state.tailgate_service
        original = service.quoter
        service.quoter = quoter
        app.state.fake_provider = provider
        yield app
        service.quoter = original

    @pytest.fixture()
    def quote_client(self, quote_app) -> TestClient:
        return TestClient(quote_app, base_url="https://testserver")

    @pytest.fixture()
    def seeded_delivery_storage(self, quote_app, storage):
        storage.upsert_drop(
            make_drop(
                "d1",
                delivery=True,
                origin="718 Haywood Rd",
                delivery_cutoff=NOW + timedelta(days=2),
            )
        )
        return storage

    def test_quote_returns_fee_and_policy(
        self, quote_client: TestClient, seeded_delivery_storage
    ) -> None:
        response = quote_client.post(
            "/api/v1/quote", json={"drop_id": "d1", "address": "22 Haywood Rd"}
        )
        assert response.status_code == 200
        data = response.json()
        assert data["ok"] is True
        assert data["minutes_one_way"] == 15
        assert data["fee_cents"] == 1000
        assert data["max_one_way_minutes"] == 30
        assert data["cents_per_hour"] == 2000

    def test_quote_caches_the_same_address(
        self, quote_client: TestClient, seeded_delivery_storage, quote_app
    ) -> None:
        for _ in range(2):
            quote_client.post("/api/v1/quote", json={"drop_id": "d1", "address": "22 Haywood Rd"})
        assert quote_app.state.fake_provider.calls == 1

    def test_quote_too_far_is_customer_safe(
        self, quote_client: TestClient, seeded_delivery_storage, quote_app
    ) -> None:
        quote_app.state.fake_provider.minutes = 45
        response = quote_client.post("/api/v1/quote", json={"drop_id": "d1", "address": "Too far"})
        assert response.status_code == 200
        data = response.json()
        assert data["ok"] is False
        assert data["reason"] == "too_far"

    def test_quote_rate_limited_per_ip(self, quote_client: TestClient) -> None:
        from tailgate.config import TailgateConfig

        assert isinstance(quote_client.app.state.tailgate_service.config, TailgateConfig)
        # exhaust the quotes-per-hour budget (default 30) with a bogus drop id
        for _ in range(30):
            response = quote_client.post(
                "/api/v1/quote", json={"drop_id": "ghost", "address": "22 Haywood Rd"}
            )
            assert response.status_code in (200, 400)
        response = quote_client.post(
            "/api/v1/quote", json={"drop_id": "ghost", "address": "22 Haywood Rd"}
        )
        assert response.status_code == 429

    def test_delivery_order_charges_the_quoted_fee(
        self, quote_client: TestClient, seeded_delivery_storage
    ) -> None:
        body = {
            **ORDER_BODY,
            "fulfillment_type": "delivery",
            "pickup_point": None,
            "lines": [{"item": "cheesecake", "unit": "whole", "quantity": 1}],
            "address": "22 Haywood Rd, Asheville",
        }
        response = quote_client.post("/api/v1/orders", json=body)
        assert response.status_code == 201, response.json()
        data = response.json()
        # whole $45.00 + $10.00 fee
        assert data["total_cents"] == 5500
