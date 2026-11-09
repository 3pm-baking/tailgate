"""Versioned configuration schema.

Policy config (slow-changing) is YAML; mutable state (drops, orders) lives in
storage. The schema is versioned: unknown versions fail loudly.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict

SCHEMA_VERSION = 1


class DeliveryConfig(BaseModel):
    """Address-based delivery quoting.

    ``cents_per_hour`` plus ``max_one_way_minutes`` are the whole pricing
    rule: the customer pays cents_per_hour for the round trip (there and
    back), and delivery is not offered past the one-way cap. The provider
    turns addresses into minutes; ``api_key`` comes from the environment in
    production (never the YAML). Zone-priced drops keep working with
    quoting disabled.
    """

    model_config = ConfigDict(frozen=True)

    enabled: bool = False
    provider: str = "none"  # "none" | "open-distance" | "google"
    api_key: str | None = None
    cents_per_hour: int = 2000
    max_one_way_minutes: int = 30
    # re-quoting the same address inside the TTL is answered from memory
    cache_minutes: int = 240
    request_timeout_seconds: float = 10.0
    # Where delivery drives FROM: the instance's own origin (e.g. the bakery
    # or home kitchen), never a customer-visible value on the wire. The
    # customer types the destination; every quote measures from here.
    origin: str | None = None


class RateLimitConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    requests_per_minute: int = 30
    # households share one public IP — keep the order budget generous
    orders_per_hour_per_ip: int = 10
    # quote lookups are cheap but hit a paid API; a generous customer needs
    # a handful at most
    quotes_per_hour_per_ip: int = 30


class SpamConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    # name must dodge browser autofill heuristics: "website"/"url"/"homepage"
    # get silently autofilled, rejecting real customers
    honeypot_field: str = "tg_verify"
    turnstile_enabled: bool = False
    turnstile_secret: str | None = None


class OrdersConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    max_items_per_order: int = 12
    max_orders_per_customer_per_drop: int = 2
    payment_grace_minutes: int = 10  # in-flight payment window past cutoff
    # Abandoned checkouts go from pending to expired this long after the
    # drop's ordering cutoff: the customer can no longer bake against them
    # and no payment ever arrived. A late webhook still flips the order to
    # paid (money is honored over expiry), so this only cleans up orders
    # where the checkout link was never completed.
    pending_expiry_grace_hours: int = 48


class SquareRailConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    enabled: bool = True
    access_token: str | None = None  # from env in production; config for dev
    location_id: str | None = None
    environment: str = "production"  # or "sandbox"
    api_version: str = "2026-08-19"  # pinned Square-Version
    webhook_signature_key: str | None = None
    # Sales tax collected on top of the order total, as a percent (e.g. 2.0).
    # None = no tax. Sent as an explicit additive order tax, so the rate is
    # version-controlled here rather than living in the Square Dashboard —
    # Square's "online pickup" tax override can silently suppress catalog-tax
    # auto-application on payment links, but not an explicit order tax.
    tax_percent: float | None = None
    tax_name: str = "Sales Tax"


class CashRailConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    enabled: bool = False  # built but off — the ghost rule


class RailsConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    square: SquareRailConfig = SquareRailConfig()
    cash: CashRailConfig = CashRailConfig()


class CancellationConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    self_service: bool = True
    deadline: str = "at_cutoff"  # "at_cutoff" | "hours_before_pickup:N"
    # Hard floor: no cancellations/refunds within this many hours of pickup,
    # even if the drop's cutoff is later. Also the minimum ordering lead time
    # enforced at drop creation (cutoff must be >= this before pickup_at).
    min_hours_before_pickup: int = 48


class NewsletterConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    enabled: bool = False
    api_url: str | None = None  # e.g. http://localhost:9000 (Listmonk)
    api_token: str | None = None
    list_id: int | None = None
    default_checked: bool = False


class NotifierConfig(BaseModel):
    """Outbound email for customer self-service (order-link recovery).

    ``backend`` selects the transport: ``none`` (disabled), ``smtp``
    (production), or ``file`` (dev/demo — writes emails to ``outbox_dir``).
    """

    model_config = ConfigDict(frozen=True)

    enabled: bool = False
    backend: str = "none"  # "none" | "smtp" | "file"
    host: str | None = None
    port: int = 587
    username: str | None = None
    password: str | None = None
    from_addr: str | None = None
    reply_to: str | None = None
    outbox_dir: str = "/tmp/tailgate-outbox"
    # recovery links expire after this many hours
    recovery_token_hours: int = 24
    # lookup abuse ceiling: emails per contact per hour
    lookup_emails_per_contact_per_hour: int = 3


class AdminConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    password: str | None = None  # required for admin routes
    session_secret: str | None = None
    tailscale_only: bool = False  # bind admin to local interface only


class MerchantConfig(BaseModel):
    """Merchant identity for customer-facing artifacts (calendar events,
    receipts). Generic: any instance fills in its own name and contact."""

    model_config = ConfigDict(frozen=True)

    name: str = ""  # e.g. the business name shown on calendar events
    contact_email: str = ""  # customer questions route, e.g. orders@…
    domain: str = ""  # UID domain for generated calendar events; empty = derive from site_origin


class ServerConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    rate_limit: RateLimitConfig = RateLimitConfig()
    spam: SpamConfig = SpamConfig()
    admin: AdminConfig = AdminConfig()
    base_url: str = ""  # public URL of this service, e.g. https://preorder.example.com
    site_origin: str = ""  # allowed CORS origin, e.g. https://shop.example.com
    db_path: str = "tailgate.db"
    publish_window_days: int = 14  # rolling window for drop generation


class NotificationsConfig(BaseModel):
    """Event notification routes — fire-and-forget fanout of order lifecycle
    events. Each route filters events and renders the payload its own way.
    Distinct from the transactional email notifier (recovery links)."""

    model_config = ConfigDict(frozen=True)

    routes: tuple[RouteConfig, ...] = ()
    # Optional link to the operator console's order list, included in
    # Discord embeds so operators land next to the order. Instance-side
    # (may be tailnet-restricted) — left empty, the embed omits it.
    admin_orders_url: str | None = None


class RouteConfig(BaseModel):
    """One notification route. ``type`` selects the transport:
    ``discord`` (webhook embed), ``webhook`` (generic JSON POST), ``file``
    (dev/demo — writes payloads to ``outbox_dir``)."""

    model_config = ConfigDict(frozen=True)

    type: str
    enabled: bool = False
    events: tuple[str, ...] = (
        "order.created",
        "order.paid",
        "order.canceled",
        "order.fulfilled",
    )
    # discord / webhook
    url: str | None = None
    # file (dev/demo)
    outbox_dir: str = "/tmp/tailgate-notifications"


class TailgateConfig(BaseModel):
    """Top-level configuration. ``schema_version`` must match SCHEMA_VERSION."""

    model_config = ConfigDict(frozen=True)

    schema_version: int = SCHEMA_VERSION
    server: ServerConfig = ServerConfig()
    merchant: MerchantConfig = MerchantConfig()
    orders: OrdersConfig = OrdersConfig()
    delivery: DeliveryConfig = DeliveryConfig()
    rails: RailsConfig = RailsConfig()
    cancellation: CancellationConfig = CancellationConfig()
    newsletter: NewsletterConfig = NewsletterConfig()
    notifier: NotifierConfig = NotifierConfig()
    notifications: NotificationsConfig = NotificationsConfig()


class ConfigError(ValueError):
    pass


def load_config(path: Path | None = None, data: dict[str, Any] | None = None) -> TailgateConfig:
    """Load config from a YAML file or a dict. Unknown schema versions fail loudly."""
    if data is None:
        if path is None:
            return TailgateConfig()
        data = yaml.safe_load(path.read_text()) or {}
    version = data.get("schema_version", SCHEMA_VERSION)
    if version != SCHEMA_VERSION:
        raise ConfigError(
            f"unsupported config schema_version {version!r} (expected {SCHEMA_VERSION})"
        )
    return TailgateConfig.model_validate(data)
