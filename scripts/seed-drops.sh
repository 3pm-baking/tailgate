#!/usr/bin/env bash
# Publish (or refresh) every upcoming tailgate drop from the schedule.
#
# Drops are perishable: each one stops being orderable at its cutoff, and
# nothing in the application notices when the last one expires. On
# 2026-10-05 the store went a week with zero open drops because seeding had
# only ever been run by hand on deploy day, and every add-to-cart control
# hid itself (the customer's site looked fine and sold nothing).
#
# Re-running is safe: POST /admin/drops is an upsert, so this refreshes the
# horizon every time instead of duplicating anything.
#
# Run manually (--dry-run first, always):
#   tailgate/scripts/seed-drops.sh --dry-run
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$REPO/tailgate"

BASE_URL="${TAILGATE_SEED_BASE_URL:-http://127.0.0.1:8010}"
SCHEDULE="${TAILGATE_SEED_SCHEDULE:-docs/examples/schedule.yaml}"
CATALOG="${TAILGATE_SEED_CATALOG:-docs/examples/catalog.yaml}"
WEEKS="${TAILGATE_SEED_WEEKS:-90}"   # days; the schedule file bounds the season
UV="${TAILGATE_UV:-}"
if [[ -z "$UV" ]]; then
  for candidate in "$HOME/.local/bin/uv" "$(command -v uv || true)"; do
    if [[ -n "$candidate" && -x "$candidate" ]]; then UV="$candidate"; break; fi
  done
fi
if [[ -z "$UV" ]]; then
  echo "uv not found — set TAILGATE_UV to its path" >&2
  exit 1
fi

if [[ ! -f .env ]]; then
  echo "tailgate/.env missing — cannot read the admin password; skipping" >&2
  exit 0
fi

# Read one key without sourcing the file: an env value may contain a pipe
# (SMTP2GO-style usernames), which `source` would try to execute.
read_env() {
  python3 - "$1" <<'PY'
import sys
key = sys.argv[1] + "="
try:
    with open(".env") as fh:
        for line in fh:
            if line.startswith(key):
                print(line[len(key):].strip().strip("'\""))
                break
except FileNotFoundError:
    pass
PY
}

PASSWORD="${TAILGATE_ADMIN_PASSWORD:-$(read_env TAILGATE_ADMIN_PASSWORD)}"
DRY_RUN=0
for arg in "$@"; do
  [[ "$arg" == "--dry-run" ]] && DRY_RUN=1
done

if [[ -z "$PASSWORD" && "$DRY_RUN" -eq 0 ]]; then
  # A dry run posts nothing, so it must work on a laptop with no .env.
  echo "TAILGATE_ADMIN_PASSWORD not set and not in .env — skipping seed" >&2
  exit 1
fi

"$UV" run --quiet python scripts/seed_drops.py \
  --schedule "$SCHEDULE" \
  --catalog "$CATALOG" \
  --base-url "$BASE_URL" \
  --password "$PASSWORD" \
  --weeks "$WEEKS" \
  --cutoff-hours 48 \
  ${PASSWORD:+--password "$PASSWORD"} \
  "$@"
status=$?

# A silent cron failure means the store can go dark (see the 2026-10-05
# incident): every drop eventually passes its cutoff and no new one appears.
# Say so loudly, where the operator actually looks.
if [[ "$status" -ne 0 && "$DRY_RUN" -eq 0 ]]; then
  WEBHOOK=$(read_env DISCORD_WEBHOOK_URL)
  if [[ -n "$WEBHOOK" ]]; then
    curl -fsS -X POST -H "Content-Type: application/json" \
      -d '{"content":"tailgate seed FAILED (exit '"$status"') - drops may go dark. Check tailgate/data/seed.log on the Pi."}' \
      "$WEBHOOK" >/dev/null || true
  fi
fi
exit "$status"
