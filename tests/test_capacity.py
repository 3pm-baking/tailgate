"""Capacity engine tests — per-item caps, total cap, race-safety arithmetic."""

from __future__ import annotations

from tailgate.capacity import check_capacity, committed_units, release

from .conftest import make_drop, make_item, make_lines


class TestCommittedUnits:
    def test_sums_by_item(self) -> None:
        lines = make_lines(
            ("cheesecake", "slice", 2), ("cheesecake", "slice", 1), ("strudel", "whole", 1)
        )
        assert committed_units(lines) == {"cheesecake": 3, "strudel": 1}

    def test_empty(self) -> None:
        assert committed_units([]) == {}


class TestCheckCapacity:
    def test_ok_within_caps(self) -> None:
        drop = make_drop(item_caps={"cheesecake": 6})
        decision = check_capacity(drop, make_lines(("cheesecake", "slice", 2)), {"cheesecake": 3})
        assert decision.ok is True
        assert decision.reason == "ok"

    def test_item_cap_exceeded(self) -> None:
        drop = make_drop(item_caps={"cheesecake": 6})
        decision = check_capacity(drop, make_lines(("cheesecake", "slice", 2)), {"cheesecake": 5})
        assert decision.ok is False
        assert decision.reason == "item_cap"
        assert decision.item_slug == "cheesecake"
        assert decision.remaining == 1

    def test_total_cap_exceeded(self) -> None:
        items = (make_item("cheesecake"), make_item("strudel"))
        drop = make_drop(items=items, item_caps={"cheesecake": 10, "strudel": 10}, total_cap=5)
        lines = make_lines(("cheesecake", "slice", 3), ("strudel", "whole", 3))
        decision = check_capacity(drop, lines, {})
        assert decision.ok is False
        assert decision.reason == "total_cap"

    def test_total_cap_ok_within(self) -> None:
        drop = make_drop(item_caps={"cheesecake": 10}, total_cap=5)
        decision = check_capacity(drop, make_lines(("cheesecake", "slice", 5)), {})
        assert decision.ok is True

    def test_unknown_item_rejected(self) -> None:
        drop = make_drop(item_caps={})
        decision = check_capacity(drop, make_lines(("ghost", "slice", 1)), {})
        assert decision.ok is False
        assert decision.reason == "invalid_unit"

    def test_unknown_unit_rejected(self) -> None:
        drop = make_drop(item_caps={"cheesecake": 6})
        decision = check_capacity(drop, make_lines(("cheesecake", "half", 1)), {})
        assert decision.ok is False
        assert decision.reason == "invalid_unit"

    def test_zero_quantity_rejected(self) -> None:
        drop = make_drop(item_caps={"cheesecake": 6})
        decision = check_capacity(drop, make_lines(("cheesecake", "slice", 0)), {})
        assert decision.ok is False

    def test_items_without_caps_are_unlimited(self) -> None:
        drop = make_drop(items=(make_item("cheesecake"),), item_caps={})  # no caps at all
        decision = check_capacity(drop, make_lines(("cheesecake", "slice", 100)), {})
        assert decision.ok is True

    def test_exact_cap_boundary_ok(self) -> None:
        drop = make_drop(item_caps={"cheesecake": 6})
        decision = check_capacity(drop, make_lines(("cheesecake", "slice", 1)), {"cheesecake": 5})
        assert decision.ok is True


class TestRelease:
    def test_releases_units(self) -> None:
        committed = {"cheesecake": 5}
        out = release(make_lines(("cheesecake", "slice", 2)), committed)
        assert out == {"cheesecake": 3}

    def test_removes_entry_at_zero(self) -> None:
        committed = {"cheesecake": 2}
        out = release(make_lines(("cheesecake", "slice", 2)), committed)
        assert out == {}

    def test_does_not_mutate_input(self) -> None:
        committed = {"cheesecake": 5}
        release(make_lines(("cheesecake", "slice", 1)), committed)
        assert committed == {"cheesecake": 5}
