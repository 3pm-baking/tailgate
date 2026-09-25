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


class CreateOrderRequest(BaseModel):
    drop_id: str = Field(max_length=64)
    fulfillment_type: str = Field(pattern="^(pickup|delivery)$")
    pickup_point: str | None = Field(default=None, max_length=100)
    lines: list[OrderLineSpec] = Field(max_length=12)
    name: str = Field(min_length=1, max_length=200)
    contact: str = Field(min_length=3, max_length=200)
    newsletter: bool = False
    rail: str | None = Field(default=None, max_length=32)


class CancelRequest(BaseModel):
    token: str = Field(max_length=512)
