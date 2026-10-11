"""iCalendar (RFC 5545) event generation for order pickups.

Pure module: no I/O, no config, no domain identity — callers supply the
order, the drop's pickup option/point, and merchant display strings. Used by
the ``calendar.ics`` endpoint so customers can add their pickup to any
calendar app (Apple, Google, Outlook).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from .models import FulfillmentOption, Order

# Fallback event length when the pickup point has no window (hours).
DEFAULT_EVENT_HOURS = 2

PRODID = "-//tailgate//order pickup//EN"
DELIVERY_PRODID = "-//tailgate//delivery run//EN"


def _ics_escape(text: str) -> str:
    """Escape a text value per RFC 5545 §3.3.11."""
    return (
        text.replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
    )


def _ics_fold(line: str) -> list[str]:
    """Fold a content line to at most 75 octets (RFC 5545 §3.1).

    Walks code points (never splitting a multi-byte character); continuation
    lines start with a single space, which counts toward their budget.
    """
    if len(line.encode("utf-8")) <= 75:
        return [line]
    out: list[str] = []
    buf: list[str] = []
    buf_octets = 0
    limit = 75  # continuation lines lose one octet to the leading space
    for ch in line:
        ch_octets = len(ch.encode("utf-8"))
        if buf_octets + ch_octets > limit:
            out.append("".join(buf))
            buf = []
            buf_octets = 0
            limit = 74
        buf.append(ch)
        buf_octets += ch_octets
    if buf:
        out.append("".join(buf))
    return [out[0]] + [" " + part for part in out[1:]]


def _ics_dt(dt: datetime) -> str:
    """UTC basic format: ``20261003T130000Z``. Naive datetimes are treated as UTC."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def _event_times(
    option: FulfillmentOption,
    window_start: str | None,
    window_end: str | None,
    tz_name: str = "UTC",
) -> tuple[datetime, datetime] | None:
    """(start, end) for the event, preferring the pickup window.

    ``window_start``/``window_end`` are local wall-clock "HH:MM" strings in
    the drop's timezone (``tz_name``); the date comes from ``option.pickup_at``
    converted to that zone. Without a window the event runs
    ``DEFAULT_EVENT_HOURS`` from ``pickup_at``. Returns None when the option
    has no ``pickup_at`` at all.
    """
    start = option.pickup_at
    if start is None:
        return None
    if window_start and window_end:
        try:
            tz = ZoneInfo(tz_name)
            local = start.astimezone(tz)
            start = local.replace(
                hour=int(window_start[:2]), minute=int(window_start[3:5]), second=0, microsecond=0
            )
            end = local.replace(
                hour=int(window_end[:2]), minute=int(window_end[3:5]), second=0, microsecond=0
            )
            if end <= start:  # window crosses midnight
                end += timedelta(days=1)
            return start, end
        except (ValueError, IndexError):
            pass  # malformed window strings — fall through to the default
    return start, start + timedelta(hours=DEFAULT_EVENT_HOURS)


def order_event_ics(
    order: Order,
    option: FulfillmentOption,
    *,
    merchant_name: str,
    contact_email: str = "",
    point_label: str = "",
    point_address: str = "",
    window_start: str | None = None,
    window_end: str | None = None,
    tz_name: str = "UTC",
    domain: str = "tailgate.local",
    fulfillment_word: str = "pickup",
) -> str:
    """Build a VCALENDAR string for the order's fulfillment event.

    ``UID`` is stable per order so re-downloading updates the event instead
    of duplicating it. Times are emitted as UTC ``Z`` values; the pickup
    window is interpreted in the drop's timezone (``tz_name``).
    """
    times = _event_times(option, window_start, window_end, tz_name)
    if times is None:
        raise ValueError("option has no pickup_at; nothing to put on a calendar")
    start, end = times

    items = "; ".join(
        f"{line.item_slug} ({line.unit_name}) x{line.quantity}" for line in order.lines
    )
    description_lines = [f"Order {order.id}", items]
    if contact_email:
        description_lines.append(f"Questions? {contact_email}")
    summary = f"{merchant_name} {fulfillment_word}"
    if point_label:
        summary = f"{merchant_name} — {fulfillment_word} at {point_label}"
    location = point_address or point_label

    fields = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        f"PRODID:{PRODID}",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "BEGIN:VEVENT",
        f"UID:{order.id}@{domain}",
        f"DTSTAMP:{_ics_dt(datetime.now(UTC))}",
        f"DTSTART:{_ics_dt(start)}",
        f"DTEND:{_ics_dt(end)}",
        f"SUMMARY:{_ics_escape(summary)}",
    ]
    if location:
        fields.append(f"LOCATION:{_ics_escape(location)}")
    fields.append(f"DESCRIPTION:{_ics_escape(chr(10).join(description_lines))}")
    fields.append("STATUS:CONFIRMED")
    fields.append("END:VEVENT")
    fields.append("END:VCALENDAR")

    out: list[str] = []
    for field in fields:
        out.extend(_ics_fold(field))
    return "\r\n".join(out) + "\r\n"


def delivery_run_ics(
    *,
    merchant_name: str,
    delivery_date: str,
    address: str,
    order_id: str,
    domain: str = "tailgate.local",
) -> str:
    """Build a VCALENDAR for a delivery run, straight from the run's data.

    Tokenless by design: the Discord delivery embed links here and the params
    carry only data already published in the embed (date, address, order
    ref). All-day event so the run shows on whichever day calendar looks at
    it without inventing a delivery time window.
    """
    fields = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        f"PRODID:{DELIVERY_PRODID}",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "BEGIN:VEVENT",
        f"UID:{order_id}-{delivery_date}@{domain}",
        f"DTSTAMP:{_ics_dt(datetime.now(UTC))}",
        f"DTSTART;VALUE=DATE:{delivery_date.replace('-', '')}",
        f"SUMMARY:{_ics_escape(merchant_name)}, delivery run ({order_id})",
        f"LOCATION:{_ics_escape(address)}",
        "STATUS:CONFIRMED",
        "END:VEVENT",
        "END:VCALENDAR",
    ]
    out: list[str] = []
    for field in fields:
        out.extend(_ics_fold(field))
    return "\r\n".join(out) + "\r\n"
