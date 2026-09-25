"""Seed production drops into tailgate from the real market registry.

Reads data/markets/registry.yaml for market schedules (weekly/biweekly,
exclude/extra dates) and the site product YAMLs + recipe sale units for the
catalog, then POSTs each drop to the admin API.

Usage (from the repo root, on the Mac or the Pi):

    uv run python tailgate/scripts/seed_drops.py \
        --base-url https://order.example.com \
        --password "$TAILGATE_ADMIN_PASSWORD" \
        --weeks 4 --cutoff-hours 24

Dry run first (prints drops, posts nothing):

    uv run python tailgate/scripts/seed_drops.py --dry-run --weeks 4
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
TZ = ZoneInfo("America/New_York")

# registry key -> pickup point shown to customers
MARKETS = {
    "west-asheville": {
        "slug": "west-asheville",
        "label": "West Asheville Tailgate Market",
    },
    "black-mountain-main": {
        "slug": "black-mountain",
        "label": "Black Mountain Tailgate Market",
    },
}

DEFAULT_ITEM_CAP = 6
DEFAULT_TOTAL_CAP = 100


def market_dates(schedule: dict, within: date) -> list[date]:
    """Market dates on or after `within`, honoring frequency/exclude/extra."""
    start = date.fromisoformat(str(schedule["start_date"]))
    end = date.fromisoformat(str(schedule["end_date"]))
    interval = int(schedule.get("frequency", {}).get("interval_weeks", 1))
    offset = int(schedule.get("frequency", {}).get("offset_weeks", 0))
    excluded = {date.fromisoformat(str(d)) for d in schedule.get("exclude_dates", [])}
    extra = sorted(date.fromisoformat(str(d)) for d in schedule.get("extra_dates", []))

    # anchor: first scheduled occurrence matching the offset
    anchor = start + timedelta(weeks=offset)
    dates = []
    d = anchor
    while d <= end:
        if d >= within and d not in excluded:
            dates.append(d)
        d += timedelta(weeks=interval)
    dates.extend(e for e in extra if e >= within and e not in excluded)
    return sorted(set(dates))


def load_catalog() -> dict[str, dict]:
    """slug -> {name, unit, price_cents} from site products + recipe sale units."""
    sale_units: dict[str, str] = {}
    for recipe_file in (REPO_ROOT / "data" / "recipes").glob("*.yaml"):
        recipe = yaml.safe_load(recipe_file.read_text()) or {}
        if recipe.get("name") and recipe.get("sale_unit"):
            sale_units[recipe["name"]] = recipe["sale_unit"]

    catalog: dict[str, dict] = {}
    products_dir = REPO_ROOT / "site" / "content" / "products"
    for product_file in sorted(products_dir.glob("*/*.yml")):
        product = yaml.safe_load(product_file.read_text()) or {}
        slug, title, price = product.get("slug"), product.get("title"), product.get("price")
        if not slug or not title or price is None:
            continue
        catalog[slug] = {
            "name": title,
            "unit": sale_units.get(title, "each"),
            "price_cents": int(round(float(price) * 100)),
        }
    return catalog


def build_drop(
    drop_id: str, market: dict, market_day: date, catalog: dict, *, cutoff_hours: int
) -> dict:
    pickup_at = datetime.combine(
        market_day,
        datetime.strptime(MARKET_TIMES[market["slug"]][0], "%H:%M").time(),
        tzinfo=TZ,
    )
    cutoff = pickup_at - timedelta(hours=cutoff_hours)
    items = []
    for slug, product in catalog.items():
        units = [
            {
                "name": product["unit"],
                "price_cents": product["price_cents"],
                "price_source": "retail",
                "fulfillment_types": ["pickup"],
            }
        ]
        if product["unit"] == "slice":
            units.append(
                {
                    "name": "whole",
                    "price_cents": product["price_cents"] * 9,
                    "price_source": "wholesale",
                    "fulfillment_types": ["pickup", "delivery"],
                }
            )
        items.append({"slug": slug, "name": product["name"], "units": units})
    return {
        "id": drop_id,
        "timezone": str(TZ),
        "items": items,
        "capacity": {
            "item_caps": {slug: DEFAULT_ITEM_CAP for slug in catalog},
            "total_cap": DEFAULT_TOTAL_CAP,
        },
        "fulfillment_options": [
            {
                "type": "pickup",
                "cutoff": cutoff.isoformat(),
                "pickup_at": pickup_at.isoformat(),
                "pickup_points": [
                    {
                        "slug": market["slug"],
                        "label": market["label"],
                        "window_start": MARKET_TIMES[market["slug"]][0],
                        "window_end": MARKET_TIMES[market["slug"]][1],
                    }
                ],
            }
        ],
    }


# market slug -> (window_start, window_end); registry is the source of truth
# for dates, this maps to the pickup-point display windows
MARKET_TIMES = {
    "west-asheville": ("15:30", "18:30"),
    "black-mountain": ("09:00", "12:00"),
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
    parser.add_argument("--base-url", default="http://127.0.0.1:8010")
    parser.add_argument("--password", default="")
    parser.add_argument("--weeks", type=int, default=4, help="how many days ahead to seed")
    parser.add_argument("--cutoff-hours", type=int, default=48)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    registry = yaml.safe_load((REPO_ROOT / "data" / "markets" / "registry.yaml").read_text())
    catalog = load_catalog()
    if not catalog:
        print("ERROR: empty catalog — check site/content/products/", file=sys.stderr)
        return 1

    horizon = date.today() + timedelta(days=args.weeks)
    drops = []
    for registry_key, market in MARKETS.items():
        schedule = registry["markets"][registry_key]["schedule"]
        for market_day in market_dates(schedule, date.today()):
            if market_day > horizon:
                continue
            drop_id = f"{market_day.isoformat()}-{market['slug']}"
            drops.append(
                build_drop(drop_id, market, market_day, catalog, cutoff_hours=args.cutoff_hours)
            )

    if not drops:
        print("No upcoming market dates in the registry window.")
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
            print(f"FAILED {drop['id']}: {exc.code} {exc.read().decode()}", file=sys.stderr)
            return 1
    print(f"\n{len(drops)} drop(s) published.")
    return 0


if __name__ == "__main__":
    import urllib.parse

    sys.exit(main())
