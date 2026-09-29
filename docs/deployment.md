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
cp tailgate.yaml.example tailgate.yaml   # policy config (committed)
cp .env.example .env                     # secrets (never committed)
```

Fill `.env` (see the README table for sources). Set `server.base_url` to
the **public** URL — webhook signatures verify against it, not the
internal address your proxy sees.

## 3. Sales tax

Sales tax is **off by default** and **not** added by tailgate itself:
checkout charges exactly the item + delivery-fee total
(`total_with_fee_cents`). Square only applies tax when the API payload says
so — taxes configured in the Square Dashboard do **not** auto-apply to
payment links built from ad hoc line items.

**To collect tax (option A, implemented):** create the tax in the Square
Dashboard (Settings → Payments → Sales taxes) with *applies to custom
amounts* enabled, then set the config flag:

```yaml
rails:
  square:
    auto_apply_taxes: true   # passes pricing_options: {auto_apply_taxes: true}
```

Square then applies the location's eligible catalog taxes to the checkout
line items (items and delivery-fee line alike) and shows a tax line on the
receipt. The rate itself stays in the Square UI; tailgate has no opinion
about it.

**Refunds already handle the added tax.** `SquareRail.refund()` reads the
charged total from the Payments API (`payment.total_money`) and refunds
that — not `total_with_fee_cents` — so Square's tax is returned in full
even though tailgate never computed it.

Alternative policies, if you need per-order control instead:

| Option | How | Trade-offs |
|---|---|---|
| **B. Config-driven order tax** | `order.taxes: [{percentage, type: ADDITIVE, scope: ORDER}]` from a `rails.square.tax_percent` field | Rate lives in `tailgate.yaml`; needs a rail change |
| **C. Tax as a line item** | Compute tax in tailgate, add a "Sales tax" ad hoc line item | No Square-side config; Square reports it as revenue, not tax |
| **D. Tax-inclusive (`INCLUSIVE`)** | `order.taxes` with `type: INCLUSIVE` | Total unchanged; receipt shows included-tax breakdown |
| **E. Status quo** | Prices are already tax-inclusive; back-calculate at filing: `revenue × rate / (1 + rate)` | Zero code; tax not shown on receipt; filing math is manual |

**Dashboard-only path:** the *Online delivery and pickup tax overrides*
(Settings → Payments → Sales taxes) also govern payment links — setting
*Online pickup sales* to *Apply default rates for pickup sales tax* can
make checkout collect the location's default tax. Manual destination-based
rates are **not** supported on payment links. Set the config flag
regardless: it is what makes the behavior explicit and independent of
dashboard toggles.

**Processing fee:** Square's fee (payment links: 3.3% + 30¢) is deducted
from the payout, never charged to the buyer, and applies to the full
charged total including tax. It is not configurable on hosted checkout —
Square does not support surcharging card payments on payment links, so
cover it in your prices.

**Sandbox caveat:** tax preview on payment links is unreliable in the
Square sandbox — verify with a real production link (refund yourself).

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
| Checkout shows no sales tax | `auto_apply_taxes` off and/or the dashboard pickup tax override is "Not collecting" | set `rails.square.auto_apply_taxes: true` and *Online pickup sales* → *Apply default rates* — see §3 |
| Admin login loops | password mismatch or cookie rejected (insecure context) | check `TAILGATE_ADMIN_PASSWORD`; admin requires HTTPS in production |

## Operations notes

- **Order lifecycle**: `pending → paid → fulfilled | no_show`, with
  `canceled` (auto-refund before cutoff) and `expired` (grace window).
  Capacity is reserved by *paid* orders only.
- **Replays are no-ops**: webhook processing is idempotent, so re-sending
  a `payment.updated` body is safe.
- **Secrets**: environment variables only; `tailgate.yaml` holds policy
  and is safe to commit.
