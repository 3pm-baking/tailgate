"""Cutoff engine — the authoritative gate for order and cancellation windows.

Server-side only. The cutoff lives on the drop's fulfillment options; nothing
client-side can extend it. Cancellations additionally respect a hard floor:
no refunds within ``min_hours_before_pickup`` of the pickup time, even if the
drop's ordering cutoff is later.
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


def cancellation_deadline(
    drop: Drop,
    ftype: FulfillmentType,
    *,
    min_hours_before_pickup: int = 0,
) -> datetime:
    """The instant after which cancellations are refused.

    min(cutoff, pickup_at - min_hours) — the earlier of the ordering cutoff
    and the refund floor. Without pickup_at, falls back to the cutoff.
    """
    option = drop.option(ftype)
    deadline = option.cutoff
    if option.pickup_at is not None and min_hours_before_pickup > 0:
        floor = option.pickup_at - timedelta(hours=min_hours_before_pickup)
        deadline = min(deadline, floor)
    return deadline


def validate_lead_time(
    drop: Drop,
    *,
    min_hours_before_pickup: int = 48,
) -> None:
    """Reject drops whose ordering cutoff violates the lead-time floor.

    Small-batch logistics: shopping + a full baking day means orders must
    close at least ``min_hours_before_pickup`` before fulfillment. Raises
    ValueError when any fulfillment option's cutoff is too late.
    """
    for option in drop.fulfillment_options:
        if option.pickup_at is None or min_hours_before_pickup <= 0:
            continue
        floor = option.pickup_at - timedelta(hours=min_hours_before_pickup)
        if option.cutoff > floor:
            raise ValueError(
                f"drop {drop.id!r} ({option.type.value}): cutoff "
                f"{option.cutoff.isoformat()} is later than the "
                f"{min_hours_before_pickup}h lead-time floor "
                f"{floor.isoformat()} (pickup at {option.pickup_at.isoformat()})"
            )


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


def cancellation_open(
    drop: Drop,
    ftype: FulfillmentType,
    now: datetime,
    *,
    min_hours_before_pickup: int = 0,
) -> bool:
    """Self-service cancellation is allowed until the earlier of the ordering
    cutoff and the refund floor (pickup_at - min_hours)."""
    return now <= cancellation_deadline(
        drop, ftype, min_hours_before_pickup=min_hours_before_pickup
    )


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
