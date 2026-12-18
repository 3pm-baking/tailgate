# Deployment guide

Go-live runbook and troubleshooting for a tailgate deployment. The README
covers what tailgate is; this covers how to run it for real.

**Local testing is the priority.** Prove everything on localhost before
touching production: the test suite, then the demo harness
(`tests/integration/demo.py` — full stack with Square sandbox and a
notification outbox), then `--dry-run` scripts. Production is the last
place you should be debugging; the troubleshooting table at the bottom
exists because of the times we didn't follow that rule.

## 1. Square app (one-time)

1. Sign in at [developer.squareup.com](https://developer.squareup.com)
2. Create an app → note the **Personal Access Token**
3. Webhooks → add a subscription for `payment.updated` pointing at
   `https://preorder.yourdomain.com/webhooks/square` → note the
   **signature key**
4. Locations → note the **location ID** for online orders
5. Optional: enable Cash App Pay in Dashboard → Settings → Checkout

## 2. Configure

```bash
cp tailgate.yaml.example tailgate.yaml   # policy config (never committed; git-ignored)
cp .env.example .env                     # secrets (never committed)
```

Fill `.env` (see the README table for sources). Set `server.base_url` to
the **public** URL — webhook signatures verify against it, not the
internal address your proxy sees.

## 3. Sales tax

Sales tax is **off by default** and **not** added by tailgate itself:
checkout charges exactly the item + delivery-fee total
(`total_with_fee_cents`) unless you configure a rate. Two Square mechanisms
exist and they behave differently on payment links (verified on a real
account, 2026-09-28):

| Mechanism | Payload | Behavior |
|---|---|---|
| **Catalog tax auto-application** (what this instance uses) | `order.taxes: [{percentage, type: ADDITIVE, scope: ORDER}]` | Always applies. The rate lives in the local (never-committed) `tailgate.yaml`. |
| `pricing_options.auto_apply_taxes` | `{"auto_apply_taxes": true}` | **Silently collects nothing** when the Dashboard's *Online pickup sales* override is set to *Not collecting* — verified: order created with `total_tax_money: 0`. Don't rely on it. |

**To collect tax:** set the rate in `tailgate.yaml`:

```yaml
rails:
  square:
    tax_percent: 2.0        # null/absent = no tax
    tax_name: NC Sales Tax  # receipt line label
```

Square then adds tax on top of the line items (items and delivery-fee line
alike) and reports it in its tax reports and on the receipt.

**Refunds already handle the added tax.** `SquareRail.refund()` reads the
charged total from the Payments API (`payment.total_money`) and refunds
that — not `total_with_fee_cents` — so Square's tax is returned in full
even though tailgate never computed it.

**Keep a catalog tax configured too** if you also sell in person: the
in-person POS path uses the Dashboard tax, and the two must agree. Verify
with a scratch payment link (create one via the API, `GET /v2/orders/{id}`,
check `total_tax_money`, then `DELETE` the link) rather than a real
customer order.

**Totals shown in tailgate are pre-tax.** tailgate never computes the tax,
so `total_with_fee_cents` is a *subtotal* and the status page, admin table,
and event payloads label it that way, adding "sales tax added at checkout"
when a rate is configured. The authoritative charged total is whatever
Square collects (line items + delivery fee + tax).

**Processing fee:** Square's fee (payment links: 3.3% + 30¢) is deducted
from the payout, never charged to the buyer, and applies to the full
charged total including tax. It is not configurable on hosted checkout —
Square does not support surcharging card payments on payment links, so
cover it in your prices.

**Sandbox caveat:** tax behavior on payment links differs between sandbox
and production — verify on a real production link (refund yourself).

Confirm your applicable rate with your state revenue department before
enabling.

## 4. Expose the service

Point your reverse proxy or tunnel at the service port (compose binds
`127.0.0.1:8000`; adjust `server.db_path` to a mounted volume). The
service must be reachable by Square's webhook endpoint over HTTPS.

Verify the proxy gotchas from the README before launch:

- [ ] `server.base_url` matches the public hostname exactly
- [ ] honeypot field name tested in a real browser with autofill data
- [ ] `orders_per_hour_per_ip` sized for shared-IP households
- [ ] any custom outbound webhook calls use a non-default User-Agent

## 5. Seed drops

```bash
python scripts/seed_drops.py \
  --schedule docs/examples/schedule.yaml \
  --catalog docs/examples/catalog.yaml \
  --base-url https://preorder.yourdomain.com \
  --password "$TAILGATE_ADMIN_PASSWORD" \
  --weeks 4 --cutoff-hours 48 --dry-run   # then without --dry-run
```

`--cutoff-hours` must be ≥ the API's lead-time floor (48h). Verify in the
owner console (`/admin/drops`).

Seeding is a manual/operational step — nothing in CI does it. A seed that is
not re-run before the last seeded drop's cutoff passes leaves the store with
zero orderable drops: the customer pages hide every add-to-cart control on
purpose (fail-soft UI), so the site *looks* fine but sells nothing.
`tailgate health` fails this on purpose now (see below); re-run the seeder
forward through the season to clear it.

## 5c. What health checks mean

`tailgate health --base-url <api> [--site-base-url <public site>]`:

- counts **open** drops only (option `status: "open"`) — closed drops are
  listed for old-order lookups but order nothing, so counting them kept the
  15-min CI green for a week while customers could not order (2026-10-04).
- `--orderable-window-days 15` (default): at least one open drop must pick up
  within that window, not just exist far out — otherwise the *next* market is
  never orderable. `0` disables.
- `--site-base-url https://www.example.com` walks what a customer browser
  walks: home page must carry `preorder.js` + `TAILGATE_API_BASE` +
  add-group markup, the order-status page must carry `TAILGATE_MARKETS`, a
  baked local/demo API base fails, and the **baked** API base must itself
  report an open drop — a stale build pointing elsewhere is the same
  symptom from the customer's seat.
- Cloudflare proxies 403 the default python user agent; site checks and the
  baked-base fetch send a browser UA on purpose.
## 6. Acceptance test (before announcing anything)

Run one real order through the whole lifecycle:

1. Place an order from your real site → hosted form → Square checkout
2. Pay with a real card (refund yourself after)
3. Confirm: order flips to **paid** (webhook), notification route fires,
   recovery email arrives
4. Cancel via the magic link → confirm automatic refund + capacity
   released

If any step fails, the table below usually names the cause in one line.

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| Square webhook → HTTP 401 | signature verified against the wrong URL (internal vs public) | verify against `server.base_url`; keep it equal to the public hostname |
| Payment captured, order stays pending | Square checkout payment missing `payment.reference_id` | tailgate falls back to a Square order lookup; if the order is still unknown, replay a corrected `payment.updated` webhook body with the order ref |
| Outbound webhook returns 403, error code 1010 | Cloudflare bot protection blocks default python user-agents | send a browser-like/custom User-Agent (tailgate's routes already do) |
| Real customer sees "Something went wrong", API returns 200 | honeypot field autofilled by the browser | rename `spam.honeypot_field` away from autofill tokens (`website`, `url`, `homepage`); test with saved autofill |
| Random 429 at checkout | `orders_per_hour_per_ip` too tight for shared IPs | raise the limit (default 10) |
| Discord card never appears | webhook URL malformed (e.g. a bot token pasted instead) | URL format is `https://discord.com/api/webhooks/<id>/<token>`; test with a direct POST first |
| Route send fails silently | notification sends are fire-and-forget on a background thread | test the route URL directly (curl/POST), then re-fire the event |
| Drop creation rejected | cutoff inside the API lead-time floor | seed with `--cutoff-hours 48` or more |
| Site looks fine, customers cannot order anything | zero **open** drops — the seeder was never re-run after the last seeded cutoff passed; closed drops still list on availability | re-run `seed_drops.py` forward through the season; `tailgate health` now fails until an open drop exists |
| Ordering markup missing from a live page / API base bakes localhost | a demo build, or a source change that lost the markup | rebuild with the production `TAILGATE_API_BASE`; `--site-base-url` on `tailgate health` catches this from the public side |
| Checkout shows no sales tax | `tax_percent` unset, or a stale config the container didn't reload | set `rails.square.tax_percent`, then `docker compose up -d`; probe with a scratch payment link — see §3 |
| Admin login loops | password mismatch or cookie rejected (insecure context) | check `TAILGATE_ADMIN_PASSWORD`; admin requires HTTPS in production |

## Operations notes

- **Order lifecycle**: `pending → paid → fulfilled | no_show`, with
  `canceled` (auto-refund before cutoff) and `expired` (grace window).
  Capacity is reserved by *paid* orders only.
- **Replays are no-ops**: webhook processing is idempotent, so re-sending
  a `payment.updated` body is safe.
- **Secrets**: environment variables only. `tailgate.yaml` holds instance
  policy/identity and is never committed (git-ignored); start from
  `tailgate.yaml.example`.
