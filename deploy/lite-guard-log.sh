#!/usr/bin/env bash
# What lite mode's sidecar guard (deploy/lite-sidecar-guard.sh) wrote: which sidecars it
# sealed, and why not the others. ./setup and the T2 checks print it when they fail, because a
# refused sandbox says only that its sidecar was not sealed.
#
#   deploy/lite-guard-log.sh [<wrangler dev's log>]
#
# Without an argument, the log of the platform in AMP_STATE_DIR (its default as in lib.sh). It never fails: what failed
# before it counts.
set -euo pipefail

log=${1:-${AMP_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/amp}/lite/wrangler.log}
echo "--- sidecar guard ($log)"
# Also what Docker and the sidecar said before a "NOT sealed".
grep -a -F -B 2 '[amp-lite-guard]' "$log" || echo "no line of the guard"
