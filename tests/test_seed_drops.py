"""Seeder tests — the drop a customer is offered is built here.

`seed_drops.py` lives in `scripts/` rather than the package (it is an
operator tool, not a library), so it is loaded by path. That is worth the
awkwardness: this is where a catalog line becomes the prices a customer
sees, and a silent slip here is a silent price on the website.
"""

from __future__ import annotations

import importlib.util
from datetime import date
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "seed_drops.py"


def _load():
    spec = importlib.util.spec_from_file_location("seed_drops_under_test", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


seed_drops = _load()


EVENT = {
    "slug": "downtown-market",
    "label": "Downtown Farmers Market",
    "window_start": "15:30",
    "window_end": "18:30",
}


def build(entry: dict, *, whole_multiplier: int = 9):
    catalog = {"items": [entry], "item_cap": 6, "total_cap": 100}
    if whole_multiplier:
        catalog["whole_multiplier"] = whole_multiplier
    drop = build_drop_with(catalog)
    return drop["items"][0]


def entry(slug: str, **fields) -> dict:
    return {"slug": slug, "name": slug.replace("-", " ").title(), **fields}


def test_an_explicit_slice_sells_the_whole_too() -> None:
    item = build(entry("raspberry-sheet-cake", unit="slice", price_cents=600, whole=True))
    assert [(u["name"], u["price_cents"]) for u in item["units"]] == [
        ("slice", 600),
        ("whole", 5400),
    ]


def test_no_whole_when_the_recipe_never_chose_a_unit() -> None:
    """The 2026-10-05 defect: a guessed slice unit produced a $54 "whole"
    for a product that is sold whole at $6."""
    item = build(entry("vanilla-sugar", unit="slice", price_cents=600, whole=False))
    assert [u["name"] for u in item["units"]] == ["slice"]


def test_a_legacy_catalog_without_the_flag_keeps_its_behaviour() -> None:
    item = build(entry("cheesecake", unit="slice", price_cents=700))
    assert [u["name"] for u in item["units"]] == ["slice", "whole"]


def test_only_slice_items_get_a_whole() -> None:
    item = build(entry("spaetzle", unit="each", price_cents=1000, whole=True))
    assert [u["name"] for u in item["units"]] == ["each"]


def test_the_whole_carries_pickup_and_delivery() -> None:
    item = build(entry("cheesecake", unit="slice", price_cents=700, whole=True))
    whole = next(u for u in item["units"] if u["name"] == "whole")
    assert whole["fulfillment_types"] == ["pickup", "delivery"]


@pytest.mark.parametrize("cutoff_hours", [48, 72])
def test_cutoff_is_lead_time_before_pickup(cutoff_hours: int) -> None:
    drop = seed_drops.build_drop(
        "2026-10-13-downtown-market",
        {**EVENT, "address": "123 Main St"},
        date(2026, 10, 13),
        {"items": [entry("x", unit="each", price_cents=100)], "item_cap": 6},
        schedule={"timezone": "America/New_York", "delivery": {"units": []}},
        cutoff_hours=cutoff_hours,
        timezone="America/New_York",
    )
    pickup = drop["fulfillment_options"][0]
    assert pickup["cutoff"] < pickup["pickup_at"]
    assert pickup["pickup_at"].startswith("2026-10-13T15:30")


# ---------------------------------------------------------------------------
# delivery: the catalog delivery block turns into a fulfillment option
# ---------------------------------------------------------------------------


SCHEDULE = {
    "timezone": "America/New_York",
    "delivery": {"units": ["each"]},
}


def delivery_catalog(**fields) -> dict:
    schedule = {**SCHEDULE, "delivery": {"units": ["each"], **fields}}
    return {
        "items": [entry("strudel", unit="each", price_cents=3000)],
        "item_cap": 6,
    }, schedule


def build_drop_with(catalog: dict, address: str | None = None, schedule=None) -> dict:
    if isinstance(catalog, tuple):
        catalog, schedule = catalog
    event = {**EVENT, **({"address": address} if address else {})}
    return seed_drops.build_drop(
        "2026-10-13-downtown-market",
        event,
        date(2026, 10, 13),
        catalog,
        schedule=schedule or SCHEDULE,
        cutoff_hours=48,
        timezone="America/New_York",
    )


def test_delivery_block_publishes_a_delivery_option() -> None:
    drop = build_drop_with(delivery_catalog())
    types = [o["type"] for o in drop["fulfillment_options"]]
    assert types == ["pickup", "delivery"]
    delivery = drop["fulfillment_options"][1]
    assert delivery["cutoff"] < delivery["pickup_at"]
    assert delivery["delivery"]["origin"] is None  # nothing configured to quote from


def test_delivery_origin_defaults_to_the_event_address() -> None:
    drop = build_drop_with(delivery_catalog(), address="123 Main St, Springfield, NC 28799")
    assert drop["fulfillment_options"][1]["delivery"]["origin"] == (
        "123 Main St, Springfield, NC 28799"
    )


def test_delivery_marks_only_the_configured_units() -> None:
    drop = build_drop_with(delivery_catalog())
    units = {u["name"]: u for u in drop["items"][0]["units"]}
    assert units["each"]["fulfillment_types"] == ["pickup", "delivery"]


def test_without_delivery_units_units_stay_pickup_only() -> None:
    """No delivery config in the schedule: nothing becomes deliverable."""
    drop = build_drop_with(
        {"items": [entry("strudel", unit="each", price_cents=3000)]},
        schedule={"timezone": "America/New_York"},
    )
    units = {u["name"]: u for u in drop["items"][0]["units"]}
    assert units["each"]["fulfillment_types"] == ["pickup"]
    assert [o["type"] for o in drop["fulfillment_options"]] == ["pickup"]


def test_delivery_min_order_travels_with_the_option() -> None:
    drop = build_drop_with(delivery_catalog(min_order_cents=3000))
    assert drop["fulfillment_options"][1]["min_order_cents"] == 3000


def test_delivery_zone_fallback_travels_with_the_option() -> None:
    drop = build_drop_with(delivery_catalog(default_fee_cents=1000, fee_tiers=[["close", 500]]))
    delivery = drop["fulfillment_options"][1]["delivery"]
    assert delivery["fee_tiers"] == [["close", 500]]
    assert delivery["default_fee_cents"] == 1000


# ---------------------------------------------------------------------------
# per-event narrowing: the off-season event (whole/each, delivery only)
# ---------------------------------------------------------------------------


def build_event_drop(event: dict, catalog: dict, schedule: dict | None = None) -> dict:
    return seed_drops.build_drop(
        "2026-12-26-winter-delivery",
        event,
        date(2026, 12, 26),
        catalog,
        schedule=schedule
        or {"timezone": "America/New_York", "delivery": {"units": ["whole", "each"]}},
        cutoff_hours=48,
        timezone="America/New_York",
    )


OFFSEASON = {
    "slug": "winter-delivery",
    "label": "Winter Delivery",
    "address": "1 Corridor Rd",
    "window_start": "09:00",
    "window_end": "17:00",
    "delivery_only": True,
    "units": ["whole", "each"],
}

OFFSEASON_CATALOG = {
    "whole_multiplier": 9,
    "item_cap": 6,
    "items": [
        entry("cheesecake", unit="slice", price_cents=700, whole=True),
        entry("vanilla-sugar", unit="each", price_cents=600, whole=False),
        # slice-only: the recipe never chose a unit, so no whole exists to sell
        entry("guessed-slice", unit="slice", price_cents=600, whole=False),
    ],
}


def test_offseason_event_offers_whole_and_each_but_never_slice() -> None:
    drop = build_event_drop(OFFSEASON, OFFSEASON_CATALOG)
    by_slug = {i["slug"]: i for i in drop["items"]}
    assert [u["name"] for u in by_slug["cheesecake"]["units"]] == ["whole"]
    assert by_slug["cheesecake"]["units"][0]["price_cents"] == 6300
    assert [u["name"] for u in by_slug["vanilla-sugar"]["units"]] == ["each"]
    # a slice-only item has nothing sellable under a whole-only filter: it
    # drops out instead of advertising a unit the event never offered
    assert "guessed-slice" not in by_slug
    assert set(drop["capacity"]["item_caps"]) == set(by_slug)


def test_delivery_only_event_has_no_pickup_option() -> None:
    drop = build_event_drop(OFFSEASON, OFFSEASON_CATALOG)
    assert [o["type"] for o in drop["fulfillment_options"]] == ["delivery"]
    for item in drop["items"]:
        for unit in item["units"]:
            assert unit["fulfillment_types"] == ["delivery"]


def test_delivery_only_without_a_delivery_block_fails_loudly() -> None:
    with pytest.raises(ValueError, match="delivery_only"):
        build_event_drop(OFFSEASON, OFFSEASON_CATALOG, schedule={"timezone": "America/New_York"})


def test_event_items_allowlist_narrows_the_catalog() -> None:
    drop = build_event_drop({**OFFSEASON, "items": ["cheesecake"]}, OFFSEASON_CATALOG)
    assert [i["slug"] for i in drop["items"]] == ["cheesecake"]
