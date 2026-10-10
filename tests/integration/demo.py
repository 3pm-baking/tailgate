"""Demo harness: run the live tailgate server + static-site fixture with
realistic data so the widget can be viewed in a browser.

    uv run python tests/integration/demo.py [--port 8901] [--site-port 8902]

Square sandbox flow: checkout redirects to Square's sandbox page; complete
the test payment there, then deliver the webhook locally (Square cannot
reach localhost):

    uv run python tests/integration/complete_payment.py <order_ref>
"""

from __future__ import annotations

import argparse
import functools
import threading
import time
from datetime import UTC, datetime, timedelta
from datetime import time as dt_time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import uvicorn

import tailgate.api.app as app_module
from tailgate.api.app import create_app
from tailgate.config import load_config
from tailgate.models import (
    Capacity,
    Drop,
    FulfillmentOption,
    FulfillmentType,
    Item,
    PickupPoint,
    Unit,
)
from tailgate.rails.square import SquareRail
from tailgate.storage.sqlite import SQLiteStorage

STATIC_SITE_DIR = Path(__file__).parent / "static_site"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--api-port", type=int, default=8901)
    parser.add_argument("--site-port", type=int, default=8902)
    parser.add_argument("--site-origin", default=None, help="CORS origin of the consuming site")
    parser.add_argument("--square-token", default=None, help="sandbox token (overrides local .env)")
    args = parser.parse_args()

    import tempfile

    tmp = Path(tempfile.mkdtemp())
    data = {
        "schema_version": 1,
        "server": {
            "db_path": str(tmp / "tailgate.db"),
            "base_url": f"http://127.0.0.1:{args.api_port}",
            "site_origin": args.site_origin or f"http://127.0.0.1:{args.site_port}",
            "admin": {"password": "demo", "session_secret": "demo-secret"},
            "rate_limit": {
                "requests_per_minute": 240,
                "orders_per_hour_per_ip": 100,  # demo: allow repeated testing
            },
        },
        "rails": {"square": {"enabled": False}, "cash": {"enabled": True}},
        "merchant": {
            "name": "Example Bakery",
            "contact_email": "mary@example.com",
        },
        # file backend: recovery emails land in /tmp/tailgate-outbox/ so the
        # find-my-order flow is verifiable locally without an SMTP server
        "notifier": {
            "enabled": True,
            "backend": "file",
            "outbox_dir": "/tmp/tailgate-outbox",
            "from_addr": "demo@tailgate.local",
            "reply_to": "mary@example.com",
            # demo: repeated testing from one IP; production default is 3
            "lookup_emails_per_contact_per_hour": 60,
        },
        # file route: order lifecycle payloads land in /tmp/tailgate-notifications/
        "notifications": {
            "routes": [
                {"type": "file", "enabled": True, "outbox_dir": "/tmp/tailgate-notifications"}
            ],
        },
        # address-delivery quoting: free, keyless open-distance provider;
        # the delivery OPTIONS below carry zone fees as a demo fallback for
        # when the public endpoint cannot answer
        "delivery": {
            "enabled": True,
            "provider": "open-distance",
            "cents_per_hour": 2000,
            "max_one_way_minutes": 30,
        },
    }
    cfg = load_config(data=data)

    # Local .env (gitignored) may carry a sandbox token — enables the real
    # Square sandbox checkout experience. The value is never displayed.
    env_file = Path(__file__).resolve().parents[2] / ".env"
    sandbox_token = None
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            if line.startswith("SQUARE_ACCESS_TOKEN="):
                value = line.split("=", 1)[1].strip()
                if value:
                    sandbox_token = value
    if args.square_token:
        sandbox_token = args.square_token
    if sandbox_token:
        # enable the square rail in the config so the service selects it
        cfg = cfg.model_copy(
            update={
                "rails": cfg.rails.model_copy(
                    update={
                        "square": cfg.rails.square.model_copy(
                            update={
                                "enabled": True,
                                "environment": "sandbox",
                                "access_token": sandbox_token,
                                "location_id": "LF5G5Z009CNF2",
                            }
                        )
                    }
                )
            }
        )

    storage = SQLiteStorage(cfg.server.db_path)
    storage.migrate()

    now = datetime.now(UTC)
    today = datetime.now().astimezone().date()
    # Real market cadence: West Asheville Tuesdays 3:30–6:30 PM (weekly),
    # Black Mountain Saturdays 9:00 AM–12:00 PM. Cutoff = pickup − 48h
    # (the lead-time floor), so "order by" lands on a meaningful clock time.
    next_tuesday = _next_weekday(today, 1)
    next_saturday = _next_weekday(today, 5)
    # Skip a Saturday whose 48h cutoff already passed so the demo always
    # shows an open Black Mountain card
    while _local_at(next_saturday, 9, 0) - timedelta(hours=48) <= now:
        next_saturday += timedelta(days=7)
    tuesday_after = next_tuesday + timedelta(days=7)
    past_tuesday = next_tuesday - timedelta(days=7)

    def west_drop(day, *, cutoff=None):
        pickup = _local_at(day, 15, 30)
        return build_drop(
            day.isoformat(),
            cutoff=cutoff or (pickup - timedelta(hours=48)),
            pickup_at=pickup,
            points=(WEST_ASHVILLE_POINT,),
            caps={"german-cheesecake": 6, "apple-strudel": 12, "russian-pull-cake": 8},
            delivery=True,
        )

    def black_mountain_drop(day, *, cutoff=None):
        pickup = _local_at(day, 9, 0)
        return build_drop(
            day.isoformat(),
            cutoff=cutoff or (pickup - timedelta(hours=48)),
            pickup_at=pickup,
            points=(BLACK_MOUNTAIN_POINT,),
            caps={"german-cheesecake": 6, "apple-strudel": 12, "russian-pull-cake": 8},
            delivery=True,
        )

    # Upcoming markets: open
    west_open = west_drop(next_tuesday)
    saturday_open = black_mountain_drop(next_saturday)
    west_next = west_drop(tuesday_after)
    # Past Tuesday: closed (cutoff passed)
    west_closed = west_drop(past_tuesday, cutoff=now - timedelta(hours=1))
    for drop in (west_open, saturday_open, west_next, west_closed):
        storage.upsert_drop(drop)

    # simulate some sales on the Saturday market: 4 cheesecake slices claimed
    from tailgate.models import Order, OrderLine, OrderStatus

    for i in range(2):
        order = Order(
            id=f"demo{i}",
            drop_id=saturday_open.id,
            fulfillment_type="pickup",
            pickup_point_slug="black-mountain",
            lines=(
                OrderLine(
                    item_slug="german-cheesecake",
                    unit_name="slice",
                    quantity=2,
                    unit_price_cents=600,
                ),
            ),
            customer_name=f"Demo {i}",
            customer_contact=f"demo{i}@example.com",
            status=OrderStatus.PAID,
        )
        storage.create_order(order)

    def fake_build_rails(c):
        from tailgate.rails.cash import CashRail

        if sandbox_token:
            # Real Square sandbox rail: checkout redirects to Square's page.
            # A local webhook key lets the test harness deliver signed
            # payment.updated events (the real key arrives at registration).
            import secrets

            webhook_key = secrets.token_hex(24)
            Path("/tmp/tailgate-demo-webhook-key").write_text(webhook_key)
            print("square rail: SANDBOX (checkout redirects to Square)")
            return {
                "square": SquareRail(
                    access_token=sandbox_token,
                    location_id="LF5G5Z009CNF2",
                    environment="sandbox",
                    webhook_signature_key=webhook_key,
                ),
                "cash": CashRail(),
            }
        print("square rail: disabled (cash rail only)")
        return {"square": SquareRail(access_token=None, location_id="x"), "cash": CashRail()}

    app_module.build_rails = fake_build_rails
    app = create_app(config=cfg)

    api_server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=args.api_port, log_level="warning")
    )
    threading.Thread(target=api_server.run, daemon=True).start()
    while not api_server.started:
        time.sleep(0.05)

    dest = Path(tempfile.mkdtemp())
    (dest / "index.html").write_text(
        (STATIC_SITE_DIR / "index.html")
        .read_text()
        .replace("__API_BASE__", f"http://127.0.0.1:{args.api_port}")
    )
    (dest / "widget.js").write_text((STATIC_SITE_DIR / "widget.js").read_text())
    handler = functools.partial(SimpleHTTPRequestHandler, directory=str(dest))
    httpd = ThreadingHTTPServer(("127.0.0.1", args.site_port), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    print(f"API:  http://127.0.0.1:{args.api_port}")
    print(f"Site: http://127.0.0.1:{args.site_port}")
    print("Ctrl-C to stop")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass


# Demo catalog: built from the REAL recipe data — site product YAMLs give
# slug/title/price (synced from data/recipes), and the recipe files give the
# real sale_unit (slice/each/cookie...). Whole-cake variants price at 9× the
# slice, matching observed direct-sale practice ($7 slice → $63 cake).
DEMO_PRODUCTS: dict[str, dict] = {}

# Real market times (data/markets/registry.yaml):
#   West Asheville Tailgate — Tuesdays 3:30–6:30 PM, weekly
#   Black Mountain Tailgate — Saturdays 9:00 AM–12:00 PM, biweekly
WEST_ASHVILLE_POINT = PickupPoint(
    slug="west-asheville",
    label="West Asheville Tailgate Market",
    window_start="15:30",
    window_end="18:30",
    address="718 Haywood Rd., Asheville, NC 28806",
)
BLACK_MOUNTAIN_POINT = PickupPoint(
    slug="black-mountain",
    label="Black Mountain Tailgate Market",
    window_start="09:00",
    window_end="12:00",
    address="First Baptist Church, Black Mountain, NC 28711",
)


def _next_weekday(after, weekday: int):
    """Next occurrence of weekday (0=Mon..6=Sun) strictly after `after`."""
    days_ahead = (weekday - after.weekday()) % 7
    if days_ahead == 0:
        days_ahead = 7
    return after + timedelta(days=days_ahead)


def _local_at(day, hour: int, minute: int) -> datetime:
    """Naive wall-clock on `day` interpreted in the machine's local zone."""
    return datetime.combine(day, dt_time(hour, minute)).astimezone()


def _load_demo_catalog() -> None:
    """Load real products from the site sync YAMLs + recipe sale units."""
    import yaml

    root = Path(__file__).resolve().parents[3]
    sale_units: dict[str, str] = {}
    recipes_dir = root / "data" / "recipes"
    if recipes_dir.exists():
        for recipe_file in recipes_dir.glob("*.yaml"):
            recipe = yaml.safe_load(recipe_file.read_text()) or {}
            if recipe.get("name") and recipe.get("sale_unit"):
                sale_units[recipe["name"]] = recipe["sale_unit"]

    products_dir = root / "site" / "content" / "products"
    for subdir in ("also-available", "pantry"):
        subdir_path = products_dir / subdir
        if not subdir_path.exists():
            continue
        for product_file in sorted(subdir_path.glob("*.yml")):
            product = yaml.safe_load(product_file.read_text()) or {}
            slug = product.get("slug")
            title = product.get("title")
            price = product.get("price")
            if not slug or not title or price is None:
                continue
            unit_name = sale_units.get(title, "each")
            DEMO_PRODUCTS[slug] = {
                "name": title,
                "price_cents": int(round(float(price) * 100)),
                "unit": unit_name,
            }


_load_demo_catalog()


def build_drop(drop_id, *, cutoff, pickup_at, points, caps, caps_default=6, delivery=False):
    items = []
    for slug, product in DEMO_PRODUCTS.items():
        unit_name = product["unit"]
        types = {FulfillmentType.PICKUP}
        if delivery:
            types.add(FulfillmentType.DELIVERY)
        units = [
            Unit(
                name=unit_name,
                price_cents=product["price_cents"],
                price_source="retail",
                fulfillment_types=frozenset(types),
            )
        ]
        # whole-cake variant for slice-based products (9× slice, matching
        # observed direct-sale practice), deliverable + pickup
        if unit_name == "slice":
            units.append(
                Unit(
                    name="whole",
                    price_cents=product["price_cents"] * 9,
                    price_source="wholesale",
                    fulfillment_types=frozenset({FulfillmentType.PICKUP, FulfillmentType.DELIVERY}),
                )
            )
        items.append(Item(slug=slug, name=product["name"], units=tuple(units)))
    options = [
        FulfillmentOption(
            type=FulfillmentType.PICKUP,
            cutoff=cutoff,
            pickup_at=pickup_at,
            pickup_points=points,
        )
    ]
    if delivery:
        from tailgate.models import DeliveryOption

        options.append(
            FulfillmentOption(
                type=FulfillmentType.DELIVERY,
                cutoff=cutoff,
                pickup_at=pickup_at,
                delivery=DeliveryOption(
                    zones=("asheville-city",),
                    fee_tiers=(("asheville-city", 500),),
                    default_fee_cents=1000,
                    # demo quoting origin: the market the drop is for
                    origin=points[0].address,
                ),
                min_order_cents=4000,
            )
        )
    return Drop(
        id=drop_id,
        items=tuple(items),
        fulfillment_options=tuple(options),
        capacity=Capacity(
            item_caps={
                slug: (caps.get(slug, caps_default) if isinstance(caps, dict) else caps)
                for slug in DEMO_PRODUCTS
            },
            total_cap=100,
        ),
    )


if __name__ == "__main__":
    main()
