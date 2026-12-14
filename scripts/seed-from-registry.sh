#!/usr/bin/env bash
# Rebuild the seed schedule from the market registry, then publish drops.
#
# The registry (data/markets/registry.yaml) is the single source of truth for
# market dates; tailgate/seed-policy.yaml decides which of them accept
# preorders. This script regenerates tailgate/data/seed/schedule.yaml from
# the two (never edit that file by hand) and then runs seed-drops.sh, which
# resolves its own base URL (tailnet IP) and catalog (data/seed/ when
# present). See references/operations.md, "Seeding" (2026-12-14: a registry
# edit never reached the hand-maintained schedule and the store sat with
# zero open drops).
#
# Run manually (--dry-run first, always):
#   tailgate/scripts/seed-from-registry.sh --dry-run
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$REPO"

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

# Regenerate from the checkout this script runs against. Fails loudly (and
# publishes nothing) if the registry and policy disagree.
"$UV" run --quiet expenses tailgate schedule \
  --output tailgate/data/seed/schedule.yaml

exec tailgate/scripts/seed-drops.sh "$@"
