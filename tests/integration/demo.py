"""Demo harness: run the live tailgate server + static-site fixture with
realistic data so the widget can be viewed in a browser.

    uv run python tests/integration/demo.py [--port 8901] [--site-port 8902]
"""

from __future__ import annotations

import argparse
import functools
import threading
import time
from datetime import UTC, datetime, timedelta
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
    # Saturday market: open, partially sold cheesecake
    saturday = build_drop(
        "2026-09-26",
        label="Black Mountain Tailgate Market",
        cutoff=now + timedelta(days=2),
        caps={"german-cheesecake": 6, "apple-strudel": 12, "russian-pull-cake": 8},
        delivery=True,
    )
    # Tuesday market: closed (cutoff passed)
    tuesday = build_drop(
        "2026-09-22",
        label="West Asheville Tailgate Market",
        cutoff=now - timedelta(hours=1),
        caps={"german-cheesecake": 6, "apple-strudel": 12, "russian-pull-cake": 8},
    )
    # Next Saturday: plenty of notice
    next_saturday = build_drop(
        "2026-10-03",
        label="Black Mountain Tailgate Market",
        cutoff=now + timedelta(days=9),
        caps={"german-cheesecake": 6, "apple-strudel": 12, "russian-pull-cake": 8},
    )
    for drop in (saturday, tuesday, next_saturday):
        storage.upsert_drop(drop)

    # simulate some sales on Saturday: 4 cheesecake slices claimed
    from tailgate.models import Order, OrderLine, OrderStatus

    for i in range(2):
        order = Order(
            id=f"demo{i}",
            drop_id="2026-09-26",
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


def build_drop(drop_id, *, label, cutoff, caps, caps_default=6, delivery=False):
    items = []
    for slug, product in DEMO_PRODUCTS.items():
        unit_name = product["unit"]
        units = [
            Unit(
                name=unit_name,
                price_cents=product["price_cents"],
                price_source="retail",
                fulfillment_types=frozenset({FulfillmentType.PICKUP}),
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
    # pickup happens on the drop's date at market-open (9am), so the lead-time
    # floor can be enforced against a real fulfillment moment
    pickup_at = cutoff + timedelta(days=2)  # cutoff is ~2 days before market
    options = [
        FulfillmentOption(
            type=FulfillmentType.PICKUP,
            cutoff=cutoff,
            pickup_at=pickup_at,
            pickup_points=(
                PickupPoint(slug="west-asheville", label="West Asheville Tailgate Market"),
                PickupPoint(slug="black-mountain", label="Black Mountain Tailgate Market"),
            ),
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
