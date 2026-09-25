"""Hand-deliver a signed Square payment.updated webhook to a local tailgate
server.

Square's sandbox cannot reach localhost, so after paying on the sandbox
checkout page the order stays "Awaiting payment" until the webhook arrives.
This helper signs and delivers it exactly as Square would, using the demo
webhook key that demo.py writes to /tmp/tailgate-demo-webhook-key.

One-shot (order ref from the checkout redirect URL):

    uv run python tests/integration/complete_payment.py <order_ref>
    uv run python tests/integration/complete_payment.py <order_ref> \
        --api http://127.0.0.1:8901 --payment-id PAY1

Watch mode: polls the demo database and auto-completes every pending
Square-rail order, so no manual step is needed during demo sessions:

    uv run python tests/integration/complete_payment.py --watch
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_KEY_FILE = "/tmp/tailgate-demo-webhook-key"
DEFAULT_API = "http://127.0.0.1:8901"


def sign(body: bytes, url: str, key: str) -> str:
    """Square signs: HMAC-SHA256(notification_url + body, signature_key)."""
    digest = hmac.new(key.encode(), url.encode() + body, hashlib.sha256).digest()
    return base64.b64encode(digest).decode()


def deliver(order_ref: str, api: str, key: str, payment_id: str) -> bool:
    """POST a signed payment.updated webhook. Returns True on success."""
    body = json.dumps(
        {
            "type": "payment.updated",
            "data": {
                "object": {
                    "payment": {
                        "id": payment_id,
                        "status": "COMPLETED",
                        "reference_id": order_ref,
                    }
                }
            },
        }
    ).encode()
    url = f"{api}/webhooks/square"
    request = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "x-square-hmacsha256-signature": sign(body, url, key),
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request) as response:
            print(f"order {order_ref}: {response.status} {response.read().decode()}")
            return response.status == 200
    except urllib.error.HTTPError as exc:
        print(f"error: {exc.code} {exc.read().decode()}", file=sys.stderr)
        return False


def find_demo_db() -> Path | None:
    """Newest tailgate.db under the temp dirs (demo harness uses mkdtemp)."""
    import glob
    import os

    candidates = []
    for pattern in (
        os.path.join(os.environ.get("TMPDIR", "/tmp"), "*/tailgate.db"),
        "/tmp/*/tailgate.db",
    ):
        for path in glob.glob(pattern):
            p = Path(path)
            if "pytest" in path:
                continue
            candidates.append(p)
    if not candidates:
        return None
    return max(candidates, key=lambda p: p.stat().st_mtime)


def pending_square_orders(db_path: Path) -> list[str]:
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT id FROM tg_orders WHERE status = 'pending' "
            "AND json_extract(data, '$.rail') = 'square'"
        ).fetchall()
    finally:
        conn.close()
    return [r[0] for r in rows]


def watch(db_path: Path, api: str, key: str, interval: float) -> None:
    print(f"watching {db_path} for pending Square orders (every {interval:.0f}s)…")
    while True:
        for order_ref in pending_square_orders(db_path):
            deliver(order_ref, api, key, f"PAY-{order_ref}")
        time.sleep(interval)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("order_ref", nargs="?", help="order id from the checkout redirect URL")
    parser.add_argument("--api", default=DEFAULT_API)
    parser.add_argument("--key-file", default=DEFAULT_KEY_FILE)
    parser.add_argument("--payment-id", default=None, help="default: PAY-<order_ref>")
    parser.add_argument(
        "--watch",
        action="store_true",
        help="poll the demo DB and auto-complete pending Square orders",
    )
    parser.add_argument("--db", default=None, help="demo DB path (default: auto-discover)")
    parser.add_argument("--interval", type=float, default=5.0, help="watch poll interval (s)")
    args = parser.parse_args()

    key_file = Path(args.key_file)
    if not key_file.exists():
        print(f"error: webhook key not found at {key_file}", file=sys.stderr)
        print("start the demo harness first:", file=sys.stderr)
        print("  uv run python tests/integration/demo.py", file=sys.stderr)
        return 1
    key = key_file.read_text().strip()

    if args.watch:
        db_path = Path(args.db) if args.db else find_demo_db()
        if db_path is None or not db_path.exists():
            print("error: no demo DB found (pass --db)", file=sys.stderr)
            return 1
        try:
            watch(db_path, args.api, key, args.interval)
        except KeyboardInterrupt:
            print("\nstopped")
        return 0

    if not args.order_ref:
        parser.error("provide an order_ref or use --watch")
    ok = deliver(args.order_ref, args.api, key, args.payment_id or f"PAY-{args.order_ref}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
