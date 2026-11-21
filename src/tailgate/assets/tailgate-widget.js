/**
 * tailgate widget — the canonical front-end consumer of the tailgate API.
 *
 * Packaged with the service and served by it at /widget/tailgate-widget.js,
 * so an integration never copies files and the widget is always in sync
 * with the API contract it talks to. The integration tests execute this
 * contract against a live server.
 *
 * Usage (paste into any page, no build step):
 *   <div id="tailgate-widget"></div>
 *   <script src="https://preorder.example.com/widget/tailgate-widget.js"></script>
 *
 * Self-hosting the file also works: point window.TAILGATE_API_BASE at the
 * service's public URL and call initTailgateWidget() after load.
 */
"use strict";

const TG_STORAGE_KEY = "tailgate_order";

async function initTailgateWidget() {
  const container = document.getElementById("tailgate-widget");
  if (!container) return;
  const apiBase = (window.TAILGATE_API_BASE || "").replace(/\/$/, "");
  if (!apiBase) {
    container.innerHTML = "";
    return;
  }
  try {
    const res = await fetch(`${apiBase}/api/v1/availability`);
    if (!res.ok) throw new Error(`availability ${res.status}`);
    const data = await res.json();
    container.innerHTML = "";
    renderOrderChip(container, apiBase);
    renderAvailability(container, data);
  } catch (err) {
    // fail-soft: the site must never break because pre-orders are down
    container.innerHTML =
      '<p class="tg-unavailable">Pre-orders are unavailable right now.</p>';
  }
}

function renderAvailability(container, data) {
  for (const drop of data.drops) {
    const section = document.createElement("section");
    section.className = "tg-drop";

    for (const opt of drop.fulfillment_options) {
      const line = document.createElement("p");
      line.className = "tg-fulfillment";
      const badge = document.createElement("span");
      badge.className = "tg-badge" + (opt.status === "closed" ? " tg-badge--closed" : "");
      badge.textContent = opt.type;
      line.appendChild(badge);

      if (opt.status === "open") {
        line.appendChild(document.createTextNode(` order by ${formatCutoff(opt.cutoff)}`));
      } else {
        // closed: keep visible, disabled, with a "too late" tooltip
        const closed = document.createElement("span");
        closed.className = "tg-closed";
        closed.title = `Orders for this pickup closed ${formatCutoff(opt.cutoff)}.` +
          (opt.next_open_drop_id ? ` Next pickup: ${opt.next_open_drop_id}.` : "");
        closed.textContent = " closed";
        const lock = document.createElementNS("http://www.w3.org/2000/svg", "svg");
        lock.setAttribute("viewBox", "0 0 16 16");
        lock.setAttribute("class", "tg-icon");
        lock.innerHTML =
          '<path d="M4 7V5a4 4 0 0 1 8 0v2h1a1 1 0 0 1 1 1v6a1 1 0 0 1-1 1H3a1 1 0 0 1-1-1V8a1 1 0 0 1 1-1h1zm2 0h4V5a2 2 0 1 0-4 0v2z"/>';
        closed.prepend(lock);
        line.appendChild(closed);
      }
      section.appendChild(line);
    }

    for (const item of drop["items"]) {
      const card = document.createElement("div");
      card.className = "tg-item" + (item.sold_out ? " tg-item--sold-out" : "");
      const name = document.createElement("strong");
      name.textContent = item.name;
      card.appendChild(name);
      if (item.sold_out) {
        const badge = document.createElement("span");
        badge.className = "tg-badge tg-badge--closed";
        badge.textContent = "sold out";
        card.appendChild(badge);
      } else if (item.remaining !== null) {
        const left = document.createElement("span");
        left.className = "tg-remaining";
        left.textContent = `${item.remaining} left`;
        card.appendChild(left);
      }
      for (const unit of item.units) {
        const row = document.createElement("div");
        row.className = "tg-unit";
        row.textContent = `${unit.name} — $${unit.price}`;
        card.appendChild(row);
      }
      section.appendChild(card);
    }

    const cta = document.createElement("a");
    cta.className = "tg-cta";
    cta.href = `${window.TAILGATE_API_BASE}/`;
    cta.textContent = "Pre-order";
    section.appendChild(cta);
    container.appendChild(section);
  }
}

function renderOrderChip(container, apiBase) {
  let saved;
  try {
    saved = JSON.parse(localStorage.getItem(TG_STORAGE_KEY) || "null");
  } catch {
    saved = null;
  }
  if (!saved || !saved.ref) return;
  const chip = document.createElement("a");
  chip.className = "tg-chip";
  chip.href = `${apiBase}/order/${saved.ref}?token=${encodeURIComponent(saved.token)}`;
  chip.textContent = `Your order for ${saved.pickup || "pickup"} — view`;
  container.prepend(chip);
}

function formatCutoff(iso) {
  try {
    return new Date(iso).toLocaleString([], {
      weekday: "short", hour: "numeric", minute: "2-digit",
    });
  } catch {
    return iso;
  }
}

if (typeof document !== "undefined") {
  const boot = () => initTailgateWidget();
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
}
