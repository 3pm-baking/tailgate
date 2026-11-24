"""Square Checkout rail — hosted checkout via Payment Links + payment.updated webhook.

Uses Square's Checkout API (``POST /v2/online-checkout/payment-links``) to
create a Square-hosted checkout page per order, and confirms via the
``payment.updated`` webhook (HMAC-SHA256 signature verified, idempotent).

The HTTP client is injected (``httpx2.AsyncClient``) so the adapter stays
testable without network access.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import uuid
from typing import Any

import httpx2 as httpx

from ..contact import parse_buyer_contact
from ..models import Order, OrderStatus, transition
from . import PaymentInstructions, Rail, RailError

PRODUCTION_BASE = "https://connect.squareup.com"
SANDBOX_BASE = "https://connect.squareupsandbox.com"


class SquareRail(Rail):
    slug = "square"

    def __init__(
        self,
        *,
        access_token: str,
        location_id: str,
        api_version: str = "2026-08-19",
        environment: str = "production",
        webhook_signature_key: str | None = None,
        tax_percent: float | None = None,
        tax_name: str = "Sales Tax",
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.access_token = access_token
        self.location_id = location_id
        self.api_version = api_version
        self.base_url = SANDBOX_BASE if environment == "sandbox" else PRODUCTION_BASE
        self.webhook_signature_key = webhook_signature_key
        self.tax_percent = tax_percent
        self.tax_name = tax_name
        self._client = client

    async def create_payment(
        self,
        order: Order,
        *,
        redirect_url: str | None = None,
        note: str | None = None,
        item_names: dict[str, str] | None = None,
        manage_note: str | None = None,
    ) -> PaymentInstructions:
        """Create a Square-hosted checkout page for ``order``.

        Line items mirror the order lines; the delivery fee (if any) is a
        separate line item so item revenue and fee revenue stay distinct.
        ``redirect_url`` sends the customer back to the merchant's status
        page after payment. ``note`` (fulfillment summary) is attached to
        each line item so Square's receipt email carries where/when.
        ``item_names`` maps item slugs to display names — Square receipts
        are customer-facing, so raw slugs must never reach them.
        ``manage_note`` rides in ``payment_note`` (Square renders it as its
        own receipt line; line-item notes truncate at ~80 chars).
        """
        names = item_names or {}
        line_items = [
            {
                "name": f"{names.get(line.item_slug, line.item_slug)} ({line.unit_name})",
                "quantity": str(line.quantity),
                "base_price_money": {"amount": line.unit_price_cents, "currency": "USD"},
                **({"note": note} if note else {}),
            }
            for line in order.lines
        ]
        if order.fee_cents > 0:
            line_items.append(
                {
                    "name": "Delivery fee",
                    "quantity": "1",
                    "base_price_money": {"amount": order.fee_cents, "currency": "USD"},
                }
            )
        order_body: dict[str, Any] = {
            "location_id": self.location_id,
            "reference_id": order.id,
            "line_items": line_items,
        }
        if self.tax_percent is not None:
            # Explicit additive order tax. Preferred over
            # pricing_options.auto_apply_taxes: Square's dashboard
            # "online pickup" override can suppress catalog-tax
            # auto-application on payment links, but never an explicit tax.
            order_body["taxes"] = [
                {
                    "name": self.tax_name,
                    "percentage": f"{self.tax_percent}",
                    "type": "ADDITIVE",
                    "scope": "ORDER",
                }
            ]
        body = {
            "idempotency_key": str(uuid.uuid5(uuid.NAMESPACE_URL, f"tailgate:{order.id}")),
            "order": order_body,
            "checkout_options": {"redirect_url": redirect_url},
            "payment_note": manage_note or f"tailgate order {order.id}",
        }
        # best-effort: Square's checkout arrives with the contact the buyer
        # already typed in the cart, instead of asking again (parse returns
        # {} for unclassifiable contacts, and then Square asks from scratch)
        pre_populated = parse_buyer_contact(order.customer_contact)
        if pre_populated:
            body["pre_populated_data"] = pre_populated
        response = await self._client_or_raise().post(
            "/v2/online-checkout/payment-links", json=body
        )
        data = response.json()
        if response.status_code >= 400 or "payment_link" not in data:
            errors = data.get("errors", [])
            raise RailError(f"square create_payment failed: {errors or response.text}")
        url = data["payment_link"].get("url") or data["payment_link"].get("long_url")
        if not url:
            raise RailError("square create_payment returned no checkout url")
        return PaymentInstructions(rail=self.slug, redirect_url=url)

    async def confirm(self, payload: dict[str, Any], order: Order) -> Order:
        """Apply a ``payment.updated`` webhook payload.

        Idempotent: already-paid orders return unchanged; non-COMPLETED
        statuses leave the order untouched. Stores the Square payment id as
        the rail reference (refunds need it).
        """
        if order.status is OrderStatus.PAID:
            return order
        payment = payload.get("data", {}).get("object", {}).get("payment", {})
        if payment.get("status") != "COMPLETED":
            return order  # not a completion event; leave untouched
        if order.rail_ref and payment.get("id") and order.rail_ref != payment["id"]:
            raise RailError(f"payment id mismatch for order {order.id}: {payment.get('id')}")
        updated = transition(order, OrderStatus.PAID)
        return updated.model_copy(update={"rail_ref": payment.get("id")})

    async def order_reference(self, square_order_id: str) -> str | None:
        """Fetch an order's reference_id from the Square Orders API.

        Checkout-created payments don't always carry reference_id, but the
        order always does (we set it at checkout creation).
        """
        response = await self._client_or_raise().get(f"/v2/orders/{square_order_id}")
        data = response.json()
        if response.status_code >= 400:
            return None
        return (data.get("order") or {}).get("reference_id")

    async def refund(self, order: Order) -> str:
        amount = await self._charged_amount(order.rail_ref)
        body = {
            "idempotency_key": str(uuid.uuid4()),
            "payment_id": order.rail_ref,
            "amount_money": {"amount": amount, "currency": "USD"},
            "reason": f"tailgate cancellation {order.id}",
        }
        response = await self._client_or_raise().post("/v2/refunds", json=body)
        data = response.json()
        if response.status_code >= 400 or "refund" not in data:
            raise RailError(f"square refund failed: {data.get('errors', response.text)}")
        return data["refund"]["id"]

    async def _charged_amount(self, payment_id: str) -> int:
        """The total the customer actually paid, from the Payments API.

        ``total_with_fee_cents`` alone under-refunds once Square-applied tax
        rides on top of the checkout total, so refund what was charged.
        """
        response = await self._client_or_raise().get(f"/v2/payments/{payment_id}")
        data = response.json()
        if response.status_code >= 400:
            raise RailError(f"square payment lookup failed: {data.get('errors', response.text)}")
        total = ((data.get("payment") or {}).get("total_money") or {}).get("amount")
        if total is None:
            raise RailError(f"square payment {payment_id} returned no total_money")
        return total

    def verify_webhook_signature(self, *, body: bytes, signature: str, url: str) -> bool:
        """Verify Square's HMAC-SHA256 webhook signature.

        Square signs: HMAC-SHA256(notification_url + body, signature_key),
        base64-encoded, delivered in the ``x-square-hmacsha256-signature`` header.
        """
        if not self.webhook_signature_key:
            raise RailError("webhook_signature_key not configured")
        expected = base64.b64encode(
            hmac.new(
                self.webhook_signature_key.encode(),
                url.encode() + body,
                hashlib.sha256,
            ).digest()
        ).decode()
        return hmac.compare_digest(expected, signature or "")

    def _client_or_raise(self) -> httpx.AsyncClient:
        if self.access_token is None:
            raise RailError("square access_token not configured")
        return self._client_or_default()

    def _client_or_default(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self.base_url,
                headers={
                    "Authorization": f"Bearer {self.access_token}",
                    "Square-Version": self.api_version,
                    "Content-Type": "application/json",
                },
            )
        return self._client


def parse_webhook_event(body: bytes) -> dict[str, Any]:
    """Parse a webhook body into its event dict (merchant_id, type, data)."""
    return json.loads(body)
