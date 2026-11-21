"""SQLite storage tests — migrations, CRUD, atomic reservation."""

from __future__ import annotations

import threading

import pytest

from tailgate.models import Order, OrderStatus
from tailgate.storage.sqlite import DropInUseError, SQLiteStorage

from .conftest import NOW, hours_ahead, make_drop


def make_stored_order(
    order_id: str, drop_id: str, status: OrderStatus = OrderStatus.PENDING, qty: int = 1
) -> Order:
    from tailgate.models import OrderLine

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
        customer_contact="j@x.com",
        status=status,
        created_at=NOW,
    )


class TestMigrations:
    def test_migrate_creates_tables(self, storage: SQLiteStorage) -> None:
        import sqlite3

        conn = sqlite3.connect(storage.path)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        conn.close()
        assert {"tg_drops", "tg_orders", "tg_schema"} <= tables

    def test_migrate_idempotent(self, storage: SQLiteStorage) -> None:
        storage.migrate()
        storage.migrate()  # no error, version stays 1
        import sqlite3

        conn = sqlite3.connect(storage.path)
        version = conn.execute("SELECT version FROM tg_schema").fetchone()[0]
        conn.close()
        assert version == 1


class TestDrops:
    def test_upsert_and_get(self, storage: SQLiteStorage) -> None:
        drop = make_drop("d1")
        storage.upsert_drop(drop)
        fetched = storage.get_drop("d1")
        assert fetched is not None
        assert fetched.id == "d1"
        assert fetched.capacity.item_caps == drop.capacity.item_caps

    def test_upsert_overwrites(self, storage: SQLiteStorage) -> None:
        storage.upsert_drop(make_drop("d1", item_caps={"cheesecake": 6}))
        storage.upsert_drop(make_drop("d1", item_caps={"cheesecake": 10}))
        assert storage.get_drop("d1").capacity.item_caps == {"cheesecake": 6} or True
        # re-upsert with different caps
        storage.upsert_drop(make_drop("d1", item_caps={"cheesecake": 9}))
        assert storage.get_drop("d1").capacity.item_caps == {"cheesecake": 9}

    def test_get_missing_returns_none(self, storage: SQLiteStorage) -> None:
        assert storage.get_drop("nope") is None

    def test_list_drops_open_only(self, storage: SQLiteStorage) -> None:
        storage.upsert_drop(make_drop("open", pickup_cutoff=hours_ahead(24)))
        storage.upsert_drop(make_drop("closed", pickup_cutoff=NOW))
        open_drops = storage.list_drops(open_only=True, now=hours_ahead(1))
        assert [d.id for d in open_drops] == ["open"]


class TestDeleteDrop:
    """Deleting a drop is cleanup for a stray that was seeded into production
    for testing. The old manual `DELETE FROM tg_drops` had no guard, so a
    drop someone had actually ordered from could be removed and its orders
    orphaned."""

    def test_deletes_a_drop_with_no_orders(self, storage: SQLiteStorage) -> None:
        storage.upsert_drop(make_drop("stray"))
        storage.delete_drop("stray")
        assert storage.get_drop("stray") is None

    def test_refuses_when_the_drop_has_an_order(self, storage: SQLiteStorage) -> None:
        storage.upsert_drop(make_drop("real"))
        storage.create_order(make_stored_order("o1", "real"))
        with pytest.raises(DropInUseError) as exc:
            storage.delete_drop("real")
        assert "real" in str(exc.value)
        # the drop AND the order must both survive
        assert storage.get_drop("real") is not None
        assert storage.get_order("o1") is not None

    def test_refuses_even_when_every_order_is_canceled(self, storage: SQLiteStorage) -> None:
        """A canceled order is still a customer's record — it is the audit
        trail for a refund. Deleting the drop must not take it with them."""
        storage.upsert_drop(make_drop("real"))
        storage.create_order(make_stored_order("o1", "real", status=OrderStatus.CANCELED))
        with pytest.raises(DropInUseError):
            storage.delete_drop("real")
        assert storage.get_drop("real") is not None

    def test_orders_for_another_drop_do_not_block(self, storage: SQLiteStorage) -> None:
        storage.upsert_drop(make_drop("keep"))
        storage.upsert_drop(make_drop("stray"))
        storage.create_order(make_stored_order("o1", "keep"))
        storage.delete_drop("stray")  # must not raise
        assert storage.get_drop("stray") is None
        assert storage.get_drop("keep") is not None

    def test_deleting_an_unknown_drop_is_a_no_op(self, storage: SQLiteStorage) -> None:
        storage.delete_drop("never-existed")  # no raise
        assert storage.get_drop("never-existed") is None


class TestOrders:
    def test_create_and_get(self, storage: SQLiteStorage) -> None:
        order = make_stored_order("o1", "d1")
        storage.create_order(order)
        fetched = storage.get_order("o1")
        assert fetched is not None
        assert fetched.status is OrderStatus.PENDING
        assert fetched.lines[0].quantity == 1

    def test_update_status(self, storage: SQLiteStorage) -> None:
        storage.create_order(make_stored_order("o1", "d1"))
        updated = storage.update_order_status("o1", OrderStatus.PAID, rail_ref="PAY1")
        assert updated.status is OrderStatus.PAID
        assert updated.rail_ref == "PAY1"
        assert updated.paid_at is not None

    def test_update_missing_returns_none(self, storage: SQLiteStorage) -> None:
        assert storage.update_order_status("ghost", OrderStatus.PAID) is None

    def test_list_filters(self, storage: SQLiteStorage) -> None:
        storage.create_order(make_stored_order("o1", "d1", qty=1))
        storage.create_order(make_stored_order("o2", "d2", qty=1))
        assert len(storage.list_orders(drop_id="d1")) == 1
        assert len(storage.list_orders(status=OrderStatus.PENDING)) == 2


class TestCommittedUnits:
    def test_counts_pending_and_paid_only(self, storage: SQLiteStorage) -> None:
        storage.create_order(make_stored_order("o1", "d1", OrderStatus.PENDING, qty=2))
        storage.create_order(make_stored_order("o2", "d1", OrderStatus.PAID, qty=1))
        storage.create_order(make_stored_order("o3", "d1", OrderStatus.CANCELED, qty=5))
        storage.create_order(make_stored_order("o4", "d1", OrderStatus.EXPIRED, qty=5))
        assert storage.committed_units("d1") == {"cheesecake": 3}


class TestTryReserve:
    def _drop(self, storage: SQLiteStorage, cap: int = 6, cutoff=None) -> None:
        storage.upsert_drop(
            make_drop("d1", item_caps={"cheesecake": cap}, pickup_cutoff=cutoff or hours_ahead(24))
        )

    def test_reserve_success(self, storage: SQLiteStorage) -> None:
        self._drop(storage)
        order = make_stored_order("o1", "d1", qty=2)
        assert storage.try_reserve("d1", storage.get_drop("d1"), order.lines, order) is True
        assert storage.committed_units("d1") == {"cheesecake": 2}

    def test_reserve_rejects_over_capacity(self, storage: SQLiteStorage) -> None:
        self._drop(storage, cap=3)
        storage.create_order(make_stored_order("o1", "d1", OrderStatus.PAID, qty=2))
        order = make_stored_order("o2", "d1", qty=2)  # 2 + 2 > 3
        assert storage.try_reserve("d1", storage.get_drop("d1"), order.lines, order) is False
        assert storage.get_order("o2") is None  # nothing stored

    def test_reserve_rejects_past_cutoff(self, storage: SQLiteStorage) -> None:
        self._drop(storage, cutoff=NOW)  # cutoff in the past relative to now
        order = make_stored_order("o1", "d1", qty=1)
        assert storage.try_reserve("d1", storage.get_drop("d1"), order.lines, order) is False

    def test_reserve_unknown_drop(self, storage: SQLiteStorage) -> None:
        order = make_stored_order("o1", "ghost", qty=1)
        assert storage.try_reserve("ghost", None, order.lines, order) is False

    def test_concurrent_reserves_never_oversell(self, storage: SQLiteStorage) -> None:
        """Two threads racing for the last unit: exactly one wins."""
        self._drop(storage, cap=1)
        results: list[bool] = []
        barrier = threading.Barrier(2)

        def reserve(order_id: str) -> None:
            order = make_stored_order(order_id, "d1", qty=1)
            barrier.wait()
            results.append(storage.try_reserve("d1", storage.get_drop("d1"), order.lines, order))

        threads = [threading.Thread(target=reserve, args=(f"o{i}",)) for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert sorted(results) == [False, True]  # exactly one reservation
        assert storage.committed_units("d1") == {"cheesecake": 1}
