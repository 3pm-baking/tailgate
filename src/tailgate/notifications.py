"""Event notification routes — fire-and-forget fanout of order lifecycle
events to configured transports (Discord embed, generic webhook, file).

Design rules:
- Routes are config-driven; adding a transport = one class, no core changes.
- Dispatch never raises and never blocks the order flow: an outage must not
  break checkout (same rule as the newsletter opt-in).
- The payload is transport-agnostic; each route renders it its own way.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2 as httpx

from .config import RouteConfig
from .models import Order

logger = logging.getLogger("tailgate")

EVENT_TITLES = {
    "order.created": "New order",
    "order.paid": "Order paid",
    "order.canceled": "Order canceled",
    "order.fulfilled": "Order fulfilled",
}


def event_payload(
    event: str,
    order: Order,
    at: datetime | None = None,
    pickup: dict[str, str] | None = None,
    tax_percent: float | None = None,
    delivery_address: str | None = None,
    delivery_date: str | None = None,
) -> dict[str, Any]:
    """Transport-agnostic event payload. ``pickup`` (optional) carries
    human-readable fulfillment references: {"label", "when"};
    ``delivery_address`` rides as-is so the destination is known.

    ``total_cents`` is the pre-tax subtotal: when ``tax_percent`` is set the
    rail adds tax on top at Square checkout, so the charged total is
    ``total_cents`` plus that tax and only Square knows the exact figure.
    """
    return {
        "event": event,
        "order_id": order.id,
        "drop_id": order.drop_id,
        "status": order.status.value,
        "total_cents": order.total_with_fee_cents,
        "tax_percent": tax_percent,
        "lines": [
            {"item": line.item_slug, "unit": line.unit_name, "qty": line.quantity}
            for line in order.lines
        ],
        "customer_name": order.customer_name,
        "pickup_point": order.pickup_point_slug,
        "pickup_label": (pickup or {}).get("label"),
        "pickup_when": (pickup or {}).get("when"),
        "delivery_address": delivery_address or order.delivery_address,
        "delivery_date": delivery_date or order.delivery_date,
        "at": (at or datetime.now(UTC)).isoformat(),
    }


class Route:
    """Base for one notification transport."""

    def __init__(self, config: RouteConfig, client: httpx.AsyncClient | None = None) -> None:
        self.config = config
        self._client = client  # injectable for tests

    def handles(self, event: str) -> bool:
        return self.config.enabled and event in self.config.events

    def _client_or_default(self) -> httpx.AsyncClient:
        if self._client is None:
            # Cloudflare bot protection (error 1010) blocks default python
            # user-agents — discord.com webhooks need a browser-like UA.
            self._client = httpx.AsyncClient(
                timeout=10,
                headers={"User-Agent": "tailgate/1.0 (+https://github.com/3pm-baking)"},
            )
        return self._client

    async def send(self, payload: dict[str, Any]) -> bool:  # pragma: no cover
        raise NotImplementedError


def pickup_value(payload: dict[str, Any]) -> str:
    """Human pickup reference: label + when, falling back to the slug."""
    label = payload.get("pickup_label") or payload.get("pickup_point")
    when = payload.get("pickup_when")
    if not label:
        return "—"
    return f"{label} · {when}" if when else label


class DiscordRoute(Route):
    """Discord webhook: rich embed card."""

    async def send(self, payload: dict[str, Any]) -> bool:
        if not self.config.url:
            return False
        lines = ", ".join(
            f"{line['item']} ({line['unit']}) ×{line['qty']}" for line in payload["lines"]
        )
        tax_percent = payload.get("tax_percent")
        tax_line = f" +{tax_percent:g}% tax at checkout" if tax_percent is not None else ""
        embed = {
            "title": EVENT_TITLES.get(payload["event"], payload["event"]),
            "color": 0x1E7D3C if payload["event"] == "order.paid" else 0x8A8A8A,
            "fields": [
                {"name": "Order", "value": payload["order_id"], "inline": True},
                {
                    "name": "Subtotal",
                    "value": f"${payload['total_cents'] / 100:.2f}{tax_line}",
                    "inline": True,
                },
                {"name": "Items", "value": lines or "—"},
                {"name": "Customer", "value": payload["customer_name"] or "—", "inline": True},
                {"name": "Pickup", "value": pickup_value(payload), "inline": True},
                # delivery destination when the order carries one; else absent
                *(
                    [
                        {"name": "Deliver to", "value": payload["delivery_address"]},
                        {"name": "Deliver on", "value": payload["delivery_date"]},
                    ]
                    if payload.get("delivery_address") or payload.get("delivery_date")
                    else []
                ),
            ],
            "timestamp": payload["at"],
            "footer": {"text": "tailgate"},
        }
        try:
            response = await self._client_or_default().post(
                self.config.url, json={"embeds": [embed]}
            )
            return response.status_code < 400
        except Exception as exc:
            logger.warning("discord route failed: %s", exc)
            return False


class WebhookRoute(Route):
    """Generic HTTP POST of the raw event JSON — any consumer."""

    async def send(self, payload: dict[str, Any]) -> bool:
        if not self.config.url:
            return False
        try:
            response = await self._client_or_default().post(self.config.url, json=payload)
            return response.status_code < 400
        except Exception as exc:
            logger.warning("webhook route failed: %s", exc)
            return False


class FileRoute(Route):
    """Dev/demo: write the payload JSON to outbox_dir."""

    async def send(self, payload: dict[str, Any]) -> bool:
        try:
            outbox = Path(self.config.outbox_dir)
            outbox.mkdir(parents=True, exist_ok=True)
            name = f"{payload['at'].replace(':', '')}-{payload['event']}-{payload['order_id']}.json"
            (outbox / name).write_text(
                json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8"
            )
            return True
        except Exception as exc:
            logger.warning("file route failed: %s", exc)
            return False


ROUTE_TYPES: dict[str, type[Route]] = {
    "discord": DiscordRoute,
    "webhook": WebhookRoute,
    "file": FileRoute,
}


def build_routes(config) -> list[Route]:
    routes = []
    for route_config in config.routes:
        cls = ROUTE_TYPES.get(route_config.type)
        if cls is None:
            logger.warning("unknown notification route type: %s", route_config.type)
            continue
        routes.append(cls(route_config))
    return routes


class NotificationHub:
    """Fanout: dispatch an event to every enabled route that handles it."""

    def __init__(self, routes: list[Route], tax_percent: float | None = None) -> None:
        self.routes = routes
        self.tax_percent = tax_percent

    def dispatch(
        self,
        event: str,
        order: Order,
        at: datetime | None = None,
        pickup: dict[str, str] | None = None,
        delivery_address: str | None = None,
        delivery_date: str | None = None,
    ) -> None:
        """Fire-and-forget: never raises, never blocks the caller.

        Inside a running loop (FastAPI request handlers) the send is a task
        on that loop; without a loop (sync callers) it runs on a daemon
        thread with its own loop.
        """
        payload = event_payload(
            event,
            order,
            at,
            pickup,
            tax_percent=self.tax_percent,
            delivery_address=delivery_address,
            delivery_date=delivery_date,
        )
        for route in self.routes:
            if not route.handles(event):
                continue
            try:
                task = asyncio.create_task(route.send(payload))
                task.add_done_callback(_log_task_exception)
            except RuntimeError:
                threading.Thread(target=_run_send, args=(route, payload), daemon=True).start()


def _log_task_exception(task: asyncio.Task) -> None:
    if not task.cancelled() and task.exception() is not None:
        logger.warning("notification route raised: %s", task.exception())


def _run_send(route: Route, payload: dict[str, Any]) -> None:
    try:
        asyncio.run(route.send(payload))
    except Exception as exc:
        logger.warning("notification route raised: %s", exc)
