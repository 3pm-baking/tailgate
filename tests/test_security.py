"""Security hardening tests — every fix gets a test that would fail without it.

Covers: unsigned-webhook rejection, IP-spoof resistance, per-IP and
per-customer order ceilings, input bounds, security headers, admin login
throttling, body-size limits, and the CORS POST origin matrix.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from tailgate.api.app import create_app

from .conftest import NOW, make_drop, make_square_webhook_body


@pytest.fixture()
def app(config, square_rail, monkeypatch):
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
def seeded(config, storage):
    storage.upsert_drop(
        make_drop("d1", pickup_cutoff=NOW + timedelta(days=2), item_caps={"cheesecake": 20})
    )
    return storage


ORDER_BODY = {
    "drop_id": "d1",
    "fulfillment_type": "pickup",
    "pickup_point": "downtown-market",
    "lines": [{"item": "cheesecake", "unit": "slice", "quantity": 1}],
    "name": "Jane Doe",
    "contact": "jane@example.com",
    "newsletter": False,
}


class TestUnsignedWebhookRejection:
    """The cash rail has no webhook — an unsigned POST must never mark paid."""

    def test_cash_webhook_route_does_not_exist(self, client: TestClient, seeded) -> None:
        created = client.post("/api/v1/orders", json=ORDER_BODY).json()
        body = make_square_webhook_body(created["order_ref"])
        response = client.post(
            "/webhooks/cash",
            content=body,
            headers={"content-type": "application/json"},
        )
        assert response.status_code == 404
        # order remains pending — nothing was marked paid
        assert seeded.get_order(created["order_ref"]).status.value == "pending"

    def test_square_webhook_without_signature_rejected(self, client: TestClient, seeded) -> None:
        created = client.post("/api/v1/orders", json=ORDER_BODY).json()
        body = make_square_webhook_body(created["order_ref"])
        response = client.post("/webhooks/square", content=body)  # no signature header
        assert response.status_code == 401
        assert seeded.get_order(created["order_ref"]).status.value == "pending"


class TestIpSpoofResistance:
    def test_spoofed_x_forwarded_for_does_not_bypass_limiter(
        self, client: TestClient, seeded
    ) -> None:
        """Rotating a client-supplied header must not reset the limiter."""
        codes = []
        for i in range(35):  # default limit is 30/min
            response = client.get(
                "/api/v1/availability",
                headers={"x-forwarded-for": f"198.51.100.{i}"},  # spoofed each time
            )
            codes.append(response.status_code)
        assert 429 in codes  # limiter tripped despite rotating spoofed headers

    def test_cf_connecting_ip_is_trusted(self, client: TestClient, seeded) -> None:
        """Distinct CF-Connecting-IP values get independent limiter buckets."""
        codes = []
        for i in range(5):
            response = client.get(
                "/api/v1/availability",
                headers={"cf-connecting-ip": f"203.0.113.{i}"},
            )
            codes.append(response.status_code)
        assert all(code == 200 for code in codes)


class TestPerIpOrderCeiling:
    def test_orders_per_hour_enforced(self, client: TestClient, seeded) -> None:
        """orders_per_hour_per_ip=10 (default): the 11th order from one IP is 429."""
        codes = []
        for i in range(11):
            body = {**ORDER_BODY, "contact": f"c{i}@example.com", "name": f"C{i}"}
            codes.append(client.post("/api/v1/orders", json=body).status_code)
        assert codes[:10] == [201] * 10
        assert codes[10] == 429


class TestPerCustomerCeiling:
    def test_max_orders_per_customer_per_drop(self, client: TestClient, seeded) -> None:
        """max_orders_per_customer_per_drop=2: the 3rd order by same contact fails."""
        for i in range(2):
            response = client.post(
                "/api/v1/orders",
                json={
                    **ORDER_BODY,
                    "lines": [{"item": "cheesecake", "unit": "slice", "quantity": 1}],
                },
                headers={"cf-connecting-ip": f"203.0.115.{i}"},  # distinct IPs, same customer
            )
            assert response.status_code == 201
        third = client.post(
            "/api/v1/orders",
            json=ORDER_BODY,
            headers={"cf-connecting-ip": "203.0.115.99"},
        )
        assert third.status_code == 400
        assert third.json()["error"] == "order_limit"

    def test_canceled_orders_do_not_count(self, client: TestClient, seeded) -> None:
        first = client.post("/api/v1/orders", json=ORDER_BODY).json()
        client.post(
            f"/api/v1/orders/{first['order_ref']}/cancel",
            json={"token": first["status_token"]},
        )
        again = client.post("/api/v1/orders", json=ORDER_BODY)
        assert again.status_code == 201  # canceled orders free the customer's slot


class TestInputBounds:
    def test_oversized_name_rejected(self, client: TestClient, seeded) -> None:
        body = {**ORDER_BODY, "name": "x" * 500}
        response = client.post("/api/v1/orders", json=body)
        assert response.status_code == 422
        assert response.json()["error"] == "invalid_input"

    def test_oversized_contact_rejected(self, client: TestClient, seeded) -> None:
        body = {**ORDER_BODY, "contact": "x" * 500}
        response = client.post("/api/v1/orders", json=body)
        assert response.status_code == 422

    def test_quantity_bounds_enforced(self, client: TestClient, seeded) -> None:
        body = {
            **ORDER_BODY,
            "lines": [{"item": "cheesecake", "unit": "slice", "quantity": 1000}],
        }
        response = client.post("/api/v1/orders", json=body)
        assert response.status_code == 422

    def test_unknown_fulfillment_type_rejected(self, client: TestClient, seeded) -> None:
        body = {**ORDER_BODY, "fulfillment_type": "teleport"}
        response = client.post("/api/v1/orders", json=body)
        assert response.status_code == 422

    def test_bad_rail_slug_rejected(self, client: TestClient, seeded) -> None:
        body = {**ORDER_BODY, "rail": "x" * 100}
        response = client.post("/api/v1/orders", json=body)
        assert response.status_code == 422


class TestSecurityHeaders:
    def test_headers_on_all_responses(self, client: TestClient, seeded) -> None:
        for path in ("/health", "/api/v1/availability", "/"):
            response = client.get(path)
            assert response.headers["x-content-type-options"] == "nosniff"
            assert response.headers["x-frame-options"] == "DENY"
            assert response.headers["referrer-policy"] == "strict-origin-when-cross-origin"
            assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
            assert "max-age" in response.headers["strict-transport-security"]


class TestAdminSurfaceHardening:
    """Cookie Secure flag + route-schema disclosure (external audit T2/T4)."""

    def test_session_cookie_is_always_secure(self, client: TestClient) -> None:
        # Behind the tunnel uvicorn sees plain http, so deriving `secure` from
        # request.url.scheme issued a non-Secure cookie in production. It must
        # be unconditional (issue #177).
        response = client.post(
            "/admin/login", data={"password": "test-password"}, follow_redirects=False
        )
        attributes = [part.strip() for part in response.headers["set-cookie"].lower().split(";")]
        assert "secure" in attributes
        assert "httponly" in attributes

    def test_openapi_schema_is_disabled(self, client: TestClient) -> None:
        # The schema lists every route including admin endpoints — same
        # disclosure as the already-disabled /docs (issue #178).
        response = client.get("/openapi.json")
        assert response.status_code == 404


class TestAdminGateRendersHtml:
    """Browser navigation never meets raw JSON on the admin surface.

    Off-tailnet: readable HTML page (403). On-tailnet signed out: 303 to
    the login form, never the old 401 JSON body.
    """

    def test_off_tailnet_gets_html_gate(self, config, square_rail, monkeypatch) -> None:
        from tailgate.config import load_config

        raw = config.model_dump(mode="json")
        raw["server"]["admin"]["tailscale_only"] = True
        config = load_config(data=raw)
        import tailgate.api.app as app_module

        def fake_build_rails(cfg):
            from tailgate.rails.cash import CashRail

            return {"square": square_rail, "cash": CashRail()}

        monkeypatch.setattr(app_module, "build_rails", fake_build_rails)
        app = create_app(config=config)
        client = TestClient(app, base_url="https://testserver")
        response = client.get("/admin/orders", follow_redirects=False)
        assert response.status_code == 403
        assert response.headers["content-type"].startswith("text/html")
        assert "Tailscale" in response.text
        assert "<a href=" in response.text  # the tailnet address is clickable


class TestSecurityEventLogging:
    """Abuse signals must reach container logs (assessment logging slice).

    Each event class records once per occurrence at WARNING with the source IP.
    """

    @pytest.fixture(autouse=True)
    def _capwarn(self, caplog: pytest.LogCaptureFixture) -> None:
        import logging

        caplog.set_level(logging.WARNING, logger="tailgate")
        self.caplog = caplog

    def test_admin_login_failure_logged(self, client: TestClient) -> None:
        client.post("/admin/login", data={"password": "wrong"})
        text = " ".join(r.getMessage() for r in self.caplog.records)
        assert "admin_login_failed" in text

    def test_admin_login_throttle_logged(self, client: TestClient) -> None:
        for _ in range(6):  # 429 on the 6th
            client.post("/admin/login", data={"password": "wrong"})
        text = " ".join(r.getMessage() for r in self.caplog.records)
        assert "admin_login_rate_limited" in text

    def test_rate_limit_guard_logged(self, client: TestClient) -> None:
        # 30 requests/min ceiling on availability (config requests_per_minute)
        codes = [client.get("/api/v1/availability").status_code for _ in range(32)]
        assert 429 in codes
        text = " ".join(r.getMessage() for r in self.caplog.records)
        assert "rate_limit: 429" in text

    def test_webhook_signature_rejection_logged(self, client: TestClient, seeded) -> None:
        response = client.post(
            "/webhooks/square", content=b"{}", headers={"content-type": "application/json"}
        )
        assert response.status_code == 401
        text = " ".join(r.getMessage() for r in self.caplog.records)
        assert "webhook_signature_rejected" in text


class TestAdminLoginThrottle:
    def test_sixth_rapid_attempt_is_429(self, client: TestClient) -> None:
        codes = []
        for _ in range(6):
            response = client.post("/admin/login", data={"password": "wrong"})
            codes.append(response.status_code)
        assert codes[:5] == [401] * 5
        assert codes[5] == 429  # brute-force ceiling

    def test_successful_login_counts_toward_limit(self, client: TestClient) -> None:
        client.post("/admin/login", data={"password": "test-password"}, follow_redirects=False)
        for _ in range(4):
            assert client.post("/admin/login", data={"password": "wrong"}).status_code == 401
        assert client.post("/admin/login", data={"password": "x"}).status_code == 429


class TestAdminDeleteDrop:
    """The console's stray-drop cleanup. It mutates customer-visible state, so
    it is auth-gated and refuses when real orders are attached."""

    @pytest.fixture()
    def admin(self, client: TestClient) -> TestClient:
        client.post("/admin/login", data={"password": "test-password"}, follow_redirects=False)
        return client

    def test_requires_auth(self, client: TestClient, storage) -> None:
        storage.upsert_drop(make_drop("stray"))
        response = client.post("/admin/drops/stray/delete", follow_redirects=False)
        assert response.status_code in (302, 303, 401, 403)
        assert storage.get_drop("stray") is not None, "an unauthenticated call must not delete"

    def test_deletes_an_unordered_drop(self, admin: TestClient, storage) -> None:
        storage.upsert_drop(make_drop("stray"))
        assert admin.post("/admin/drops/stray/delete").status_code == 200
        assert storage.get_drop("stray") is None

    def test_refuses_a_drop_with_orders(self, admin: TestClient, storage) -> None:
        from tailgate.models import Order, OrderLine, OrderStatus

        storage.upsert_drop(make_drop("real", pickup_cutoff=NOW + timedelta(days=2)))
        storage.create_order(
            Order(
                id="o1",
                drop_id="real",
                fulfillment_type="pickup",
                pickup_point_slug="downtown-market",
                lines=(
                    OrderLine(
                        item_slug="cheesecake",
                        unit_name="slice",
                        quantity=1,
                        unit_price_cents=600,
                    ),
                ),
                customer_name="J",
                customer_contact="j@x.com",
                status=OrderStatus.PAID,
            )
        )
        response = admin.post("/admin/drops/real/delete")
        assert response.status_code == 409
        assert "order" in response.json()["detail"].lower()
        assert storage.get_drop("real") is not None, "a drop with orders must survive"

    def test_unknown_drop_is_404(self, admin: TestClient) -> None:
        assert admin.post("/admin/drops/never-existed/delete").status_code == 404

    def test_console_offers_delete_only_where_it_is_allowed(
        self, admin: TestClient, storage
    ) -> None:
        """The button should be absent, not merely broken, where deletion
        would 409 — the console should say why instead of letting the owner
        click into a refusal."""
        from tailgate.models import Order, OrderLine, OrderStatus

        storage.upsert_drop(make_drop("stray", pickup_cutoff=NOW + timedelta(days=2)))
        storage.upsert_drop(make_drop("real", pickup_cutoff=NOW + timedelta(days=2)))
        storage.create_order(
            Order(
                id="o1",
                drop_id="real",
                fulfillment_type="pickup",
                pickup_point_slug="downtown-market",
                lines=(
                    OrderLine(
                        item_slug="cheesecake",
                        unit_name="slice",
                        quantity=1,
                        unit_price_cents=600,
                    ),
                ),
                customer_name="J",
                customer_contact="j@x.com",
                status=OrderStatus.PAID,
            )
        )
        html = admin.get("/admin/drops").text
        assert "/admin/drops/stray/delete" in html
        assert "/admin/drops/real/delete" not in html
        assert "1 order" in html


class TestBodySizeLimit:
    def test_oversized_body_is_413(self, client: TestClient) -> None:
        response = client.post(
            "/api/v1/orders",
            content=b"x" * 100_000,
            headers={"content-type": "application/json"},
        )
        assert response.status_code == 413


class TestCorsPostMatrix:
    def test_post_from_site_origin_allowed(self, client: TestClient, seeded) -> None:
        response = client.post(
            "/api/v1/orders",
            json=ORDER_BODY,
            headers={"Origin": "https://shop.example.com"},
        )
        assert response.status_code == 201

    def test_post_from_other_origin_gets_no_cors_grant(self, client: TestClient, seeded) -> None:
        """CORS is browser-enforced: a foreign origin's POST may execute, but
        the response carries no allow-origin header, so foreign-site JS cannot
        read it. The API itself validates every request regardless."""
        response = client.post(
            "/api/v1/orders",
            json=ORDER_BODY,
            headers={"Origin": "https://evil.example.com"},
        )
        assert "access-control-allow-origin" not in response.headers

    def test_preflight_from_other_origin_rejected(self, client: TestClient) -> None:
        """The CORS preflight for a foreign origin must not succeed — browsers
        refuse to send the actual POST when preflight fails."""
        response = client.options(
            "/api/v1/orders",
            headers={
                "Origin": "https://evil.example.com",
                "Access-Control-Request-Method": "POST",
            },
        )
        assert "access-control-allow-origin" not in response.headers

    def test_preflight_from_site_origin_allowed(self, client: TestClient) -> None:
        response = client.options(
            "/api/v1/orders",
            headers={
                "Origin": "https://shop.example.com",
                "Access-Control-Request-Method": "POST",
            },
        )
        assert response.headers["access-control-allow-origin"] == "https://shop.example.com"
