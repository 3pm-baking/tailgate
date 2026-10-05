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
    "slug": "west-asheville",
    "label": "West Asheville Tailgate Market",
    "window_start": "15:30",
    "window_end": "18:30",
}


def build(entry: dict, *, whole_multiplier: int = 9):
    catalog = {"items": [entry], "item_cap": 6, "total_cap": 100}
    if whole_multiplier:
        catalog["whole_multiplier"] = whole_multiplier
    drop = seed_drops.build_drop(
        "2026-10-13-west-asheville",
        EVENT,
        date(2026, 10, 13),
        catalog,
        cutoff_hours=48,
        timezone="America/New_York",
    )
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
        "2026-10-13-west-asheville",
        EVENT,
        date(2026, 10, 13),
        {"items": [entry("x", unit="each", price_cents=100)], "item_cap": 6},
        cutoff_hours=cutoff_hours,
        timezone="America/New_York",
    )
    pickup = drop["fulfillment_options"][0]
    assert pickup["cutoff"] < pickup["pickup_at"]
    assert pickup["pickup_at"].startswith("2026-10-13T15:30")
