"""Schedule helper tests: dark windows and date expansion.

Dark windows matter because ``tailgate health``'s orderable-window check
would otherwise page through an intentional schedule break (issue #197):
a registry gap wider than the horizon is not an outage.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from tailgate.schedule import in_dark_window, parse_dark_windows, upcoming_dates


def write_schedule(tmp_path, text: str):
    path = tmp_path / "schedule.yaml"
    path.write_text(text)
    return path


class TestDarkWindows:
    def test_today_inside_a_window_is_dark(self, tmp_path) -> None:
        today = date.today()
        end = (today + timedelta(days=10)).isoformat()
        schedule = write_schedule(
            tmp_path,
            "events:\n"
            "- slug: downtown-market\n"
            "  start_date: 2026-01-01\n"
            "  end_date: 2027-01-01\n"
            f"  dark_windows: [['{today.isoformat()}', '{end}']]\n",
        )
        assert in_dark_window(schedule, today) is True

    def test_window_boundaries_are_inclusive(self, tmp_path) -> None:
        today = date.today()
        schedule = write_schedule(
            tmp_path,
            "events:\n"
            "- slug: downtown-market\n"
            "  start_date: 2026-01-01\n"
            "  end_date: 2027-01-01\n"
            f"  dark_windows: [['{today.isoformat()}', '{today.isoformat()}']]\n",
        )
        assert in_dark_window(schedule, today) is True
        assert in_dark_window(schedule, today - timedelta(days=1)) is False
        assert in_dark_window(schedule, today + timedelta(days=1)) is False

    def test_no_covering_window_is_not_dark(self, tmp_path) -> None:
        today = date.today()
        schedule = write_schedule(
            tmp_path,
            "events:\n"
            "- slug: downtown-market\n"
            "  start_date: 2026-01-01\n"
            "  end_date: 2027-01-01\n"
            f"  dark_windows: [['{today.isoformat()}', '{today.isoformat()}']]\n",
        )
        assert in_dark_window(schedule, today + timedelta(days=2)) is False

    def test_schedule_without_dark_windows_is_never_dark(self, tmp_path) -> None:
        schedule = write_schedule(
            tmp_path,
            "events:\n- slug: downtown-market\n  start_date: 2026-01-01\n  end_date: 2027-01-01\n",
        )
        assert in_dark_window(schedule, date.today()) is False

    def test_unquoted_yaml_dates_parse(self, tmp_path) -> None:
        """YAML reads ``2026-12-09`` as a date object, not a string."""
        schedule = write_schedule(
            tmp_path,
            "events:\n"
            "- slug: downtown-market\n"
            "  start_date: 2026-01-01\n"
            "  end_date: 2027-01-01\n"
            "  dark_windows: [[2026-12-09, 2026-12-20]]\n",
        )
        assert in_dark_window(schedule, date(2026, 12, 15)) is True
        assert in_dark_window(schedule, date(2026, 12, 21)) is False

    def test_malformed_date_raises_even_behind_a_match(self, tmp_path) -> None:
        """A bad window must fail loudly, not hide behind an earlier match."""
        schedule = write_schedule(
            tmp_path,
            "events:\n"
            "- slug: downtown-market\n"
            "  start_date: 2026-01-01\n"
            "  end_date: 2027-01-01\n"
            "  dark_windows: [[2026-01-01, 2027-01-01], [not-a-date, 2027-01-01]]\n",
        )
        with pytest.raises(ValueError):
            parse_dark_windows(schedule)

    def test_reversed_window_raises(self, tmp_path) -> None:
        """A syntactically valid but reversed window must fail loudly."""
        schedule = write_schedule(
            tmp_path,
            "events:\n"
            "- slug: downtown-market\n"
            "  start_date: 2026-01-01\n"
            "  end_date: 2027-01-01\n"
            "  dark_windows: [[2026-12-20, 2026-12-09]]\n",
        )
        with pytest.raises(ValueError, match="reversed"):
            parse_dark_windows(schedule)

    def test_dark_windows_across_events_all_parse(self, tmp_path) -> None:
        """Only the second event carries dark_windows; both events still parse."""
        schedule = write_schedule(
            tmp_path,
            "events:\n"
            "- slug: downtown-market\n"
            "  start_date: 2026-01-01\n"
            "  end_date: 2027-01-01\n"
            "- slug: west-end-market\n"
            "  start_date: 2026-01-01\n"
            "  end_date: 2027-01-01\n"
            "  dark_windows: [[2026-12-09, 2026-12-20]]\n",
        )
        assert parse_dark_windows(schedule) == [(date(2026, 12, 9), date(2026, 12, 20))]

    def test_missing_file_raises(self, tmp_path) -> None:
        with pytest.raises(OSError):
            parse_dark_windows(tmp_path / "missing.yaml")


class TestUpcomingDatesRegression:
    """The helpers share the same file; expansion must still work."""

    def test_event_dates_still_expand(self, tmp_path) -> None:
        schedule = write_schedule(
            tmp_path,
            "events:\n- slug: downtown-market\n  start_date: 2026-12-01\n  end_date: 2026-12-31\n",
        )
        dates = upcoming_dates(schedule, date(2026, 12, 1), date(2026, 12, 31))
        assert date(2026, 12, 1) in dates
