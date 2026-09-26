"""Payment rail interface — the pluggable "way to get paid".

A rail implements two operations:

* ``create_payment`` — given an order, return either a redirect URL (hosted
  checkout) or payment instructions (manual rails).
* ``confirm`` — mark the order paid, either from a webhook payload (automatic
  rails) or an owner action (manual rails).

The core never names a provider; rails are identified by slug.
"""

from __future__ import annotations

import abc
from dataclasses import dataclass
from typing import Any

from ..models import Order


class RailError(RuntimeError):
    pass


@dataclass(frozen=True)
class PaymentInstructions:
    """What the customer sees after submitting an order."""

    redirect_url: str | None = None  # hosted checkout (Square, Stripe, ...)
    instructions: str | None = None  # manual rails: "pay @handle, include <ref>"
    rail: str = ""


class Rail(abc.ABC):
    """A payment provider adapter. Implementations must be I/O-injectable."""

    slug: str

    @abc.abstractmethod
    async def create_payment(
        self,
        order: Order,
        *,
        redirect_url: str | None = None,
        note: str | None = None,
        item_names: dict[str, str] | None = None,
        manage_note: str | None = None,
    ) -> PaymentInstructions:
        """Create the payment. ``redirect_url`` (when given) is where the
        provider should send the customer after payment completes. ``note``
        (when given) is a fulfillment summary the provider may attach to the
        customer-facing receipt. ``item_names`` maps item slugs to display
        names for customer-facing surfaces. ``manage_note`` is a short
        self-service pointer the provider may show on the receipt."""

    @abc.abstractmethod
    async def confirm(self, payload: dict[str, Any], order: Order) -> Order:
        """Apply a provider event (webhook payload) to ``order``.

        Returns the updated order (typically -> PAID). Must be idempotent:
        replayed events return the order unchanged.
        """

    @abc.abstractmethod
    async def refund(self, order: Order) -> str:
        """Refund a paid order; returns the provider refund reference."""
