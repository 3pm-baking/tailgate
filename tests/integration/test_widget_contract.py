"""Widget contract tests — the API <-> front-end contract.

The availability response is the only bridge to the static site. These tests
pin the exact shape the widget (and the build-time fallback) depends on, so
stage-2 website work can't be broken by silent API changes.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from .conftest import journey_drop, seed_drops


class TestServedWidget:
    def test_service_serves_its_own_widget(self, live_server, browser):
        """The packaged widget is reachable at the URL the docs tell
        integrators to use."""
        res = browser.get(f"{live_server}/widget/tailgate-widget.js")
        assert res.status_code == 200
        assert res.headers["content-type"].startswith("text/javascript")
        assert "initTailgateWidget" in res.text


class TestAvailabilityContract:
    def test_response_has_everything_the_widget_needs(self, live_server, storage, browser):
        seed_drops(storage, journey_drop("2026-09-29", delivery=True))
        data = browser.get(f"{live_server}/api/v1/availability").json()

        assert "generated_at" in data
        drop = data["drops"][0]
        assert drop["drop_id"] == "2026-09-29"

        # fulfillment options: status + tooltip data
        opt = drop["fulfillment_options"][0]
        assert opt["type"] == "pickup"
        assert opt["status"] == "open"
        assert opt["cutoff"]  # ISO string the widget formats
        assert opt["next_open_drop_id"] is None or isinstance(opt["next_open_drop_id"], str)
        assert any(p["slug"] == "downtown-market" for p in opt["pickup_points"])

        # items: remaining counts, sold-out, units with prices
        item = next(i for i in drop["items"] if i["slug"] == "cheesecake")
        assert item["remaining"] == 6
        assert item["sold_out"] is False
        assert item["capacity"] == 6
        units = {u["name"]: u for u in item["units"]}
        assert units["slice"]["price"] == "6.00"
        assert units["whole"]["price"] == "45.00"
        assert set(units["slice"]["fulfillment_types"]) == {"pickup"}
        assert set(units["whole"]["fulfillment_types"]) == {"pickup", "delivery"}

        # delivery option present with its own cutoff, zones, and fee data
        delivery = next(o for o in drop["fulfillment_options"] if o["type"] == "delivery")
        assert delivery["status"] == "open"
        assert delivery["delivery"]["zones"] == ["city-center"]
        assert delivery["delivery"]["fee_tiers"] == [["city-center", 500]]
        assert delivery["delivery"]["default_fee_cents"] == 1000

        # pickup option carries no delivery data
        pickup = drop["fulfillment_options"][0]
        assert pickup["delivery"] is None

    def test_sold_out_state_is_explicit(self, live_server, storage, browser):
        seed_drops(storage, journey_drop(cap=1))

        order = journey_order("o1", qty=1)
        storage.create_order(order)
        data = browser.get(f"{live_server}/api/v1/availability").json()
        item = data["drops"][0]["items"][0]
        assert item["sold_out"] is True
        assert item["remaining"] == 0

    def test_closed_market_carries_tooltip_data(self, live_server, storage, browser):
        past = journey_drop("2026-09-22", cutoff=datetime.now(UTC) - timedelta(hours=1))
        future = journey_drop("2026-10-06", cutoff=datetime.now(UTC) + timedelta(days=7))
        seed_drops(storage, past, future)
        data = browser.get(f"{live_server}/api/v1/availability").json()
        closed = next(d for d in data["drops"] if d["drop_id"] == past.id)
        opt = closed["fulfillment_options"][0]
        assert opt["status"] == "closed"
        assert opt["next_open_drop_id"] == "2026-10-06"

    def test_empty_catalog_is_a_valid_response(self, live_server, storage, browser):
        data = browser.get(f"{live_server}/api/v1/availability").json()
        assert data["drops"] == []
        assert "generated_at" in data


def journey_order(order_id="o1", qty=1):
    from tailgate.models import Order, OrderLine

    return Order(
        id=order_id,
        drop_id="2026-09-29",
        fulfillment_type="pickup",
        pickup_point_slug="downtown-market",
        lines=(
            OrderLine(
                item_slug="cheesecake",
                unit_name="slice",
                quantity=qty,
                unit_price_cents=600,
            ),
        ),
        customer_name="J",
        customer_contact="j@x.com",
    )
