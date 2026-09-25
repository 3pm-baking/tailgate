"""Cutoff engine tests — the authoritative order/cancellation gate."""

from __future__ import annotations

from datetime import timedelta

import pytest

from tailgate.cutoff import cancellation_open, check_cutoff, next_open_drop
from tailgate.models import FulfillmentType

from .conftest import NOW, hours_ahead, make_drop


class TestCheckCutoff:
    def test_open_before_cutoff(self) -> None:
        drop = make_drop(pickup_cutoff=hours_ahead(24))
        decision = check_cutoff(drop, FulfillmentType.PICKUP, NOW)
        assert decision.open is True
        assert decision.reason == "open"

    def test_closed_after_cutoff(self) -> None:
        drop = make_drop(pickup_cutoff=hours_ahead(1))
        decision = check_cutoff(drop, FulfillmentType.PICKUP, hours_ahead(2))
        assert decision.open is False
        assert decision.reason == "past_cutoff"

    def test_exact_cutoff_is_open(self) -> None:
        """now == cutoff is still open (inclusive boundary)."""
        drop = make_drop(pickup_cutoff=NOW)
        assert check_cutoff(drop, FulfillmentType.PICKUP, NOW).open is True

    def test_grace_window_honored(self) -> None:
        from datetime import timedelta as td

        drop = make_drop(pickup_cutoff=NOW)
        late = NOW + td(minutes=5)
        decision = check_cutoff(drop, FulfillmentType.PICKUP, late, grace=td(minutes=10))
        assert decision.open is True

    def test_grace_does_not_overextend(self) -> None:
        from datetime import timedelta as td

        drop = make_drop(pickup_cutoff=NOW)
        decision = check_cutoff(
            drop, FulfillmentType.PICKUP, NOW + td(minutes=15), grace=td(minutes=10)
        )
        assert decision.open is False

    def test_next_open_drop_id_populated_when_closed(self) -> None:
        nxt = make_drop("2026-10-06", pickup_cutoff=hours_ahead(24 * 8))
        drop = make_drop("2026-09-29", pickup_cutoff=hours_ahead(1))
        decision = check_cutoff(drop, FulfillmentType.PICKUP, hours_ahead(2), next_drop=nxt)
        assert decision.open is False
        assert decision.next_open_drop_id == "2026-10-06"

    def test_unknown_fulfillment_type_raises(self) -> None:
        drop = make_drop()  # pickup only
        with pytest.raises(KeyError):
            check_cutoff(drop, FulfillmentType.DELIVERY, NOW)


class TestCancellationWindow:
    def test_open_before_cutoff(self) -> None:
        drop = make_drop(pickup_cutoff=hours_ahead(2))
        assert cancellation_open(drop, FulfillmentType.PICKUP, NOW) is True

    def test_closed_after_cutoff(self) -> None:
        drop = make_drop(pickup_cutoff=NOW)
        assert cancellation_open(drop, FulfillmentType.PICKUP, hours_ahead(1)) is False


class TestNextOpenDrop:
    def test_picks_earliest_open(self) -> None:
        later = make_drop("later", pickup_cutoff=hours_ahead(48))
        sooner = make_drop("sooner", pickup_cutoff=hours_ahead(24))
        assert next_open_drop([later, sooner], FulfillmentType.PICKUP, NOW).id == "sooner"

    def test_skips_closed_drops(self) -> None:
        closed = make_drop("closed", pickup_cutoff=NOW)
        open_drop = make_drop("open", pickup_cutoff=hours_ahead(24))
        assert (
            next_open_drop([closed, open_drop], FulfillmentType.PICKUP, hours_ahead(1)).id == "open"
        )

    def test_none_when_all_closed(self) -> None:
        closed = make_drop("closed", pickup_cutoff=NOW)
        assert next_open_drop([closed], FulfillmentType.PICKUP, hours_ahead(1)) is None


class TestLeadTimeValidation:
    """The 48h floor applies to BOTH ordering and cancellation."""

    def test_valid_lead_time_passes(self) -> None:
        from tailgate.cutoff import validate_lead_time

        drop = make_drop(pickup_cutoff=NOW)  # cutoff 48h+ before pickup_at
        validate_lead_time(drop, min_hours_before_pickup=48)

    def test_late_cutoff_rejected(self) -> None:
        from tailgate.cutoff import validate_lead_time

        # pickup only 24h after the cutoff -> violates the 48h floor
        drop = make_drop(pickup_cutoff=NOW + timedelta(hours=72))
        drop = drop.model_copy(
            update={
                "fulfillment_options": tuple(
                    o.model_copy(update={"pickup_at": NOW + timedelta(hours=96)})
                    for o in drop.fulfillment_options
                )
            }
        )
        with pytest.raises(ValueError, match="lead-time floor"):
            validate_lead_time(drop, min_hours_before_pickup=48)

    def test_no_pickup_at_skips_validation(self) -> None:
        from tailgate.cutoff import validate_lead_time

        drop = make_drop(pickup_cutoff=NOW)  # no pickup_at set
        validate_lead_time(drop, min_hours_before_pickup=48)


class TestRefundFloor:
    """No cancellations within min_hours of pickup, even with a later cutoff."""

    def test_blocked_within_floor(self) -> None:
        from tailgate.cutoff import cancellation_open

        # pickup in 72h, cutoff in 48h... but floor is 48h before pickup = 24h out
        drop = make_drop(pickup_cutoff=NOW + timedelta(hours=72))
        drop = drop.model_copy(
            update={
                "fulfillment_options": tuple(
                    o.model_copy(update={"pickup_at": NOW + timedelta(hours=72)})
                    for o in drop.fulfillment_options
                )
            }
        )
        # 30h before pickup: inside the 48h floor -> blocked despite open cutoff
        assert (
            cancellation_open(
                drop,
                FulfillmentType.PICKUP,
                NOW + timedelta(hours=42),
                min_hours_before_pickup=48,
            )
            is False
        )

    def test_allowed_outside_floor(self) -> None:
        from tailgate.cutoff import cancellation_open

        drop = make_drop(pickup_cutoff=NOW + timedelta(hours=96))
        drop = drop.model_copy(
            update={
                "fulfillment_options": tuple(
                    o.model_copy(update={"pickup_at": NOW + timedelta(hours=96)})
                    for o in drop.fulfillment_options
                )
            }
        )
        # 60h before pickup: outside the floor -> allowed
        assert (
            cancellation_open(
                drop,
                FulfillmentType.PICKUP,
                NOW + timedelta(hours=36),
                min_hours_before_pickup=48,
            )
            is True
        )
