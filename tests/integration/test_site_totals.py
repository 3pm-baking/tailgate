"""The end-to-end money test: the total the customer is shown is the total
they are charged.

The other suites stub the API, which is right for pinning behaviour but cannot
catch the failure that actually costs money — a field renamed on one side, or a
price the two sides compute differently. So this one runs the real
``site/preorder.js`` against a real tailgate server:

    GET  /api/v1/availability   -> render the cart with the real preorder.js
    POST /api/v1/orders          -> read total_cents off the server's answer

and asserts the two agree. ``total_cents`` is the pre-tax sum, so the
invariant holds whether or not a rate is configured; the tax *label* is
asserted separately, from whatever the API publishes.

The frontend runs in a node subprocess because the server is the thing under
test here — the page is the client. Skips (never fails) when node or a
consuming-site checkout (TAILGATE_SITE_ROOT) is absent.
"""

from __future__ import annotations

import itertools
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import httpx2
import pytest

from .conftest import journey_drop

# Optional: checkout of a consuming static site, for the cross-check that
# built pages stay consistent with API totals. Set TAILGATE_SITE_ROOT to run.
SITE_ROOT = Path(os.environ.get("TAILGATE_SITE_ROOT", ""))
DRIVER = SITE_ROOT / "tests" / "_live_total.mjs"
BUILT_CART = SITE_ROOT / "cart" / "index.html"

# journey_drop's catalog: (slug, unit, unit price in cents)
CATALOG = [
    ("cheesecake", "slice", 600),
    ("cheesecake", "whole", 4500),
    ("apple-strudel", "slice", 500),
]


def _skip_reason() -> str | None:
    if not shutil.which("node"):
        return "node is not installed"
    if not SITE_ROOT:
        return "TAILGATE_SITE_ROOT is not set (checkout of a consuming site)"
    if not (SITE_ROOT / "preorder.js").exists():
        return "preorder.js is missing (set TAILGATE_SITE_ROOT to a site checkout)"
    if not BUILT_CART.exists():
        return "cart/index.html is missing (build the site first)"
    if not DRIVER.exists():
        return "tests/_live_total.mjs is missing"
    return None


def _render_cart(base_url: str, cart: dict) -> dict:
    """Load the real built cart page against the live API and report what the
    customer would see."""
    result = subprocess.run(
        ["node", str(DRIVER), json.dumps({"apiBase": base_url, "cart": cart})],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=SITE_ROOT,
        env={**os.environ, "NODE_PATH": str(SITE_ROOT / "node_modules")},
    )
    if result.returncode != 0:
        pytest.fail(f"frontend driver failed:\n{result.stdout}\n{result.stderr}")
    return json.loads(result.stdout.strip().splitlines()[-1])


_order_seq = itertools.count(1)


def _place_order(browser, base_url: str, lines: list[dict]):
    response = browser.post(
        f"{base_url}/api/v1/orders",
        json={
            "drop_id": "2026-09-29",
            "fulfillment_type": "pickup",
            "pickup_point": "downtown-market",
            "lines": lines,
            "name": "Jane Doe",
            # a distinct contact per order: the per-customer ceiling is
            # enforced, and the sweep below places several on one drop
            "contact": f"jane+{next(_order_seq)}@example.com",
            "newsletter": False,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def _get_json(url: str):
    with httpx2.Client(follow_redirects=True) as client:
        response = client.get(url)
        response.raise_for_status()
        return response.json()


def _site_markets() -> dict:
    """The TAILGATE_MARKETS map build.py baked into the order-status page."""
    html = (SITE_ROOT / "order-status" / "index.html").read_text()
    match = re.search(r"TAILGATE_MARKETS\s*=\s*(\{.*?\});", html, re.S)
    assert match, "the order-status page has no TAILGATE_MARKETS map — rebuild the site"
    return json.loads(match.group(1))


@pytest.fixture(autouse=True)
def _requires_frontend():
    reason = _skip_reason()
    if reason:
        pytest.skip(f"frontend unavailable: {reason}")


class TestShownTotalEqualsChargedTotal:
    def test_a_mixed_cart_agrees(self, live_server, storage, browser):
        """2 slices + 1 whole + 1 slice = 1200 + 4500 + 500 = $62.00."""
        storage.upsert_drop(journey_drop("2026-09-29", cap=20))

        lines = [
            {"item": "cheesecake", "unit": "slice", "quantity": 2},
            {"item": "cheesecake", "unit": "whole", "quantity": 1},
            {"item": "apple-strudel", "unit": "slice", "quantity": 1},
        ]
        cart = {
            "items": [
                {"slug": "cheesecake", "unit": "slice", "qty": 2},
                {"slug": "cheesecake", "unit": "whole", "qty": 1},
                {"slug": "apple-strudel", "unit": "slice", "qty": 1},
            ]
        }

        shown = _render_cart(live_server, cart)
        assert shown["rows"] == 3, "the page must render every cart line"
        charged_cents = _place_order(browser, live_server, lines)["total_cents"]

        assert charged_cents == 6200
        assert shown["renderedTotal"] == f"${charged_cents / 100:.2f}", (
            f"the page showed {shown['renderedTotal']} but the server charged "
            f"${charged_cents / 100:.2f}"
        )

    def test_every_unit_and_quantity_agrees(self, live_server, storage, browser):
        """Sweep the whole catalog rather than one hand-picked cart: a mismatch
        on a unit nobody happened to order by hand still ships."""
        storage.upsert_drop(journey_drop("2026-09-29", cap=20))

        for slug, unit, cents in CATALOG:
            for qty in (1, 3):
                cart = {"items": [{"slug": slug, "unit": unit, "qty": qty}]}
                shown = _render_cart(live_server, cart)
                charged = _place_order(
                    browser, live_server, [{"item": slug, "unit": unit, "quantity": qty}]
                )["total_cents"]

                assert charged == cents * qty, f"{slug} ({unit}) priced wrong by the server"
                assert shown["renderedTotal"] == f"${charged / 100:.2f}", (
                    f"{slug} ({unit}) x{qty}: page showed {shown['renderedTotal']}, "
                    f"server charged ${charged / 100:.2f}"
                )

    def test_the_tax_label_tracks_the_configured_rate(self, live_server, storage, browser):
        """A taxed deployment must not present the pre-tax sum as the total."""
        storage.upsert_drop(journey_drop("2026-09-29", cap=20))

        availability = browser.get(f"{live_server}/api/v1/availability").json()
        assert "tax_percent" in availability, "the API must publish its tax rate"

        cart = {"items": [{"slug": "cheesecake", "unit": "slice", "qty": 2}]}
        shown = _render_cart(live_server, cart)

        if availability["tax_percent"] is None:
            assert shown["renderedLabel"] == "Total"
            assert "tax" not in shown["taxNote"].lower()
        else:
            assert shown["renderedLabel"] == "Subtotal", (
                "with a tax rate configured the pre-tax sum is a subtotal, not a total"
            )
            assert str(availability["tax_percent"]) in shown["taxNote"]
            assert "tax" in shown["taxNote"].lower()

    def test_the_status_page_shows_the_same_number_as_checkout(self, live_server, storage, browser):
        """The receipt and the cart must not disagree with each other."""
        storage.upsert_drop(journey_drop("2026-09-29", cap=20))

        lines = [{"item": "cheesecake", "unit": "slice", "quantity": 2}]
        cart = {"items": [{"slug": "cheesecake", "unit": "slice", "qty": 2}]}
        shown = _render_cart(live_server, cart)
        created = _place_order(browser, live_server, lines)

        status = browser.get(
            f"{live_server}/api/v1/orders/{created['order_ref']}",
            params={"token": created["status_token"]},
        ).json()

        assert status["total_cents"] == created["total_cents"]
        assert shown["renderedTotal"] == f"${status['total_cents'] / 100:.2f}"
        # both surfaces must agree on the tax rate, or the cart and the receipt
        # would label the same number differently
        availability = browser.get(f"{live_server}/api/v1/availability").json()
        assert status["tax_percent"] == availability["tax_percent"]


class TestPickupMarketsAreResolvable:
    """Every market the API sells must render on the status page.

    The pickup card resolves a market by *label* against a map the site bakes
    from its own locations content. Nothing in the build can compare the two —
    the labels live in the drop, the map lives in the site — so this compares
    them against a live server. A mismatch means a customer who needs
    directions gets a pickup card with no address on it.
    """

    def test_every_published_pickup_point_has_a_market_entry(self, live_server, storage):
        storage.upsert_drop(journey_drop("2026-09-29", cap=20))
        availability = _get_json(f"{live_server}/api/v1/availability")

        published = {
            point["label"]
            for drop in availability["drops"]
            for option in drop["fulfillment_options"]
            for point in option["pickup_points"]
        }
        assert published, "the fixture drop should publish at least one pickup point"

        html = (SITE_ROOT / "order-status" / "index.html").read_text()
        match = re.search(r"TAILGATE_MARKETS\s*=\s*(\{.*?\});", html, re.S)
        assert match, "the order-status page has no TAILGATE_MARKETS map"
        markets = json.loads(match.group(1))

        unresolvable = sorted(published - set(markets))
        assert not unresolvable, (
            "these markets are sold but missing from the site's order-status map, "
            "so the pickup card would render with no address or hours:\n  - "
            + "\n  - ".join(unresolvable)
            + "\nAdd them to the deploying site's locations data and rebuild."
        )

    def test_every_market_entry_has_the_fields_the_card_renders(self, live_server, storage):
        storage.upsert_drop(journey_drop("2026-09-29", cap=20))
        markets = _site_markets()

        thin = sorted(
            name
            for name, entry in markets.items()
            if not (entry.get("address") and entry.get("schedule_display"))
        )
        assert not thin, f"markets missing an address or hours: {thin}"
