# tailgate

Self-hosted pre-order engine for market vendors.

Customers pre-order from a rotating menu for market-booth pickup, pay
through the vendor's own payment account, and the vendor manages
everything through a light owner console and CLI. **No platform fee.
Your data, your database, your website.**

```
customer → your website (widget) → hosted order form → your payment rail
                                     ↓ webhook
                              your database → owner console / CLI / analytics
```

## Start here

- **Installation & deployment** — config, Square app setup, running
  for real, and troubleshooting. Start with local testing.
- **Frontend guide** — embed the hosted form with one link, or build
  the preorder experience into your own site against the versioned
  `/api/v1/*` contract.
- **Examples** — a generic catalog and seed schedule you can copy
  and edit for your own events.

The full rationale, architecture, and operations reference live in
the [project README](https://github.com/3pm-baking/tailgate).
