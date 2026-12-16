"""Seed drops into tailgate from a schedule YAML and a catalog YAML.

This is the programmatic path for drop generation: drops are plain JSON, so a
scheduled script can rebuild them from whatever schedule source you already
run. The script reads two YAML files, builds one drop per upcoming event date,
and POSTs each to the admin API.

Input formats (see docs/examples/ for a filled-in example):

    schedule.yaml — recurring selling events:
        timezone: America/New_York
        delivery:                        # optional: publishes a delivery option
            units: [whole, each]         # unit names orderable for delivery
            min_order_cents: 3000        # optional items-only minimum
            fee_tiers: [[near, 500]]     # optional zone fallback pricing
            default_fee_cents: 0
            origin: 123 Main St          # optional; defaults to the event address
        events:
          - slug: my-market
            label: My Market
            address: 123 Main St, Springfield, NC   # optional; calendar LOCATION
            window_start: "15:30"        # pickup window shown to customers
            window_end: "18:30"
            start_date: 2026-09-01
            end_date: 2026-12-15
            frequency: {interval_weeks: 1, offset_weeks: 0}
            exclude_dates: [2026-11-25]
            extra_dates: [2026-12-22]

    catalog.yaml — what is on offer, with capacity policy:
        item_cap: 6
        total_cap: 100
        whole_multiplier: 9              # optional: whole = price * multiplier
        items:
          - slug: cheesecake
            name: Cheesecake
            unit: slice
            whole: true                  # optional per item (default true):
                                         # sell this item whole as well
            price_cents: 600

    Per-event narrowing (the off-season shape): an event may carry
        units: [whole, each]             # only these units are offered
        items: [cheesecake, strudel]     # optional slug allowlist
        delivery_only: true              # no pickup option; delivery only
    Units an item cannot offer under the filter drop the item from the
    drop entirely — a drop never advertises something unsellable.

Usage:

    python scripts/seed_drops.py \
        --schedule docs/examples/schedule.yaml \
        --catalog docs/examples/catalog.yaml \
        --base-url https://preorder.yourdomain.com \
        --password "$TAILGATE_ADMIN_PASSWORD" \
        --weeks 4 --cutoff-hours 48

Dry run first (prints drops, posts nothing):

    python scripts/seed_drops.py --schedule ... --catalog ... --dry-run
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

from tailgate.schedule import event_dates


def _delivery_units(schedule: dict) -> list[str]:
    """Unit names orderable for delivery (schedule ``delivery.units``).

    Delivery lives in the SCHEDULE, not the catalog: the catalog file is a
    generated artifact of the site's product data, and policy that would be
    stripped on the next regeneration is policy that silently disappears.
    """
    return [str(u) for u in (schedule.get("delivery", {}) or {}).get("units", []) or []]


def build_drop(
    drop_id: str,
    event: dict,
    event_day: date,
    catalog: dict,
    schedule: dict,
    *,
    cutoff_hours: int,
    timezone: str,
) -> dict:
    tz = ZoneInfo(timezone)
    pickup_at = datetime.combine(
        event_day, datetime.strptime(event["window_start"], "%H:%M").time(), tzinfo=tz
    )
    cutoff = pickup_at - timedelta(hours=cutoff_hours)
    delivery_only = bool(event.get("delivery_only"))
    if delivery_only and not (schedule.get("delivery") or {}):
        raise ValueError(
            f"event {event.get('slug')!r} is delivery_only but the schedule "
            "has no delivery block; a drop with no fulfillment option is unsellable"
        )
    offered_units = event.get("units")  # None = every unit the catalog defines
    offered_items = event.get("items")  # None = the whole catalog
    items = []
    for entry in catalog["items"]:
        if offered_items is not None and entry["slug"] not in offered_items:
            continue
        units = [
            {
                "name": entry["unit"],
                "price_cents": entry["price_cents"],
                "price_source": "retail",
                "fulfillment_types": ["pickup"],
            }
        ]
        multiplier = catalog.get("whole_multiplier")
        # `whole: true` is the catalog's per-item permission to sell the whole
        # thing. Without it, a slice unit is a guess (the recipe never chose
        # one), and slice x multiplier would advertise a price nobody set.
        if multiplier and entry["unit"] == "slice" and entry.get("whole", True):
            units.append(
                {
                    "name": "whole",
                    "price_cents": entry["price_cents"] * int(multiplier),
                    "price_source": "wholesale",
                    "fulfillment_types": ["pickup", "delivery"],
                }
            )
        # mark only the units the instance offers for delivery: each unit
        # keeps its own price wherever it is orderable
        deliverable = set(_delivery_units(schedule))
        if deliverable:
            for u in units:
                if u["name"] in deliverable and "delivery" not in u["fulfillment_types"]:
                    u["fulfillment_types"] = ["pickup", "delivery"]
        if offered_units is not None:
            units = [u for u in units if u["name"] in offered_units]
        if delivery_only:
            for u in units:
                u["fulfillment_types"] = ["delivery"]
        if not units:
            continue  # nothing this event may sell (e.g. slice-only, whole-only event)
        items.append({"slug": entry["slug"], "name": entry["name"], "units": units})

    options = []
    if not delivery_only:
        options.append(
            {
                "type": "pickup",
                "cutoff": cutoff.isoformat(),
                "pickup_at": pickup_at.isoformat(),
                "pickup_points": [
                    {
                        "slug": event["slug"],
                        "label": event["label"],
                        "window_start": event["window_start"],
                        "window_end": event["window_end"],
                        **({"address": event["address"]} if event.get("address") else {}),
                    }
                ],
            }
        )
    delivery_cfg = schedule.get("delivery") or {}
    if delivery_cfg:
        # delivery closes with the pickup window; the fee rule itself lives
        # in instance config (delivery.cents_per_hour etc.), and the quoter
        # measures from this event's address
        delivery: dict = {
            "zones": list(delivery_cfg.get("zones", [])),
            "fee_tiers": [list(tier) for tier in (delivery_cfg.get("fee_tiers") or [])],
            "default_fee_cents": int(delivery_cfg.get("default_fee_cents", 0)),
            "origin": delivery_cfg.get("origin") or event.get("address"),
        }
        option: dict = {
            "type": "delivery",
            "cutoff": cutoff.isoformat(),
            "pickup_at": pickup_at.isoformat(),
            "delivery": delivery,
        }
        if delivery_cfg.get("min_order_cents") is not None:
            option["min_order_cents"] = int(delivery_cfg["min_order_cents"])
        options.append(option)

    return {
        "id": drop_id,
        "timezone": timezone,
        "items": items,
        "capacity": {
            "item_caps": {i["slug"]: int(catalog.get("item_cap", 6)) for i in items},
            "total_cap": int(catalog.get("total_cap", 100)),
        },
        "fulfillment_options": options,
    }


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ARG002
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def admin_session(base_url: str, password: str) -> str:
    """Login and return the session cookie value (does not follow the 303)."""
    data = urllib.parse.urlencode({"password": password}).encode()
    req = urllib.request.Request(f"{base_url}/admin/login", data=data, method="POST")
    try:
        resp = _opener.open(req)
    except urllib.error.HTTPError as exc:
        if exc.status != 303:  # 303 = login success (redirect to /admin/orders)
            raise SystemExit(f"login failed: HTTP {exc.status}") from None
        resp = exc
    with resp:
        cookie = resp.headers.get("Set-Cookie", "")
    return cookie.split(";")[0]


def post_drop(base_url: str, cookie: str, drop: dict) -> None:
    req = urllib.request.Request(
        f"{base_url}/admin/drops",
        data=json.dumps(drop).encode(),
        method="POST",
        headers={"Content-Type": "application/json", "Cookie": cookie},
    )
    with urllib.request.urlopen(req) as resp:
        resp.read()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schedule", required=True, help="schedule YAML path")
    parser.add_argument("--catalog", required=True, help="catalog YAML path")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--password", default="")
    parser.add_argument("--weeks", type=int, default=4, help="how many days ahead to seed")
    parser.add_argument("--cutoff-hours", type=int, default=48)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    schedule = yaml.safe_load(Path(args.schedule).read_text())
    catalog = yaml.safe_load(Path(args.catalog).read_text())
    if not catalog.get("items"):
        print(f"ERROR: empty catalog — check {args.catalog}", file=sys.stderr)
        return 1

    timezone = schedule.get("timezone", "UTC")
    horizon = date.today() + timedelta(days=args.weeks)
    drops = []
    for event in schedule["events"]:
        for event_day in event_dates(event, date.today()):
            if event_day > horizon:
                continue
            drop_id = f"{event_day.isoformat()}-{event['slug']}"
            drops.append(
                build_drop(
                    drop_id,
                    event,
                    event_day,
                    catalog,
                    schedule=schedule,
                    cutoff_hours=args.cutoff_hours,
                    timezone=timezone,
                )
            )

    if not drops:
        print("No upcoming event dates in the schedule window.")
        return 0

    for drop in drops:
        pickup = drop["fulfillment_options"][0]
        print(
            f"{drop['id']}: cutoff {pickup['cutoff']}, "
            f"pickup {pickup['pickup_at']}, {len(drop['items'])} items"
        )
    if args.dry_run:
        print(f"\n(dry run — {len(drops)} drop(s) not posted)")
        return 0

    if not args.password:
        print("ERROR: --password required to publish", file=sys.stderr)
        return 1
    cookie = admin_session(args.base_url, args.password)
    for drop in drops:
        try:
            post_drop(args.base_url, cookie, drop)
            print(f"published {drop['id']}")
        except urllib.error.HTTPError as exc:
            body = exc.read().decode()
            print(f"FAILED {drop['id']}: {exc.code} {body[:200]}", file=sys.stderr)
            return 1
    print(f"\n{len(drops)} drop(s) published.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
