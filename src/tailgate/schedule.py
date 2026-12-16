"""Event-date expansion shared by the drop seeder and the health check.

One implementation of "which dates does this schedule produce": the seeder
turns them into drops, and ``health`` uses the same expansion to tell a real
outage (dates are scheduled but nothing is orderable) from the quiet season
(no scheduled dates at all), so the store's off-months do not page anyone.
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import yaml


def parse_dark_windows(schedule_file: Path) -> list[tuple[date, date]]:
    """Every event's ``dark_windows`` (inclusive ISO date pairs), validated.

    Parses all windows up front, so a malformed one (a bad date string) fails
    loudly instead of silently reading as "not dark" behind an earlier match.
    """
    raw = yaml.safe_load(schedule_file.read_text(encoding="utf-8")) or {}
    windows = []
    for event in raw.get("events") or []:
        for window in event.get("dark_windows") or []:
            start = date.fromisoformat(str(window[0]))
            end = date.fromisoformat(str(window[1]))
            if start > end:
                raise ValueError(
                    f"dark window reversed: start {start} is after end {end}"
                    " (the window would silently never match)"
                )
            windows.append((start, end))
    return windows


def in_dark_window(schedule_file: Path, now: date) -> bool:
    """True when ``now`` falls inside an event's dark_windows break.

    Dark windows are intentional schedule breaks (cutoff-to-pickup, both ends
    inclusive): ``health`` skips its orderable-window page for them, but no
    other check. Raises whatever the file read or parse raises.
    """
    return any(start <= now <= end for start, end in parse_dark_windows(schedule_file))


def event_dates(event: dict, within: date) -> list[date]:
    """Event dates on or after `within`, honoring frequency/exclude/extra."""
    start = date.fromisoformat(str(event["start_date"]))
    end = date.fromisoformat(str(event["end_date"]))
    interval = int(event.get("frequency", {}).get("interval_weeks", 1))
    offset = int(event.get("frequency", {}).get("offset_weeks", 0))
    excluded = {date.fromisoformat(str(d)) for d in event.get("exclude_dates", [])}
    extra = sorted(date.fromisoformat(str(d)) for d in event.get("extra_dates", []))

    anchor = start + timedelta(weeks=offset)
    dates = []
    d = anchor
    while d <= end:
        if d >= within and d not in excluded:
            dates.append(d)
        d += timedelta(weeks=interval)
    dates.extend(e for e in extra if e >= within and e not in excluded)
    return sorted(set(dates))


def upcoming_dates(schedule_file: Path, within: date, horizon: date) -> list[date]:
    """Every event date in [within, horizon] across a schedule file's events.

    Raises whatever the file read or parse raises: a caller that cannot read
    its own schedule must not silently conclude "off-season".
    """
    raw = yaml.safe_load(schedule_file.read_text(encoding="utf-8")) or {}
    dates = []
    for event in raw.get("events") or []:
        dates.extend(d for d in event_dates(event, within) if d <= horizon)
    return sorted(set(dates))
