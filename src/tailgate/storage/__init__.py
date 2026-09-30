"""Storage interface — persistence for drops, orders, and committed capacity.

The core is storage-free; adapters implement this protocol. The default
adapter is SQLite (the canonical DB on the host machine). Implementations
must make check-and-decrement atomic: the service obtains a capacity
snapshot and commits an order in one transaction.
"""

from __future__ import annotations

import abc
from typing import Any

from ..models import Drop, Order, OrderLine, OrderStatus


class Storage(abc.ABC):
    """Persistence for drops and orders."""

    @abc.abstractmethod
    def migrate(self) -> None:
        """Create/upgrade tables. Numbered migrations from migration #1."""

    # -- drops -------------------------------------------------------------
    @abc.abstractmethod
    def upsert_drop(self, drop: Drop) -> None: ...

    @abc.abstractmethod
    def get_drop(self, drop_id: str) -> Drop | None: ...

    @abc.abstractmethod
    def list_drops(self, *, open_only: bool = False, now: Any = None) -> list[Drop]: ...

    @abc.abstractmethod
    def delete_drop(self, drop_id: str) -> None:
        """Delete a drop. Must raise DropInUseError if the drop has orders."""

    # -- orders ------------------------------------------------------------
    @abc.abstractmethod
    def create_order(self, order: Order) -> None: ...

    @abc.abstractmethod
    def get_order(self, order_id: str) -> Order | None: ...

    @abc.abstractmethod
    def update_order_status(
        self,
        order_id: str,
        status: OrderStatus,
        *,
        rail_ref: str | None = None,
        refund_ref: str | None = None,
        at: Any = None,
    ) -> Order | None: ...

    @abc.abstractmethod
    def list_orders(
        self, *, drop_id: str | None = None, status: OrderStatus | None = None
    ) -> list[Order]: ...

    # -- capacity ----------------------------------------------------------
    @abc.abstractmethod
    def committed_units(self, drop_id: str) -> dict[str, int]:
        """Units committed by non-terminal orders (pending + paid), atomically."""

    @abc.abstractmethod
    def try_reserve(
        self,
        drop_id: str,
        drop: Drop,
        lines: list[OrderLine],
        order: Order,
        *,
        now: Any = None,
    ) -> bool:
        """Atomically check capacity + cutoff and insert ``order``.

        Returns True on success (order stored, capacity consumed); False if
        capacity or cutoff checks fail. Must be race-safe under concurrency.
        ``now`` is the authoritative timestamp (injected for testability).
        """
