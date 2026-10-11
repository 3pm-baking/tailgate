"""Core domain models.

Pure, I/O-free, domain-agnostic. The core speaks of drops, items, pickup
points, rails, capacity, and cutoffs — never of markets, recipes, or bakeries.
Deploying applications map their own vocabulary onto these types via config.
"""

from __future__ import annotations

import enum
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict


class FulfillmentType(enum.StrEnum):
    PICKUP = "pickup"
    DELIVERY = "delivery"


class OrderStatus(enum.StrEnum):
    """Order lifecycle: pending -> paid -> fulfilled | no_show | canceled."""

    PENDING = "pending"  # created, awaiting payment (or cash confirmation)
    PAID = "paid"  # rail confirmed payment
    FULFILLED = "fulfilled"  # handed to the customer
    NO_SHOW = "no_show"  # customer never arrived
    CANCELED = "canceled"  # canceled (optionally refunded) before fulfillment
    EXPIRED = "expired"  # payment never completed within the grace window


TERMINAL_STATUSES = frozenset(
    {OrderStatus.FULFILLED, OrderStatus.NO_SHOW, OrderStatus.CANCELED, OrderStatus.EXPIRED}
)


class Unit(BaseModel):
    """A sellable unit of an item (e.g. slice vs whole).

    Price is in integer cents. ``price_source`` is an opaque tag the deploying
    application uses to map units onto its own pricing fields (retail,
    wholesale, ...); the core never interprets it.
    """

    model_config = ConfigDict(frozen=True)

    name: str  # e.g. "slice", "whole"
    price_cents: int
    price_source: str = "retail"
    fulfillment_types: frozenset[FulfillmentType] = frozenset({FulfillmentType.PICKUP})


class Item(BaseModel):
    """A pre-orderable product within a drop."""

    model_config = ConfigDict(frozen=True)

    slug: str
    name: str
    units: tuple[Unit, ...]

    def unit(self, name: str) -> Unit:
        for u in self.units:
            if u.name == name:
                return u
        raise KeyError(f"item {self.slug!r} has no unit {name!r}")

    def units_for(self, ftype: FulfillmentType) -> tuple[Unit, ...]:
        return tuple(u for u in self.units if ftype in u.fulfillment_types)


class PickupPoint(BaseModel):
    """A place/time where pickup happens."""

    model_config = ConfigDict(frozen=True)

    slug: str
    label: str  # display name, e.g. a market name
    window_start: str | None = None  # ISO time, e.g. "09:00"
    window_end: str | None = None
    address: str | None = None  # street address for calendar events / maps


class DeliveryOption(BaseModel):
    """Delivery fulfillment for a drop.

    ``origin`` is where the delivery originates — the pickup location's own
    address — so an address-based quoter can measure drive time. Without it
    (or without a quoting provider) customers fall back to zone pricing.
    """

    model_config = ConfigDict(frozen=True)

    zones: tuple[str, ...] = ()
    fee_tiers: tuple[tuple[str, int], ...] = ()  # (zone, fee_cents), first match wins
    default_fee_cents: int = 0
    origin: str | None = None  # quoted drive time starts here


class FulfillmentOption(BaseModel):
    """One fulfillment choice within a drop."""

    model_config = ConfigDict(frozen=True)

    type: FulfillmentType
    cutoff: datetime  # per-fulfillment cutoff; orders close at this instant
    pickup_at: datetime | None = None  # when fulfillment actually happens
    pickup_points: tuple[PickupPoint, ...] = ()
    delivery: DeliveryOption | None = None
    min_order_cents: int | None = None  # items-only minimum (fees excluded)


class Capacity(BaseModel):
    """Capacity limits for a drop.

    ``item_caps`` maps item slug -> max units. ``total_capacity`` is an
    optional backstop across all items (set high; per-item caps do the work).
    """

    model_config = ConfigDict(frozen=True)

    item_caps: dict[str, int]
    total_cap: int | None = None


class Drop(BaseModel):
    """A selling event: items, fulfillment options, capacity, cutoffs."""

    model_config = ConfigDict(frozen=True)

    id: str
    items: tuple[Item, ...]
    fulfillment_options: tuple[FulfillmentOption, ...]
    capacity: Capacity
    timezone: str = "UTC"

    def item(self, slug: str) -> Item:
        for i in self.items:
            if i.slug == slug:
                return i
        raise KeyError(f"drop {self.id!r} has no item {slug!r}")

    def option(self, ftype: FulfillmentType) -> FulfillmentOption:
        for o in self.fulfillment_options:
            if o.type is ftype:
                return o
        raise KeyError(f"drop {self.id!r} has no {ftype.value} fulfillment option")


class OrderLine(BaseModel):
    model_config = ConfigDict(frozen=True)

    item_slug: str
    unit_name: str
    quantity: int
    unit_price_cents: int


class Order(BaseModel):
    """A customer order. State machine: pending -> paid -> fulfilled/no_show/canceled."""

    model_config = ConfigDict(frozen=True)

    id: str
    drop_id: str
    fulfillment_type: FulfillmentType
    pickup_point_slug: str | None = None
    lines: tuple[OrderLine, ...]
    customer_name: str
    customer_contact: str  # email or phone; the core never interprets it
    status: OrderStatus = OrderStatus.PENDING
    rail: str | None = None  # rail slug used for payment
    rail_ref: str | None = None  # opaque provider reference (session/payment id)
    total_cents: int = 0  # items only; fees are rail-side line items
    fee_cents: int = 0
    delivery_address: str | None = None  # where the order was delivered
    # delivery runs any day the customer picks (>= two days out); the drop
    # anchors the bake batch and capacity, this date anchors the delivery run
    delivery_date: str | None = None  # ISO yyyy-mm-dd, instance-picked
    created_at: datetime | None = None
    paid_at: datetime | None = None
    fulfilled_at: datetime | None = None
    canceled_at: datetime | None = None
    refund_ref: str | None = None
    newsletter_opt_in: bool = False

    @property
    def item_total_cents(self) -> int:
        return sum(line.unit_price_cents * line.quantity for line in self.lines)

    @property
    def total_with_fee_cents(self) -> int:
        return self.item_total_cents + self.fee_cents

    def can_transition_to(self, new: OrderStatus) -> bool:
        return new in ALLOWED_TRANSITIONS[self.status]


ALLOWED_TRANSITIONS: dict[OrderStatus, frozenset[OrderStatus]] = {
    OrderStatus.PENDING: frozenset({OrderStatus.PAID, OrderStatus.CANCELED, OrderStatus.EXPIRED}),
    OrderStatus.PAID: frozenset({OrderStatus.FULFILLED, OrderStatus.NO_SHOW, OrderStatus.CANCELED}),
    OrderStatus.FULFILLED: frozenset(),
    OrderStatus.NO_SHOW: frozenset(),
    OrderStatus.CANCELED: frozenset(),
    # EXPIRED -> PAID: money beats expiry. Expired means "abandoned checkout",
    # not "payment forbidden" — if a stale checkout link completes after the
    # sweep, the webhook must be able to honor the (real, collected)
    # payment. The operator can then cancel + refund if it was a mistake.
    OrderStatus.EXPIRED: frozenset({OrderStatus.PAID}),
}


def transition(order: Order, new: OrderStatus, *, at: datetime | None = None) -> Order:
    """Return a copy of ``order`` moved to ``new`` status, or raise ValueError."""
    if not order.can_transition_to(new):
        raise ValueError(f"illegal transition {order.status.value} -> {new.value}")
    at = at or datetime.now(UTC)
    data: dict[str, Any] = {"status": new}
    if new is OrderStatus.PAID:
        data["paid_at"] = at
    elif new is OrderStatus.FULFILLED:
        data["fulfilled_at"] = at
    elif new is OrderStatus.CANCELED:
        data["canceled_at"] = at
    return order.model_copy(update=data)


def order_total_cents(lines: list[OrderLine]) -> int:
    return sum(line.unit_price_cents * line.quantity for line in lines)


def money(cents: int) -> Decimal:
    return Decimal(cents) / 100
