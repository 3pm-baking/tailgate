"""SQLite storage adapter.

Stores drops (JSON-serialized models) and orders in relational tables with
numbered migrations. ``try_reserve`` performs the cutoff + capacity check and
order insert inside a single transaction (``BEGIN IMMEDIATE``) so concurrent
submissions cannot oversell.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..capacity import check_capacity
from ..cutoff import check_cutoff
from ..models import Drop, Order, OrderLine, OrderStatus


class DropInUseError(ValueError):
    """Refusing to delete a drop that has orders — those are real customers."""


MIGRATIONS: list[str] = [
    # 1 — initial schema
    """
    CREATE TABLE IF NOT EXISTS tg_drops (
        id TEXT PRIMARY KEY,
        data TEXT NOT NULL,            -- full Drop JSON (frozen model)
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS tg_orders (
        id TEXT PRIMARY KEY,
        drop_id TEXT NOT NULL,
        status TEXT NOT NULL,
        data TEXT NOT NULL,            -- full order JSON (source of truth)
        rail TEXT,
        rail_ref TEXT,
        refund_ref TEXT,
        created_at TEXT NOT NULL,
        paid_at TEXT,
        fulfilled_at TEXT,
        canceled_at TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_tg_orders_drop ON tg_orders(drop_id);
    CREATE INDEX IF NOT EXISTS idx_tg_orders_status ON tg_orders(status);
    """,
]


def _now() -> str:
    return datetime.now(UTC).isoformat()


class SQLiteStorage:
    """SQLite-backed storage. Thread-safe via a lock + WAL mode."""

    def __init__(self, path: str | Path = "tailgate.db") -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = None  # lazily opened per-connection for thread safety

    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def migrate(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                applied = {
                    row[0]
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name='tg_schema'"
                    )
                }
                version = 0
                if applied:
                    version = conn.execute("SELECT version FROM tg_schema").fetchone()[0]
                for i, sql in enumerate(MIGRATIONS, start=1):
                    if i > version:
                        conn.executescript(sql)
                        conn.execute(
                            "CREATE TABLE IF NOT EXISTS tg_schema (version INTEGER NOT NULL)"
                        )
                        conn.execute("DELETE FROM tg_schema")
                        conn.execute("INSERT INTO tg_schema (version) VALUES (?)", (i,))
                        conn.commit()
            finally:
                conn.close()

    # -- drops -------------------------------------------------------------
    def upsert_drop(self, drop: Drop) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "INSERT INTO tg_drops (id, data, created_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(id) DO UPDATE SET data = excluded.data",
                    (drop.id, drop.model_dump_json(), _now()),
                )
                conn.commit()
            finally:
                conn.close()

    def get_drop(self, drop_id: str) -> Drop | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT data FROM tg_drops WHERE id = ?", (drop_id,)).fetchone()
            finally:
                conn.close()
        return Drop.model_validate(json.loads(row["data"])) if row else None

    def list_drops(self, *, open_only: bool = False, now: Any = None) -> list[Drop]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute("SELECT data FROM tg_drops ORDER BY id").fetchall()
            finally:
                conn.close()
        drops = [Drop.model_validate(json.loads(r["data"])) for r in rows]
        if open_only and now is not None:
            drops = [
                d
                for d in drops
                if any(check_cutoff(d, o.type, now).open for o in d.fulfillment_options)
            ]
        return drops

    def delete_drop(self, drop_id: str) -> None:
        """Remove a drop. Refuses when the drop has any orders.

        Drops are normally created by the seeder, so deleting one is almost
        always cleanup of a stray that was seeded into production for testing
        and is now visible to customers. But a drop that someone actually
        ordered from is real data, not a test — the old manual
        ``DELETE FROM tg_drops`` gave no such protection. Raise
        ``DropInUseError`` rather than orphaning orders.
        """
        orders = self.list_orders(drop_id=drop_id)
        if orders:
            raise DropInUseError(
                f"drop {drop_id} has {len(orders)} order(s) "
                f"({', '.join(sorted({o.id for o in orders}))}) and cannot be deleted"
            )
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("DELETE FROM tg_drops WHERE id = ?", (drop_id,))
                conn.commit()
            finally:
                conn.close()

    # -- orders ------------------------------------------------------------
    def create_order(self, order: Order) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "INSERT INTO tg_orders (id, drop_id, status, data, rail, rail_ref, "
                    "refund_ref, created_at, paid_at, fulfilled_at, canceled_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        order.id,
                        order.drop_id,
                        order.status.value,
                        order.model_dump_json(),
                        order.rail,
                        order.rail_ref,
                        order.refund_ref,
                        (order.created_at or datetime.now(UTC)).isoformat(),
                        order.paid_at.isoformat() if order.paid_at else None,
                        order.fulfilled_at.isoformat() if order.fulfilled_at else None,
                        order.canceled_at.isoformat() if order.canceled_at else None,
                    ),
                )
                conn.commit()
            finally:
                conn.close()

    def get_order(self, order_id: str) -> Order | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT data FROM tg_orders WHERE id = ?", (order_id,)
                ).fetchone()
            finally:
                conn.close()
        return Order.model_validate(json.loads(row["data"])) if row else None

    def update_order_status(
        self,
        order_id: str,
        status: OrderStatus,
        *,
        rail_ref: str | None = None,
        refund_ref: str | None = None,
        at: Any = None,
    ) -> Order | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT data FROM tg_orders WHERE id = ?", (order_id,)
                ).fetchone()
                if not row:
                    return None
                order = Order.model_validate(json.loads(row["data"]))
                updates: dict[str, Any] = {"status": status}
                if rail_ref:
                    updates["rail_ref"] = rail_ref
                if refund_ref:
                    updates["refund_ref"] = refund_ref
                if status is OrderStatus.PAID:
                    updates["paid_at"] = at or datetime.now(UTC)
                elif status is OrderStatus.FULFILLED:
                    updates["fulfilled_at"] = at or datetime.now(UTC)
                elif status is OrderStatus.CANCELED:
                    updates["canceled_at"] = at or datetime.now(UTC)
                new = order.model_copy(update=updates)
                conn.execute(
                    "UPDATE tg_orders SET status = ?, data = ?, rail_ref = COALESCE(?, rail_ref), "
                    "refund_ref = COALESCE(?, refund_ref), paid_at = COALESCE(?, paid_at), "
                    "fulfilled_at = COALESCE(?, fulfilled_at), "
                    "canceled_at = COALESCE(?, canceled_at) "
                    "WHERE id = ?",
                    (
                        status.value,
                        new.model_dump_json(),
                        rail_ref,
                        refund_ref,
                        new.paid_at.isoformat() if new.paid_at else None,
                        new.fulfilled_at.isoformat() if new.fulfilled_at else None,
                        new.canceled_at.isoformat() if new.canceled_at else None,
                        order_id,
                    ),
                )
                conn.commit()
                return new
            finally:
                conn.close()

    def list_orders(
        self, *, drop_id: str | None = None, status: OrderStatus | None = None
    ) -> list[Order]:
        query = "SELECT data FROM tg_orders"
        clauses, params = [], []
        if drop_id:
            clauses.append("drop_id = ?")
            params.append(drop_id)
        if status:
            clauses.append("status = ?")
            params.append(status.value)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY created_at"
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(query, params).fetchall()
            finally:
                conn.close()
        return [Order.model_validate(json.loads(r["data"])) for r in rows]

    # -- capacity ----------------------------------------------------------
    def committed_units(self, drop_id: str) -> dict[str, int]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT data FROM tg_orders WHERE drop_id = ? "
                    "AND status IN ('pending', 'paid')",
                    (drop_id,),
                ).fetchall()
            finally:
                conn.close()
        totals: dict[str, int] = {}
        for row in rows:
            order = Order.model_validate(json.loads(row["data"]))
            for line in order.lines:
                totals[line.item_slug] = totals.get(line.item_slug, 0) + line.quantity
        return totals

    def try_reserve(
        self,
        drop_id: str,
        drop: Drop,
        lines: list[OrderLine],
        order: Order,
        *,
        now: Any = None,
    ) -> bool:
        """Atomically check cutoff + capacity, then insert the order.

        BEGIN IMMEDIATE serializes writers; the cutoff and capacity checks
        run inside the transaction so concurrent submissions cannot oversell.
        """
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT data FROM tg_drops WHERE id = ?", (drop_id,)).fetchone()
                if not row:
                    conn.rollback()
                    return False
                current_drop = Drop.model_validate(json.loads(row["data"]))

                # cutoff check (no grace here; grace is applied by the caller
                # for in-flight payments, not new submissions)
                ftype = order.fulfillment_type
                try:
                    option = current_drop.option(ftype)
                except KeyError:
                    conn.rollback()
                    return False
                now = now or datetime.now(UTC)
                if now > option.cutoff:
                    conn.rollback()
                    return False

                # capacity snapshot + check inside the transaction
                rows = conn.execute(
                    "SELECT data FROM tg_orders WHERE drop_id = ? "
                    "AND status IN ('pending', 'paid')",
                    (drop_id,),
                ).fetchall()
                committed: dict[str, int] = {}
                for r in rows:
                    o = Order.model_validate(json.loads(r["data"]))
                    for line in o.lines:
                        committed[line.item_slug] = committed.get(line.item_slug, 0) + line.quantity

                decision = check_capacity(current_drop, lines, committed)
                if not decision.ok:
                    conn.rollback()
                    return False

                conn.execute(
                    "INSERT INTO tg_orders (id, drop_id, status, data, rail, rail_ref, "
                    "refund_ref, created_at, paid_at, fulfilled_at, canceled_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        order.id,
                        order.drop_id,
                        order.status.value,
                        order.model_dump_json(),
                        order.rail,
                        order.rail_ref,
                        order.refund_ref,
                        (order.created_at or datetime.now(UTC)).isoformat(),
                        None,
                        None,
                        None,
                    ),
                )
                conn.commit()
                return True
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
