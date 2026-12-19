"""Owner console — admin routes with session auth.

Minimal by design: login, orders view (fulfill / no-show / cancel+refund),
and drop management. Session cookie is signed (itsdangerous), HttpOnly,
Secure, SameSite=lax. CSRF: same-site cookie + POST-only mutations.
"""

from __future__ import annotations

import logging
import os
import secrets
from urllib.parse import quote

from fastapi import APIRouter, Form, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from ..config import TailgateConfig
from ..models import OrderStatus
from ..service import OrderError, TailgateService
from ..storage import Storage
from .app import RateLimiter

SESSION_COOKIE = "tg_session"


class _AdminGate(Exception):
    """Raise inside require_admin; carries the browser-facing response.

    Admin page navigation must never answer raw JSON: a signed-out GET
    redirects to the login form (with the intended target preserved), an
    off-tailnet request gets a readable HTML page. Handler is registered
    in register_admin_routes.
    """

    def __init__(self, response: Response) -> None:
        self.response = response


def _make_signer(config: TailgateConfig):
    from itsdangerous import URLSafeSerializer

    secret = config.server.admin.session_secret or secrets.token_hex(32)
    return URLSafeSerializer(secret, salt="tailgate-admin")


def register_admin_routes(
    app, config: TailgateConfig, storage: Storage, service: TailgateService, templates
) -> None:
    signer = _make_signer(config)
    router = APIRouter(prefix="/admin")

    @router.get("/")
    async def admin_root():
        # The console is /admin/login; a bare /admin should never answer a
        # customer-facing API 404 to the owner who is just guessing URLs.
        return RedirectResponse("/admin/login", status_code=303)

    login_limiter = RateLimiter(limit=5, window_seconds=900)  # 5 attempts / 15 min
    logger = logging.getLogger("tailgate")

    @app.exception_handler(_AdminGate)
    async def _admin_gate_handler(request: Request, exc: _AdminGate) -> Response:
        return exc.response

    def client_ip(request: Request) -> str:
        cf_ip = request.headers.get("cf-connecting-ip", "").strip()
        if cf_ip:
            return cf_ip
        return request.client.host if request.client else "unknown"

    def sign_in_url(request: Request) -> str:
        """Login URL that returns the operator to the intended page."""
        target = request.url.path
        if request.url.query:
            target += f"?{request.url.query}"
        return f"/admin/login?next={quote(target, safe='')}"

    def require_admin(request: Request) -> None:
        if config.server.admin.tailscale_only:
            host = request.client.host if request.client else ""
            if not host.startswith("100."):  # Tailscale CGNAT range
                raise _AdminGate(
                    templates.TemplateResponse(
                        request,
                        "admin/gate.html",
                        {
                            "admin_hint": os.environ.get(
                                "TAILGATE_ADMIN_HINT",
                                "http://<your-tailnet-ip>:8010/admin",
                            ),
                        },
                        status_code=403,
                    )
                )
        cookie = request.cookies.get(SESSION_COOKIE)
        signed_in = False
        if cookie:
            try:
                data = signer.loads(cookie)
                signed_in = bool(data.get("admin"))
            except Exception:
                signed_in = False
        if not signed_in:
            raise _AdminGate(RedirectResponse(sign_in_url(request), status_code=303))

    @router.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request, next: str = ""):
        # Only in-console targets are honored; anything else falls back.
        if not (next.startswith("/admin") and not next.startswith("//")):
            next = "/admin/orders"
        return templates.TemplateResponse(request, "admin/login.html", {"next": next})

    @router.post("/login")
    async def login(request: Request, password: str = Form(...), next: str = Form("")):
        if not login_limiter.allow(client_ip(request)):
            logger.warning("admin_login_rate_limited from %s", client_ip(request))
            raise HTTPException(status_code=429, detail="Too many attempts — wait 15 minutes")
        expected = config.server.admin.password
        if not expected or not secrets.compare_digest(password, expected):
            logger.warning("admin_login_failed from %s", client_ip(request))
            return templates.TemplateResponse(
                request,
                "admin/login.html",
                {"error": "Wrong password", "next": next},
                status_code=401,
            )
        # In-console targets only; anything else falls back to the orders list.
        if not (next.startswith("/admin") and not next.startswith("//")):
            next = "/admin/orders"
        response = RedirectResponse(next, status_code=303)
        response.set_cookie(
            SESSION_COOKIE,
            signer.dumps({"admin": True}),
            httponly=True,
            samesite="lax",
            # Always Secure: production sits behind the Cloudflare tunnel, and
            # uvicorn sees plain http there — request.url.scheme can't be
            # trusted to decide. Insecure only on localhost dev.
            secure=True,
            max_age=60 * 60 * 12,
        )
        return response

    @router.get("/orders", response_class=HTMLResponse)
    async def orders_page(request: Request, drop_id: str = "", status: str = ""):
        require_admin(request)
        status_filter = OrderStatus(status) if status else None
        orders = storage.list_orders(drop_id=drop_id or None, status=status_filter)
        # Newest first (same key as the CLI): the order you just took or the
        # pickup you just handled should be at the top without scrolling.
        from datetime import UTC, datetime

        orders.sort(
            key=lambda o: o.created_at or datetime.min.replace(tzinfo=UTC),
            reverse=True,
        )
        drops = storage.list_drops()
        # Same read-time resolution as the customer status endpoint: human item
        # names and pickup labels come from the drop's catalog at render time,
        # so a rename reaches old orders and the console never prints slugs.
        enrich: dict[str, dict] = {}
        for order in orders:
            drop = next((d for d in drops if d.id == order.drop_id), None)
            info: dict = {}
            if drop is not None:
                info["item_names"] = {item.slug: item.name for item in drop.items}
                for option in drop.fulfillment_options:
                    if option.type == order.fulfillment_type:
                        point = next(
                            (p for p in option.pickup_points if p.slug == order.pickup_point_slug),
                            None,
                        )
                        if point is not None:
                            info["pickup_label"] = point.label
                        if option.pickup_at is not None:
                            info["pickup_at"] = option.pickup_at
                        break
            enrich[order.id] = info
        return templates.TemplateResponse(
            request,
            "admin/orders.html",
            {
                "orders": orders,
                "drops": drops,
                "drop_id": drop_id,
                "status": status,
                "enrich": enrich,
            },
        )

    @router.post("/orders/{order_id}/fulfill")
    async def fulfill(request: Request, order_id: str, no_show: str = Form(default="")):
        require_admin(request)
        try:
            service.fulfill_order(order_id, no_show=bool(no_show))
        except OrderError as exc:
            raise HTTPException(status_code=400, detail=exc.message) from exc
        return RedirectResponse("/admin/orders", status_code=303)

    @router.post("/orders/{order_id}/cancel")
    async def admin_cancel(request: Request, order_id: str):
        require_admin(request)
        try:
            await service.cancel_order(order_id, owner=True)
        except OrderError as exc:
            raise HTTPException(status_code=400, detail=exc.message) from exc
        return RedirectResponse("/admin/orders", status_code=303)

    @router.get("/drops", response_class=HTMLResponse)
    async def drops_page(request: Request):
        require_admin(request)
        drops = storage.list_drops()
        # Order counts drive whether the delete button is offered: a drop with
        # orders cannot be deleted, so the console says so up front instead of
        # letting the owner click into a 409.
        order_counts: dict[str, int] = {}
        for drop in drops:
            order_counts[drop.id] = len(storage.list_orders(drop_id=drop.id))
        return templates.TemplateResponse(
            request, "admin/drops.html", {"drops": drops, "order_counts": order_counts}
        )

    @router.post("/drops")
    async def upsert_drop(request: Request):
        """Upsert a drop from JSON (used by the publish pipeline and console)."""
        require_admin(request)

        body = await request.json()
        from ..cutoff import validate_lead_time
        from ..models import Drop

        try:
            drop = Drop.model_validate(body)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid drop: {exc}") from exc
        # lead-time floor: orders must close >= min_hours before pickup
        try:
            validate_lead_time(
                drop,
                min_hours_before_pickup=config.cancellation.min_hours_before_pickup,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        storage.upsert_drop(drop)
        return {"ok": True, "drop_id": drop.id}

    @router.post("/drops/{drop_id}/delete")
    async def delete_drop(drop_id: str, request: Request):
        """Delete a drop — the cleanup path for strays.

        Strays exist because anything seeded into production for testing is
        customer-visible the moment it lands, and a drop with multiple pickup
        points renders one card per point, so a single test drop can look like
        several duplicates. This replaces a manual ``DELETE FROM tg_drops``
        against the container's database, which had no guard: a mis-typed id,
        or a drop someone had actually ordered from, went through silently.

        POST rather than DELETE to match the console's form-based mutations
        (session cookie is SameSite=lax, so a cross-site DELETE isn't
        usefully protected anyway).
        """
        require_admin(request)
        from ..storage.sqlite import DropInUseError

        if storage.get_drop(drop_id) is None:
            raise HTTPException(status_code=404, detail=f"No such drop: {drop_id}")
        try:
            storage.delete_drop(drop_id)
        except DropInUseError as exc:
            # 409: the request was well-formed but conflicts with real data.
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"ok": True, "deleted": drop_id}

    app.include_router(router)
