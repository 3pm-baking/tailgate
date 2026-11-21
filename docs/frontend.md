# Front-end integration guide

How to consume tailgate from your own website. The service ships a hosted
order form and status pages, so a working integration can be as little as
one link — but the API lets you build the pre-order experience directly
into your site: availability badges, a custom cart, an order-status chip.

The API is a stable versioned contract (`/api/v1/*`). The service is
CORS-locked to your site's origin (`server.site_origin`), so browser
JavaScript can call it directly — no server of your own needed.

## Endpoints

| Endpoint | Method | Auth | Purpose |
|---|---|---|---|
| `/api/v1/availability` | GET | public | what's on offer, remaining counts, open/closed |
| `/api/v1/orders` | POST | public | create an order → payment redirect |
| `/api/v1/orders/{ref}?token=` | GET | magic token | order status (the link customers receive) |
| `/api/v1/orders/lookup` | POST | public | email magic links for a contact's orders |
| `/api/v1/orders/{ref}/cancel` | POST | magic token | self-service cancellation before cutoff |
| `/health` | GET | public | uptime probe |

## 1. Availability widget

The quickest integration needs no code of your own. The service serves its
own widget, packaged with the API it talks to:

```html
<div id="tailgate-widget"></div>
<script src="https://preorder.yourdomain.com/widget/tailgate-widget.js"></script>
```

The widget renders drops with open/closed badges and sold-out states, and
hands off to the hosted order form. Self-hosting the file instead of
copying it is also fine (see the usage header in the file itself).

The raw API underneath:

```js
const res = await fetch("https://preorder.yourdomain.com/api/v1/availability");
const { drops } = await res.json();
```

Each drop:

```jsonc
{
  "drop_id": "2026-09-29",
  "items": [{
    "slug": "cheesecake", "name": "Cheesecake",
    "capacity": 6, "remaining": 4, "sold_out": false,
    "units": [
      {"name": "slice", "price_cents": 600, "price": "6.00",
       "fulfillment_types": ["pickup"]},
      {"name": "whole", "price_cents": 5400, "price": "54.00",
       "fulfillment_types": ["pickup", "delivery"]}
    ]
  }],
  "fulfillment_options": [{
    "type": "pickup",
    "cutoff": "2026-09-28T18:00:00-04:00",
    "pickup_at": "2026-09-29T15:30:00-04:00",
    "status": "open",                  // "open" | "closed"
    "next_open_drop_id": "2026-10-06", // present when closed
    "pickup_points": [{"slug": "my-market", "label": "My Market",
                       "window_start": "15:30", "window_end": "18:30"}]
  }]
}
```

Rendering rules that make the widget feel right:

- Show `remaining` when it's low ("2 left"), hide it when plentiful —
  scarcity is information, not decoration
- A closed drop is still worth rendering: show "Closed — next opens
  <date>" using `next_open_drop_id` instead of hiding the section
- `sold_out` items stay visible with a disabled state; customers who
  wanted them should see what they missed
- Prices are `price_cents` (integer); `price` is a preformatted string —
  prefer the string for display, the cents for math
- Filter units by the fulfillment type you're offering; a slice may be
  pickup-only while a whole is also deliverable

## 2. Creating an order

```js
const res = await fetch("https://preorder.yourdomain.com/api/v1/orders", {
  method: "POST",
  headers: {"Content-Type": "application/json"},
  body: JSON.stringify({
    drop_id: "2026-09-29",
    fulfillment_type: "pickup",
    pickup_point: "my-market",
    lines: [{item: "cheesecake", unit: "slice", quantity: 2}],
    name: "Jane Doe",
    contact: "jane@example.com",
    newsletter: false,
    tg_verify: "",          // honeypot: must be empty (see below)
  }),
});
```

Success (201):

```jsonc
{
  "order_ref": "a7cf40da96a7",
  "status_token": "…",                  // keep out of shared URLs
  "status_url": "https://preorder.yourdomain.com/order/a7cf40da96a7?token=…",
  "redirect_url": "https://square.link/…",  // hosted checkout
  "instructions": null,                 // set for non-redirect rails (cash)
  "total_cents": 1200
}
```

Send the customer to `redirect_url` (`window.location.href = …`). Payment
completion is confirmed by the payment provider's webhook — **never** by
the client. The `status_url` is the customer's magic link: bookmarkable,
used for status and self-service cancellation.

Error handling:

| Status | Meaning | UX |
|---|---|---|
| 422 | invalid input (`detail` has field errors) | fix the form |
| 400 | business rule (`error` = reason, e.g. `sold_out`, `over_capacity`; `remaining` included) | show remaining counts |
| 409 | `past_cutoff` | offer the next drop (`next_open_drop_id`) |
| 429 | per-IP order rate limit | "try again later" |
| 200 + no order | honeypot tripped (bot) | pretend success; do nothing |

**The honeypot field**: include the hidden field named by
`spam.honeypot_field` (default `tg_verify`) in your form, always empty.
Humans never see it; bots fill it and get a fake success. The name must
dodge browser autofill — never use `website`, `url`, or `homepage`.

## 3. Order status chip

For a "my order" chip on your site, fetch with the customer's token (from
`status_url` or your own storage of it):

```js
const res = await fetch(
  `https://preorder.yourdomain.com/api/v1/orders/${ref}?token=${token}`
);
const order = await res.json();
// {order_ref, status, lines, total_cents, drop_id, pickup_point,
//  pickup_at, cancellable, cancellation_deadline}
```

- `status`: `pending → paid → fulfilled | no_show`, or `canceled` /
  `expired`
- `cancellable` is true until the earlier of the ordering cutoff and the
  refund floor (`cancellation_deadline`, ISO) — disable the cancel button
  past it
- `pickup_at` and `pickup_point` are raw; render human text (the hosted
  status page does this for you if you'd rather link out)

## 4. Order lookup ("find my order")

```js
await fetch("https://preorder.yourdomain.com/api/v1/orders/lookup", {
  method: "POST",
  headers: {"Content-Type": "application/json"},
  body: JSON.stringify({contact: "jane@example.com"}),
});
```

Emails magic links for that contact's active orders. The response is
uniform whether or not orders exist (no email enumeration) — always show
the generic "If an order exists…" message. Rate-limited per IP.

## 5. Cancellation

```js
await fetch(
  `https://preorder.yourdomain.com/api/v1/orders/${ref}/cancel`,
  {method: "POST", headers: {"Content-Type": "application/json"},
   body: JSON.stringify({token})}
);
```

Refund is automatic (Square Refunds API) and capacity is released. Past
the deadline the API returns 400 with the reason.

## Design rules for consumers

- **Never compute prices client-side.** Totals come from the server
  (`total_cents`); the client only displays them.
- **Treat the API as the only source of truth for availability.** Don't
  cache `remaining` across page loads longer than a few seconds —
  capacity moves in real time.
- **Keep `status_token` out of analytics URLs.** It grants order access.
- **Fail soft.** If the availability fetch fails, render the page without
  the widget (or with stale data + a retry), never a broken page.
- **Respect rate limits.** Availability is per-IP limited like everything
  else; don't poll it in a tight loop.
