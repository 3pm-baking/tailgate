"""FastAPI application — thin routes over the service layer.

Route trees are separated: public (customer), admin (owner console), and the
rail webhook. The API is the only bridge to external front-ends.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError

from ..ics import delivery_run_ics, order_event_ics
from ..rails import RailError
from ..rails.cash import CashRail
from ..rails.square import SquareRail
from ..service import OrderError, TailgateService
from ..storage.sqlite import SQLiteStorage
from .schemas import CreateOrderRequest, QuoteRequest

TEMPLATES_DIR = Path(__file__).parent.parent / "templates"
ASSETS_DIR = Path(__file__).parent.parent / "assets"


def build_rails(config):
    rails = {}
    sq = config.rails.square
    if sq.enabled and sq.access_token and sq.location_id:
        rails["square"] = SquareRail(
            access_token=sq.access_token,
            location_id=sq.location_id,
            api_version=sq.api_version,
            environment=sq.environment,
            webhook_signature_key=sq.webhook_signature_key,
            tax_percent=sq.tax_percent,
            tax_name=sq.tax_name,
        )
    rails["cash"] = CashRail()
    return rails


def _build_newsletter(cfg):
    from ..newsletter import NewsletterClient

    if not cfg.newsletter.enabled:
        return None
    return NewsletterClient(cfg.newsletter)


def _build_notifier(cfg):
    from ..notifier import EmailNotifier

    if not cfg.notifier.enabled:
        return None
    return EmailNotifier(cfg.notifier)


logger = logging.getLogger("tailgate")


class RateLimiter:
    """In-memory sliding-window limiter, per key (IP)."""

    def __init__(self, limit: int, window_seconds: float = 60.0) -> None:
        self.limit = limit
        self.window = window_seconds
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        hits = self._hits[key]
        while hits and now - hits[0] > self.window:
            hits.popleft()
        if len(hits) >= self.limit:
            return False
        hits.append(now)
        return True


# Body size ceiling for API requests (orders are small JSON; 64KB is generous)
MAX_BODY_BYTES = 65_536


def create_app(config_path=None, config=None) -> FastAPI:
    if config is not None:
        cfg = config
    else:
        from ..main import load_runtime_config

        env_path = os.environ.get("TAILGATE_CONFIG")
        cfg = load_runtime_config(Path(env_path) if env_path else config_path)
    storage = SQLiteStorage(cfg.server.db_path)
    storage.migrate()
    service_instance = TailgateService(
        cfg,
        storage,
        build_rails(cfg),
        newsletter=_build_newsletter(cfg),
        notifier=_build_notifier(cfg),
    )
    limiter = RateLimiter(cfg.server.rate_limit.requests_per_minute)
    order_limiter = RateLimiter(cfg.server.rate_limit.orders_per_hour_per_ip, window_seconds=3600)
    lookup_limiter = RateLimiter(
        cfg.notifier.lookup_emails_per_contact_per_hour, window_seconds=3600
    )
    # quoting hits a paid routing API; its budget is its own
    quote_limiter = RateLimiter(cfg.server.rate_limit.quotes_per_hour_per_ip, window_seconds=3600)

    if not cfg.server.admin.password or not cfg.server.admin.session_secret:
        logging.getLogger("tailgate").warning(
            "admin.password or admin.session_secret is not configured — "
            "admin login is disabled and status tokens use an ephemeral secret. "
            "Set both before going live."
        )

    # docs/redoc/openapi all disabled: the schema serves the full route list
    # (including admin endpoints) to anyone who asks.
    app = FastAPI(
        title="tailgate", version="0.1.0", docs_url=None, redoc_url=None, openapi_url=None
    )
    # uvicorn configures its own loggers only; without a root handler our
    # INFO output (quote latency lines, security events) never reaches docker
    # logs, which is exactly where the ops story needs it
    logging.basicConfig(level=logging.INFO, format="%(levelname)s:%(name)s:%(message)s")
    app.state.tailgate_service = service_instance  # test/introspection hook
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

    # -- shippable front-end components -----------------------------------
    # The canonical widget is packaged with the service, so an integration
    # never copies files: point a <script> at this URL and the widget is
    # always in sync with the API it talks to.
    @app.get("/widget/tailgate-widget.js")
    async def widget_script() -> Response:
        return FileResponse(
            ASSETS_DIR / "tailgate-widget.js",
            media_type="text/javascript",
            headers={"Cache-Control": "public, max-age=300"},
        )

    if cfg.server.site_origin:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=[cfg.server.site_origin],
            allow_methods=["GET", "POST"],  # site JS creates orders + cancels cross-origin
            allow_headers=["*"],
        )

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        if (
            request.headers.get("content-length")
            and int(request.headers["content-length"]) > MAX_BODY_BYTES
        ):
            return JSONResponse({"detail": "Request body too large"}, status_code=413)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
            "connect-src 'self'; frame-ancestors 'none'"
        )
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        return response

    def client_ip(request: Request) -> str:
        # Behind Cloudflare, CF-Connecting-IP is set by the edge and cannot be
        # spoofed by the client. Never trust client-supplied X-Forwarded-For.
        cf_ip = request.headers.get("cf-connecting-ip", "").strip()
        if cf_ip:
            return cf_ip
        return request.client.host if request.client else "unknown"

    def guard(request: Request) -> None:
        if not limiter.allow(client_ip(request)):
            # Logged so abuse spikes survive restarts and show up in docker
            # logs (rate limiter state itself is in-memory, unlogged).
            logger.warning(
                "rate_limit: 429 on %s %s from %s",
                request.method,
                request.url.path,
                client_ip(request),
            )
            raise HTTPException(status_code=429, detail="Too many requests")

    # -- public API --------------------------------------------------------
    @app.get("/health")
    def health() -> dict:
        return {"status": "ok", "time": datetime.now(UTC).isoformat()}

    @app.get("/api/v1/availability")
    def availability(request: Request) -> dict:
        guard(request)
        return service_instance.availability()

    @app.post("/api/v1/quote")
    async def quote_delivery(request: Request) -> JSONResponse:
        """Address -> {ok, minutes_one_way, fee_cents | reason, message}.

        Free of side effects: nothing stored, so a frontend can quote before
        the cart holds anything. Per-IP budgeted separately because each
        uncached quote costs the routing provider a billable event.
        """
        guard(request)
        if not quote_limiter.allow(client_ip(request)):
            logger.warning("quote_rate_limit: 429 from %s", client_ip(request))
            raise HTTPException(status_code=429, detail="Too many quotes — try again later")
        body = await request.json()
        try:
            spec = QuoteRequest.model_validate(body)
        except ValidationError:
            return JSONResponse(
                {"error": "invalid_input", "message": "Invalid quote request."},
                status_code=422,
            )
        try:
            result = await service_instance.quote_delivery(spec.drop_id, spec.address)
        except OrderError as exc:
            return JSONResponse(
                {"error": exc.reason, "message": exc.message},
                status_code=400,
            )
        return JSONResponse(result)

    @app.post("/api/v1/orders")
    async def create_order(request: Request) -> JSONResponse:
        guard(request)
        if not order_limiter.allow(client_ip(request)):
            logger.warning("order_rate_limit: 429 from %s", client_ip(request))
            raise HTTPException(status_code=429, detail="Too many orders — try again later")
        body = await request.json()
        honeypot = body.get(cfg.server.spam.honeypot_field, "")
        if honeypot:
            # bots fill the hidden field; pretend success without storing
            return JSONResponse({"status": "ok"}, status_code=200)
        try:
            spec = CreateOrderRequest.model_validate(body)
        except ValidationError as exc:
            return JSONResponse(
                {
                    "error": "invalid_input",
                    "message": "Invalid order request.",
                    "detail": exc.errors(),
                },
                status_code=422,
            )
        try:
            result = await service_instance.create_order(
                drop_id=spec.drop_id,
                fulfillment_type=spec.fulfillment_type,
                pickup_point_slug=spec.pickup_point,
                lines_spec=[line.model_dump() for line in spec.lines],
                customer_name=spec.name,
                customer_contact=spec.contact,
                newsletter_opt_in=spec.newsletter,
                rail_slug=spec.rail,
                address=spec.address,
                delivery_date=spec.delivery_date,
            )
        except OrderError as exc:
            status = 400 if exc.reason != "past_cutoff" else 409
            return JSONResponse(
                {"error": exc.reason, "message": exc.message, "remaining": exc.remaining},
                status_code=status,
            )
        order = result.order
        token = result.status_token
        return JSONResponse(
            {
                "order_ref": order.id,
                "status_token": token,
                "status_url": f"{cfg.server.base_url}/order/{order.id}?token={token}",
                "redirect_url": result.payment.redirect_url,
                "instructions": result.payment.instructions,
                "total_cents": order.total_with_fee_cents,
            },
            status_code=201,
        )

    @app.get("/api/v1/orders/{order_ref}")
    def order_status(order_ref: str, token: str, request: Request) -> dict:
        guard(request)
        if service_instance.resolve_status_token(token) != order_ref:
            raise HTTPException(status_code=403, detail="Invalid link")
        order = storage.get_order(order_ref)
        if order is None:
            raise HTTPException(status_code=404, detail="Order not found")
        # the customer-facing cancellation deadline (earlier of the ordering
        # cutoff and the refund floor)
        cancellation_deadline = None
        pickup_at = None
        pickup_label = None
        item_names: dict[str, str] = {}
        drop = storage.get_drop(order.drop_id)
        if drop is not None:
            from ..cutoff import cancellation_deadline as compute_deadline

            cancellation_deadline = compute_deadline(
                drop,
                order.fulfillment_type,
                min_hours_before_pickup=cfg.cancellation.min_hours_before_pickup,
            ).isoformat()
            option = next(
                (o for o in drop.fulfillment_options if o.type == order.fulfillment_type),
                None,
            )
            if option is not None and option.pickup_at is not None:
                pickup_at = option.pickup_at.isoformat()
            if option is not None:
                point = next(
                    (p for p in option.pickup_points if p.slug == order.pickup_point_slug),
                    None,
                )
                if point is not None:
                    pickup_label = point.label
            item_names = {item.slug: item.name for item in drop.items}
        # Human-readable names travel with the order, resolved at read time so a
        # rename in the catalog shows up on old orders. A client that had to
        # build these names from /availability would degrade to printing raw
        # slugs (`Pickup: downtown-market`) whenever availability is unreachable
        # or the drop has aged out of the publish window — which is exactly
        # when a customer opens their receipt.
        lines = []
        for line in order.lines:
            payload = line.model_dump()
            payload["item_name"] = item_names.get(line.item_slug, line.item_slug)
            lines.append(payload)
        return {
            "order_ref": order.id,
            "status": order.status.value,
            "lines": lines,
            "total_cents": order.total_with_fee_cents,
            "drop_id": order.drop_id,
            "pickup_point": order.pickup_point_slug,
            "pickup_label": pickup_label,
            "pickup_at": pickup_at,
            "cancellable": order.status.value in ("pending", "paid"),
            "cancellation_deadline": cancellation_deadline,
            "tax_percent": cfg.rails.square.tax_percent,
            "delivery_address": order.delivery_address,
            "delivery_date": order.delivery_date,
        }

    @app.get("/api/v1/orders/{order_ref}/calendar.ics")
    def order_calendar(order_ref: str, token: str, request: Request) -> Response:
        """RFC 5545 event for the order's pickup, so customers can add it to
        any calendar app. Same bearer-token model as the status endpoint."""
        guard(request)
        if service_instance.resolve_status_token(token) != order_ref:
            raise HTTPException(status_code=403, detail="Invalid link")
        order = storage.get_order(order_ref)
        if order is None:
            raise HTTPException(status_code=404, detail="Order not found")
        drop = storage.get_drop(order.drop_id)
        option = (
            next((o for o in drop.fulfillment_options if o.type == order.fulfillment_type), None)
            if drop is not None
            else None
        )
        if option is None or option.pickup_at is None:
            raise HTTPException(status_code=404, detail="No scheduled pickup for this order")
        point = next((p for p in option.pickup_points if p.slug == order.pickup_point_slug), None)
        domain = cfg.merchant.domain
        if not domain and cfg.server.site_origin:
            from urllib.parse import urlparse

            domain = urlparse(cfg.server.site_origin).hostname or "tailgate.local"
        try:
            ics = order_event_ics(
                order,
                option,
                merchant_name=cfg.merchant.name,
                contact_email=cfg.merchant.contact_email,
                point_label=point.label if point else (order.pickup_point_slug or ""),
                point_address=(point.address or "") if point else "",
                window_start=point.window_start if point else None,
                window_end=point.window_end if point else None,
                tz_name=drop.timezone,
                domain=domain,
                fulfillment_word=order.fulfillment_type.value,
            )
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return Response(
            content=ics,
            media_type="text/calendar; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="pickup-{order.id}.ics"'},
        )

    @app.get("/api/v1/ics")
    def delivery_run_ics_endpoint(
        request: Request,
        date: str,
        address: str,
        order: str = "run",
    ) -> Response:
        """Stateless .ics for a delivery run — calendar-agnostic download.

        Carries only data already published in the Discord run embed (date,
        address, order ref), which is what makes working without a token OK:
        there is nothing here the embed doesn't already show. Guards apply
        like every other route."""
        guard(request)
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", date or ""):
            raise HTTPException(status_code=422, detail="date must be YYYY-MM-DD")
        if len(address) > 300 or len(order) > 80:
            raise HTTPException(status_code=422, detail="invalid parameters")
        ics = delivery_run_ics(
            merchant_name=cfg.merchant.name or "pre-order",
            delivery_date=date,
            address=address,
            order_id=order,
            domain=cfg.merchant.domain
            or (urlparse(cfg.server.site_origin).hostname if cfg.server.site_origin else None)
            or "tailgate.local",
        )
        return Response(
            content=ics,
            media_type="text/calendar; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="delivery-{order}-{date}.ics"'},
        )

    @app.post("/api/v1/orders/lookup")
    async def lookup_orders(request: Request):
        """Email magic links for a contact's active orders.

        Uniform response regardless of whether orders exist — no email
        enumeration. Rate-limited per IP (abuse ceiling for the mail relay).
        """
        if not lookup_limiter.allow(client_ip(request)):
            logger.warning("lookup_rate_limit: 429 from %s", client_ip(request))
            raise HTTPException(status_code=429, detail="Too many requests")
        guard(request)
        body = await request.json()
        contact = (body.get("contact") or "").strip()
        if not contact or "@" not in contact or len(contact) > 200:
            raise HTTPException(status_code=400, detail="Enter a valid email address.")
        summaries = await service_instance.lookup_orders(contact)
        return {
            "sent": True,
            "message": "If an order exists for that email, we've sent the link(s).",
            "orders": summaries,
        }

    @app.post("/api/v1/orders/{order_ref}/cancel")
    async def cancel_order(order_ref: str, request: Request):
        guard(request)
        content_type = request.headers.get("content-type", "")
        if "json" in content_type:
            body = await request.json()
        else:  # form post (status-page button)
            body = dict(await request.form())
        try:
            order = await service_instance.cancel_order(order_ref, token=body.get("token"))
        except OrderError as exc:
            if "json" in content_type:
                return JSONResponse({"error": exc.reason, "message": exc.message}, status_code=400)
            context = status_context(order_ref, body.get("token", ""), {"error": exc.message})
            if context is None:
                raise HTTPException(status_code=401, detail="Invalid link") from exc
            return templates.TemplateResponse(request, "status.html", context, status_code=400)
        if "json" in content_type:
            return {"order_ref": order.id, "status": order.status.value}
        # form post: back to the status page (now showing canceled)
        return RedirectResponse(f"/order/{order.id}?token={body.get('token', '')}", status_code=303)

    # -- rail webhook ------------------------------------------------------
    @app.post("/webhooks/{rail_slug}")
    async def rail_webhook(rail_slug: str, request: Request) -> dict:
        body = await request.body()
        rail = service_instance.rails.get(rail_slug)
        # Only rails with signature verification expose webhooks. Manual rails
        # (cash) have no webhook — they are confirmed by the owner, so an
        # unsigned POST must never be able to mark an order paid.
        if rail is None or not hasattr(rail, "verify_webhook_signature"):
            raise HTTPException(status_code=404, detail="Unknown rail")
        signature = request.headers.get("x-square-hmacsha256-signature", "")
        # Square signs the NOTIFICATION URL; behind the tunnel request.url is
        # the internal address, so verify against the configured public base.
        url = f"{cfg.server.base_url}/webhooks/square"
        if not rail.verify_webhook_signature(body=body, signature=signature, url=url):
            # A valid-signature flood is the probing indicator; keep a
            # permanent record in the container logs.
            logger.warning(
                "webhook_signature_rejected rail=%s from %s", rail_slug, client_ip(request)
            )
            raise HTTPException(status_code=401, detail="Bad signature")
        import json

        payload = json.loads(body)
        # Square payment.updated carries reference_id = our order id; some
        # checkout payments omit it, so fall back to the Square order lookup.
        payment = payload.get("data", {}).get("object", {}).get("payment", {})
        order_ref = payment.get("reference_id")
        if not order_ref and payment.get("order_id") and hasattr(rail, "order_reference"):
            order_ref = await rail.order_reference(payment["order_id"])
        try:
            order = await service_instance.handle_webhook(rail_slug, payload, order_ref)
        except RailError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"handled": order is not None}

    # -- hosted order form (service surface) --------------------------------
    @app.get("/", response_class=HTMLResponse)
    async def form_page(request: Request):
        guard(request)
        data = service_instance.availability()
        return templates.TemplateResponse(
            request,
            "form.html",
            {"availability": data, "config": cfg},
        )

    @app.post("/submit")
    async def submit_form(request: Request):
        guard(request)
        form = await request.form()
        if form.get(cfg.server.spam.honeypot_field):
            return RedirectResponse("/", status_code=303)
        lines_spec = []
        for key in form:
            if key.startswith("qty:"):
                slug, unit = key[4:].split(":", 1)
                try:
                    qty = int(form[key])
                except (TypeError, ValueError):
                    qty = 0
                if qty > 0:
                    lines_spec.append(
                        {"item": slug, "unit": unit, "quantity": qty, "zone": form.get("zone", "")}
                    )
        try:
            result = await service_instance.create_order(
                drop_id=form.get("drop_id", ""),
                fulfillment_type=form.get("fulfillment_type", "pickup"),
                pickup_point_slug=form.get("pickup_point"),
                lines_spec=lines_spec,
                customer_name=form.get("name", ""),
                customer_contact=form.get("contact", ""),
                newsletter_opt_in=form.get("newsletter") == "on",
                rail_slug=form.get("rail"),
            )
        except OrderError as exc:
            data = service_instance.availability()
            return templates.TemplateResponse(
                request,
                "form.html",
                {"availability": data, "config": cfg, "error": exc.message},
                status_code=400,
            )
        if result.payment.redirect_url:
            return RedirectResponse(result.payment.redirect_url, status_code=303)
        token = service_instance.status_token(result.order.id)
        return RedirectResponse(f"/order/{result.order.id}?token={token}", status_code=303)

    def status_context(order_ref: str, token: str, extra: dict) -> dict | None:
        """Status-page template context, or None if the token is invalid."""
        if service_instance.resolve_status_token(token) != order_ref:
            return None
        order = storage.get_order(order_ref)
        if order is None:
            return None
        return {"order": order, "token": token, "config": cfg, **extra}

    @app.get("/order/{order_ref}", response_class=HTMLResponse)
    async def status_page(request: Request, order_ref: str, token: str = ""):
        context = status_context(order_ref, token, {})
        if context is None:
            raise HTTPException(status_code=401, detail="Invalid link")
        return templates.TemplateResponse(request, "status.html", context)

    # -- admin (owner console) ----------------------------------------------
    from .admin import register_admin_routes

    register_admin_routes(app, cfg, storage, service_instance, templates)

    # -- abandoned-checkout janitor -----------------------------------------
    # Pending orders whose drop's cutoff is well past can never convert into
    # a bake; without a sweep they sit pending forever and pollute the owner
    # console. Explicit context manager (not FastAPI's deprecated on_event).
    # The sweep is docile by design: it only expires PENDING orders beyond
    # the cutoff + grace window, and a late payment webhook still flips the
    # order back to paid — money is honored over expiry.

    @asynccontextmanager
    async def _janitor_lifespan(app: FastAPI):
        logger.info("janitor: initial stale-pending sweep")
        await asyncio.to_thread(service_instance.expire_stale_pending)

        async def _sweep_forever():
            while True:
                await asyncio.sleep(3600)  # hourly; nothing to respond to
                await asyncio.to_thread(service_instance.expire_stale_pending)

        task = asyncio.create_task(_sweep_forever(), name="pending-expiry-janitor")
        try:
            yield
        finally:
            task.cancel()

    app.router.lifespan_context = _janitor_lifespan

    return app
