"""Customer journey tests — the full dogfooding loop against a live server.

Each test walks a real story end-to-end: static site -> API -> Square (mocked)
-> webhook -> owner console. No real Square credentials; everything else is
the real HTTP stack.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx2

from .conftest import complete_payment, journey_drop, seed_drops


def make_order_body(drop_id="2026-09-29", **overrides):
    body = {
        "drop_id": drop_id,
        "fulfillment_type": "pickup",
        "pickup_point": "west-asheville",
        "lines": [{"item": "german-cheesecake", "unit": "slice", "quantity": 2}],
        "name": "Jane Doe",
        "contact": "jane@example.com",
        "newsletter": False,
    }
    body.update(overrides)
    return body


class TestFullLifecycle:
    def test_browse_order_pay_fulfill(self, live_server, static_site, storage, browser):
        seed_drops(storage, journey_drop())

        # 1. customer loads the static site; the page references the widget
        page = browser.get(f"{static_site}/index.html")
        assert page.status_code == 200
        assert "tailgate-widget" in page.text
        assert live_server in page.text  # API base substituted

        # 2. widget fetches availability (the same call the JS makes)
        availability = browser.get(f"{live_server}/api/v1/availability").json()
        drop = availability["drops"][0]
        assert drop["drop_id"] == "2026-09-29"
        cheesecake = next(i for i in drop["items"] if i["slug"] == "german-cheesecake")
        assert cheesecake["remaining"] == 6
        assert cheesecake["sold_out"] is False

        # 3. customer orders 2 slices
        response = browser.post(f"{live_server}/api/v1/orders", json=make_order_body())
        assert response.status_code == 201, response.text
        order = response.json()
        assert order["redirect_url"] == "https://square.link/u/TESTCHECKOUT"

        # 4. availability reflects the reservation immediately
        availability = browser.get(f"{live_server}/api/v1/availability").json()
        cheesecake = next(
            i for i in availability["drops"][0]["items"] if i["slug"] == "german-cheesecake"
        )
        assert cheesecake["remaining"] == 4

        # 5. Square completes the payment (signed webhook)
        complete_payment(browser, live_server, order["order_ref"])
        status = browser.get(
            f"{live_server}/api/v1/orders/{order['order_ref']}",
            params={"token": order["status_token"]},
        ).json()
        assert status["status"] == "paid"

        # 6. owner fulfills
        with httpx2.Client(base_url=live_server, follow_redirects=True) as owner:
            login = owner.post(
                f"{live_server}/admin/login",
                data={"password": "owner-password"},
                follow_redirects=False,
            )
            # The session cookie is Secure (always, even in tests); httpx
            # won't send it back over the test server's http:// origin.
            # Re-seed it non-secure so the owner client carries it onward.
            set_cookie = login.headers.get_list("set-cookie")[0]
            cookie_name, cookie_value = set_cookie.split(";")[0].split("=", 1)
            owner.cookies.set(cookie_name, cookie_value)
            fulfill = owner.post(f"{live_server}/admin/orders/{order['order_ref']}/fulfill")
            assert fulfill.status_code == 200

        # 7. customer sees fulfilled on their status link
        final = browser.get(
            f"{live_server}/api/v1/orders/{order['order_ref']}",
            params={"token": order["status_token"]},
        )
        assert final.json()["status"] == "fulfilled"
        assert final.json()["cancellable"] is False


class TestCancellationStory:
    def test_cancel_releases_capacity_for_next_customer(self, live_server, storage, browser):
        seed_drops(storage, journey_drop(cap=2))

        first = browser.post(f"{live_server}/api/v1/orders", json=make_order_body()).json()
        complete_payment(browser, live_server, first["order_ref"])

        # drop is now sold out
        availability = browser.get(f"{live_server}/api/v1/availability").json()
        item = availability["drops"][0]["items"][0]
        assert item["sold_out"] is True

        # second customer is rejected
        rejected = browser.post(f"{live_server}/api/v1/orders", json=make_order_body())
        assert rejected.status_code == 400
        assert rejected.json()["error"] == "item_cap"

        # first customer cancels via magic link -> refund -> capacity released
        cancel = browser.post(
            f"{live_server}/api/v1/orders/{first['order_ref']}/cancel",
            json={"token": first["status_token"]},
        )
        assert cancel.status_code == 200
        assert cancel.json()["status"] == "canceled"

        # second customer can now order
        second = browser.post(f"{live_server}/api/v1/orders", json=make_order_body())
        assert second.status_code == 201, second.text
        assert storage.committed_units("2026-09-29")["german-cheesecake"] == 2


class TestSoldOutStory:
    def test_partial_sellout_shows_remaining(self, live_server, storage, browser):
        seed_drops(storage, journey_drop(cap=6))
        body = make_order_body(
            lines=[{"item": "german-cheesecake", "unit": "slice", "quantity": 5}]
        )
        response = browser.post(f"{live_server}/api/v1/orders", json=body)
        assert response.status_code == 201
        availability = browser.get(f"{live_server}/api/v1/availability").json()
        item = availability["drops"][0]["items"][0]
        assert item["remaining"] == 1
        assert item["sold_out"] is False

        # order for 2 more is rejected with the remaining count
        rejected = browser.post(
            f"{live_server}/api/v1/orders",
            json=make_order_body(
                lines=[{"item": "german-cheesecake", "unit": "slice", "quantity": 2}]
            ),
        )
        assert rejected.status_code == 400
        assert rejected.json()["remaining"] == 1


class TestClosedMarketStory:
    def test_closed_market_shows_next_open_and_rejects_late_orders(
        self, live_server, storage, browser
    ):
        past = journey_drop("2026-09-22", cutoff=datetime.now(UTC) - timedelta(hours=1))
        future = journey_drop("2026-10-06", cutoff=datetime.now(UTC) + timedelta(days=7))
        seed_drops(storage, past, future)

        availability = browser.get(f"{live_server}/api/v1/availability").json()
        closed = next(d for d in availability["drops"] if d["drop_id"] == past.id)
        opt = closed["fulfillment_options"][0]
        assert opt["status"] == "closed"
        assert opt["next_open_drop_id"] == "2026-10-06"  # tooltip data for the widget

        late = browser.post(f"{live_server}/api/v1/orders", json=make_order_body(drop_id=past.id))
        assert late.status_code == 409
        assert late.json()["error"] == "past_cutoff"

        # the open drop still accepts orders
        ok = browser.post(
            f"{live_server}/api/v1/orders", json=make_order_body(drop_id="2026-10-06")
        )
        assert ok.status_code == 201


class TestMultiMarketWeek:
    def test_two_drops_independent_cutoffs(self, live_server, storage, browser):
        tuesday = journey_drop("2026-09-29", cutoff=datetime.now(UTC) + timedelta(days=1))
        saturday = journey_drop("2026-10-03", cutoff=datetime.now(UTC) + timedelta(days=5))
        seed_drops(storage, tuesday, saturday)

        # order for Saturday while Tuesday is still open
        response = browser.post(
            f"{live_server}/api/v1/orders", json=make_order_body(drop_id="2026-10-03")
        )
        assert response.status_code == 201

        # capacity is tracked per drop
        assert storage.committed_units("2026-10-03") == {"german-cheesecake": 2}
        assert storage.committed_units("2026-09-29") == {}


class TestDeliveryStory:
    def test_whole_cake_delivery_with_zone_fee(self, live_server, storage, browser):
        seed_drops(storage, journey_drop(delivery=True))
        response = browser.post(
            f"{live_server}/api/v1/orders",
            json=make_order_body(
                fulfillment_type="delivery",
                pickup_point=None,
                lines=[
                    {
                        "item": "german-cheesecake",
                        "unit": "whole",
                        "quantity": 1,
                        "zone": "asheville-city",
                    }
                ],
            ),
        )
        assert response.status_code == 201, response.text
        order = response.json()
        # wholesale unit price + tiered zone fee
        assert order["total_cents"] == 4500 + 500

    def test_slice_delivery_rejected(self, live_server, storage, browser):
        seed_drops(storage, journey_drop(delivery=True))
        response = browser.post(
            f"{live_server}/api/v1/orders",
            json=make_order_body(
                fulfillment_type="delivery",
                pickup_point=None,
                lines=[
                    {
                        "item": "german-cheesecake",
                        "unit": "slice",
                        "quantity": 3,
                        "zone": "asheville-city",
                    }
                ],
            ),
        )
        assert response.status_code == 400
        assert response.json()["error"] == "unit_not_fulfillable"

    def test_delivery_minimum_enforced(self, live_server, storage, browser):
        drop = journey_drop("2026-10-10", delivery=True)
        # raise the minimum above one whole cake
        options = list(drop.fulfillment_options)
        options[1] = options[1].model_copy(update={"min_order_cents": 10000})
        drop = drop.model_copy(update={"fulfillment_options": tuple(options)})
        seed_drops(storage, drop)
        response = browser.post(
            f"{live_server}/api/v1/orders",
            json=make_order_body(
                drop_id="2026-10-10",
                fulfillment_type="delivery",
                pickup_point=None,
                lines=[
                    {
                        "item": "german-cheesecake",
                        "unit": "whole",
                        "quantity": 1,
                        "zone": "asheville-city",
                    }
                ],
            ),
        )
        assert response.status_code == 400
        assert response.json()["error"] == "min_order"


class TestNewsletterOptIn:
    def test_checked_box_calls_listmonk_pending(
        self, live_server, storage, browser, mocked_newsletter
    ):
        seed_drops(storage, journey_drop())
        response = browser.post(
            f"{live_server}/api/v1/orders", json=make_order_body(newsletter=True)
        )
        assert response.status_code == 201
        assert len(mocked_newsletter) == 1
        body = json.loads(mocked_newsletter[0].content)
        assert body["status"] == "pending"  # double opt-in, never auto-confirmed
        assert body["lists"] == [2]
        assert body["email"] == "jane@example.com"

    def test_unchecked_box_never_calls_listmonk(
        self, live_server, storage, browser, mocked_newsletter
    ):
        seed_drops(storage, journey_drop())
        response = browser.post(
            f"{live_server}/api/v1/orders", json=make_order_body(newsletter=False)
        )
        assert response.status_code == 201
        assert mocked_newsletter == []  # no consent, no call
