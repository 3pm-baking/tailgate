"""Service layer — orchestrates order creation, webhooks, cancellation, availability.

The FastAPI routes are thin wrappers around this module. All business rules
(cutoff, capacity, unit eligibility, minimums) are enforced here, server-side.
"""

from __future__ import annotations

import contextlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from .config import TailgateConfig
from .contact import validate_email
from .cutoff import cancellation_open, check_cutoff, next_open_drop
from .delivery import TOO_FAR, UNAVAILABLE, DeliveryQuoter, build_quoter
from .models import (
    Drop,
    FulfillmentType,
    Order,
    OrderLine,
    OrderStatus,
    Unit,
)
from .rails import PaymentInstructions, Rail, RailError


class OrderError(ValueError):
    """Customer-facing order validation failure. ``reason`` is machine-readable."""

    def __init__(self, reason: str, message: str, *, remaining: int | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.message = message
        self.remaining = remaining


@dataclass
class CreateResult:
    order: Order
    payment: PaymentInstructions
    status_token: str


class TailgateService:
    def __init__(
        self,
        config: TailgateConfig,
        storage,
        rails: dict[str, Rail],
        newsletter=None,
        notifier=None,
        quoter: DeliveryQuoter | None = None,
    ) -> None:
        self.config = config
        self.storage = storage
        self.rails = rails
        self.newsletter = newsletter  # optional NewsletterClient
        self.notifier = notifier  # optional EmailNotifier
        # address-based quoting when the instance configures a provider;
        # tests inject a quoter with a fake provider
        self.quoter = quoter if quoter is not None else build_quoter(config)
        self._token_signer = None  # lazily built (itsdangerous) from admin.session_secret
        self._recovery_signer_cache = None
        from .notifications import NotificationHub, build_routes

        self.notifications = NotificationHub(build_routes(config.notifications))

    # -- tokens (magic links) ---------------------------------------------
    def _signer(self):
        if self._token_signer is None:
            from itsdangerous import URLSafeSerializer

            secret = self.config.server.admin.session_secret or secrets.token_hex(32)
            self._token_signer = URLSafeSerializer(secret, salt="tailgate-order")
        return self._token_signer

    def status_token(self, order_id: str) -> str:
        return self._signer().dumps({"o": order_id})

    def verify_status_token(self, token: str) -> str | None:
        try:
            data = self._signer().loads(token)
            return data.get("o")
        except Exception:
            return None

    def _recovery_signer(self):
        if self._recovery_signer_cache is None:
            from itsdangerous import URLSafeTimedSerializer

            secret = self.config.server.admin.session_secret or secrets.token_hex(32)
            self._recovery_signer_cache = URLSafeTimedSerializer(
                secret, salt="tailgate-order-recovery"
            )
        return self._recovery_signer_cache

    def recovery_token(self, order_id: str) -> str:
        """Short-lived magic-link token (expires after recovery_token_hours)."""
        return self._recovery_signer().dumps({"o": order_id})

    def verify_recovery_token(self, token: str) -> str | None:
        try:
            data = self._recovery_signer().loads(
                token, max_age=self.config.notifier.recovery_token_hours * 3600
            )
            return data.get("o")
        except Exception:
            return None

    def resolve_status_token(self, token: str) -> str | None:
        """Accept either a permanent status token or a fresh recovery token."""
        return self.verify_status_token(token) or self.verify_recovery_token(token)

    # -- order-link recovery ------------------------------------------------
    async def lookup_orders(self, contact: str) -> list[dict]:
        """Email magic links for a contact's active orders.

        Returns masked summaries (item names, quantity, pickup date, masked
        contact) for on-screen display — never a link or token, those only
        travel by email. Sends one email per order so each carries its own
        link.
        """
        if not self.notifier or not self.notifier.config.enabled:
            return []
        contact_key = contact.strip().lower()
        if "@" not in contact_key:
            return []
        active = [
            o
            for o in self.storage.list_orders()
            if o.customer_contact.strip().lower() == contact_key
            and o.status in (OrderStatus.PENDING, OrderStatus.PAID)
        ]
        origin = self.config.server.site_origin
        summaries = []
        for order in active:
            token = self.recovery_token(order.id)
            link = f"{origin}/order-status/?ref={order.id}&token={token}"
            body = (
                "Here are your pre-order links. Each link opens your order "
                "status page, where you can view details or cancel before "
                f"the deadline.\n\nOrder {order.id}: {link}\n\n"
                "This link expires. Request a fresh one any time from the "
                "find-my-order page."
            )
            await self.notifier.send(order.customer_contact, "Your pre-order links", body)
            summaries.append(self._masked_summary(order))
        return summaries

    def _masked_summary(self, order: Order) -> dict:
        contact = order.customer_contact
        name, _, domain = contact.partition("@")
        masked = f"{name[:1]}{'•' * max(len(name) - 1, 1)}@{domain}" if domain else contact
        return {
            "order_id": order.id,
            "status": order.status.value,
            "items": [
                f"{line.item_slug} ({line.unit_name}) ×{line.quantity}" for line in order.lines
            ],
            "total_cents": order.total_with_fee_cents,
            "contact_masked": masked,
        }

    # -- delivery quoting -------------------------------------------------
    def _delivery_origin(self, drop: Drop, option) -> str | None:
        """Where delivery drives from: the instance's configured origin
        (delivery.origin — the vendor's origin, not a market) wins over the drop's
        per-drop origin and the pickup-point address, so a deploying
        application can quote from where it bakes rather than where it
        sells. Nothing here ever reaches the frontend: it is config-side
        only, and the availability payload carries no address."""
        configured = self.config.delivery.origin
        if configured:
            return configured
        if option.delivery is not None and option.delivery.origin:
            return option.delivery.origin
        for other in drop.fulfillment_options:
            for point in other.pickup_points:
                if point.address:
                    return point.address
        return None

    async def quote_delivery(self, drop_id: str, address: str) -> dict:
        """Address -> {ok, minutes_one_way, fee_cents | reason, message}.

        Soft failures return ``ok: False`` with a customer-safe message;
        hard input problems raise ``OrderError``. Nothing is stored — the
        order creation re-quotes authoritatively via the shared cache.
        """
        drop = self.storage.get_drop(drop_id)
        if drop is None:
            raise OrderError("unknown_drop", "That pickup window no longer exists.")
        option = self._option_or_error(drop, FulfillmentType.DELIVERY)
        origin = self._delivery_origin(drop, option)
        if origin is None or self.quoter is None:
            return {
                "ok": False,
                "reason": UNAVAILABLE,
                "message": "Delivery from this location cannot be quoted right now.",
            }
        result = await self.quoter.quote(origin, address)
        result["max_one_way_minutes"] = self.quoter.max_one_way_minutes
        result["cents_per_hour"] = self.quoter.cents_per_hour
        return result

    def availability(self, now: datetime | None = None) -> dict:
        """Public availability snapshot: open drops, items, remaining counts.

        Also carries the two instance-policy facts a client cannot otherwise
        know, so a static front end never has to bake its own copy: the sales
        tax rate collected on top of the line-item sum, and whether newsletter
        opt-in is available. Without the rate a cart renders its pre-tax sum as
        "Total", which understates what the customer is actually charged.
        """
        now = now or datetime.now(UTC)
        drops = self.storage.list_drops()
        out = []
        for drop in sorted(drops, key=lambda d: d.id):
            committed = self.storage.committed_units(drop.id)
            options = []
            for option in drop.fulfillment_options:
                decision = check_cutoff(drop, option.type, now)
                nxt = next_open_drop(drops, option.type, now)
                options.append(
                    {
                        "type": option.type.value,
                        "cutoff": option.cutoff.isoformat(),
                        "pickup_at": (option.pickup_at.isoformat() if option.pickup_at else None),
                        "status": "open" if decision.open else "closed",
                        "next_open_drop_id": decision.next_open_drop_id
                        or (nxt.id if nxt and nxt.id != drop.id else None),
                        "pickup_points": [
                            {
                                "slug": p.slug,
                                "label": p.label,
                                "window_start": p.window_start,
                                "window_end": p.window_end,
                            }
                            for p in option.pickup_points
                        ],
                        "delivery": {
                            "zones": list(option.delivery.zones),
                            # the items-only delivery minimum travels with
                            # availability so the cart can grey the option
                            # out before checkout instead of erroring after
                            "min_order_cents": option.min_order_cents,
                            "fee_tiers": [
                                [zone, cents] for zone, cents in option.delivery.fee_tiers
                            ],
                            "default_fee_cents": option.delivery.default_fee_cents,
                            # the quote origin never travels: it is instance
                            # config (where the vendor is), not public data
                            # pricing rule travels with availability so the
                            # front end never bakes its own copy
                            "quote": {
                                "enabled": self.quoter is not None,
                                "max_one_way_minutes": self.config.delivery.max_one_way_minutes,
                                "cents_per_hour": self.config.delivery.cents_per_hour,
                            }
                            if option.delivery
                            else None,
                        }
                        if option.delivery
                        else None,
                    }
                )
            items = []
            for item in drop.items:
                cap = drop.capacity.item_caps.get(item.slug)
                used = committed.get(item.slug, 0)
                remaining = None if cap is None else max(cap - used, 0)
                units = [
                    {
                        "name": u.name,
                        "price_cents": u.price_cents,
                        "price": f"{Decimal(u.price_cents) / 100:.2f}",
                        "fulfillment_types": sorted(ft.value for ft in u.fulfillment_types),
                    }
                    for u in item.units
                ]
                items.append(
                    {
                        "slug": item.slug,
                        "name": item.name,
                        "capacity": cap,
                        "remaining": remaining,
                        "sold_out": remaining == 0,
                        "units": units,
                    }
                )
            out.append(
                {
                    "drop_id": drop.id,
                    "items": items,
                    "fulfillment_options": options,
                }
            )
        return {
            "generated_at": now.isoformat(),
            "tax_percent": self.config.rails.square.tax_percent,
            "newsletter_enabled": self.config.newsletter.enabled,
            "drops": out,
        }

    # -- order creation ----------------------------------------------------
    async def create_order(
        self,
        *,
        drop_id: str,
        fulfillment_type: str,
        pickup_point_slug: str | None,
        lines_spec: list[dict],
        customer_name: str,
        customer_contact: str,
        newsletter_opt_in: bool = False,
        rail_slug: str | None = None,
        address: str | None = None,
        delivery_date: str | None = None,
        now: datetime | None = None,
    ) -> CreateResult:
        now = now or datetime.now(UTC)
        drop = self.storage.get_drop(drop_id)
        if drop is None:
            raise OrderError("unknown_drop", "That pickup window no longer exists.")

        ftype = FulfillmentType(fulfillment_type)
        option = self._option_or_error(drop, ftype)

        # cutoff (no grace for new submissions)
        decision = check_cutoff(drop, ftype, now)
        if not decision.open:
            raise OrderError(
                "past_cutoff",
                "Orders for this pickup have closed. See the next available pickup.",
            )

        # two-day notice on delivery, independent of the market cutoff: the
        # customer picks ANY day at least two calendar days out. The chosen
        # date is authoritative (absent one, the drop's run date stands).
        # Delivery is not anchored to market days — that was the wrong rule.
        delivery_day_for_order = None
        if ftype is FulfillmentType.DELIVERY:
            today_local = now.astimezone(ZoneInfo(drop.timezone)).date()
            if delivery_date:
                try:
                    delivery_day = date.fromisoformat(delivery_date)
                except ValueError:
                    raise OrderError(
                        "bad_delivery_date",
                        "Pick a valid delivery date (YYYY-MM-DD).",
                    ) from None
                delivery_day_for_order = delivery_day
            elif option.pickup_at is not None:
                # Compare in the drop's local calendar: pickup_at is stored
                # aware (UTC); a naive .date() takes the UTC date, which
                # after ~5pm ET is a day ahead of the merchant's local date
                # and credits evening orders with extra notice.
                delivery_day = option.pickup_at.astimezone(ZoneInfo(drop.timezone)).date()
            else:
                delivery_day = today_local
            if delivery_day < today_local + timedelta(days=2):
                raise OrderError(
                    "delivery_notice",
                    "Deliveries need two days notice. Pick a later date or choose pickup.",
                )

        # resolve lines: unit eligibility + prices come from the drop's items
        lines = self._resolve_lines(drop, ftype, lines_spec)
        item_total = sum(line.unit_price_cents * line.quantity for line in lines)

        # minimum order (items only, fees excluded)
        if option.min_order_cents is not None and item_total < option.min_order_cents:
            raise OrderError(
                "min_order",
                f"Delivery orders require a minimum of "
                f"${Decimal(option.min_order_cents) / 100:.2f} in items.",
            )

        # delivery fee: authoritative re-quote from the customer's address
        # when quoting is configured, else the zone/default tier
        delivery_address: str | None = None
        if ftype is FulfillmentType.DELIVERY:
            if self.quoter is not None:
                if not address or not address.strip():
                    raise OrderError("address_required", "Enter a delivery address.")
                origin = self._delivery_origin(drop, option)
                if origin is None:
                    raise OrderError(
                        "quote_unavailable",
                        "Delivery from this location cannot be quoted right now.",
                    )
                quote = await self.quoter.quote(origin, address)
                if not quote["ok"]:
                    if quote["reason"] is TOO_FAR:
                        raise OrderError("too_far", quote["message"])
                    raise OrderError(
                        "quote_unavailable",
                        "Delivery to this address could not be priced right now — "
                        "try again shortly.",
                    )
                fee_cents = quote["fee_cents"]
                delivery_address = address.strip()
            else:
                fee_cents = self._delivery_fee(drop, option, lines_spec)
        else:
            fee_cents = 0

        # pickup point validation
        if ftype is FulfillmentType.PICKUP and (
            not pickup_point_slug
            or not any(p.slug == pickup_point_slug for p in option.pickup_points)
        ):
            raise OrderError("unknown_pickup_point", "Choose a valid pickup location.")

        # per-customer order limit for this drop (config-enforced ceiling)
        contact_key = customer_contact.strip().lower()
        prior = [
            o
            for o in self.storage.list_orders(drop_id=drop_id)
            if o.customer_contact.strip().lower() == contact_key
            and o.status not in (OrderStatus.CANCELED, OrderStatus.EXPIRED)
        ]
        if len(prior) >= self.config.orders.max_orders_per_customer_per_drop:
            raise OrderError(
                "order_limit",
                "You've reached the order limit for this pickup — contact us if you need more.",
            )

        # rail selection
        rail = self._rail_or_error(rail_slug, ftype)

        order = Order(
            id=self._new_order_id(),
            drop_id=drop_id,
            fulfillment_type=ftype,
            pickup_point_slug=pickup_point_slug if ftype is FulfillmentType.PICKUP else None,
            lines=tuple(lines),
            customer_name=customer_name,
            customer_contact=customer_contact,
            delivery_address=delivery_address,
            delivery_date=delivery_day_for_order.isoformat() if delivery_day_for_order else None,
            rail=rail.slug,
            total_cents=item_total,
            fee_cents=fee_cents,
            created_at=now,
            newsletter_opt_in=newsletter_opt_in,
        )

        # atomic reserve: cutoff + capacity + insert in one transaction
        reserved = self.storage.try_reserve(drop_id, drop, lines, order, now=now)
        if not reserved:
            # distinguish capacity vs cutoff for messaging
            committed = self.storage.committed_units(drop_id)

            cap_decision = _capacity_only(drop, lines, committed)
            if not cap_decision.ok:
                raise OrderError(
                    cap_decision.reason,
                    "That item just sold out — remaining capacity was claimed by another order.",
                    remaining=cap_decision.remaining,
                )
            raise OrderError("past_cutoff", "Orders for this pickup have closed.")

        # rail payment: on failure, release the reservation (no orphaned pending
        # orders consuming capacity or blocking the customer's limit)
        # The status token is generated BEFORE the payment link so the provider
        # can redirect the customer back to the merchant's status page.
        token = self.status_token(order.id)
        redirect_url = None
        if self.config.server.site_origin:
            redirect_url = (
                f"{self.config.server.site_origin}/order-status/?ref={order.id}&token={token}"
            )
        try:
            payment = await rail.create_payment(
                order,
                redirect_url=redirect_url,
                note=self._fulfillment_note(drop, option, order),
                item_names={item.slug: item.name for item in drop.items},
                manage_note=self._manage_note(order),
            )
        except RailError:
            self.storage.update_order_status(order.id, OrderStatus.EXPIRED, at=now)
            raise
        if payment.redirect_url:
            order = order.model_copy(update={"rail_ref": _extract_ref(payment)})
        await self._maybe_subscribe(order)
        self.notifications.dispatch(
            "order.created",
            order,
            at=now,
            pickup=self._pickup_details(drop, option),
            delivery_address=order.delivery_address,
            delivery_date=order.delivery_date,
            ics_url=self._delivery_ics_url(order),
            manage_url=self._manage_url(),
            admin_orders_url=self._admin_orders_url(),
        )
        return CreateResult(order=order, payment=payment, status_token=token)

    async def _maybe_subscribe(self, order: Order) -> None:
        """Best-effort newsletter opt-in; never blocks or fails checkout."""
        if not order.newsletter_opt_in or self.newsletter is None:
            return
        email = validate_email(order.customer_contact)  # Listmonk wants an
        if email is None:  # address; the contact may be a phone number
            return
        with contextlib.suppress(Exception):  # an outage must never break checkout
            await self.newsletter.subscribe(email, order.customer_name)

    def _resolve_lines(
        self, drop: Drop, ftype: FulfillmentType, lines_spec: list[dict]
    ) -> list[OrderLine]:
        lines: list[OrderLine] = []
        for spec in lines_spec:
            slug = spec.get("item")
            unit_name = spec.get("unit")
            quantity = int(spec.get("quantity", 0))
            try:
                item = drop.item(slug)
            except KeyError:
                raise OrderError("unknown_item", f"Unknown item: {slug}") from None
            try:
                unit: Unit = item.unit(unit_name)
            except KeyError:
                raise OrderError(
                    "invalid_unit",
                    f"{item.name} is not available in {unit_name!r} units.",
                ) from None
            if ftype not in unit.fulfillment_types:
                raise OrderError(
                    "unit_not_fulfillable",
                    f"{item.name} ({unit_name}) is not available for "
                    f"{ftype.value} — choose another fulfillment option.",
                )
            lines.append(
                OrderLine(
                    item_slug=slug,
                    unit_name=unit_name,
                    quantity=quantity,
                    unit_price_cents=unit.price_cents,
                )
            )
        if not lines:
            raise OrderError("empty_order", "Your order is empty.")
        if len(lines) > self.config.orders.max_items_per_order:
            raise OrderError("too_many_lines", "Too many distinct items in one order.")
        return lines

    def _delivery_fee(self, drop: Drop, option, lines_spec: list[dict]) -> int:
        if option.type is not FulfillmentType.DELIVERY or option.delivery is None:
            return 0
        zone = (lines_spec[0].get("zone") if lines_spec else None) or ""
        for z, cents in option.delivery.fee_tiers:
            if z == zone:
                return cents
        return option.delivery.default_fee_cents

    def _pickup_details(self, drop: Drop, option, order: Order | None = None) -> dict[str, str]:
        """Human-readable pickup references for notification payloads."""
        slug = (order.pickup_point_slug if order else None) or (
            option.pickup_points[0].slug if option.pickup_points else None
        )
        point = next((p for p in option.pickup_points if p.slug == slug), None)
        if point is None:
            return {}
        when = ""
        if option.pickup_at is not None:
            when = _relative_pickup_date(option.pickup_at)
            if point.window_start and point.window_end:
                when += f" · {_clock(point.window_start)}–{_clock(point.window_end)}"
        return {"label": point.label, "when": when}

    def _fulfillment_note(self, drop: Drop, option, order: Order) -> str:
        """Fulfillment summary attached to payment line items so the provider's
        receipt email carries where/when. Receipt emails truncate line-item
        notes hard (~80 chars), so this stays short — the self-service manage
        pointer rides separately in ``manage_note``."""
        parts = []
        if option.type is FulfillmentType.DELIVERY and order.delivery_address:
            parts.append(f"Delivery to: {order.delivery_address[:60]}")
        if option.type is FulfillmentType.PICKUP and order.pickup_point_slug:
            point = next(
                (p for p in option.pickup_points if p.slug == order.pickup_point_slug), None
            )
            if point is not None:
                when = ""
                if option.pickup_at is not None:
                    when = f", {option.pickup_at.strftime('%a %b %-d')}"
                    if point.window_start and point.window_end:
                        when += f" {_clock(point.window_start)}–{_clock(point.window_end)}"
                parts.append(f"Pickup: {point.label}{when}")
        return " ".join(parts)

    def _delivery_ics_url(self, order: Order) -> str | None:
        """Tokenless .ics download for the delivery run (any calendar app).

        The URL carries only data already published in the embed — date,
        address, order ref — so it cannot leak anything the embed doesn't.
        """
        base = self.config.server.base_url
        if not base or not order.delivery_date:
            return None
        from urllib.parse import urlencode

        query = urlencode(
            {
                "date": order.delivery_date,
                "address": order.delivery_address or "",
                "order": order.id,
            }
        )
        return f"{base}/api/v1/ics?{query}"

    def _admin_orders_url(self) -> str | None:
        """Operator console order list (config-driven, may be tailnet
        restricted) so staff embeds link straight to the order context
        instead of the customer-facing find-my-order page."""
        return self.config.notifications.admin_orders_url or None

    def _manage_url(self) -> str | None:
        """Tokenless find-my-order URL for staff links — no status token is
        ever published in a Discord embed."""
        if not self.config.server.site_origin:
            return None
        return f"{self.config.server.site_origin}/orders/"

    def _manage_note(self, order: Order) -> str | None:
        """Short self-service pointer for the receipt's payment_note line.
        Uses the tokenless find-my-order page — permanent status tokens never
        travel by receipt email."""
        if not self.config.server.site_origin:
            return None
        return f"Manage or cancel: {self.config.server.site_origin}/orders/"

    def _rail_or_error(self, rail_slug: str | None, ftype: FulfillmentType) -> Rail:
        if rail_slug is None:
            # default rail: Square if configured, else cash if enabled
            sq_cfg = self.config.rails.square
            if (
                "square" in self.rails
                and sq_cfg.enabled
                and sq_cfg.access_token
                and sq_cfg.location_id
            ):
                slug = "square"
            elif self.config.rails.cash.enabled:
                slug = "cash"
            else:
                raise OrderError("no_rail", "No payment method is configured.")
        else:
            slug = rail_slug
        rail = self.rails.get(slug)
        if rail is None:
            raise OrderError("unknown_rail", "Payment option unavailable.")
        if slug == "cash" and not self.config.rails.cash.enabled:
            raise OrderError("rail_disabled", "Pay-at-pickup is not enabled.")
        return rail

    def _option_or_error(self, drop: Drop, ftype: FulfillmentType):
        try:
            return drop.option(ftype)
        except KeyError:
            raise OrderError(
                "unknown_fulfillment", "That fulfillment option is not offered."
            ) from None

    def _new_order_id(self) -> str:
        return uuid.uuid4().hex[:12]

    # -- webhooks ----------------------------------------------------------
    async def handle_webhook(
        self, rail_slug: str, payload: dict, order_ref: str | None
    ) -> Order | None:
        """Apply a rail webhook event. Idempotent."""
        order = None
        if order_ref:
            order = self.storage.get_order(order_ref)
        if order is None:
            return None
        rail = self.rails.get(rail_slug)
        if rail is None:
            raise RailError(f"unknown rail {rail_slug!r}")
        updated = await rail.confirm(payload, order)
        if updated.status is not order.status:
            result = self.storage.update_order_status(
                order.id,
                updated.status,
                rail_ref=updated.rail_ref,
                at=updated.paid_at,
            )
            if result.status is OrderStatus.PAID:
                drop = self.storage.get_drop(order.drop_id)
                option = (
                    self._option_or_error(drop, order.fulfillment_type)
                    if drop is not None
                    else None
                )
                self.notifications.dispatch(
                    "order.paid",
                    result,
                    at=updated.paid_at,
                    pickup=self._pickup_details(drop, option, order) if option else {},
                    delivery_address=result.delivery_address,
                    delivery_date=result.delivery_date,
                    ics_url=self._delivery_ics_url(result),
                    manage_url=self._manage_url(),
                    admin_orders_url=self._admin_orders_url(),
                )
            return result
        return order

    # -- cancellation ------------------------------------------------------
    async def cancel_order(
        self,
        order_id: str,
        *,
        token: str | None = None,
        now: datetime | None = None,
        owner: bool = False,
    ) -> Order:
        now = now or datetime.now(UTC)
        order = self.storage.get_order(order_id)
        if order is None:
            raise OrderError("unknown_order", "Order not found.")
        if not owner:
            if not token or self.resolve_status_token(token) != order_id:
                raise OrderError("bad_token", "Invalid cancellation link.")
            if not self.config.cancellation.self_service:
                raise OrderError("canceled_disabled", "Self-service cancellation is off.")

        if order.status in (OrderStatus.FULFILLED, OrderStatus.NO_SHOW):
            raise OrderError("already_fulfilled", "This order was already picked up.")
        if order.status is OrderStatus.CANCELED:
            return order  # idempotent

        if order.status is OrderStatus.PENDING:
            # unpaid: just cancel + release
            canceled = self.storage.update_order_status(order.id, OrderStatus.CANCELED, at=now)
            drop = self.storage.get_drop(order.drop_id)
            option = (
                self._option_or_error(drop, order.fulfillment_type) if drop is not None else None
            )
            self.notifications.dispatch(
                "order.canceled",
                canceled,
                at=now,
                pickup=self._pickup_details(drop, option, order) if option else {},
            )
            return canceled

        # paid: check cancellation window (owner bypasses)
        drop = self.storage.get_drop(order.drop_id)
        if drop is None:
            raise OrderError("unknown_drop", "Order drop not found.")
        # the refund floor: no cancellations within min_hours of pickup,
        # even if the drop's ordering cutoff is later (owner bypasses)
        if not owner and not cancellation_open(
            drop,
            order.fulfillment_type,
            now,
            min_hours_before_pickup=self.config.cancellation.min_hours_before_pickup,
        ):
            raise OrderError(
                "past_cutoff",
                "The cancellation window has closed — contact us and we'll help.",
            )

        rail = self.rails.get(order.rail or "")
        refund_ref = None
        if rail is not None and order.status is OrderStatus.PAID:
            refund_ref = await rail.refund(order)
        updated = self.storage.update_order_status(
            order.id, OrderStatus.CANCELED, refund_ref=refund_ref, at=now
        )
        option = self._option_or_error(drop, order.fulfillment_type)
        self.notifications.dispatch(
            "order.canceled",
            updated,
            at=now,
            pickup=self._pickup_details(drop, option, order),
        )
        return updated

    # -- pending expiry ------------------------------------------------------
    def expire_stale_pending(self, *, now: datetime | None = None) -> list[Order]:
        """Flip pending orders to expired once their drop's cutoff is well past.

        An abandoned checkout sits pending forever otherwise — it never
        converts into a bake (cutoff passed, no payment arrived) and it
        pollutes every 'pending' view until someone cancels by hand. The
        grace window stays deliberately wide (default 48h) so in-flight payments
        whose webhook is slow are never race-expired; a genuine late
        payment still reaches PAID through handle_webhook — money beats
        expiry every time.
        """
        now = now or datetime.now(UTC)
        grace = timedelta(hours=self.config.orders.pending_expiry_grace_hours)
        expired: list[Order] = []
        for order in self.storage.list_orders(status=OrderStatus.PENDING):
            if order.created_at is None:
                continue  # restored-from-backup row: no trustworthy timeline
            drop = self.storage.get_drop(order.drop_id)
            if drop is None:
                continue
            try:
                cutoff = drop.option(order.fulfillment_type).cutoff
            except KeyError:
                continue
            if now > cutoff + grace:
                expired.append(
                    self.storage.update_order_status(order.id, OrderStatus.EXPIRED, at=now)
                )
        return expired

    # -- fulfillment -------------------------------------------------------
    def fulfill_order(self, order_id: str, *, no_show: bool = False) -> Order:
        order = self.storage.get_order(order_id)
        if order is None:
            raise OrderError("unknown_order", "Order not found.")
        status = OrderStatus.NO_SHOW if no_show else OrderStatus.FULFILLED
        updated = self.storage.update_order_status(order.id, status)
        if not no_show:
            drop = self.storage.get_drop(order.drop_id)
            option = (
                self._option_or_error(drop, order.fulfillment_type) if drop is not None else None
            )
            self.notifications.dispatch(
                "order.fulfilled",
                updated,
                pickup=self._pickup_details(drop, option, order) if option else {},
            )
        return updated


def _capacity_only(drop: Drop, lines: list[OrderLine], committed: dict[str, int]):
    from .capacity import check_capacity

    return check_capacity(drop, lines, committed)


def _clock(hhmm: str) -> str:
    """'15:30' → '3:30 PM'."""
    hour, minute = (int(part) for part in hhmm.split(":"))
    ampm = "PM" if hour >= 12 else "AM"
    return f"{hour % 12 or 12}:{minute:02d} {ampm}"


def _relative_pickup_date(pickup_at: datetime) -> str:
    """'Next Tuesday, Sep 29' when within a week, else 'Tuesday, Sep 29'."""
    weekday = pickup_at.strftime("%A")
    date = pickup_at.strftime("%b %-d")
    days_ahead = (pickup_at.date() - datetime.now().date()).days
    prefix = "Next " if 0 <= days_ahead <= 7 else ""
    return f"{prefix}{weekday}, {date}"


def _extract_ref(payment: PaymentInstructions) -> str | None:
    # Square checkout URLs don't carry the payment id; the webhook matches via
    # order reference_id. Store the order id as the rail reference for now.
    return None
