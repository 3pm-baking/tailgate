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


def build_drop(drop_id, *, label, cutoff, caps, delivery=False):
    cheesecake = Item(
        slug="german-cheesecake",
        name="German Cheesecake",
        units=(
            Unit(
                name="slice",
                price_cents=600,
                price_source="retail",
                fulfillment_types=frozenset({FulfillmentType.PICKUP}),
            ),
            Unit(
                name="whole",
                price_cents=4500,
                price_source="wholesale",
                fulfillment_types=frozenset({FulfillmentType.PICKUP, FulfillmentType.DELIVERY}),
            ),
        ),
    )
    strudel = Item(
        slug="apple-strudel",
        name="Apple Strudel",
        units=(
            Unit(
                name="slice",
                price_cents=500,
                price_source="retail",
                fulfillment_types=frozenset({FulfillmentType.PICKUP}),
            ),
        ),
    )
    zupfkuchen = Item(
        slug="russian-pull-cake",
        name="Russian Pull Cake",
        units=(
            Unit(
                name="slice",
                price_cents=650,
                price_source="retail",
                fulfillment_types=frozenset({FulfillmentType.PICKUP}),
            ),
        ),
    )
    options = [
        FulfillmentOption(
            type=FulfillmentType.PICKUP,
            cutoff=cutoff,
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
        items=(cheesecake, strudel, zupfkuchen),
        fulfillment_options=tuple(options),
        capacity=Capacity(item_caps=caps, total_cap=100),
    )


if __name__ == "__main__":
    main()
