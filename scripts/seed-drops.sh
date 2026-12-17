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
# Defaults: base URL is this machine's tailnet IP (the admin gate is
# Tailscale-only), schedule/catalog come from data/seed/ when present, else
# docs/examples/. Override any of them via TAILGATE_SEED_BASE_URL,
# TAILGATE_SEED_SCHEDULE, TAILGATE_SEED_CATALOG, TAILGATE_SEED_WEEKS.
#
# Run manually (--dry-run first, always):
#   tailgate/scripts/seed-drops.sh --dry-run
set -euo pipefail

# Stamp every line we emit with a local timestamp: the Pi cron appends this
# output to tailgate/data/seed.log, and an undated failure log cannot answer
# "how long has this been failing?" (issue #196). ONE stamp process for both
# streams (`exec > >(stamp) 2>&1`): merging stderr into stdout's pipe
# preserves stream order in the log. Two stamp processes interleaved, and
# the seeder's block-buffered stdout flushed after its stderr FAILED line
# (hence `python -u` below), so FAILED was rarely the last line. The stamp
# process is an orphan that drains the pipe even after this script exits,
# leaving the cron's `>> seed.log 2>&1` redirection and every exit status
# untouched. `date` (not printf %(...)T) so this also works under macOS's
# bash 3.2.
stamp() {
  while IFS= read -r line || [[ -n "$line" ]]; do
    printf '%s %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$line"
  done
}
exec > >(stamp) 2>&1

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$REPO/tailgate"

# Default the base URL to this machine's tailnet IP: the admin gate is
# Tailscale-only (api/admin.py), and under host networking 127.0.0.1 belongs
# to the Cloudflare tunnel, where admin 403s by design. 2026-11-23: the cron
# posted to 127.0.0.1 for six weeks and every seed died at the gate.
BASE_URL="${TAILGATE_SEED_BASE_URL:-}"
if [[ -z "$BASE_URL" ]]; then
  TS_IP=$(tailscale ip -4 2>/dev/null | head -n1 || true)
  if [[ -n "$TS_IP" ]]; then
    BASE_URL="http://${TS_IP}:8010"
  else
    # Off-tailnet (laptop): the API is reachable but admin posts will 403.
    BASE_URL="http://127.0.0.1:8010"
  fi
fi

# Prefer the production seed config when it exists (Pi-side, untracked),
# falling back to the committed example for fresh checkouts.
SCHEDULE="${TAILGATE_SEED_SCHEDULE:-}"
if [[ -z "$SCHEDULE" ]]; then
  if [[ -f data/seed/schedule.yaml ]]; then
    SCHEDULE=data/seed/schedule.yaml
  else
    SCHEDULE=docs/examples/schedule.yaml
  fi
fi
CATALOG="${TAILGATE_SEED_CATALOG:-}"
if [[ -z "$CATALOG" ]]; then
  if [[ -f data/seed/catalog.yaml ]]; then
    CATALOG=data/seed/catalog.yaml
  else
    CATALOG=docs/examples/catalog.yaml
  fi
fi
WEEKS="${TAILGATE_SEED_WEEKS:-90}"   # days; the schedule file bounds the season
UV="${TAILGATE_UV:-}"
if [[ -z "$UV" ]]; then
  for candidate in "$HOME/.local/bin/uv" "$(command -v uv || true)"; do
    if [[ -n "$candidate" && -x "$candidate" ]]; then UV="$candidate"; break; fi
  done
fi
if [[ -z "$UV" ]]; then
  echo "uv not found — set TAILGATE_UV to its path" >&2
  echo "seed exit status=1" >&2
  exit 1
fi

if [[ ! -f .env ]]; then
  echo "tailgate/.env missing — cannot read the admin password; skipping" >&2
  echo "seed exit status=1" >&2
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
  echo "seed exit status=1" >&2
  exit 1
fi

# Capture the status despite `set -e` (a `||` list is exempt) so the
# result marker emitted here — and the failure webhook below — always
# run. The marker is the health check's primary failure signal:
# seed_drops.py's canonical 403 is SystemExit("login failed: HTTP 403"),
# which carries no FAILED/ERROR/Traceback token to match on.
status=0
"$UV" run --quiet python -u scripts/seed_drops.py \
  --schedule "$SCHEDULE" \
  --catalog "$CATALOG" \
  --base-url "$BASE_URL" \
  --password "$PASSWORD" \
  --weeks "$WEEKS" \
  --cutoff-hours 48 \
  ${PASSWORD:+--password "$PASSWORD"} \
  "$@" 2>&1 || status=$?
echo "seed exit status=$status"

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
