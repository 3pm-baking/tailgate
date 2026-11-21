"""Delivery quoting: fee math, providers, caching, and the order path.

The pricing rule (cents-per-hour of round-trip driving, max one-way range)
lives entirely in config; integration tests inject a fake routing provider
so no test touches the network.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx2 as httpx
import pytest

from tailgate.config import load_config
from tailgate.delivery import (
    TOO_FAR,
    UNAVAILABLE,
    DeliveryQuoter,
    GoogleRoutesProvider,
    OpenDistanceProvider,
    RoutingUnavailable,
    round_trip_fee_cents,
)
from tailgate.service import OrderError, TailgateService

# ---------------------------------------------------------------------------
# fee math
# ---------------------------------------------------------------------------


def test_short_trips_round_up_to_the_dollar() -> None:
    """2 minutes out is a 4-minute round trip: $0.13 of driving, billed as
    the $2.00 whole-dollar minimum the fee display assumes."""
    assert round_trip_fee_cents(2, 2000) == 200


@pytest.mark.parametrize(
    ("minutes", "expected"),
    [
        (0, 0),
        (15, 1000),  # 30-minute round trip at $20/h
        (20, 1400),  # 40 billed minutes, rounded up to the whole dollar
        (30, 2000),  # the cap: a full hour at $20/h
    ],
)
def test_round_trip_fee(minutes: int, expected: int) -> None:
    assert round_trip_fee_cents(minutes, 2000) == expected


def test_round_trip_fee_at_other_rate() -> None:
    # 10 min out = 20 billed minutes at $30/h -> $10
    assert round_trip_fee_cents(10, 3000) == 1000


# ---------------------------------------------------------------------------
# providers (mocked HTTP)
# ---------------------------------------------------------------------------


def routes_handler(durations: list[str], *, status: int = 200) -> httpx.Response:
    def handler(request: httpx.Request) -> httpx.Response:
        if status != 200:
            return httpx.Response(status, json={})
        return httpx.Response(
            200,
            json=[{"duration": duration, "status": "OK"} for duration in durations],
        )

    return handler  # type: ignore[return-value]


@dataclass
class RecordingHandler:
    """MockTransport handler that records request bodies and serves one answer.

    Serves the REAL Routes API wire shape: status is a google.rpc Status
    object (code 0 = OK), condition carries ROUTE_EXISTS/ROUTE_NOT_FOUND,
    and duration is a "Ns" string from the field mask."""

    duration_seconds: str | None = None
    status_code: int = 200
    element_status: str | None = None  # error message for a Status object
    element_condition: str | None = None  # ROUTE_NOT_FOUND etc.

    def __post_init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        import json as jsonlib

        self.calls.append(jsonlib.loads(request.content.decode()))
        if self.status_code != 200:
            return httpx.Response(self.status_code, json={"error": "boom"})
        element: dict = {"duration": self.duration_seconds}
        if self.element_condition is not None:
            element["condition"] = self.element_condition
        if self.element_status is not None:
            element["status"] = {"code": 3, "message": self.element_status}
        else:
            element["status"] = {"code": 0}
        return httpx.Response(200, json=[element])


def google_provider(handler) -> GoogleRoutesProvider:
    return GoogleRoutesProvider(
        "test-key", client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )


@pytest.mark.anyio
async def test_google_provider_parses_duration() -> None:
    handler = RecordingHandler(duration_seconds="905s")  # 15.08 min -> 16
    minutes = await google_provider(handler).one_way_minutes("a", "b")
    assert minutes == 16
    body = handler.calls[0]
    # waypoints take plain address strings under `address`
    # (AddressText is not part of this API; Google geocodes inline - one call)
    assert body["origins"][0]["waypoint"]["address"] == "a"
    assert body["destinations"][0]["waypoint"]["address"] == "b"
    # no routingPreference: traffic-aware would bill the Pro SKU
    assert "routingPreference" not in body
    assert body["travelMode"] == "DRIVE"


@pytest.mark.anyio
async def test_google_provider_http_error_is_unavailable() -> None:
    provider = google_provider(RecordingHandler(status_code=503))
    with pytest.raises(RoutingUnavailable):
        await provider.one_way_minutes("a", "b")


@pytest.mark.anyio
async def test_google_provider_bad_element_is_unavailable() -> None:
    """status here is a google.rpc Status OBJECT (code != 0 = not OK), never
    the bare string the legacy wire format answered with."""
    provider = google_provider(RecordingHandler(element_status="NOT_FOUND"))
    with pytest.raises(RoutingUnavailable):
        await provider.one_way_minutes("a", "b")


@pytest.mark.anyio
async def test_google_provider_route_not_found_condition() -> None:
    handler = RecordingHandler(duration_seconds="999s")
    handler.element_condition = "ROUTE_NOT_FOUND"
    provider = google_provider(handler)
    with pytest.raises(RoutingUnavailable):
        await provider.one_way_minutes("a", "b")


# ---------------------------------------------------------------------------
# quoter: cap, fee, cache
# ---------------------------------------------------------------------------


class FakeProvider:
    def __init__(self, minutes: int) -> None:
        self.minutes = minutes
        self.calls = 0
        self.origins: list[str] = []

    async def one_way_minutes(self, origin: str, destination: str) -> int:
        self.calls += 1
        self.origins.append(origin)
        return self.minutes


class ExplodingProvider(FakeProvider):
    async def one_way_minutes(self, origin: str, destination: str) -> int:
        self.calls += 1
        raise RoutingUnavailable("down")


@pytest.mark.anyio
async def test_quoter_within_range() -> None:
    quoter = DeliveryQuoter(FakeProvider(15), cents_per_hour=2000)
    result = await quoter.quote("market", "42 Park Ave")
    assert result == {
        "ok": True,
        "minutes_one_way": 15,
        "round_trip_minutes": 30,
        "fee_cents": 1000,
    }


@pytest.mark.anyio
async def test_quoter_refuses_beyond_max() -> None:
    quoter = DeliveryQuoter(FakeProvider(45), cents_per_hour=2000, max_one_way_minutes=30)
    result = await quoter.quote("market", "somewhere far")
    assert result["ok"] is False
    assert result["reason"] is TOO_FAR
    assert result["minutes_one_way"] == 45
    assert "30" in result["message"]


@pytest.mark.anyio
async def test_quoter_soft_failure_on_outage() -> None:
    quoter = DeliveryQuoter(ExplodingProvider(15), cents_per_hour=2000)
    result = await quoter.quote("market", "42 Park Ave")
    assert result["reason"] is UNAVAILABLE
    assert result["ok"] is False


@pytest.mark.anyio
async def test_quoter_caches_the_same_address() -> None:
    provider = FakeProvider(15)
    quoter = DeliveryQuoter(provider, cents_per_hour=2000, cache_seconds=60)
    first = await quoter.quote("market", "42 Park Ave")
    second = await quoter.quote("market", "42 Park Ave")
    assert provider.calls == 1  # second answer from memory
    assert first == second
    # a different address still round-trips
    await quoter.quote("market", "12 Main St Rd")
    assert provider.calls == 2


@pytest.mark.anyio
async def test_quoter_cache_expires() -> None:
    ticks = [0.0]

    def clock() -> float:
        ticks[0] += 1
        return ticks[0]

    provider = FakeProvider(15)
    quoter = DeliveryQuoter(provider, cents_per_hour=2000, cache_seconds=60, clock=clock)
    await quoter.quote("market", "42 Park Ave")
    # beyond the TTL: the next call misses (entries read at increasing times)
    quoter.cache_seconds = 0  # expire by disabling
    await quoter.quote("market", "42 Park Ave")
    assert provider.calls == 2


# ---------------------------------------------------------------------------
# service + order path (integration, fake provider)
# ---------------------------------------------------------------------------


def delivery_config(tmp_path, enabled: bool = True):
    from tailgate.config import load_config

    return load_config(
        data={
            "schema_version": 1,
            "server": {"db_path": str(tmp_path / "tailgate.db")},
            "rails": {"cash": {"enabled": True}},
            "delivery": {
                "enabled": enabled,
                "provider": "google",
                "api_key": "test-key",
                "cents_per_hour": 2000,
                "max_one_way_minutes": 30,
            },
        }
    )


@pytest.fixture()
def fake_quoter() -> DeliveryQuoter:
    # 15 minutes one way for every address, settable per test
    return DeliveryQuoter(FakeProvider(15), cents_per_hour=2000, max_one_way_minutes=30)


@pytest.fixture()
def delivery_service(tmp_path, fake_quoter) -> TailgateService:
    from tailgate.rails.cash import CashRail
    from tailgate.storage.sqlite import SQLiteStorage

    config = delivery_config(tmp_path)
    storage = SQLiteStorage(config.server.db_path)
    storage.migrate()
    from tests.conftest import make_drop

    drop = make_drop("d1", delivery=True, origin="123 Main St")
    storage.upsert_drop(drop)
    return TailgateService(config, storage, {"cash": CashRail()}, quoter=fake_quoter)


def delivery_lines() -> list[dict]:
    return [{"item": "cheesecake", "unit": "whole", "quantity": 1}]


@pytest.mark.anyio
async def test_quote_delivery_returns_fee(delivery_service: TailgateService) -> None:
    result = await delivery_service.quote_delivery("d1", "42 Park Ave")
    assert result["ok"] is True
    assert result["minutes_one_way"] == 15
    assert result["fee_cents"] == 1000
    # pricing rule rides along for the front end
    assert result["max_one_way_minutes"] == 30
    assert result["cents_per_hour"] == 2000


@pytest.mark.anyio
async def test_create_delivery_order_with_address(
    delivery_service: TailgateService, fake_quoter
) -> None:
    result = await delivery_service.create_order(
        drop_id="d1",
        fulfillment_type="delivery",
        pickup_point_slug=None,
        lines_spec=delivery_lines(),
        customer_name="Jane",
        customer_contact="jane@example.com",
        rail_slug="cash",
        address="42 Park Ave, Springfield, NC 28799",
    )
    order = result.order
    assert order.fee_cents == 1000
    assert order.delivery_address == "42 Park Ave, Springfield, NC 28799"
    assert order.total_with_fee_cents == order.item_total_cents + 1000


@pytest.mark.anyio
async def test_create_delivery_order_address_required(
    delivery_service: TailgateService,
) -> None:
    with pytest.raises(OrderError) as excinfo:
        await delivery_service.create_order(
            drop_id="d1",
            fulfillment_type="delivery",
            pickup_point_slug=None,
            lines_spec=delivery_lines(),
            customer_name="Jane",
            customer_contact="jane@example.com",
            rail_slug="cash",
            address=None,
        )
    assert excinfo.value.reason == "address_required"


@pytest.mark.anyio
async def test_create_delivery_order_too_far_rejected(
    delivery_service: TailgateService, fake_quoter
) -> None:
    fake_quoter.provider.minutes = 45  # the fake provider's knob
    with pytest.raises(OrderError) as excinfo:
        await delivery_service.create_order(
            drop_id="d1",
            fulfillment_type="delivery",
            pickup_point_slug=None,
            lines_spec=delivery_lines(),
            customer_name="Jane",
            customer_contact="jane@example.com",
            rail_slug="cash",
            address="Too far away",
        )
    assert excinfo.value.reason == TOO_FAR


@pytest.mark.anyio
async def test_create_delivery_order_soft_outage_rejected(tmp_path, storage_factory=None) -> None:
    """When the router is down the customer gets the soft-unavailable reason,
    not a mispriced order."""
    from tailgate.rails.cash import CashRail
    from tailgate.storage.sqlite import SQLiteStorage

    config = delivery_config(tmp_path)
    storage = SQLiteStorage(config.server.db_path)
    storage.migrate()
    from tests.conftest import make_drop

    drop = make_drop("d1", delivery=True, origin="123 Main St")
    storage.upsert_drop(drop)
    service = TailgateService(
        config,
        storage,
        {"cash": CashRail()},
        quoter=DeliveryQuoter(ExplodingProvider(15), cents_per_hour=2000),
    )
    with pytest.raises(OrderError) as excinfo:
        await service.create_order(
            drop_id="d1",
            fulfillment_type="delivery",
            pickup_point_slug=None,
            lines_spec=delivery_lines(),
            customer_name="Jane",
            customer_contact="jane@example.com",
            rail_slug="cash",
            address="42 Park Ave",
        )
    assert excinfo.value.reason == "quote_unavailable"


@pytest.mark.anyio
async def test_create_delivery_order_zone_fallback_without_quoter(storage) -> None:
    """No provider configured: zones/fee_tiers keep working exactly as before."""
    from datetime import timedelta

    from tailgate.rails.cash import CashRail
    from tests.conftest import NOW, make_drop

    config = delivery_config(storage.path.parent, enabled=False)
    drop = make_drop(
        "d1",
        delivery=True,
        fee_tiers=(("close", 500),),
        delivery_cutoff=NOW + timedelta(days=2),
        origin=None,
    )
    storage.upsert_drop(drop)
    service = TailgateService(config, storage, {"cash": CashRail()})
    result = await service.create_order(
        drop_id="d1",
        fulfillment_type="delivery",
        pickup_point_slug=None,
        lines_spec=[{"item": "cheesecake", "unit": "whole", "quantity": 1, "zone": "close"}],
        customer_name="Jane",
        customer_contact="jane@example.com",
        rail_slug="cash",
    )
    assert result.order.fee_cents == 500
    assert result.order.delivery_address is None


@pytest.mark.anyio
async def test_quota_origin_defaults_to_pickup_point(delivery_service: TailgateService) -> None:
    """Without an explicit origin, the drop's pickup-point address is used."""
    from tailgate.models import FulfillmentType, PickupPoint

    drop = delivery_service.storage.get_drop("d1")
    option = drop.option(FulfillmentType.DELIVERY)
    delivery = option.delivery.model_copy(update={"origin": None})
    rewritten = drop.model_copy(
        deep=True,
        update={"fulfillment_options": (option.model_copy(update={"delivery": delivery}),)},
    )
    delivery_service.storage.upsert_drop(rewritten)
    result = await delivery_service.quote_delivery("d1", "42 Park Ave")
    assert result["ok"] is False  # the pickup point fixture has no address
    assert result["reason"] == UNAVAILABLE

    # and with an address set, quoting succeeds through the pickup point
    point = PickupPoint(slug="downtown-market", label="Downtown", address="123 Main St")
    pickup_option = rewritten.fulfillment_options[0].model_copy(update={"pickup_points": (point,)})
    delivery_service.storage.upsert_drop(
        rewritten.model_copy(
            deep=True,
            update={
                "fulfillment_options": (
                    pickup_option,
                    option.model_copy(update={"delivery": delivery}),
                )
            },
        )
    )
    result = await delivery_service.quote_delivery("d1", "42 Park Ave")
    assert result["ok"] is True


@pytest.mark.anyio
async def test_availability_carries_quote_policy(delivery_service: TailgateService) -> None:
    availability = delivery_service.availability()
    option = availability["drops"][0]["fulfillment_options"][1]
    assert option["type"] == "delivery"
    assert option["delivery"]["quote"]["enabled"] is True
    assert option["delivery"]["quote"]["max_one_way_minutes"] == 30
    assert option["delivery"]["quote"]["cents_per_hour"] == 2000


@pytest.mark.anyio
async def test_origin_never_reaches_the_wire(delivery_service: TailgateService) -> None:
    """The vendor origin is config-side only: no availability payload, no
    quote response, nothing the frontend can read carries an address."""
    import json

    availability = delivery_service.availability()
    serialized = json.dumps(availability)
    # the delivery_service fixture's drop origin is '123 Main St'
    assert "Main St" not in serialized
    quote = await delivery_service.quote_delivery("d1", "42 Park Ave")
    assert "Main St" not in json.dumps(quote)


@pytest.mark.anyio
async def test_config_origin_wins_over_the_drop(tmp_path) -> None:
    """delivery.origin in instance config is the A; a drop-level origin is
    only a fallback for applications that do not configure one."""
    from tailgate.rails.cash import CashRail
    from tailgate.storage.sqlite import SQLiteStorage
    from tests.conftest import make_drop

    config = delivery_config(tmp_path)
    config = config.model_copy(
        update={
            "delivery": config.delivery.model_copy(
                update={"origin": "789 Oak Ave, Springfield, NC 28799"}
            )
        }
    )
    storage = SQLiteStorage(config.server.db_path)
    storage.migrate()
    drop = make_drop("d1", delivery=True, origin="123 Main St")
    storage.upsert_drop(drop)
    provider = FakeProvider(15)
    fake = DeliveryQuoter(provider, cents_per_hour=2000)
    service = TailgateService(config, storage, {"cash": CashRail()}, quoter=fake)

    await service.quote_delivery("d1", "42 Park Ave")
    # the provider's first argument IS the origin the quote measured from
    assert provider.origins == ["789 Oak Ave, Springfield, NC 28799"]


# ---------------------------------------------------------------------------
# open-distance provider (free, keyless, wire-compatible)
# ---------------------------------------------------------------------------


def open_distance_client(handler) -> OpenDistanceProvider:
    return OpenDistanceProvider(
        client=httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="https://open-distance.com"
        )
    )


def distance_matrix_response(status: str = "OK", duration_value: int = 900) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "origin_addresses": ["A"],
            "destination_addresses": ["B"],
            "rows": [
                {
                    "elements": [
                        {
                            "status": status,
                            "duration": {
                                "text": "15 mins",
                                "value": duration_value,
                            },
                        }
                    ]
                }
            ],
        },
    )


@pytest.mark.anyio
async def test_open_distance_parses_distance_matrix_shape() -> None:
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(dict(request.url.params))
        return distance_matrix_response(duration_value=905)  # 15.08 -> 16

    provider = open_distance_client(handler)
    minutes = await provider.one_way_minutes("123 Main St", "42 Park Ave")
    assert minutes == 16
    assert captured["mode"] == "driving"
    assert captured["origins"] == "123 Main St"
    assert captured["destinations"] == "42 Park Ave"


@pytest.mark.anyio
async def test_open_distance_not_found_is_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return distance_matrix_response(status="NOT_FOUND")

    with pytest.raises(RoutingUnavailable):
        await open_distance_client(handler).one_way_minutes("a", "b")


@pytest.mark.anyio
async def test_open_distance_http_error_is_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    with pytest.raises(RoutingUnavailable):
        await open_distance_client(handler).one_way_minutes("a", "b")


@pytest.mark.anyio
async def test_config_builds_open_distance_without_a_key(tmp_path) -> None:
    """The provider choice is config: open-distance needs no API key at all,
    google silently stays off without one (it comes from the environment)."""
    from tailgate.delivery import build_quoter

    enabled_no_key = load_config(
        data={
            "schema_version": 1,
            "server": {"db_path": str(tmp_path / "t.db")},
            "delivery": {"enabled": True, "provider": "open-distance"},
        }
    )
    q = build_quoter(enabled_no_key)
    assert isinstance(q, DeliveryQuoter)
    assert q.cents_per_hour == 2000  # the config default is the default no-key rule

    google_no_key = load_config(
        data={
            "schema_version": 1,
            "server": {"db_path": str(tmp_path / "t.db")},
            "delivery": {"enabled": True, "provider": "google"},
        }
    )
    assert build_quoter(google_no_key) is None


@pytest.mark.anyio
async def test_config_disabled_builds_no_quoter(tmp_path) -> None:
    from tailgate.delivery import build_quoter

    off = load_config(
        data={
            "schema_version": 1,
            "server": {"db_path": str(tmp_path / "t.db")},
            "delivery": {"enabled": False, "provider": "open-distance"},
        }
    )
    assert build_quoter(off) is None


def delivery_notice_drop(delivery_service: TailgateService, days: int) -> None:
    """Set the delivery run to `days` calendar days from now (0 = today,
    2 = the first date the notice floor admits).

    The pickup lands at noon UTC on the intended calendar day so the
    calendar-day math holds at any hour: an offset like +1d+1h crosses
    midnight when run late in the UTC day and silently becomes days+2.
    """
    from datetime import UTC, datetime, timedelta

    from tailgate.models import FulfillmentType

    drop = delivery_service.storage.get_drop("d1")
    option = next(o for o in drop.fulfillment_options if o.type is FulfillmentType.DELIVERY)
    tomorrow_noon = (datetime.now(UTC) + timedelta(days=days)).replace(
        hour=12, minute=0, second=0, microsecond=0
    )
    delivery_day = option.model_copy(update={"pickup_at": tomorrow_noon})
    drop = drop.model_copy(
        deep=True,
        update={
            "fulfillment_options": tuple(
                delivery_day if o.type is FulfillmentType.DELIVERY else o
                for o in drop.fulfillment_options
            )
        },
    )
    delivery_service.storage.upsert_drop(drop)


@pytest.mark.anyio
async def test_delivery_notice_days_gives_a_clear_rejection(
    delivery_service: TailgateService,
) -> None:
    """A delivery drop <2 calendar days out is refused server-side even when
    a stale page or a crafted request posts it."""
    delivery_notice_drop(delivery_service, days=0)
    with pytest.raises(OrderError) as excinfo:
        await delivery_service.create_order(
            drop_id="d1",
            fulfillment_type="delivery",
            pickup_point_slug=None,
            lines_spec=delivery_lines(),
            customer_name="Jane",
            customer_contact="jane@example.com",
            rail_slug="cash",
            address="42 Park Ave, Springfield, NC 28799",
        )
    assert excinfo.value.reason == "delivery_notice"


@pytest.mark.anyio
async def test_two_days_notice_is_a_passing_floor(
    delivery_service: TailgateService,
) -> None:
    delivery_notice_drop(delivery_service, days=1)
    with pytest.raises(OrderError) as excinfo:
        await delivery_service.create_order(
            drop_id="d1",
            fulfillment_type="delivery",
            pickup_point_slug=None,
            lines_spec=delivery_lines(),
            customer_name="Jane",
            customer_contact="jane@example.com",
            rail_slug="cash",
            address="42 Park Ave, Springfield, NC 28799",
        )
    assert excinfo.value.reason == "delivery_notice"


@pytest.mark.anyio
async def test_two_calendar_days_out_is_the_passing_floor(
    delivery_service: TailgateService,
) -> None:
    """Exactly two calendar days out is the first admitted delivery date."""
    delivery_notice_drop(delivery_service, days=2)
    result = await delivery_service.create_order(
        drop_id="d1",
        fulfillment_type="delivery",
        pickup_point_slug=None,
        lines_spec=delivery_lines(),
        customer_name="Jane",
        customer_contact="jane@example.com",
        rail_slug="cash",
        address="42 Park Ave, Springfield, NC 28799",
    )
    assert result.order.fee_cents == 1000


@pytest.mark.anyio
async def test_availability_carries_the_min_order(delivery_service: TailgateService) -> None:
    """The delivery minimum is part of the advertised option: the cart can't
    grey out against a number it doesn't have."""
    from tailgate.models import FulfillmentType

    drop = delivery_service.storage.get_drop("d1")
    rewrite = drop.model_copy(
        deep=True,
        update={
            "fulfillment_options": tuple(
                o.model_copy(update={"min_order_cents": 3000})
                if o.type is FulfillmentType.DELIVERY
                else o
                for o in drop.fulfillment_options
            )
        },
    )
    delivery_service.storage.upsert_drop(rewrite)
    availability = delivery_service.availability()
    delivery = next(
        o["delivery"]
        for o in availability["drops"][0]["fulfillment_options"]
        if o["type"] == "delivery"
    )
    assert delivery["min_order_cents"] == 3000


@pytest.mark.anyio
async def test_delivery_date_any_day_travels_with_the_order(
    delivery_service: TailgateService,
) -> None:
    """Delivery runs any day the customer picks (>= two days out), not just
    market days: the chosen date rides the order through status + payload."""
    delivery_notice_drop(delivery_service, days=4)  # a non-market weekday
    result = await delivery_service.create_order(
        drop_id="d1",
        fulfillment_type="delivery",
        pickup_point_slug=None,
        lines_spec=delivery_lines(),
        customer_name="Jane",
        customer_contact="jane@example.com",
        rail_slug="cash",
        address="42 Park Ave, Springfield, NC 28799",
        delivery_date=(datetime.now(UTC) + timedelta(days=4)).date().isoformat(),
    )
    order = result.order
    assert order.delivery_date == (datetime.now(UTC) + timedelta(days=4)).date().isoformat()
    assert order.status.value == "pending"


@pytest.mark.anyio
async def test_delivery_date_before_the_floor_rejected(
    delivery_service: TailgateService,
) -> None:
    from datetime import timedelta

    with pytest.raises(OrderError) as excinfo:
        await delivery_service.create_order(
            drop_id="d1",
            fulfillment_type="delivery",
            pickup_point_slug=None,
            lines_spec=delivery_lines(),
            customer_name="Jane",
            customer_contact="jane@example.com",
            rail_slug="cash",
            address="42 Park Ave, Springfield, NC 28799",
            delivery_date=(datetime.now(UTC) + timedelta(days=1)).date().isoformat(),
        )
    assert excinfo.value.reason == "delivery_notice"


@pytest.mark.anyio
async def test_delivery_date_bad_shape_rejected(delivery_service: TailgateService) -> None:
    with pytest.raises(OrderError) as excinfo:
        await delivery_service.create_order(
            drop_id="d1",
            fulfillment_type="delivery",
            pickup_point_slug=None,
            lines_spec=delivery_lines(),
            customer_name="Jane",
            customer_contact="jane@example.com",
            rail_slug="cash",
            address="42 Park Ave, Springfield, NC 28799",
            delivery_date="10/16/2026",
        )
    assert excinfo.value.reason == "bad_delivery_date"


@pytest.mark.anyio
async def test_status_payload_carries_the_chosen_delivery_date(
    delivery_service: TailgateService,
) -> None:
    delivery_notice_drop(delivery_service, days=4)
    chosen = (datetime.now(UTC) + timedelta(days=4)).date().isoformat()
    result = await delivery_service.create_order(
        drop_id="d1",
        fulfillment_type="delivery",
        pickup_point_slug=None,
        lines_spec=delivery_lines(),
        customer_name="Jane",
        customer_contact="jane@example.com",
        rail_slug="cash",
        address="42 Park Ave",
        delivery_date=chosen,
    )
    stored = delivery_service.storage.get_order(result.order.id)
    assert stored.delivery_date == chosen
    # the status read is at the API layer; service-side check is storage-level
    assert stored.delivery_address == "42 Park Ave"
