"""``tailgate`` — operational CLI for a pre-order deployment.

The API is the customer-facing surface and the admin console is the browser
surface; this is the third one, for the owner who wants to answer questions
from a shell: what can customers order right now, which drops exist, what
happened to that order, and is the service actually healthy.

Design notes:

* **Reads the database directly.** The canonical store *is* the SQLite file,
  so there is no reason to stand up HTTP to answer "what's open?". That also
  means it works with the service stopped, and needs no admin password.
  ``health`` is the exception: it is deliberately an HTTP check, because the
  question there is "is the thing customers hit answering?", not "is the file
  present?".
* **Opens read-only by default.** Anything that mutates (drop deletion) has to
  be asked for explicitly with ``--write``, so a mistyped command in a script
  cannot quietly change production state.
* **JSON on ``--json``.** stdout is for machines; the tables are for people.
  Same rule the wider project uses.
* **Vendor-agnostic.** Nothing here knows who the operator is or what they
  sell. An instance is config plus this tool.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from .config import load_config
from .models import Drop, OrderStatus
from .schedule import in_dark_window, upcoming_dates
from .service import TailgateService
from .storage.sqlite import DropInUseError, SQLiteStorage

DEFAULT_DB = "tailgate.db"
DEFAULT_CONFIG = "tailgate.yaml"


# ---------------------------------------------------------------- formatting
def _money(cents: int) -> str:
    return f"${cents / 100:,.2f}"


def _stamp(value: datetime | None) -> str:
    if value is None:
        return "-"
    return value.astimezone(UTC).strftime("%Y-%m-%d %H:%M")


def _stamp_iso(value: str | None) -> str:
    """Human stamp for an ISO string from the API, tolerating null."""
    if not value:
        return "-"
    return _stamp(_parse(value))


def _table(headers: list[str], rows: list[list[str]]) -> str:
    if not rows:
        return "(none)"
    # cells may be ints (remaining counts) — normalise once, so widths and
    # rendering agree.
    body = [[str(cell) for cell in row] for row in rows]
    widths = [len(h) for h in headers]
    for row in body:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    out = ["  ".join(h.ljust(widths[i]) for i, h in enumerate(headers))]
    out.append("  ".join("-" * widths[i] for i in range(len(headers))))
    for row in body:
        out.append("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)))
    return "\n".join(out)


def _emit(args, payload, rendered: str) -> None:
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, default=str))
    else:
        print(rendered)


# ------------------------------------------------------------------- context
class Context:
    """Storage plus a service, built from the config's db_path."""

    def __init__(self, db_path: str, config_path: str | None) -> None:
        path = Path(db_path)
        if not path.exists():
            raise SystemExit(
                f"No database at {path}\n"
                f"Pass --db, or run from the directory holding {DEFAULT_CONFIG}."
            )
        config = load_config(Path(config_path) if config_path else None)
        self.storage = SQLiteStorage(path)
        self.service = TailgateService(config, self.storage, rails={})
        self.now = datetime.now(UTC)

    def open_drops(self) -> list[Drop]:
        return self.storage.list_drops(open_only=True, now=self.now)


def _mask(contact: str) -> str:
    """Never print a customer's raw contact to a shared terminal."""
    if "@" in contact:
        local, _, domain = contact.partition("@")
        head = local[0] if local else ""
        return f"{head}***@{domain}"
    digits = "".join(ch for ch in contact if ch.isdigit())
    return f"***{digits[-2:]}" if len(digits) >= 2 else "***"


# ----------------------------------------------------------------- commands
def cmd_availability(ctx: Context, args) -> int:
    """What a customer can order right now — the same view the site renders.

    The API lists every drop and marks each option open or closed, because the
    client has to be able to explain *why* a previously-open drop is no longer
    orderable. This command answers the narrower question, so it filters to
    open options unless ``--all`` is given.
    """
    data = ctx.service.availability(now=ctx.now)

    def shown(drop):
        options = [o for o in drop["fulfillment_options"] if args.all or o["status"] == "open"]
        return drop, options

    listed = [shown(d) for d in data["drops"]]
    rows = []
    for drop, options in listed:
        for option in options:
            points = ", ".join(p["label"] for p in option["pickup_points"])
            rows.append(
                [
                    drop["drop_id"],
                    option["status"],
                    _stamp_iso(option["cutoff"]),
                    _stamp_iso(option["pickup_at"]),
                    points,
                ]
            )
    # An item is orderable if any of its drop's options is open.
    items = [
        {
            "drop_id": drop["drop_id"],
            "slug": item["slug"],
            "name": item["name"],
            "remaining": item["remaining"],
            "sold_out": item["sold_out"],
            "units": [{"name": u["name"], "price_cents": u["price_cents"]} for u in item["units"]],
        }
        for drop, options in listed
        if options
        for item in drop["items"]
    ]
    rendered = (
        _table(["DROP", "STATUS", "ORDER BY", "PICKUP", "MARKETS"], rows)
        + "\n\n"
        + _table(
            ["ITEM", "NAME", "REMAINING", "UNITS"],
            [
                [
                    i["slug"],
                    i["name"],
                    i["remaining"],
                    ", ".join(f"{u['name']} {_money(u['price_cents'])}" for u in i["units"]),
                ]
                for i in items
            ],
        )
    )
    rendered += (
        f"\n\ntax {data['tax_percent'] if data['tax_percent'] is not None else 'unset'}"
        f"  |  newsletter {'on' if data['newsletter_enabled'] else 'off'}"
    )
    if not rows:
        rendered = (
            "Nothing is open for ordering right now.\n"
            "Seeds come from the market schedule; see `tailgate drops list` "
            "for drops that have closed."
        )
    # The JSON must be the same view as the table, or a script would see closed
    # drops the operator does not.
    _emit(
        args,
        {
            "generated_at": data["generated_at"],
            "tax_percent": data["tax_percent"],
            "newsletter_enabled": data["newsletter_enabled"],
            "drops": [
                {
                    "drop_id": drop["drop_id"],
                    "items": drop["items"],
                    "fulfillment_options": options,
                }
                for drop, options in listed
                if options
            ],
        },
        rendered,
    )
    return 0


def cmd_drops_list(ctx: Context, args) -> int:
    drops = ctx.storage.list_drops()
    committed = {d.id: sum(ctx.storage.committed_units(d.id).values()) for d in drops}
    payload = [
        {
            "drop_id": d.id,
            "items": [i.slug for i in d.items],
            "committed": committed[d.id],
            "options": [
                {
                    "type": o.type.value,
                    "cutoff": o.cutoff.isoformat(),
                    "pickup_at": o.pickup_at.isoformat() if o.pickup_at else None,
                    "pickup_points": [p.slug for p in o.pickup_points],
                }
                for o in d.fulfillment_options
            ],
        }
        for d in drops
    ]
    rendered = _table(
        ["DROP", "ITEMS", "COMMITTED", "PICKUP POINTS"],
        [
            [
                d.id,
                len(d.items),
                committed[d.id],
                ", ".join(p.slug for o in d.fulfillment_options for p in o.pickup_points),
            ]
            for d in drops
        ],
    )
    _emit(args, payload, rendered)
    return 0


def cmd_drops_show(ctx: Context, args) -> int:
    drop = ctx.storage.get_drop(args.drop_id)
    if drop is None:
        print(f"No such drop: {args.drop_id}", file=sys.stderr)
        return 1
    committed = ctx.storage.committed_units(drop.id)
    rows = [
        [
            item.slug,
            item.name,
            str(drop.capacity.item_caps.get(item.slug, "—")),
            str(committed.get(item.slug, 0)),
            ", ".join(f"{u.name} {_money(u.price_cents)}" for u in item.units),
        ]
        for item in drop.items
    ]
    payload = {
        "drop_id": drop.id,
        "items": [
            {
                "slug": i.slug,
                "name": i.name,
                "cap": drop.capacity.item_caps.get(i.slug),
                "committed": committed.get(i.slug, 0),
                "units": [{"name": u.name, "price_cents": u.price_cents} for u in i.units],
            }
            for i in drop.items
        ],
        "fulfillment_options": [
            {
                "type": o.type.value,
                "cutoff": o.cutoff.isoformat(),
                "pickup_at": o.pickup_at.isoformat() if o.pickup_at else None,
                "pickup_points": [{"slug": p.slug, "label": p.label} for p in o.pickup_points],
            }
            for o in drop.fulfillment_options
        ],
    }
    rendered = _table(["SLUG", "NAME", "CAP", "COMMITTED", "UNITS"], rows)
    rendered += "\n\n" + "\n".join(
        f"{o.type.value}: order by {_stamp(o.cutoff)}"
        + (f", pickup {_stamp(o.pickup_at)}" if o.pickup_at else "")
        + "\n  "
        + "\n  ".join(f"{p.slug} — {p.label}" for p in o.pickup_points)
        for o in drop.fulfillment_options
    )
    _emit(args, payload, rendered)
    return 0


def cmd_drops_delete(ctx: Context, args) -> int:
    drop = ctx.storage.get_drop(args.drop_id)
    if drop is None:
        print(f"No such drop: {args.drop_id}", file=sys.stderr)
        return 1
    orders = ctx.storage.list_orders(drop_id=args.drop_id)
    if orders and not args.force:
        print(
            f"Refusing: drop {args.drop_id} has {len(orders)} order(s) "
            f"({', '.join(sorted(o.id for o in orders))}).\n"
            f"Those are real customers, not test data — this is the same guard the\n"
            f"admin console and API apply.",
            file=sys.stderr,
        )
        return 1
    if not args.write:
        print(
            f"This would delete drop {args.drop_id}.\nRe-run with --write to confirm.",
            file=sys.stderr,
        )
        return 1
    try:
        ctx.storage.delete_drop(args.drop_id)
    except DropInUseError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    _emit(args, {"deleted": args.drop_id}, f"Deleted drop {args.drop_id}")
    return 0


def cmd_orders_list(ctx: Context, args) -> int:
    # argparse gives a plain string; storage filters on the enum.
    status = OrderStatus(args.status) if args.status else None
    orders = ctx.storage.list_orders(drop_id=args.drop, status=status)
    orders.sort(key=lambda o: o.created_at or datetime.min.replace(tzinfo=UTC), reverse=True)
    orders = orders[: args.limit]
    payload = [
        {
            "order_ref": o.id,
            "drop_id": o.drop_id,
            "status": o.status.value,
            "contact": _mask(o.customer_contact),
            "total_cents": o.total_with_fee_cents,
            "created_at": o.created_at.isoformat() if o.created_at else None,
            "paid_at": o.paid_at.isoformat() if o.paid_at else None,
        }
        for o in orders
    ]
    rendered = _table(
        ["REF", "STATUS", "TOTAL", "CONTACT", "DROP", "CREATED"],
        [
            [
                o.id,
                o.status.value,
                _money(o.total_with_fee_cents),
                _mask(o.customer_contact),
                o.drop_id,
                _stamp(o.created_at),
            ]
            for o in orders
        ],
    )
    _emit(args, payload, rendered)
    return 0


def cmd_orders_show(ctx: Context, args) -> int:
    order = ctx.storage.get_order(args.order_ref)
    if order is None:
        print(f"No such order: {args.order_ref}", file=sys.stderr)
        return 1
    lines = [
        [
            line.item_slug,
            line.unit_name,
            str(line.quantity),
            _money(line.unit_price_cents),
            _money(line.unit_price_cents * line.quantity),
        ]
        for line in order.lines
    ]
    timeline = [
        [label, _stamp(getattr(order, attr))]
        for label, attr in (
            ("created", "created_at"),
            ("paid", "paid_at"),
            ("fulfilled", "fulfilled_at"),
            ("canceled", "canceled_at"),
        )
    ]
    payload = {
        "order_ref": order.id,
        "status": order.status.value,
        "drop_id": order.drop_id,
        "pickup_point": order.pickup_point_slug,
        "contact": _mask(order.customer_contact),
        "lines": [
            {
                "item": line.item_slug,
                "unit": line.unit_name,
                "quantity": line.quantity,
                "unit_price_cents": line.unit_price_cents,
            }
            for line in order.lines
        ],
        "item_total_cents": order.item_total_cents,
        "fee_cents": order.fee_cents,
        "total_with_fee_cents": order.total_with_fee_cents,
        "rail": order.rail,
        "rail_ref": order.rail_ref,
        "refund_ref": order.refund_ref,
    }
    rendered = f"order {order.id}  [{order.status.value}]\n"
    rendered += f"drop {order.drop_id}  pickup {order.pickup_point_slug or '-'}\n"
    rendered += f"contact {_mask(order.customer_contact)}  rail {order.rail or '-'}\n\n"
    rendered += _table(["ITEM", "UNIT", "QTY", "UNIT $", "LINE $"], lines) + "\n\n"
    rendered += f"items {_money(order.item_total_cents)}"
    if order.fee_cents:
        rendered += f"  + fee {_money(order.fee_cents)}"
    rendered += f"  = {_money(order.total_with_fee_cents)}\n\n"
    rendered += _table(["EVENT", "WHEN"], timeline)
    _emit(args, payload, rendered)
    return 0


def cmd_logs(ctx: Context, args) -> int:
    """Order lifecycle feed, newest first.

    Derived from the order timestamps rather than a separate log table, so it
    is exactly the history the database holds. The notifier and Discord routes
    fan out the same events elsewhere; this is the copy you can grep.
    """
    since = ctx.now - timedelta(hours=args.since)
    events: list[dict] = []
    for order in ctx.storage.list_orders():
        for label, attr in (
            ("created", "created_at"),
            ("paid", "paid_at"),
            ("fulfilled", "fulfilled_at"),
            ("canceled", "canceled_at"),
        ):
            when = getattr(order, attr)
            if when is not None and when >= since:
                events.append(
                    {
                        "at": when,
                        "order_ref": order.id,
                        "event": label,
                        "status": order.status.value,
                        "drop_id": order.drop_id,
                        "total_cents": order.total_with_fee_cents,
                        "contact": _mask(order.customer_contact),
                    }
                )
    events.sort(key=lambda e: e["at"], reverse=True)
    events = events[: args.limit]
    rendered = _table(
        ["WHEN", "EVENT", "REF", "STATUS", "TOTAL", "DROP"],
        [
            [
                _stamp(e["at"]),
                e["event"],
                e["order_ref"],
                e["status"],
                _money(e["total_cents"]),
                e["drop_id"],
            ]
            for e in events
        ],
    )
    if not events:
        rendered = f"No order events in the last {args.since}h."
    _emit(
        args,
        [{"at": e["at"].isoformat(), **{k: v for k, v in e.items() if k != "at"}} for e in events],
        rendered,
    )
    return 0


def _health_fetch(url: str, user_agent: str) -> bytes:
    import urllib.request

    request = urllib.request.Request(url, headers={"User-Agent": user_agent})
    with urllib.request.urlopen(request, timeout=15) as response:
        return response.read()


def cmd_health(ctx: Context, args) -> int:
    """Assert the invariants a customer depends on.

    Deliberately an HTTP check against a running service rather than a look at
    the database: the question is whether the thing customers hit is answering.
    Run with ``--base-url http://127.0.0.1:8010`` on the host running the
    service (bypassing a CDN/proxy also avoids being blocked by its bot
    protection on a default user agent).

    With ``--site-base-url https://example.com`` also walks the
    chain a customer browser walks: the public home page must carry the
    ordering markup (preorder.js, add groups, markets map), must not bake a
    local/demo API base, and the API base it bakes must itself report an open
    drop — because a page with zero open drops hides every order control.
    """
    import urllib.error
    import urllib.request

    # Browsers UA wherever we cross the tunnel/edge: Cloudflare 403s the
    # default Python user agent on the proxied hostname.
    UA = (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
    )

    base = (args.base_url or "").rstrip("/")
    if not base:
        print("health needs --base-url (e.g. http://127.0.0.1:8010)", file=sys.stderr)
        return 2
    try:
        request = urllib.request.Request(
            f"{base}/api/v1/availability", headers={"User-Agent": "tailgate-cli/1.0"}
        )
        with urllib.request.urlopen(request, timeout=15) as response:
            data = json.load(response)
    except Exception as exc:  # noqa: BLE001 - report whatever the network did
        print(f"FAIL availability unreachable at {base} ({exc})")
        return 1

    problems: list[str] = []
    for key in ("tax_percent", "newsletter_enabled"):
        if key not in data:
            problems.append(f"availability is missing '{key}' (a client would mislabel its total)")
    drops = data.get("drops") or []
    # preorder.js reveals an item's add-to-cart controls only when the item
    # sits in a drop whose pickup option reports status "open" — closed drops
    # are listed (so an old order can still be viewed) but order nothing.
    # Counting them as open made CI green while customers saw no ordering at
    # all (2026-10-04: all drops past their cutoff for a week).
    open_drops = [
        d for d in drops if any(o.get("status") == "open" for o in d.get("fulfillment_options", []))
    ]
    # Zero open drops means one of two very different things: the seeder
    # failed while dates are scheduled (a customer-facing outage), or the
    # season simply has no scheduled dates left (an off-month that should
    # not page anyone). The schedule file the seeder itself reads tells
    # them apart; without it, keep the conservative failure.
    off_season = False
    if not open_drops and args.schedule:
        horizon = date.today() + timedelta(days=args.season_horizon_days)
        try:
            upcoming = upcoming_dates(Path(args.schedule), date.today(), horizon)
        except Exception as exc:  # noqa: BLE001 - an unreadable schedule is itself a problem
            problems.append(f"schedule file {args.schedule} unreadable ({exc})")
            upcoming = None
        if upcoming is not None and not upcoming:
            off_season = True
    if not open_drops and not off_season:
        if not drops:
            problems.append("no drops at all — seed the schedule forward")
        else:
            problems.append(
                f"all {len(drops)} drop(s) closed (cutoffs passed) — "
                "customers see no ordering; seed the schedule forward"
            )
    elif open_drops and args.orderable_window_days > 0:
        # An intentional schedule break (a dark window in the schedule) can
        # legitimately leave no open drop inside the horizon; do not page on
        # one. A malformed window fails like an unreadable schedule.
        dark = False
        if args.schedule:
            try:
                dark = in_dark_window(Path(args.schedule), date.today())
            except Exception as exc:  # noqa: BLE001 - a broken window is itself a problem
                problems.append(f"schedule file {args.schedule} unreadable ({exc})")
        if not dark:
            horizon = datetime.now(UTC) + timedelta(days=args.orderable_window_days)
            soon = any(
                o.get("pickup_at") and _parse(o["pickup_at"]) <= horizon
                for d in open_drops
                for o in d.get("fulfillment_options", [])
            )
            if not soon:
                problems.append(
                    f"no open drop picks up within {args.orderable_window_days}d — "
                    "customers can only order far out; seed the schedule forward"
                )

    floor = args.min_lead_hours
    for drop in drops:
        for option in drop.get("fulfillment_options", []):
            cutoff, pickup = option.get("cutoff"), option.get("pickup_at")
            if not (cutoff and pickup):
                continue
            lead = (_parse(pickup) - _parse(cutoff)).total_seconds() / 3600
            if lead < floor:
                problems.append(
                    f"drop {drop['drop_id']} allows {lead:.0f}h between cutoff and pickup "
                    f"(floor {floor}h)"
                )
    strays = [d["drop_id"] for d in drops if not _SEEDED_ID.match(d["drop_id"])]
    if strays:
        problems.append(
            "drops the seeder did not publish: "
            + ", ".join(strays)
            + " (see `tailgate drops list`)"
        )

    site_info: dict = {}
    site_base = (args.site_base_url or "").rstrip("/")
    if site_base:
        site_info = _health_check_site(site_base, UA, off_season=off_season)
        problems.extend(site_info.pop("problems", []))

    if off_season and not problems:
        _emit(
            args,
            {
                "ok": True,
                "base_url": base,
                "open_drops": 0,
                "off_season": True,
                "tax_percent": data["tax_percent"],
                "newsletter_enabled": data["newsletter_enabled"],
                **site_info,
            },
            f"OK {base}: off-season — no scheduled event dates within "
            f"{args.season_horizon_days}d; 0 open drop(s) expected",
        )
        return 0

    if problems:
        for problem in problems:
            print(f"FAIL {problem}")
        return 1
    tax = data["tax_percent"]
    _emit(
        args,
        {
            "ok": True,
            "base_url": base,
            "open_drops": len(open_drops),
            "off_season": off_season,
            "tax_percent": tax,
            "newsletter_enabled": data["newsletter_enabled"],
            **site_info,
        },
        f"OK {base}: {len(open_drops)} orderable drop(s), tax "
        f"{tax if tax is not None else 'unset'}%, newsletter {data['newsletter_enabled']}"
        + (f", site {site_base} wired" if site_info else ""),
    )
    return 0


def _health_check_site(site_base: str, user_agent: str, *, off_season: bool = False) -> dict:
    """Verify the static site still exposes ordering, from the outside in.

    The API can be perfectly healthy while the site a customer visits sells
    nothing: a build without the order markup, or one that baked a local demo
    API base. Both are pre-order checks at build time; this re-checks the
    deployed pages from the public side, then follows the baked API base.
    Each page carries its own subset of the ordering layer:
    - the home page (Available Now grid): add-group markup
    - the order-status page: the pickup-markets map (pickup_label resolution)
    """
    import json
    import re

    problems: list[str] = []

    def page(path: str) -> str:
        return _health_fetch(f"{site_base}{path}", user_agent).decode("utf-8", "replace")

    try:
        home = page("/")
    except Exception as exc:  # noqa: BLE001
        return {"problems": [f"site {site_base}/ unreachable ({exc})"]}
    home_markers = [
        m for m in ("preorder.js", "TAILGATE_API_BASE", "data-tg-add-group") if m not in home
    ]
    if home_markers:
        problems.append(f"site home page missing ordering markup: {', '.join(home_markers)}")
    try:
        status_page = page("/order-status/")
    except Exception:  # noqa: BLE001
        status_page = ""
    if "TAILGATE_MARKETS" not in status_page:
        problems.append("site order-status page missing the pickup-markets map")

    baked = None
    m = re.search(r'TAILGATE_API_BASE\s*=\s*"([^"]+)"', home)
    if m:
        baked = m.group(1)
        if "127.0.0.1" in baked or "localhost" in baked:
            problems.append(f"site bakes a local API base ({baked}) — demo build pushed?")
    else:
        problems.append("site home page does not bake TAILGATE_API_BASE")
    if baked and "127.0.0.1" not in baked and "localhost" not in baked:
        # follow the chain a customer browser walks: the baked base must be an
        # answering API with something orderable, or every control stays hidden
        try:
            data = json.loads(_health_fetch(f"{baked.rstrip('/')}/api/v1/availability", user_agent))
            if not off_season and not any(
                o.get("status") == "open"
                for d in data.get("drops", [])
                for o in d.get("fulfillment_options", [])
            ):
                problems.append(f"site's baked API ({baked}) reports no open drops")
        except Exception as exc:  # noqa: BLE001
            problems.append(f"site's baked API ({baked}) unreachable ({exc})")
    return {"problems": problems, **({"site_api_base": baked} if baked else {})}


# ------------------------------------------------------------------ plumbing
def _parse(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


_SEEDED_ID = __import__("re").compile(r"^\d{4}-\d{2}-\d{2}-[a-z0-9][a-z0-9-]*$")


def _json_flag(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Accept --json after the subcommand too.

    With ``default=SUPPRESS`` an absent flag leaves the top-level value alone,
    so ``tailgate --json orders list`` and ``tailgate orders list --json`` both
    work and neither resets the other.
    """
    parser.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="emit JSON instead of a table",
    )
    return parser


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tailgate",
        description="Operational CLI for a tailgate pre-order deployment.",
    )
    parser.add_argument(
        "--db",
        default=os.environ.get("TAILGATE_DB", DEFAULT_DB),
        help=f"path to the SQLite database (env TAILGATE_DB, default {DEFAULT_DB})",
    )
    parser.add_argument(
        "--config", default=None, help="path to tailgate.yaml (default: ./tailgate.yaml)"
    )
    parser.add_argument("--json", action="store_true", help="emit JSON instead of a table")
    sub = parser.add_subparsers(dest="command", required=True)

    availability_cmd = _json_flag(
        sub.add_parser("availability", help="what customers can order right now")
    )
    availability_cmd.add_argument(
        "--all", action="store_true", help="include drops whose cutoff has passed"
    )
    availability_cmd.set_defaults(func=cmd_availability)

    health = _json_flag(sub.add_parser("health", help="check the invariants customers depend on"))
    health.add_argument(
        "--base-url",
        default=os.environ.get("TAILGATE_BASE_URL"),
        help="service base URL, e.g. http://127.0.0.1:8010",
    )
    health.add_argument("--min-lead-hours", type=int, default=48, help="ordering lead-time floor")
    health.add_argument(
        "--orderable-window-days",
        type=int,
        default=15,
        help="at least one open drop must pick up within this many days "
        "(0 disables the window check)",
    )
    health.add_argument(
        "--site-base-url",
        default=None,
        help="public site base URL; assert its home page still exposes ordering "
        "and its baked API base reports an open drop",
    )
    health.add_argument(
        "--schedule",
        default=os.environ.get("TAILGATE_SCHEDULE_FILE"),
        help="seed schedule YAML (the same file the seeder reads); lets health "
        "tell a real zero-open-drops outage from the quiet season",
    )
    health.add_argument(
        "--season-horizon-days",
        type=int,
        default=90,
        help="scheduled dates within this many days count as in-season "
        "(match the seeder's horizon)",
    )
    health.set_defaults(func=cmd_health)

    drops = sub.add_parser("drops", help="inspect drops").add_subparsers(
        dest="drops_command", required=True
    )
    _json_flag(drops.add_parser("list", help="all drops, including closed")).set_defaults(
        func=cmd_drops_list
    )
    show = _json_flag(drops.add_parser("show", help="one drop: items, prices, capacity"))
    show.add_argument("drop_id")
    show.set_defaults(func=cmd_drops_show)
    delete = _json_flag(
        drops.add_parser("delete", help="remove a stray drop (refuses if it has orders)")
    )
    delete.add_argument("drop_id")
    delete.add_argument("--write", action="store_true", help="actually delete")
    delete.add_argument("--force", action="store_true", help="delete even with orders (dangerous)")
    delete.set_defaults(func=cmd_drops_delete)

    orders = sub.add_parser("orders", help="inspect orders").add_subparsers(
        dest="orders_command", required=True
    )
    order_list = _json_flag(orders.add_parser("list", help="recent orders"))
    order_list.add_argument("--drop", default=None, help="filter by drop id")
    order_list.add_argument("--status", default=None, choices=[s.value for s in OrderStatus])
    order_list.add_argument("--limit", type=int, default=50)
    order_list.set_defaults(func=cmd_orders_list)
    order_show = _json_flag(orders.add_parser("show", help="one order in full"))
    order_show.add_argument("order_ref")
    order_show.set_defaults(func=cmd_orders_show)

    logs = _json_flag(sub.add_parser("logs", help="order lifecycle feed"))
    logs.add_argument("--since", type=int, default=24, help="hours of history (default 24)")
    logs.add_argument("--limit", type=int, default=100)
    logs.set_defaults(func=cmd_logs)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "health":
        # health talks to a running service, not the database
        return args.func(None, args)
    try:
        ctx = Context(args.db, args.config)
    except SystemExit as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return args.func(ctx, args)


if __name__ == "__main__":
    raise SystemExit(main())
