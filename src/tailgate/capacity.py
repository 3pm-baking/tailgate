"""Capacity engine — per-item and per-drop-total caps, race-safe by design.

The engine is pure: it computes decisions from a snapshot of committed
quantities. The storage layer is responsible for making the
check-and-decrement atomic (single transaction); this module defines the
arithmetic and validation so both sides agree on the rules.
"""

from __future__ import annotations

from dataclasses import dataclass

from .models import Drop, OrderLine


@dataclass(frozen=True)
class CapacityDecision:
    ok: bool
    reason: str  # "ok" | "item_cap" | "total_cap" | "unknown_item" | "invalid_unit"
    item_slug: str | None = None
    remaining: int | None = None


def committed_units(lines: list[OrderLine]) -> dict[str, int]:
    """Total committed units per item slug from a list of order lines."""
    totals: dict[str, int] = {}
    for line in lines:
        totals[line.item_slug] = totals.get(line.item_slug, 0) + line.quantity
    return totals


def check_capacity(
    drop: Drop,
    requested: list[OrderLine],
    committed: dict[str, int],
) -> CapacityDecision:
    """Validate ``requested`` lines against ``drop`` capacity.

    ``committed`` maps item slug -> units already claimed by paid/pending
    orders. The caller must have obtained this snapshot atomically.
    """
    for line in requested:
        try:
            item = drop.item(line.item_slug)
        except KeyError:
            return CapacityDecision(ok=False, reason="invalid_unit", item_slug=line.item_slug)
        try:
            item.unit(line.unit_name)
        except KeyError:
            return CapacityDecision(ok=False, reason="invalid_unit", item_slug=line.item_slug)
        if line.quantity < 1:
            return CapacityDecision(ok=False, reason="item_cap", item_slug=line.item_slug)

    new_committed = dict(committed)
    for line in requested:
        new_committed[line.item_slug] = new_committed.get(line.item_slug, 0) + line.quantity

    for slug, used in new_committed.items():
        cap = drop.capacity.item_caps.get(slug)
        if cap is None:
            continue
        if used > cap:
            return CapacityDecision(
                ok=False,
                reason="item_cap",
                item_slug=slug,
                remaining=max(cap - committed.get(slug, 0), 0),
            )

    if drop.capacity.total_cap is not None:
        total = sum(new_committed.values())
        if total > drop.capacity.total_cap:
            return CapacityDecision(
                ok=False,
                reason="total_cap",
                remaining=max(drop.capacity.total_cap - sum(committed.values()), 0),
            )

    return CapacityDecision(ok=True, reason="ok")


def release(lines: list[OrderLine], committed: dict[str, int]) -> dict[str, int]:
    """Return a new committed map with ``lines`` released (cancellation/expiry)."""
    out = dict(committed)
    for line in lines:
        remaining = out.get(line.item_slug, 0) - line.quantity
        if remaining <= 0:
            out.pop(line.item_slug, None)
        else:
            out[line.item_slug] = remaining
    return out
