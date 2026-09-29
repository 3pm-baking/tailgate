"""Notification route tests — payload shape, rendering, fail-soft dispatch."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx2 as httpx

from tailgate.config import RouteConfig
from tailgate.notifications import (
    DiscordRoute,
    FileRoute,
    NotificationHub,
    WebhookRoute,
    build_routes,
    event_payload,
)

from .conftest import make_order

NOW = datetime(2026, 9, 25, 12, 0, tzinfo=UTC)


class TestEventPayload:
    def test_shape(self) -> None:
        payload = event_payload("order.paid", make_order(status="paid"), at=NOW)
        assert payload["event"] == "order.paid"
        assert payload["order_id"] == "abc123"
        assert payload["total_cents"] == 1200
        assert payload["lines"] == [{"item": "cheesecake", "unit": "slice", "qty": 2}]
        assert payload["customer_name"] == "Jane"
        assert payload["pickup_point"] == "west-asheville"
        assert payload["pickup_label"] is None
        assert payload["pickup_when"] is None

    def test_pickup_details_included(self) -> None:
        pickup = {
            "label": "West Asheville Tailgate Market",
            "when": "Tue, Sep 29 · 3:30 PM–6:30 PM",
        }
        payload = event_payload("order.paid", make_order(status="paid"), at=NOW, pickup=pickup)
        assert payload["pickup_label"] == "West Asheville Tailgate Market"
        assert payload["pickup_when"] == "Tue, Sep 29 · 3:30 PM–6:30 PM"


class TestDiscordRoute:
    async def test_embed_wrapping(self) -> None:
        calls: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(204)

        route = DiscordRoute(
            RouteConfig(type="discord", enabled=True, url="https://discord.com/api/webhooks/x"),
            client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )
        payload = event_payload("order.paid", make_order(status="paid"), at=NOW)
        assert await route.send(payload) is True
        body = json.loads(calls[0].content)
        embed = body["embeds"][0]
        assert embed["title"] == "Order paid"
        assert any(f["name"] == "Subtotal" and f["value"] == "$12.00" for f in embed["fields"])

    async def test_tax_note_appears_when_configured(self) -> None:
        calls: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(204)

        route = DiscordRoute(
            RouteConfig(type="discord", enabled=True, url="https://discord.com/api/webhooks/x"),
            client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )
        payload = event_payload("order.paid", make_order(status="paid"), at=NOW, tax_percent=2.0)
        assert await route.send(payload) is True
        embed = json.loads(calls[0].content)["embeds"][0]
        assert any(
            f["name"] == "Subtotal" and f["value"] == "$12.00 +2% tax at checkout"
            for f in embed["fields"]
        )

    async def test_missing_url_fails_soft(self) -> None:
        route = DiscordRoute(RouteConfig(type="discord", enabled=True, url=None))
        assert await route.send({"lines": [], "total_cents": 0, "at": NOW.isoformat()}) is False


class TestWebhookRoute:
    async def test_posts_raw_payload(self) -> None:
        calls: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(200)

        route = WebhookRoute(
            RouteConfig(type="webhook", enabled=True, url="https://hooks.example.com/x"),
            client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )
        payload = event_payload("order.created", make_order(), at=NOW)
        assert await route.send(payload) is True
        assert json.loads(calls[0].content)["event"] == "order.created"


class TestFileRoute:
    async def test_writes_payload(self, tmp_path: Path) -> None:
        route = FileRoute(
            RouteConfig(type="file", enabled=True, outbox_dir=str(tmp_path / "outbox"))
        )
        payload = event_payload("order.paid", make_order(status="paid"), at=NOW)
        assert await route.send(payload) is True
        files = list((tmp_path / "outbox").glob("*.json"))
        assert len(files) == 1
        assert json.loads(files[0].read_text())["event"] == "order.paid"


class TestHub:
    async def test_event_filtering(self, tmp_path: Path) -> None:
        routes = [
            FileRoute(
                RouteConfig(
                    type="file",
                    enabled=True,
                    events=("order.paid",),
                    outbox_dir=str(tmp_path / "a"),
                )
            ),
            FileRoute(
                RouteConfig(
                    type="file",
                    enabled=False,
                    outbox_dir=str(tmp_path / "b"),
                )
            ),
        ]
        hub = NotificationHub(routes)
        hub.dispatch("order.created", make_order(), at=NOW)  # filtered out
        hub.dispatch("order.paid", make_order(status="paid"), at=NOW)
        await _drain_tasks()
        assert len(list((tmp_path / "a").glob("*.json"))) == 1

    async def test_failing_route_never_breaks_dispatch(self) -> None:
        class ExplodingRoute(FileRoute):
            async def send(self, payload):
                raise RuntimeError("route down")

        hub = NotificationHub([ExplodingRoute(RouteConfig(type="file", enabled=True))])
        hub.dispatch("order.paid", make_order(status="paid"), at=NOW)  # must not raise
        await _drain_tasks()

    def test_build_routes_skips_unknown_type(self) -> None:
        from tailgate.config import NotificationsConfig

        cfg = NotificationsConfig(
            routes=(
                RouteConfig(type="file", enabled=True),
                RouteConfig(type="carrier-pigeon", enabled=True),
            )
        )
        routes = build_routes(cfg)
        assert len(routes) == 1


async def _drain_tasks() -> None:
    import asyncio

    await asyncio.sleep(0.05)
