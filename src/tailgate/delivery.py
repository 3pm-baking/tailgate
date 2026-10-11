"""Delivery quoting: address -> one-way drive minutes -> fee.

Generic capability. A deploying application expresses the pricing rule in
config (cents-per-hour of round-trip driving, a max one-way range); routing
providers turn addresses into minutes. Quotes are server-side and
authoritative: the customer sees the fee, and order creation recomputes the
same quote from the cache so the charged fee cannot drift from the quoted one.

An address the provider cannot reach (network down, unmappable) is a soft
failure: the quote says ``unavailable`` and the deploying application falls
back to whatever zone pricing it configures on the drop.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from typing import Any, Protocol

import httpx2 as httpx

logger = logging.getLogger("tailgate")

#: quote answers that mean "no delivery" (customer-visible messaging)
TOO_FAR = "too_far"
UNAVAILABLE = "unavailable"


def round_trip_fee_cents(minutes_one_way: int, cents_per_hour: int) -> int:
    """Fee for the round trip at ``cents_per_hour``, rounded up to the dollar.

    The customer pays for both legs: 15 minutes one way bills as 30 minutes,
    so 2000 cents/hour yields nothing at 0 min, 1000 at 15, and 2000 — the
    cap for a provider-enforced 30-minute ceiling — at 30. Between those,
    the fee rounds UP to the next whole dollar: 20 minutes out is $14.00,
    not $13.33. Integer math via Decimal so a rule in config is never
    expressed in float drift.
    """
    billable_minutes = Decimal(minutes_one_way) * 2
    cents = billable_minutes * Decimal(cents_per_hour) / Decimal(60)
    cents = cents.to_integral_value(rounding=ROUND_HALF_UP)
    return int((Decimal(cents) / 100).to_integral_value(rounding=ROUND_CEILING)) * 100


class RoutingUnavailable(Exception):
    """The routing provider could not be reached or the address did not map."""


class RoutingProvider(Protocol):
    """Turns an origin/destination address pair into one-way drive minutes."""

    async def one_way_minutes(self, origin: str, destination: str) -> int: ...


class GoogleRoutesProvider:
    """Google Routes API ``computeRouteMatrix`` (REST, address-text waypoints).

    Deliberately no ``TRAFFIC_AWARE`` routing preference: requests without
    traffic features bill on the Essentials SKU with a monthly free tier —
    a drop's worth of addresses costs nothing. The injected client keeps
    tests on a mock transport; production builds one here.
    """

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = "https://routes.googleapis.com",
        timeout: float = 10.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._client = client or httpx.AsyncClient(
            timeout=timeout,
            base_url=base_url,
            headers={
                "X-Goog-Api-Key": api_key,
                # reverse-y UA: Google's edge, like Cloudflare, dislikes the
                # default python user agent.
                "User-Agent": "tailgate/1.0 (+https://github.com/3pm-baking)",
            },
        )
        # element-level paths: computeRouteMatrix answers a flat array of
        # elements, each carrying duration/status/condition
        self._field_mask = "duration,status,condition"

    async def one_way_minutes(self, origin: str, destination: str) -> int:
        # waypoints take plain address strings (the Waypoint.address field —
        # `addressText` is not part of this API); Google geocodes them
        # internally, so a quote is one round trip, no separate geocode step
        body = {
            "origins": [{"waypoint": {"address": origin}}],
            "destinations": [{"waypoint": {"address": destination}}],
            "travelMode": "DRIVE",
        }
        try:
            response = await self._client.post(
                "/distanceMatrix/v2:computeRouteMatrix",
                json=body,
                headers={"X-Goog-FieldMask": self._field_mask},
            )
        except httpx.HTTPError as exc:
            raise RoutingUnavailable(f"routing request failed: {exc}") from exc
        if response.status_code != 200:
            raise RoutingUnavailable(f"routing API returned {response.status_code}")
        for element in response.json() or {}:
            # element may carry the bare condition or an error status
            condition = element.get("condition")
            if condition == "ROUTE_NOT_FOUND":
                raise RoutingUnavailable("address did not map (ROUTE_NOT_FOUND)")
            status = element.get("status")
            # status is a google.rpc Status OBJECT here ({"code": 0} = OK),
            # never the bare "OK" string
            if isinstance(status, dict) and status.get("code", 0) != 0:
                raise RoutingUnavailable(f"address did not map ({status.get('message') or status})")
            duration = element.get("duration", "")
            seconds = str(duration).removesuffix("s")
            if not seconds.isdigit():
                raise RoutingUnavailable(f"unparseable duration {duration!r}")
            # round up: half a minute still means the fee's whole minute
            return -(-int(seconds) // 60)
        raise RoutingUnavailable("routing API returned no elements")

    async def aclose(self) -> None:
        await self._client.aclose()


class OpenDistanceProvider:
    """open-distance.com — free, keyless, Distance-Matrix wire-compatible.

    A shared Apache-2.0 resource on Cloudflare's edge: continental US, own
    geocoder, free-flow durations (no live traffic — the same trade the
    Google Essentials call makes, at $0). Shared means best-effort: "can
    change, slow down, or go offline without notice", so every failure here
    is a soft one and the deploying application may fall back to zones.
    Fork-and-deploy keeps it fully ours if it ever disappears.
    """

    def __init__(
        self,
        *,
        base_url: str = "https://open-distance.com",
        timeout: float = 15.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._client = client or httpx.AsyncClient(
            timeout=timeout,
            base_url=base_url,
            headers={"User-Agent": "tailgate/1.0 (+https://github.com/3pm-baking)"},
        )

    async def one_way_minutes(self, origin: str, destination: str) -> int:
        try:
            response = await self._client.get(
                "/maps/api/distancematrix/json",
                params={
                    "origins": origin,
                    "destinations": destination,
                    "mode": "driving",
                },
            )
        except httpx.HTTPError as exc:
            raise RoutingUnavailable(f"routing request failed: {exc}") from exc
        if response.status_code != 200:
            raise RoutingUnavailable(f"routing API returned {response.status_code}")
        try:
            element = response.json()["rows"][0]["elements"][0]
        except (KeyError, IndexError) as exc:
            raise RoutingUnavailable("routing API returned no elements") from exc
        if element.get("status") != "OK":
            raise RoutingUnavailable(f"address did not map ({element.get('status')})")
        seconds = element.get("duration", {}).get("value")
        if not isinstance(seconds, int) or seconds < 0:
            raise RoutingUnavailable(f"unparseable duration {element.get('duration')!r}")
        # round up: half a minute still means the fee's whole minute
        return -(-seconds // 60)

    async def aclose(self) -> None:
        await self._client.aclose()


def build_quoter(config) -> DeliveryQuoter | None:
    """Build the quoter from instance config; ``None`` when delivery quoting
    is off — the deploying application then falls back to zone pricing.
    Providers: ``open-distance`` (free, no key) and ``google`` (paid, needs
    an API key from the environment)."""
    d = config.delivery
    if not d.enabled or d.provider == "none":
        return None
    if d.provider == "open-distance":
        provider = OpenDistanceProvider(timeout=d.request_timeout_seconds)
        logger.info("delivery: quotes via open-distance.com")
    elif d.provider == "google":
        if not d.api_key:
            return None
        provider = GoogleRoutesProvider(d.api_key, timeout=d.request_timeout_seconds)
        logger.info("delivery: quotes via Google Routes API")
    else:
        raise ValueError(f"unknown delivery provider {d.provider!r}")
    return DeliveryQuoter(
        provider,
        cents_per_hour=d.cents_per_hour,
        max_one_way_minutes=d.max_one_way_minutes,
        cache_seconds=d.cache_minutes * 60,
    )


class DeliveryQuoter:
    """Fee quoting with a bounded in-memory cache.

    The same address asked twice within the TTL is answered from memory, so
    checkout-creation re-quoting costs the routing API nothing extra and the
    charged fee always matches what the customer saw.
    """

    def __init__(
        self,
        provider: RoutingProvider,
        *,
        cents_per_hour: int,
        max_one_way_minutes: int = 30,
        cache_seconds: int = 0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.provider = provider
        self.cents_per_hour = cents_per_hour
        self.max_one_way_minutes = max_one_way_minutes
        self.cache_seconds = cache_seconds
        self.clock = clock
        self._cache: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}

    async def quote(self, origin: str, address: str) -> dict[str, Any]:
        origin = origin.strip()
        address = address.strip()
        key = (origin, address.lower())
        if self.cache_seconds:
            entry = self._cache.get(key)
            if entry is not None:
                expires_at, value = entry
                if expires_at > self.clock():
                    logger.info(
                        "quote provider=%s outcome=cached one_way=%dm elapsed=0.00s cache_hit=yes",
                        type(self.provider).__name__,
                        value.get("minutes_one_way", 0),
                    )
                    return dict(value)

        started = time.monotonic()
        try:
            minutes = await self.provider.one_way_minutes(origin, address)
        except RoutingUnavailable:
            logger.info(
                "quote provider=%s outcome=unavailable elapsed=%.2fs",
                type(self.provider).__name__,
                time.monotonic() - started,
            )
            return {
                "ok": False,
                "reason": UNAVAILABLE,
                "message": "Delivery time for this address could not be checked right now.",
            }
        logger.info(
            "quote provider=%s outcome=%s one_way=%dm elapsed=%.2fs cache_hit=%s",
            type(self.provider).__name__,
            ("too_far" if minutes > self.max_one_way_minutes else "quoted"),
            minutes,
            time.monotonic() - started,
        )

        if minutes > self.max_one_way_minutes:
            result: dict[str, Any] = {
                "ok": False,
                "reason": TOO_FAR,
                "minutes_one_way": minutes,
                "message": f"Delivery is not offered past {self.max_one_way_minutes} "
                "minutes one way.",
            }
        else:
            result = {
                "ok": True,
                "minutes_one_way": minutes,
                "round_trip_minutes": minutes * 2,
                "fee_cents": round_trip_fee_cents(minutes, self.cents_per_hour),
            }

        if self.cache_seconds:
            self._cache[key] = (self.clock() + self.cache_seconds, result)
        return dict(result)
