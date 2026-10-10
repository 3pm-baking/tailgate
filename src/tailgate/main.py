"""Entrypoint: run the service with a config file.

uv run python -m tailgate.main --config tailgate.yaml
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path

from .config import TailgateConfig, load_config


def _deep_merge(base: dict, overlay: dict) -> dict:
    """Merge overlay into base recursively — overlay values win, siblings survive."""
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _deep_merge(base[key], value)
        else:
            base[key] = value
    return base


def load_runtime_config(path: Path | None) -> TailgateConfig:
    """Load config file, then overlay secrets from the environment."""
    cfg = load_config(path)
    overlays: dict = {}

    if token := os.environ.get("SQUARE_ACCESS_TOKEN"):
        overlays.setdefault("rails", {}).setdefault("square", {})["access_token"] = token
    if key := os.environ.get("ROUTES_API_KEY"):
        overlays.setdefault("delivery", {})["api_key"] = key
    if key := os.environ.get("SQUARE_WEBHOOK_SIGNATURE_KEY"):
        overlays.setdefault("rails", {}).setdefault("square", {})["webhook_signature_key"] = key
    if loc := os.environ.get("SQUARE_LOCATION_ID"):
        overlays.setdefault("rails", {}).setdefault("square", {})["location_id"] = loc
    if pw := os.environ.get("TAILGATE_ADMIN_PASSWORD"):
        overlays.setdefault("server", {}).setdefault("admin", {})["password"] = pw
    if secret := os.environ.get("TAILGATE_SESSION_SECRET"):
        overlays.setdefault("server", {}).setdefault("admin", {})["session_secret"] = secret
    if user := os.environ.get("SMTP2GO_USERNAME"):
        overlays.setdefault("notifier", {})["username"] = user
    if password := os.environ.get("SMTP2GO_PASSWORD"):
        overlays.setdefault("notifier", {})["password"] = password
    if webhook := os.environ.get("DISCORD_WEBHOOK_URL"):
        routes = overlays.setdefault("notifications", {}).setdefault("routes", [])
        routes.append({"type": "discord", "enabled": True, "url": webhook})

    if overlays:
        merged = _deep_merge(cfg.model_dump(), overlays)
        return TailgateConfig.model_validate(merged)
    return cfg


def main() -> None:
    parser = argparse.ArgumentParser(description="tailgate pre-order service")
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(os.environ["TAILGATE_CONFIG"]) if os.environ.get("TAILGATE_CONFIG") else None,
        help="path to tailgate.yaml (defaults to $TAILGATE_CONFIG)",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    cfg = load_runtime_config(args.config)

    import uvicorn

    from .api.app import create_app

    app = create_app(config=cfg)
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
