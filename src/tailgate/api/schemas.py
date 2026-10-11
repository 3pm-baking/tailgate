"""Strict request schemas — the API's input validation boundary.

Bounds here are the first line of defense (structure, lengths, ranges);
business rules (cutoff, capacity, prices) remain in the service layer.
"""

from __future__ import annotations

from pydantic import BaseModel, Field


class OrderLineSpec(BaseModel):
    item: str = Field(max_length=100)
    unit: str = Field(max_length=50)
    quantity: int = Field(ge=1, le=99)
    zone: str = Field(default="", max_length=100)


class QuoteRequest(BaseModel):
    """Address-delivery fee quote. The address is checked against the drop's
    pickup origin; no quote is stored."""

    drop_id: str = Field(max_length=64)
    address: str = Field(min_length=5, max_length=200)


class CreateOrderRequest(BaseModel):
    drop_id: str = Field(max_length=64)
    fulfillment_type: str = Field(pattern="^(pickup|delivery)$")
    pickup_point: str | None = Field(default=None, max_length=100)
    lines: list[OrderLineSpec] = Field(max_length=12)
    name: str = Field(min_length=1, max_length=200)
    contact: str = Field(min_length=3, max_length=200)
    newsletter: bool = False
    rail: str | None = Field(default=None, max_length=32)
    # where a delivery order should land; required for delivery when the
    # instance runs address quoting, ignored otherwise
    address: str | None = Field(default=None, max_length=200)
    # the day the customer wants delivery on: ISO date (YYYY-MM-DD), at
    # least two calendar days out; delivery runs any day, not market days
    delivery_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")


class CancelRequest(BaseModel):
    token: str = Field(max_length=512)
