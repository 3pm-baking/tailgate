"""Cutoff engine — the authoritative gate for order and cancellation windows.

Server-side only. The cutoff lives on the drop's fulfillment options; nothing
client-side can extend it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from .models import Drop, FulfillmentType


@dataclass(frozen=True)
class CutoffDecision:
    open: bool
    reason: str  # machine-readable: "open" | "before_open" | "past_cutoff"
    next_open_drop_id: str | None = None  # for "too late" messaging


def check_cutoff(
    drop: Drop,
    ftype: FulfillmentType,
    now: datetime,
    *,
    grace: timedelta = timedelta(0),
    next_drop: Drop | None = None,
) -> CutoffDecision:
    """Decide whether ``drop`` accepts ``ftype`` orders at ``now``.

    ``grace`` extends the window for in-flight payments (honored at submit
    time by the service layer, not by this check).
    """
    option = drop.option(ftype)
    if now <= option.cutoff + grace:
        return CutoffDecision(open=True, reason="open")
    return CutoffDecision(
        open=False,
        reason="past_cutoff",
        next_open_drop_id=next_drop.id if next_drop else None,
    )


def cancellation_open(drop: Drop, ftype: FulfillmentType, now: datetime) -> bool:
    """Self-service cancellation is allowed until the fulfillment cutoff."""
    return check_cutoff(drop, ftype, now).open


def next_open_drop(drops: list[Drop], ftype: FulfillmentType, now: datetime) -> Drop | None:
    """Earliest drop (by cutoff) still accepting ``ftype`` orders.

    Drops that don't offer ``ftype`` at all are skipped, not errors.
    """
    candidates = []
    for d in drops:
        try:
            d.option(ftype)
        except KeyError:
            continue  # drop doesn't offer this fulfillment type
        if check_cutoff(d, ftype, now).open:
            candidates.append(d)
    if not candidates:
        return None
    return min(candidates, key=lambda d: d.option(ftype).cutoff)
