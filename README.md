# tailgate

[![CI](https://github.com/3pm-baking/tailgate/actions/workflows/ci.yml/badge.svg)](https://github.com/3pm-baking/tailgate/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.13+](https://img.shields.io/badge/python-3.13%2B-blue.svg)](pyproject.toml)

Self-hosted pre-order engine for market vendors.

Customers pre-order from a rotating menu for market-booth pickup, pay through
the vendor's own payment account, and the vendor manages everything through a
light owner console and CLI. **No platform fee. Your data, your database, your
website.**

```
customer → your website (widget) → hosted order form → your payment rail
                                     ↓ webhook
                              your database → owner console / CLI / analytics
```

## Why

Hosted platforms (Shopify + apps, farm SaaS) charge a platform fee on every
order — commonly a few percent per order or $50-$400 a month *on top of*
payment processing — and keep your order data in their dashboard, gone when
you cancel.

tailgate adds $0. You bring your own payment processing, and the processing
rate is whatever your own account charges; tailgate never takes a cut. The
built-in Square rail uses Square's Checkout API, billed at Square's Online
API rate (2.9% + 30¢ in the US, on every account tier including free) —
cheaper than Square's own free routes (payment links and the free Square
Online store bill 3.3% + 30¢) and the same rate as Square's paid plans.
Other processors plug in as rails: a rail is a small adapter (create a
hosted checkout, confirm from a signature-verified webhook), and a cash
rail ships built in. Orders land in your own SQLite database, joinable with
whatever analytics you already run.

## Core concepts (domain-agnostic)

The core never mentions markets, recipes, or bakeries. Deploying applications
map their own vocabulary onto these types via configuration.

| Term | Meaning |
|---|---|
| **drop** | A selling event with cutoffs and fulfillment options |
| **item** | A pre-orderable product with units, prices, and capacity |
| **unit** | A sellable form of an item (e.g. `slice` vs `whole`), each with its own price and allowed fulfillment types |
| **pickup point** | A place/time where fulfillment happens |
| **rail** | A payment provider (Square, cash, ...) — pluggable adapter |
| **capacity** | Per-item and per-drop order limits, race-safe |
| **cutoff** | The instant after which a drop stops accepting orders (and cancellations) |

## Architecture

```
┌────────────────────────────────────────────────────┐
│ SERVICE (this package, Docker on your host)        │
│   pure core: models, cutoff + capacity engines     │
│   rails: square (checkout + webhook), cash         │
│   storage: SQLite (your canonical DB)              │
│   owner console: /admin (password, session cookie) │
└─────────────────┬──────────────────────────────────┘
                  │ versioned API — the only bridge
┌─────────────────▼──────────────────────────────────┐
│ API (/api/v1/*)                                    │
│   GET  /api/v1/availability      public, read-only │
│   POST /api/v1/orders            create + redirect │
│   GET  /api/v1/orders/{ref}      magic-link status │
│   POST /api/v1/orders/{ref}/cancel                 │
│   POST /webhooks/{rail}          signature-verified│
└─────────────────┬──────────────────────────────────┘
                  │ JSON only
┌─────────────────▼──────────────────────────────────┐
│ FRONT-END (any static site — fully independent)    │
│   availability widget, badges, order-status chip   │
└────────────────────────────────────────────────────┘
```

**Separation of concerns**: the service owns business rules (cutoffs,
capacity, pricing, state); the API is a stable versioned contract; the
front-end is a pure consumer. Either side can evolve without touching the
other.

## Setup

### 1. Square Developer app (one-time)

1. Sign in at [developer.squareup.com](https://developer.squareup.com) with
   your Square account
2. **Create an app** → note the *Personal Access Token*
3. **Webhooks**: add a subscription for `payment.updated`, pointing at
   `https://preorder.yourdomain.com/webhooks/square`; note the *signature key*
4. **Locations**: note the location ID online orders should attach to
5. **Cash App Pay**: enable in Dashboard → Settings → Checkout (optional)

> **Sales tax:** off by default — tailgate does not add tax itself. To
> collect it, set `rails.square.tax_percent` (e.g. `2.0`) in `tailgate.yaml`;
> tailgate sends an explicit additive order tax so the rate lives in the
> local (never-committed) `tailgate.yaml` and doesn't depend on Square Dashboard toggles. See
> [docs/deployment.md § Sales tax](docs/deployment.md#3-sales-tax).

### 2. Configure

```bash
cp tailgate.yaml.example tailgate.yaml   # policy config (never committed; git-ignored)
cp .env.example .env                     # secrets (never committed)
```

Fill in `.env`:

| Variable | Source |
|---|---|
| `SQUARE_ACCESS_TOKEN` | Square Developer dashboard |
| `SQUARE_WEBHOOK_SIGNATURE_KEY` | Square webhook subscription |
| `TAILGATE_ADMIN_PASSWORD` | your choice (owner console login) |
| `TAILGATE_SESSION_SECRET` | `python -c "import secrets; print(secrets.token_hex(32))"` |
| `SMTP2GO_USERNAME`, `SMTP2GO_PASSWORD` | your SMTP relay (only if `notifier.backend: smtp`) |
| `DISCORD_WEBHOOK_URL` | Discord channel → Integrations → Webhooks → Copy URL (only if a discord route is enabled) |

Edit `tailgate.yaml` for policy: rate limits, spam controls, cancellation
window, newsletter opt-in, publish window. **Secrets never go in this file.**

### 3. Run

```bash
docker compose up -d          # binds 127.0.0.1:8000
curl localhost:8000/health    # {"status": "ok", ...}
```

Point your Cloudflare Tunnel (or reverse proxy) route at port 8000. The
service must be reachable by Square's webhook endpoint over HTTPS.

### 4. Create your first drop

Drops are data, not config — they live in the database and change weekly.
Create one via the owner console:

```bash
curl -X POST https://preorder.yourdomain.com/admin/drops \
  -H "Content-Type: application/json" \
  -b "tg_session=<your admin session>" \
  -d '{
    "id": "2026-09-29",
    "items": [{
      "slug": "cheesecake", "name": "Cheesecake",
      "units": [
        {"name": "slice", "price_cents": 600, "fulfillment_types": ["pickup"]},
        {"name": "whole", "price_cents": 4500, "price_source": "wholesale",
         "fulfillment_types": ["pickup", "delivery"]}
      ]
    }],
    "fulfillment_options": [{
      "type": "pickup",
      "cutoff": "2026-09-28T18:00:00-04:00",
      "pickup_points": [{"slug": "my-market", "label": "My Market"}]
    }],
    "capacity": {"item_caps": {"cheesecake": 6}, "total_cap": 100}
  }'
```

Or drive it programmatically — drops are plain JSON, so a scheduled script
can generate them from your own schedule source:

```bash
python scripts/seed_drops.py \
  --schedule docs/examples/schedule.yaml \
  --catalog docs/examples/catalog.yaml \
  --base-url https://preorder.yourdomain.com \
  --password "$TAILGATE_ADMIN_PASSWORD" --weeks 4 --cutoff-hours 48
```

The script reads a recurring-event schedule and a catalog YAML (formats
documented in `docs/examples/`) and posts one drop per upcoming date. Always
`--dry-run` first.

### 5. Wire up your website

Your static site consumes the API — no server needed:

```js
const res = await fetch("https://preorder.yourdomain.com/api/v1/availability");
const { drops } = await res.json();
// render remaining counts, sold-out states, closed markets (with tooltips)
```

Link your "Pre-order" button to the hosted form (`https://preorder.yourdomain.com/`)
or embed it in an iframe. The availability endpoint is CORS-locked to your
site's origin (set `server.site_origin`).

To build the pre-order experience directly into your site — availability
badges, a custom cart, an order-status chip — see
[docs/frontend.md](docs/frontend.md) for the API consumption guide.

## Operations

### CLI (`tailgate`)

For questions the console is a poor fit for. Reads the database directly, so
it works with the service stopped and needs no admin password.

```bash
tailgate availability                 # what customers can order right now
tailgate availability --all           # including drops whose cutoff has passed
tailgate drops list                   # every drop, closed ones included
tailgate drops show 2026-10-06-downtown-market
tailgate orders list --status pending
tailgate orders show abc123def456     # lines, totals, lifecycle timeline
tailgate logs --since 48              # order events, newest first
tailgate health --base-url http://127.0.0.1:8010
```

- `--json` (before or after the subcommand) for machine-readable output;
  stdout is data, stderr is problems
- `--db` / `TAILGATE_DB` select the database
- Customer contacts are always masked
- `drops delete` refuses when the drop has orders — the same guard the console
  and API apply — and needs `--write` to confirm
- `health` is the same check CI runs: contract fields present, at least one open
  drop, lead-time floor honoured, no stray drops. Point it at `localhost` on
  the host running the service; a CDN in front will 403 a default user agent

### Owner console (`/admin`)

- **Orders**: filter by drop/status; mark fulfilled, no-show, or cancel+refund
- **Drops**: view capacity and cutoffs; upsert drops as JSON; delete a stray
  (withheld when the drop has orders)
- Auth: single password → signed session cookie (HttpOnly, Secure, SameSite).
  Set `admin.tailscale_only: true` to restrict the console to your tailnet.

### Order lifecycle

```
pending → paid (webhook) → fulfilled | no_show
        └→ canceled (auto-refund before cutoff) | expired (grace window)
```

- **Prepaid only by default**: capacity is reserved by *paid* orders; the
  cash rail exists but ships disabled (no baking against ghosts)
- **Cancellation**: self-service via the magic link until the cutoff; the
  refund is automatic via Square's Refunds API and capacity is released
- **Grace window**: an order in flight at the cutoff is honored if payment
  completes within `orders.payment_grace_minutes`

### Newsletter opt-in

Set `newsletter.enabled` with your Listmonk API URL and list ID. The checkout
form shows a checkbox (**unchecked by default** — cleanest consent); checked
subscribers are added to Listmonk with *pending* status, so your existing
double-opt-in flow confirms them.

### Email & notifications

Two independent channels, both off until configured:

**Recovery notifier** (transactional email): customers get a magic link to
their order at checkout; if they lose it, the order-lookup form emails the
link again. Configure under `notifier:` — backends: `none` (default),
`smtp` (any relay; credentials from `SMTP2GO_USERNAME`/`SMTP2GO_PASSWORD`),
or `file` (dev: writes messages to `outbox_dir` instead of sending).

**Notification routes** (broadcast fanout): on every order lifecycle event
(created/paid/canceled/fulfilled) tailgate POSTs a payload to each enabled
route under `notifications.routes`:

- `discord` — rich embed card (order, total, items, customer, pickup) via a
  Discord webhook URL
- `webhook` — generic JSON POST to any consumer (Zapier, n8n, your own
  endpoint)
- `file` — dev/demo: writes payloads to `outbox_dir`

Route sends are fire-and-forget on a background thread — a slow or down
consumer never blocks checkout. Outbound calls use a custom User-Agent;
some CDNs (Cloudflare bot protection, error 1010) reject default python
user-agents.

### Deploying behind a proxy or tunnel

Four gotchas that only show up in production — all handled by default, but
worth verifying before launch:

1. **Webhook signatures verify against the public URL.** Square signs the
   notification URL it was given; tailgate verifies against
   `server.base_url`. If you change the public hostname, update
   `base_url` — a mismatch fails signature verification with HTTP 401.
2. **Outbound webhooks need a non-default User-Agent.** Cloudflare bot
   protection (error 1010) blocks default python user-agents on
   `discord.com` and similar. tailgate sends a custom UA; if you add your
   own HTTP calls, do the same.
3. **Honeypot field names must dodge browser autofill.** The hidden spam
   field is checked server-side; if its name matches an autofill heuristic
   (`website`, `url`, `homepage`), browsers silently fill it and real
   customers are rejected with a fake success. The default (`tg_verify`) is
   safe; if you rename it, test in a real browser with saved autofill data.
4. **Rate limits are per IP.** Households and offices share one public IP,
   so `orders_per_hour_per_ip` (default 10) must be generous. A too-tight
   limit looks like random 429s at checkout.

The full go-live runbook and a troubleshooting table live in
[docs/deployment.md](docs/deployment.md).

## Security model

- Availability endpoint: read-only, no PII, CORS-locked, rate-limited,
  cache-friendly — safe to expose
- All money math (totals, fees, minimums) computed server-side; the client
  never sets prices
- Webhook: HMAC-SHA256 signature verification + idempotent processing
  (replays are no-ops)
- Secrets in environment variables only; policy config contains no secrets
- Admin: password login, HttpOnly/Secure/SameSite cookie, optional
  Tailscale-only binding

## Development

**Local testing is the priority**: everything is verifiable before you touch
a production deployment. The demo harness (`tests/integration/demo.py`)
runs the full stack — API, hosted order form, Square sandbox checkout,
notification outbox — on localhost, so you can place orders, replay
webhooks, and inspect the console without any live credentials. Prefer
proving a change locally (tests → demo harness → dry-run scripts) over
debugging in production; the troubleshooting table in
[docs/deployment.md](docs/deployment.md) exists because of the times we
didn't.

```bash
uv sync --group dev
uv run python -m pytest          # full suite (unit + API integration)
uv run ruff check .              # lint
uv run ruff format .             # format
```

Tests use `httpx.MockTransport` for the Square rail and FastAPI's
`TestClient` — no network access, fully deterministic.

## Roadmap

- [x] Confirmation emails (recovery notifier, SMTP backend)
- [x] Notification routes (Discord, generic webhook, file)
- [ ] `publish` command: generate drops from a schedule source with notice rules
- [ ] Delivery fulfillment (v1.5): addresses, zones, tiered fees
- [ ] Storage adapter interface (Postgres)
- [ ] Additional rails (Stripe, manual Venmo)
- [ ] Extraction to a standalone open-source repository

## Extraction-ready

This package is developed so it can be split out into its own repository at
any time without untangling history:

- `src/tailgate/` contains **zero instance-specific code** — no vendor
  names, no hardcoded schedules, no business data. An instance is purely
  configuration (`tailgate.yaml` + `.env`) plus the consuming static site.
- Docs, scripts, and example configs stay vendor-agnostic; worked examples
  live in `docs/examples/` and are labeled as examples.
- New generic capabilities (notifiers, routes, rails) ship with a config
  example, a README mention, and test coverage — so the public surface is
  documented before anyone depends on it.

A future split is then just `git subtree split` of this directory plus
standalone CI — the docs already stand alone.

## License

MIT
