#!/usr/bin/env bash
# Fails unless every `uses:` in the workflows names a local action (./...) or pins a full commit SHA (owner/repo@<40 hex>).
#   .github/check-action-pins.sh [WORKFLOW_DIR]    (default: .github/workflows next to this script)
set -euo pipefail

dir=${1:-$(dirname "$0")/workflows}
unpinned=$(grep -rnE '^[[:space:]]*(-[[:space:]]+)?uses:' "$dir" |
    sed -E 's/^([^:]+:[0-9]+):[[:space:]]*(-[[:space:]]+)?uses:[[:space:]]*["'\'']?([^"'\''[:space:]]*).*/\1 \3/' |
    grep -vE ' (\./[^[:space:]]*|[^[:space:]@]+@[0-9a-f]{40})$' || true)
if [ -n "$unpinned" ]; then
    echo "Actions not pinned by commit SHA:" >&2
    echo "$unpinned" >&2
    exit 1
fi
