"""Concurrency dogfooding — N customers racing for the last units over real HTTP."""

from __future__ import annotations

import threading

import httpx2

from .conftest import journey_drop, seed_drops


def make_order_body(drop_id="2026-09-29", customer="Jane"):
    return {
        "drop_id": drop_id,
        "fulfillment_type": "pickup",
        "pickup_point": "west-asheville",
        "lines": [{"item": "german-cheesecake", "unit": "slice", "quantity": 1}],
        "name": customer,
        "contact": f"{customer.lower()}@example.com",
        "newsletter": False,
    }


class TestConcurrentCustomers:
    def test_race_for_last_units_never_oversells(self, live_server, storage):
        """6 customers (distinct IPs) race for 3 slices: exactly 3 win."""
        seed_drops(storage, journey_drop(cap=3))

        results: list[tuple[int, str]] = []
        barrier = threading.Barrier(6)

        def customer(i: int) -> None:
            with httpx2.Client() as client:
                barrier.wait()
                response = client.post(
                    f"{live_server}/api/v1/orders",
                    json=make_order_body(customer=f"Customer{i}"),
                    headers={"cf-connecting-ip": f"203.0.113.{i + 1}"},  # distinct customer IPs
                )
                results.append((response.status_code, response.json().get("error", "ok")))

        threads = [threading.Thread(target=customer, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        successes = [r for r in results if r[0] == 201]
        failures = [r for r in results if r[0] == 400]
        assert len(successes) == 3
        assert len(failures) == 3
        assert all(err == "item_cap" for _, err in failures)
        assert storage.committed_units("2026-09-29") == {"german-cheesecake": 3}

    def test_mixed_items_race_respects_both_caps(self, live_server, storage):
        """Cheesecake and strudel caps are independent under concurrency."""
        seed_drops(storage, journey_drop(cap=2))
        results: list[tuple[int, str]] = []
        barrier = threading.Barrier(4)

        def customer(i: int, item: str) -> None:
            with httpx2.Client() as client:
                barrier.wait()
                response = client.post(
                    f"{live_server}/api/v1/orders",
                    json={
                        "drop_id": "2026-09-29",
                        "fulfillment_type": "pickup",
                        "pickup_point": "west-asheville",
                        "lines": [{"item": item, "unit": "slice", "quantity": 1}],
                        "name": f"C{i}",
                        "contact": f"c{i}@example.com",
                        "newsletter": False,
                    },
                    headers={"cf-connecting-ip": f"203.0.114.{i + 1}"},
                )
                results.append((response.status_code, response.json().get("error", "ok")))

        threads = [
            threading.Thread(target=customer, args=(i, item))
            for i, item in enumerate(
                ["german-cheesecake", "apple-strudel", "german-cheesecake", "apple-strudel"]
            )
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert all(code == 201 for code, _ in results)  # 2+2 fits both caps
        committed = storage.committed_units("2026-09-29")
        assert committed == {"german-cheesecake": 2, "apple-strudel": 2}
