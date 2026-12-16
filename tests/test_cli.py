"""CLI tests — the operational surface an owner uses instead of the console.

These matter because the CLI is where someone looks when the console is not
handy, and a wrong answer there is acted on: deleting a real drop, or reading a
total that says $0.00.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, timedelta

import pytest

from tailgate.cli import main
from tailgate.models import Order, OrderLine, OrderStatus

from .conftest import NOW, make_drop


def make_order(
    order_id: str = "o1",
    drop_id: str = "d-open",
    *,
    status: OrderStatus = OrderStatus.PAID,
    contact: str = "jane@example.com",
    created_at=None,
    paid_at=None,
    qty: int = 2,
) -> Order:
    return Order(
        id=order_id,
        drop_id=drop_id,
        fulfillment_type="pickup",
        pickup_point_slug="downtown-market",
        lines=(
            OrderLine(
                item_slug="cheesecake", unit_name="slice", quantity=qty, unit_price_cents=600
            ),
        ),
        customer_name="J",
        customer_contact=contact,
        status=status,
        created_at=created_at,
        paid_at=paid_at,
    )


@pytest.fixture()
def db(tmp_path, storage):
    """A storage with one open drop, one closed, and two orders."""
    storage.upsert_drop(make_drop("d-open", pickup_cutoff=NOW + timedelta(days=3)))
    storage.upsert_drop(make_drop("d-closed", pickup_cutoff=NOW - timedelta(days=1)))
    storage.create_order(
        make_order(
            "o1",
            "d-open",
            created_at=NOW - timedelta(hours=5),
            paid_at=NOW - timedelta(hours=4),
        )
    )
    storage.create_order(
        make_order(
            "o2",
            "d-open",
            status=OrderStatus.PENDING,
            contact="+1 (828) 555-0199",
            created_at=NOW - timedelta(hours=2),
        )
    )
    return storage


@dataclass
class Result:
    code: int
    out: str  # stdout — data, tables
    err: str  # stderr — problems, refusals

    @property
    def both(self) -> str:
        return self.out + self.err


def run(storage, *args) -> Result:
    """Invoke the CLI against the same database file, as an operator would."""
    import io
    from contextlib import redirect_stderr, redirect_stdout

    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = main(["--db", str(storage.path), *args])
    return Result(code, out.getvalue(), err.getvalue())


class TestAvailability:
    def test_lists_open_drops_and_omits_closed(self, db) -> None:
        result = run(db, "availability")
        assert result.code == 0
        assert "d-open" in result.both
        assert "d-closed" not in result.out

    def test_reports_item_prices_and_remaining(self, db) -> None:
        result = run(db, "availability")
        assert result.code == 0
        assert "$6.00" in result.out  # slice price
        assert "$45.00" in result.out  # whole price

    def test_json_is_machine_readable(self, db) -> None:
        result = run(db, "availability", "--json")
        assert result.code == 0
        payload = json.loads(result.out)
        assert payload["drops"][0]["drop_id"] == "d-open"

    def test_json_agrees_with_the_table(self, db) -> None:
        """A script must not see closed drops the operator's screen hides."""
        result = run(db, "availability", "--json")
        payload = json.loads(result.out)
        assert "d-closed" not in result.out
        assert all(d["drop_id"] != "d-closed" for d in payload["drops"])

    def test_all_includes_closed_drops(self, db) -> None:
        result = run(db, "availability", "--all")
        assert result.code == 0
        assert "d-closed" in result.out
        assert "closed" in result.out


class TestDrops:
    def test_list_includes_closed_drops(self, db) -> None:
        result = run(db, "drops", "list")
        assert result.code == 0
        assert "d-closed" in result.out, "a closed drop still exists and may need deleting"

    def test_show_reports_capacity_and_committed(self, db) -> None:
        result = run(db, "drops", "show", "d-open")
        assert result.code == 0
        assert "cheesecake" in result.both
        assert "$6.00" in result.out

    def test_show_unknown_drop_exits_nonzero(self, db) -> None:
        result = run(db, "drops", "show", "nope")
        assert result.code == 1
        assert "No such drop" in result.both

    def test_delete_refuses_when_orders_exist(self, db) -> None:
        result = run(db, "drops", "delete", "d-open", "--write")
        assert result.code == 1
        assert "Refusing" in result.both
        assert db.get_drop("d-open") is not None

    def test_delete_requires_write_confirmation(self, db) -> None:
        result = run(db, "drops", "delete", "d-closed")
        assert result.code == 1
        assert "--write" in result.both
        assert db.get_drop("d-closed") is not None, "no --write must not delete"

    def test_delete_removes_an_unordered_drop(self, db) -> None:
        result = run(db, "drops", "delete", "d-closed", "--write")
        assert result.code == 0
        assert "Deleted" in result.both
        assert db.get_drop("d-closed") is None


class TestOrders:
    def test_list_shows_recent_first(self, db) -> None:
        result = run(db, "orders", "list")
        assert result.code == 0
        assert result.out.index("o2") < result.out.index("o1"), "newest first"

    def test_totals_are_computed_not_the_stored_zero(self, db) -> None:
        """Orders carry item totals in lines; `total_cents` is only populated by
        the create path, so a CLI reading that field reports $0.00 for every
        order restored from a backup."""
        result = run(db, "orders", "list")
        assert result.code == 0
        assert "$12.00" in result.out  # 2 x $6.00

    def test_contacts_are_masked(self, db) -> None:
        result = run(db, "orders", "list")
        assert result.code == 0
        assert "jane@example.com" not in result.out, "raw contact must never reach a terminal"
        assert "j***@example.com" in result.out
        # a phone contact keeps only its last two digits
        assert "***99" in result.out
        assert "555" not in result.out

    def test_filter_by_drop_and_status(self, db) -> None:
        result = run(db, "orders", "list", "--status", "pending")
        assert result.code == 0
        assert "o2" in result.out and "o1" not in result.out
        result = run(db, "orders", "list", "--drop", "d-closed")
        assert result.code == 0
        assert "(none)" in result.out

    def test_show_prints_a_timeline(self, db) -> None:
        result = run(db, "orders", "show", "o1")
        assert result.code == 0
        assert "created" in result.out and "paid" in result.out
        assert "$12.00" in result.out

    def test_show_unknown_ref_exits_nonzero(self, db) -> None:
        result = run(db, "orders", "show", "deadbeef")
        assert result.code == 1
        assert "No such order" in result.both


class TestLogs:
    def test_lists_lifecycle_events_newest_first(self, db) -> None:
        result = run(db, "logs", "--since", "48")
        assert result.code == 0
        assert "created" in result.out and "paid" in result.out
        assert result.out.index("o2") < result.out.index("o1")

    def test_excludes_events_outside_the_window(self, db) -> None:
        result = run(db, "logs", "--since", "1")
        assert result.code == 0
        assert "No order events" in result.both

    def test_masks_contacts(self, db) -> None:
        result = run(db, "logs", "--since", "48")
        assert "jane@example.com" not in result.both

    def test_json_carries_timestamps(self, db) -> None:
        result = run(db, "logs", "--since", "48", "--json")
        assert result.code == 0
        events = json.loads(result.out)
        assert events
        assert events[0]["at"]


class TestHealth:
    def test_requires_a_base_url(self, capsys) -> None:
        from contextlib import redirect_stderr

        with redirect_stderr(__import__("io").StringIO()):
            assert main(["health"]) == 2

    def test_reports_ok_against_a_live_shape(self, db, monkeypatch) -> None:
        payload = {
            "generated_at": NOW.isoformat(),
            "tax_percent": 2.0,
            "newsletter_enabled": False,
            "drops": [
                {
                    "drop_id": "2026-10-06-downtown-market",
                    "items": [],
                    "fulfillment_options": [
                        {
                            "type": "pickup",
                            "cutoff": (NOW + timedelta(days=2)).isoformat(),
                            "pickup_at": (NOW + timedelta(days=4)).isoformat(),
                            "status": "open",
                            "pickup_points": [],
                        }
                    ],
                }
            ],
        }
        _stub_urlopen(monkeypatch, payload)
        result = run(db, "health", "--base-url", "http://127.0.0.1:8010")
        assert result.code == 0
        assert "OK" in result.both
        assert "2.0" in result.both

    def test_flags_a_missing_contract_field(self, db, monkeypatch) -> None:
        """The silent failure this whole check exists for: a tailgate deploy
        that did not land leaves the site labelling a pre-tax sum 'Total'."""
        _stub_urlopen(monkeypatch, {"generated_at": NOW.isoformat(), "drops": []})
        result = run(db, "health", "--base-url", "http://127.0.0.1:8010")
        assert result.code == 1
        assert "tax_percent" in result.both
        assert "newsletter_enabled" in result.both

    def test_flags_no_open_drops(self, db, monkeypatch) -> None:
        _stub_urlopen(
            monkeypatch,
            {"tax_percent": 2.0, "newsletter_enabled": False, "drops": [], "generated_at": "x"},
        )
        result = run(db, "health", "--base-url", "http://127.0.0.1:8010")
        assert result.code == 1
        assert "no drops at all" in result.both

    def test_flags_all_closed_drops_as_not_orderable(self, db, monkeypatch) -> None:
        """2026-10-04 live incident: three real drops were listed, every one
        past its cutoff, customers saw no ordering, and health stayed green
        because it counted the listed rows as open."""
        payload = {
            "tax_percent": 2.0,
            "newsletter_enabled": False,
            "generated_at": "x",
            "drops": [
                {
                    "drop_id": "2026-10-06-downtown-market",
                    "items": [],
                    "fulfillment_options": [
                        {
                            "type": "pickup",
                            "cutoff": (NOW - timedelta(hours=24)).isoformat(),
                            "pickup_at": (NOW + timedelta(days=2)).isoformat(),
                            "status": "closed",
                            "pickup_points": [],
                        }
                    ],
                }
            ],
        }
        _stub_urlopen(monkeypatch, payload)
        result = run(db, "health", "--base-url", "http://127.0.0.1:8010")
        assert result.code == 1
        assert "all 1 drop(s) closed" in result.both

    def test_counts_only_open_drops(self, db, monkeypatch) -> None:
        payload = {
            "tax_percent": 2.0,
            "newsletter_enabled": False,
            "generated_at": "x",
            "drops": [
                {
                    "drop_id": "2026-10-06-downtown-market",
                    "items": [],
                    "fulfillment_options": [
                        {
                            "type": "pickup",
                            "cutoff": (NOW - timedelta(hours=24)).isoformat(),
                            "pickup_at": (NOW + timedelta(days=2)).isoformat(),
                            "status": "closed",
                            "pickup_points": [],
                        }
                    ],
                },
                {
                    "drop_id": "2026-10-13-downtown-market",
                    "items": [],
                    "fulfillment_options": [
                        {
                            "type": "pickup",
                            "cutoff": (NOW + timedelta(days=2)).isoformat(),
                            "pickup_at": (NOW + timedelta(days=4)).isoformat(),
                            "status": "open",
                            "pickup_points": [],
                        }
                    ],
                },
            ],
        }
        _stub_urlopen(monkeypatch, payload)
        result = run(db, "health", "--base-url", "http://127.0.0.1:8010")
        assert result.code == 0
        assert "1 orderable drop(s)" in result.both

    def test_flags_no_open_drop_within_the_window(self, db, monkeypatch) -> None:
        """Two months out is orderable in theory; the next market is not on
        the list, so a customer planning Tuesday cannot order at all."""
        payload = {
            "tax_percent": 2.0,
            "newsletter_enabled": False,
            "generated_at": "x",
            "drops": [
                {
                    "drop_id": "2026-12-22-downtown-market",
                    "items": [],
                    "fulfillment_options": [
                        {
                            "type": "pickup",
                            "cutoff": (NOW + timedelta(days=62)).isoformat(),
                            "pickup_at": (NOW + timedelta(days=64)).isoformat(),
                            "status": "open",
                            "pickup_points": [],
                        }
                    ],
                }
            ],
        }
        _stub_urlopen(monkeypatch, payload)
        result = run(db, "health", "--base-url", "http://127.0.0.1:8010")
        assert result.code == 1
        assert "within 15d" in result.both

    def test_site_check_passes_when_ordering_is_wired(self, db, monkeypatch) -> None:
        payload = {  # availability of the site's baked API base: one open drop
            "tax_percent": 2.0,
            "newsletter_enabled": False,
            "generated_at": "x",
            "drops": [
                {
                    "drop_id": "2026-10-13-downtown-market",
                    "items": [],
                    "fulfillment_options": [
                        {
                            "type": "pickup",
                            "cutoff": (NOW + timedelta(days=2)).isoformat(),
                            "pickup_at": (NOW + timedelta(days=4)).isoformat(),
                            "status": "open",
                            "pickup_points": [],
                        }
                    ],
                }
            ],
        }
        _stub_urlopen(
            monkeypatch,
            payload,
            {
                "https://www.example.com": (
                    '<script src="/preorder.js?v=1"></script>'
                    '<script>window.TAILGATE_API_BASE = "https://api.example.com"</script>'
                    '<div class="tg-add-group" data-tg-add-group data-slug="cake" hidden>'
                    "</div>"
                    "<script>const TAILGATE_MARKETS={}</script>"
                )
            },
        )
        result = run(
            db,
            "health",
            "--base-url",
            "http://127.0.0.1:8010",
            "--site-base-url",
            "https://www.example.com",
        )
        assert result.code == 0
        assert "site https://www.example.com wired" in result.both

    def test_site_check_fails_on_missing_add_groups(self, db, monkeypatch) -> None:
        _stub_urlopen(
            monkeypatch,
            {"tax_percent": 2.0, "newsletter_enabled": False, "generated_at": "x", "drops": []},
            {
                "https://www.example.com": (
                    '<script src="/preorder.js?v=1"></script>'
                    '<script>window.TAILGATE_API_BASE = "https://api.example.com"</script>'
                )
            },
        )
        result = run(
            db,
            "health",
            "--base-url",
            "http://127.0.0.1:8010",
            "--site-base-url",
            "https://www.example.com",
        )
        assert result.code == 1
        assert "data-tg-add-group" in result.both

    def test_site_check_fails_on_a_demo_build(self, db, monkeypatch) -> None:
        _stub_urlopen(
            monkeypatch,
            {"tax_percent": 2.0, "newsletter_enabled": False, "generated_at": "x", "drops": []},
            {
                "https://www.example.com/": (
                    '<script src="/preorder.js?v=1"></script>'
                    '<script>window.TAILGATE_API_BASE = "http://127.0.0.1:8901"</script>'
                    "<div data-tg-add-group></div>"
                ),
                "https://www.example.com/order-status/": (
                    "<script>window.TAILGATE_MARKETS = {};</script>"
                ),
            },
        )
        result = run(
            db,
            "health",
            "--base-url",
            "http://127.0.0.1:8010",
            "--site-base-url",
            "https://www.example.com",
        )
        assert result.code == 1
        assert "demo build" in result.both

    def test_flags_a_stray_drop(self, db, monkeypatch) -> None:
        """A drop seeded into production for testing is customer-visible."""
        _stub_urlopen(
            monkeypatch,
            {
                "tax_percent": 2.0,
                "newsletter_enabled": False,
                "generated_at": "x",
                "drops": [
                    {
                        "drop_id": "sandbox-test-1",
                        "items": [],
                        "fulfillment_options": [
                            {
                                "type": "pickup",
                                "cutoff": (NOW + timedelta(days=2)).isoformat(),
                                "pickup_at": (NOW + timedelta(days=3)).isoformat(),
                                "status": "open",
                                "pickup_points": [],
                            }
                        ],
                    }
                ],
            },
        )
        result = run(db, "health", "--base-url", "http://127.0.0.1:8010")
        assert result.code == 1
        assert "sandbox-test-1" in result.both

    def test_flags_a_below_floor_lead_time(self, db, monkeypatch) -> None:
        _stub_urlopen(
            monkeypatch,
            {
                "tax_percent": 2.0,
                "newsletter_enabled": False,
                "generated_at": "x",
                "drops": [
                    {
                        "drop_id": "2026-10-06-downtown-market",
                        "items": [],
                        "fulfillment_options": [
                            {
                                "type": "pickup",
                                "cutoff": (NOW + timedelta(hours=24)).isoformat(),
                                "pickup_at": (NOW + timedelta(hours=48)).isoformat(),
                                "status": "open",
                                "pickup_points": [],
                            }
                        ],
                    }
                ],
            },
        )
        result = run(db, "health", "--base-url", "http://127.0.0.1:8010")
        assert result.code == 1
        assert "between cutoff and pickup" in result.both

    def test_unreachable_service_is_a_failure(self, db, monkeypatch) -> None:
        def boom(*a, **k):
            raise OSError("connection refused")

        monkeypatch.setattr("urllib.request.urlopen", boom)
        result = run(db, "health", "--base-url", "http://127.0.0.1:8010")
        assert result.code == 1
        assert "unreachable" in result.both


def _stub_urlopen(monkeypatch, payload: dict, html_by_prefix: dict[str, str] | None = None) -> None:
    """Make urllib.request.urlopen return ``payload`` as JSON.

    ``html_by_prefix`` serves raw HTML for URLs starting with one of its keys —
    used to fake the static site pages the health check fetches.
    """
    import io

    class _Response(io.BytesIO):
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(request, timeout=None):
        url = getattr(request, "full_url", str(request)).split("?")[0]
        if html_by_prefix:
            for prefix, html in html_by_prefix.items():
                if url.startswith(prefix):
                    return _Response(html.encode())
        return _Response(json.dumps(payload).encode())

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)


class TestHealthSeason:
    """Zero open drops has two meanings: seeder failed (page someone) or the
    season simply has no scheduled dates (do not). The schedule file the
    seeder itself reads is the arbiter."""

    CLOSED_PAYLOAD = {
        "tax_percent": 2.0,
        "newsletter_enabled": False,
        "generated_at": "x",
        "drops": [
            {
                "drop_id": "2026-10-06-downtown-market",
                "items": [],
                "fulfillment_options": [
                    {
                        "type": "pickup",
                        "cutoff": (NOW - timedelta(hours=24)).isoformat(),
                        "pickup_at": (NOW + timedelta(days=2)).isoformat(),
                        "status": "closed",
                        "pickup_points": [],
                    }
                ],
            }
        ],
    }

    def _schedule_file(self, tmp_path, text: str):
        path = tmp_path / "schedule.yaml"
        path.write_text(text)
        return str(path)

    def test_off_season_passes_without_scheduled_dates(self, db, monkeypatch, tmp_path) -> None:
        _stub_urlopen(monkeypatch, dict(self.CLOSED_PAYLOAD))
        schedule = self._schedule_file(
            tmp_path,
            "events:\n- slug: old-market\n  start_date: '2026-01-01'\n  end_date: '2026-02-01'\n",
        )
        result = run(db, "health", "--base-url", "http://127.0.0.1:8010", "--schedule", schedule)
        assert result.code == 0
        assert "off-season" in result.both

    def test_zero_open_drops_fails_when_dates_are_scheduled(
        self, db, monkeypatch, tmp_path
    ) -> None:
        _stub_urlopen(monkeypatch, dict(self.CLOSED_PAYLOAD))
        future = date.today() + timedelta(days=3)
        schedule = self._schedule_file(
            tmp_path,
            "events:\n- slug: downtown-market\n"
            f"  start_date: '{future.isoformat()}'\n  end_date: '{future.isoformat()}'\n",
        )
        result = run(db, "health", "--base-url", "http://127.0.0.1:8010", "--schedule", schedule)
        assert result.code == 1
        assert "seed the schedule forward" in result.both

    def test_without_a_schedule_file_zero_open_drops_still_fails(self, db, monkeypatch) -> None:
        _stub_urlopen(monkeypatch, dict(self.CLOSED_PAYLOAD))
        result = run(db, "health", "--base-url", "http://127.0.0.1:8010")
        assert result.code == 1
        assert "seed the schedule forward" in result.both

    def test_unreadable_schedule_fails_loudly(self, db, monkeypatch, tmp_path) -> None:
        _stub_urlopen(monkeypatch, dict(self.CLOSED_PAYLOAD))
        result = run(
            db,
            "health",
            "--base-url",
            "http://127.0.0.1:8010",
            "--schedule",
            str(tmp_path / "missing.yaml"),
        )
        assert result.code == 1
        assert "unreadable" in result.both

    def test_no_drops_at_all_still_reported_with_schedule(self, db, monkeypatch, tmp_path) -> None:
        """A schedule with upcoming dates does not soften 'no drops at all'."""
        _stub_urlopen(
            monkeypatch,
            {"tax_percent": 2.0, "newsletter_enabled": False, "generated_at": "x", "drops": []},
        )
        future = date.today() + timedelta(days=3)
        schedule = self._schedule_file(
            tmp_path,
            "events:\n- slug: downtown-market\n"
            f"  start_date: '{future.isoformat()}'\n  end_date: '{future.isoformat()}'\n",
        )
        result = run(db, "health", "--base-url", "http://127.0.0.1:8010", "--schedule", schedule)
        assert result.code == 1
        assert "no drops at all" in result.both


class TestHealthDarkWindows:
    """A dark window is an intentional schedule break: the orderable-window
    check must not page through one (issue #197, Dec 2026 registry gap),
    while every other check stays unconditional."""

    FAR_OPEN_PAYLOAD = {
        "tax_percent": 2.0,
        "newsletter_enabled": False,
        "generated_at": "x",
        "drops": [
            {
                "drop_id": "2026-12-22-downtown-market",
                "items": [],
                "fulfillment_options": [
                    {
                        "type": "pickup",
                        "cutoff": (NOW + timedelta(days=62)).isoformat(),
                        "pickup_at": (NOW + timedelta(days=64)).isoformat(),
                        "status": "open",
                        "pickup_points": [],
                    }
                ],
            }
        ],
    }

    def _schedule_file(self, tmp_path, text: str):
        path = tmp_path / "schedule.yaml"
        path.write_text(text)
        return str(path)

    def _dark_window_text(self) -> str:
        today = date.today()
        return (
            "events:\n"
            "- slug: downtown-market\n"
            "  start_date: '2026-01-01'\n"
            "  end_date: '2027-01-01'\n"
            "  dark_windows:\n"
            f"  - ['{today.isoformat()}', '{(today + timedelta(days=14)).isoformat()}']\n"
        )

    def test_dark_window_suppresses_the_orderable_window_problem(
        self, db, monkeypatch, tmp_path
    ) -> None:
        """Today sits inside a planned break: an open drop 60+ days out is
        expected, not a page."""
        _stub_urlopen(monkeypatch, dict(self.FAR_OPEN_PAYLOAD))
        schedule = self._schedule_file(tmp_path, self._dark_window_text())
        result = run(db, "health", "--base-url", "http://127.0.0.1:8010", "--schedule", schedule)
        assert result.code == 0
        assert "within 15d" not in result.both

    def test_without_a_covering_window_the_problem_still_fires(
        self, db, monkeypatch, tmp_path
    ) -> None:
        _stub_urlopen(monkeypatch, dict(self.FAR_OPEN_PAYLOAD))
        schedule = self._schedule_file(
            tmp_path,
            "events:\n"
            "- slug: downtown-market\n"
            "  start_date: '2026-01-01'\n"
            "  end_date: '2027-01-01'\n",
        )
        result = run(db, "health", "--base-url", "http://127.0.0.1:8010", "--schedule", schedule)
        assert result.code == 1
        assert "within 15d" in result.both

    def test_zero_open_drops_still_fires_inside_a_dark_window(
        self, db, monkeypatch, tmp_path
    ) -> None:
        """Dark windows only excuse the orderable-window check; a drop
        outage during a planned break is still an outage."""
        _stub_urlopen(monkeypatch, dict(TestHealthSeason.CLOSED_PAYLOAD))
        schedule = self._schedule_file(tmp_path, self._dark_window_text())
        result = run(db, "health", "--base-url", "http://127.0.0.1:8010", "--schedule", schedule)
        assert result.code == 1
        assert "seed the schedule forward" in result.both

    def test_malformed_dark_window_fails_loudly(self, db, monkeypatch, tmp_path) -> None:
        _stub_urlopen(monkeypatch, dict(self.FAR_OPEN_PAYLOAD))
        schedule = self._schedule_file(
            tmp_path,
            "events:\n"
            "- slug: downtown-market\n"
            "  start_date: '2026-01-01'\n"
            "  end_date: '2027-01-01'\n"
            "  dark_windows: [[not-a-date, '2027-01-01']]\n",
        )
        result = run(db, "health", "--base-url", "http://127.0.0.1:8010", "--schedule", schedule)
        assert result.code == 1
        assert "unreadable" in result.both
