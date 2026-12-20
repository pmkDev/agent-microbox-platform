#!/usr/bin/env bash
# The public live demo on Cloudflare (docs/live-demo.md, ADR-0010). Run only by
# .github/workflows/live-demo.yml in the protected GitHub environment `live-demo`; it
# refuses to run anywhere else, so no deploy credential is ever used from a developer
# machine (ADR-0006).
#
#   deploy/live-demo.sh deploy           build, deploy, run the egress contract test against
#                                        the deployed Worker, then retire its API token
#   deploy/live-demo.sh kill-switch on   stop the demo (every request checks the flag)
#   deploy/live-demo.sh kill-switch off  resume it
#
# Needs CLOUDFLARE_API_TOKEN and CLOUDFLARE_ACCOUNT_ID; `deploy` also ANTHROPIC_DEMO_KEY and
# TURNSTILE_SECRET_KEY, and uses LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY and
# SLACK_WEBHOOK_URL when they are set (tracing and alerts are off without them). Secrets
# go to wrangler through a mode-0600 file that is deleted on exit, never on a command line
# and never in a log.
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
WORKER_DIR="$ROOT/workers/sandbox"
CONFIG="wrangler.demo.jsonc"

die() {
  printf '::error::%s\n' "$*" >&2
  exit 1
}

notice() {
  printf '::notice::%s\n' "$*"
}

require_ci() {
  if [ "${GITHUB_ACTIONS:-}" != "true" ] || [ "${CI:-}" != "true" ]; then
    die "the live demo is deployed from CI only (.github/workflows/live-demo.yml), never from a machine"
  fi
  [ "${GITHUB_REF:-}" = "refs/heads/main" ] || die "the live demo is deployed from main only, not ${GITHUB_REF:-?}"
}

require() {
  local name
  for name in "$@"; do
    [ -n "${!name:-}" ] || die "$name is not set: it is a secret or variable of the GitHub environment live-demo (docs/live-demo.md)"
  done
}

wrangler() {
  (cd "$WORKER_DIR" && WRANGLER_SEND_METRICS=false WRANGLER_HIDE_BANNER=true \
    node_modules/.bin/wrangler "$@" --config "$CONFIG")
}

random_token() {
  openssl rand -hex 32
}

# The secrets file wrangler uploads with the deploy: JSON, only the secrets that are set.
write_secrets() {
  local file=$1
  (
    umask 077
    MODEL_CREDENTIAL="$ANTHROPIC_DEMO_KEY" jq -n \
      --arg API_TOKEN "$API_TOKEN" \
      '{API_TOKEN: $API_TOKEN, MODEL_CREDENTIAL: env.MODEL_CREDENTIAL, TURNSTILE_SECRET_KEY: env.TURNSTILE_SECRET_KEY}
       + (if (env.LANGFUSE_PUBLIC_KEY // "") != "" and (env.LANGFUSE_SECRET_KEY // "") != ""
          then {LANGFUSE_PUBLIC_KEY: env.LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY: env.LANGFUSE_SECRET_KEY}
          else {} end)
       + (if (env.SLACK_WEBHOOK_URL // "") != "" then {SLACK_WEBHOOK_URL: env.SLACK_WEBHOOK_URL} else {} end)' \
      >"$file"
  )
}

retire_api_token() {
  # The sandbox API stays deployed for the next contract test; after this one nobody holds
  # a token for it.
  random_token | wrangler secret put API_TOKEN >/dev/null
  echo "the sandbox API's token was replaced by one nobody keeps"
}

deploy() {
  require_ci
  require CLOUDFLARE_API_TOKEN CLOUDFLARE_ACCOUNT_ID ANTHROPIC_DEMO_KEY TURNSTILE_SECRET_KEY
  if [ -z "${LANGFUSE_PUBLIC_KEY:-}" ] || [ -z "${LANGFUSE_SECRET_KEY:-}" ]; then
    notice "Langfuse keys are not set: the demo runs without traces and its page says so"
  fi
  [ -n "${SLACK_WEBHOOK_URL:-}" ] ||
    notice "SLACK_WEBHOOK_URL is not set: spend and kill-switch alerts are only logged"

  API_TOKEN=$(random_token)
  export API_TOKEN
  printf '::add-mask::%s\n' "$API_TOKEN"
  local secrets log url
  SCRATCH=$(mktemp -d "${RUNNER_TEMP:-/tmp}/amp-live-demo.XXXXXX")
  DEPLOYED=0
  trap cleanup EXIT
  secrets="$SCRATCH/secrets.json"
  log="$SCRATCH/deploy.log"
  write_secrets "$secrets"

  # Whatever happens after this point, the API token this job made is retired on exit.
  DEPLOYED=1
  if ! wrangler deploy --secrets-file "$secrets" >"$log" 2>&1; then
    cat "$log"
    die "wrangler deploy failed"
  fi
  rm -f "$secrets"
  cat "$log"
  url=$(grep -oE 'https://amp-live-demo\.[a-z0-9-]+\.workers\.dev' "$log" | head -n 1)
  [ -n "$url" ] || die "the deploy did not report the Worker's workers.dev URL"
  echo "deployed: $url"
  if [ -n "${GITHUB_OUTPUT:-}" ]; then echo "url=$url" >>"$GITHUB_OUTPUT"; fi
  if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then echo "Live demo deployed: $url" >>"$GITHUB_STEP_SUMMARY"; fi

  # A new deploy can take a moment before every location serves it.
  local attempt
  for attempt in $(seq 1 30); do
    if curl -fsS --max-time 10 -o /dev/null "$url/healthz"; then break; fi
    [ "$attempt" -lt 30 ] || die "the deployed Worker does not answer at $url/healthz"
    sleep 5
  done

  (cd "$ROOT" && AMP_LIVE_DEMO_URL="$url" AMP_LIVE_DEMO_API_TOKEN="$API_TOKEN" \
    uv run --locked pytest -v packages/amp-sandbox/tests/deployed_live_demo.py) ||
    die "the egress contract test failed against $url"
}

cleanup() {
  local status=$?
  rm -rf "$SCRATCH"
  if [ "$DEPLOYED" = 1 ] && ! retire_api_token; then
    printf '::error::%s\n' "the sandbox API's token could not be replaced: rerun the workflow" >&2
    status=1
  fi
  exit "$status"
}

kill_switch() {
  require_ci
  require CLOUDFLARE_API_TOKEN CLOUDFLARE_ACCOUNT_ID
  local value
  case ${1:-} in
    on) value="on: set by ${GITHUB_ACTOR:-the maintainer} with the live-demo workflow" ;;
    off) value="off" ;;
    *) die "kill-switch takes on or off" ;;
  esac
  wrangler kv key put --binding DEMO_FLAGS --remote kill-switch "$value"
  echo "kill switch: $1 (Workers KV caches it at the edge for up to a minute)"
}

case ${1:-} in
  deploy) deploy ;;
  kill-switch) kill_switch "${2:-}" ;;
  *) die "usage: deploy/live-demo.sh deploy | kill-switch on|off" ;;
esac
