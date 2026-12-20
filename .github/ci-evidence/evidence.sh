#!/usr/bin/env bash
# The CI evidence run (docs/ci-evidence.md, .github/workflows/ci-evidence.yml): scenario
# (d) in full mode, after ./setup --mode full, through forwarder, PII service and key
# proxy, and its evidence. Only for a GitHub-hosted runner: it switches the key proxy's
# upstream and writes its credential, which ./setup never does on a developer machine.
#
#   evidence.sh run claude   Claude Code on Claude Haiku 5.5. The key proxy's upstream
#                            becomes Anthropic, its credential a short-lived token that
#                            amp-wif-token keeps fresh (Workload Identity Federation;
#                            needs the job's OIDC token and ANTHROPIC_* variables).
#   evidence.sh run mock     The scripted agent on the mock model, through the same
#                            pipeline, with two proofs of what the real run relies on and
#                            no model call: the key proxy in the cluster reaches Anthropic
#                            (one count_tokens with the dummy credential, answered 401),
#                            and a credential written to the file reaches the key proxy.
#   evidence.sh collect UPSTREAM
#                            The scrubbed key proxy log, the summary and the recording's
#                            pages, after the run, whatever its outcome.
#
# Every model call of the run is priced from the key proxy's log on this runner, and the
# kill switch is pulled before the next calls could pass the ceiling (amp_eval.evidence
# budget). The token is never printed: it lives in a mode-0600 file on this runner and in
# the key proxy's Secret, and the refresher registers each one with ::add-mask::.
set -euo pipefail

AMP_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
# shellcheck source=deploy/lib.sh
. "$AMP_ROOT/deploy/lib.sh"
export KUBECONFIG="$AMP_KUBECONFIG"

: "${RUNNER_TEMP:?evidence.sh runs on a GitHub Actions runner}"
WORK="$RUNNER_TEMP/ci-evidence"
OUT="${CI_EVIDENCE_DIR:-$AMP_ROOT/ci-evidence}"
VENV="$AMP_ROOT/.venv/bin"
CREDENTIAL="$WORK/credential"
STOP="$WORK/stop"
KEY_PROXY_LOG="$WORK/key-proxy.log"
# The kill switch is pulled once the spend plus the worst case of two calls in flight
# reaches the ceiling (docs/ci-evidence.md, the cost ceiling).
CEILING_USD="${CI_EVIDENCE_CEILING_USD:-1.00}"
RESERVE_USD="${CI_EVIDENCE_RESERVE_USD:-0.25}"
SANDBOX_PORT=18091
KEY_PROXY_SELECTOR=app.kubernetes.io/name=amp-key-proxy

say() { printf '%s\n' "$*"; }
fail() {
  printf '::error title=CI evidence::%s\n' "$*"
  exit 1
}

# One count_tokens request from the PII service's pod (the key proxy's only allowed
# caller) through the key proxy to its upstream: free, and no model runs. Prints the
# status, the error type and the count as JSON, never a body or a header.
probe_key_proxy() {
  amp_kubectl exec --namespace amp deploy/amp-pii-service --container pii-service -- python -c '
import json, urllib.error, urllib.request
body = json.dumps({"model": "claude-haiku-5-5",
                   "messages": [{"role": "user", "content": "Say hello."}]}).encode()
request = urllib.request.Request(
    "http://amp-key-proxy.amp.svc:8080/v1/messages/count_tokens", data=body, method="POST",
    headers={"content-type": "application/json", "anthropic-version": "2023-06-01"})
status, answer = None, {}
try:
    with urllib.request.urlopen(request, timeout=30) as response:
        status, answer = response.status, json.load(response)
except urllib.error.HTTPError as error:
    status = error.code
    try:
        answer = json.load(error)
    except ValueError:
        pass
except OSError as error:
    answer = {"error": {"type": type(error).__name__}}
error = answer.get("error") if isinstance(answer, dict) else None
print(json.dumps({"status": status,
                  "error": error.get("type") if isinstance(error, dict) else None,
                  "input_tokens": answer.get("input_tokens") if isinstance(answer, dict) else None}))
'
}

# The key proxy's pods pick up a changed Secret or ConfigMap volume at once when the pod
# changes (amp kill does the same for its switch).
nudge_key_proxy() {
  amp_kubectl annotate pods --namespace amp --selector "$KEY_PROXY_SELECTOR" --overwrite \
    "amp/credential-sync=$(date +%s%N)" >/dev/null
}

# The Secret amp/amp-model-credential from a file. The value goes through a pipe into
# kubectl replace: never on a command line, and not kubectl apply, which would keep a copy
# in an annotation.
secret_from_file() {
  {
    printf 'apiVersion: v1\nkind: Secret\ntype: Opaque\nmetadata:\n'
    printf '  name: amp-model-credential\n  namespace: amp\n'
    printf '  labels:\n    app.kubernetes.io/part-of: amp\ndata:\n  credential: '
    base64 -w0 <"$1"
    printf '\n'
  } | amp_kubectl replace --filename - >/dev/null
}

# In the background until $STOP exists: every new version of $CREDENTIAL (the refresher
# replaces it atomically, so a new inode) goes into the key proxy's Secret.
credential_sync() {
  local seen="" now
  while [ ! -e "$STOP" ]; do
    now=$(stat -c '%i:%Y' "$CREDENTIAL" 2>/dev/null || true)
    if [ -n "$now" ] && [ "$now" != "$seen" ] && [ -s "$CREDENTIAL" ]; then
      if secret_from_file "$CREDENTIAL" && nudge_key_proxy; then
        seen=$now
        printf '{"event": "credential_synced"}\n' >>"$WORK/credential-sync.log"
      else
        printf '{"event": "credential_sync_failed"}\n' >>"$WORK/credential-sync.log"
      fi
    fi
    sleep 2
  done
}

# probe_until <expected status> <what> <seconds>: probe until the status is the expected
# one; the last answer is in $WORK/probe.json.
probe_until() {
  local expected=$1 what=$2 seconds=$3 answer=""
  for _ in $(seq "$((seconds / 3))"); do
    answer=$(probe_key_proxy 2>/dev/null || true)
    if [ "$(jq -r '.status' <<<"$answer" 2>/dev/null)" = "$expected" ]; then
      printf '%s\n' "$answer" >"$WORK/probe.json"
      say "$what: $answer"
      return 0
    fi
    sleep 3
  done
  fail "$what: no $expected from the key proxy within ${seconds}s (last answer: ${answer:-none})"
}

key_proxy_upstream() {
  helm upgrade amp-key-proxy "$AMP_ROOT/deploy/charts/amp-key-proxy" --namespace amp \
    --reuse-values --values "$1" --wait --timeout 5m >/dev/null
  amp_kubectl rollout status --namespace amp deploy/amp-key-proxy --timeout 120s >/dev/null
}

# What the mock run proves on the way, with no model call. 1: the key proxy in the
# cluster reaches Anthropic over TLS through its NetworkPolicy and injects its credential:
# with the dummy, Anthropic refuses one count_tokens request with 401. Nothing is billed,
# no model runs.
prove_anthropic_is_reachable() {
  key_proxy_upstream "$AMP_ROOT/.github/ci-evidence/key-proxy-anthropic.yaml"
  probe_until 401 "Anthropic through the key proxy, with the dummy credential" 60
  # An answer in Anthropic's error shape, not one from the key proxy or the network.
  jq -e '.error | type == "string"' "$WORK/probe.json" >/dev/null ||
    fail "the 401 is not an error in Anthropic's shape: $(cat "$WORK/probe.json")"
  cp "$WORK/probe.json" "$OUT/probe-anthropic.json"
  amp_kubectl logs --namespace amp deploy/amp-key-proxy >"$WORK/key-proxy-anthropic-probe.log" 2>&1 || true
  helm rollback amp-key-proxy --namespace amp --wait --timeout 5m >/dev/null
  amp_kubectl rollout status --namespace amp deploy/amp-key-proxy --timeout 120s >/dev/null
}

# 2: a credential written to the file reaches the running key proxy through the Secret
# (credential_sync), as the refresher's tokens do: a rotated dummy, a request, and the
# key proxy's credential_reloaded.
prove_rotation_reaches_the_key_proxy() {
  local reloaded=0
  printf '%s\n' dummy-secret-0001 >"$CREDENTIAL.new"
  chmod 600 "$CREDENTIAL.new"
  mv "$CREDENTIAL.new" "$CREDENTIAL"
  for _ in $(seq 40); do
    probe_key_proxy >/dev/null 2>&1 || true
    if amp_kubectl logs --namespace amp deploy/amp-key-proxy 2>/dev/null |
      jq -e -s 'any(.[]; .event == "credential_reloaded")' >/dev/null 2>&1; then
      reloaded=1
      break
    fi
    sleep 3
  done
  [ "$reloaded" = 1 ] || fail "the rotated credential did not reach the key proxy within 120s"
  say "a rotated credential reached the key proxy (credential_reloaded)"
  printf '{"credential_rotation": "credential_reloaded"}\n' >"$OUT/probe-rotation.json"
}

run_scenario() {
  local upstream=$1
  mkdir -p "$WORK"
  chmod 700 "$WORK"
  mkdir -p "$OUT"
  rm -f "$STOP"
  PIDS=()
  # shellcheck disable=SC2317,SC2329 # called by the trap
  cleanup() {
    touch "$STOP"
    for pid in "${PIDS[@]}"; do
      pkill -P "$pid" 2>/dev/null || true
      kill "$pid" 2>/dev/null || true
    done
    wait 2>/dev/null || true
  }
  trap cleanup EXIT

  local agent=() refresher=""
  if [ "$upstream" = claude ]; then
    : "${ANTHROPIC_FEDERATION_RULE_ID:?}" "${ANTHROPIC_ORGANIZATION_ID:?}"
    # The refresher is the only process that may mint GitHub OIDC tokens: it is started
    # first, with the request variables, and nothing started after it gets them. Its
    # stdout carries the ::add-mask:: commands to the runner; its log stays here, printed
    # only on failure.
    "$VENV/amp-wif-token" --credential-file "$CREDENTIAL" --actions-mask 2>"$WORK/refresher.log" &
    refresher=$!
    PIDS+=("$refresher")
  fi
  unset ACTIONS_ID_TOKEN_REQUEST_URL ACTIONS_ID_TOKEN_REQUEST_TOKEN

  # The sandbox service is cluster-internal: a port-forward, as ./setup's smoke test.
  amp_kubectl port-forward --namespace amp svc/amp-sandbox-service "$SANDBOX_PORT:8080" \
    --address 127.0.0.1 >"$WORK/port-forward.log" 2>&1 &
  PIDS+=("$!")
  for _ in $(seq 30); do
    curl --silent --max-time 2 "http://127.0.0.1:$SANDBOX_PORT/runs" >/dev/null && break
    sleep 1
  done

  if [ "$upstream" = claude ]; then
    for _ in $(seq 60); do
      [ -s "$CREDENTIAL" ] && break
      kill -0 "$refresher" 2>/dev/null || break
      sleep 1
    done
    if [ ! -s "$CREDENTIAL" ]; then
      echo "::error title=No federated token::the token exchange failed; the refresher's log follows, and the Console's workload identity history names the reason"
      cat "$WORK/refresher.log"
      exit 1
    fi
    key_proxy_upstream "$AMP_ROOT/.github/ci-evidence/key-proxy-anthropic.yaml"
    credential_sync &
    PIDS+=("$!")
    # The token reached the key proxy and Anthropic accepts it: count_tokens, free.
    probe_until 200 "Anthropic through the key proxy, with the federated token" 180
    agent=(--agent claude-code)
  else
    prove_anthropic_is_reachable
    credential_sync &
    PIDS+=("$!")
    prove_rotation_reaches_the_key_proxy
  fi

  # The key proxy's log, followed to a file from the current pod's start. If the stream
  # ends before the run did, the follower says so and the watchdog stops the run.
  : >"$KEY_PROXY_LOG"
  (
    amp_kubectl logs --follow --namespace amp deploy/amp-key-proxy >>"$KEY_PROXY_LOG" 2>>"$WORK/follow.err" || true
    [ -e "$STOP" ] || printf '{"event": "log_follow_ended"}\n' >>"$KEY_PROXY_LOG"
  ) 2>/dev/null &
  PIDS+=("$!")
  "$VENV/python" -m amp_eval.evidence budget --ceiling-usd "$CEILING_USD" \
    --reserve-usd "$RESERVE_USD" --log "$KEY_PROXY_LOG" --until "$STOP" \
    --state "$OUT/budget.json" -- \
    "$VENV/amp" --url "http://127.0.0.1:$SANDBOX_PORT" kill --kubectl "k3s kubectl" &
  local watchdog=$!

  set +e
  "$VENV/amp" --url "http://127.0.0.1:$SANDBOX_PORT" run coding-task "${agent[@]}" \
    --outputs-dir "$OUT/outputs" --timeout 2400 >"$WORK/scenario.json" 2>"$WORK/scenario.err"
  local status=$?
  set -e
  cat "$WORK/scenario.json" "$WORK/scenario.err" || true

  touch "$STOP"
  wait "$watchdog" || say "::warning title=Cost watchdog::the kill switch could not be pulled (see budget.json)"
  cleanup
  trap - EXIT
  # The run is over: the key proxy holds the dummy again, and the token file goes too.
  amp_secret_apply amp amp-model-credential credential "$AMP_DUMMY_CREDENTIAL"
  nudge_key_proxy || true
  printf 'scenario_exit_code=%s\n' "$status" >>"${GITHUB_OUTPUT:-/dev/null}"
  say "amp run coding-task exited $status"
}

collect() {
  local upstream=$1
  mkdir -p "$OUT"
  # Only the key proxy's log leaves the runner, scrubbed with the services' redaction
  # rules; the refresher's never does.
  for log in "$KEY_PROXY_LOG" "$WORK/key-proxy-anthropic-probe.log"; do
    [ -f "$log" ] && "$VENV/python" -m amp_eval.scrub "$log" "$OUT/$(basename "$log")"
  done
  "$VENV/python" -m amp_eval.evidence summary --outputs "$OUT/outputs" \
    --budget "$OUT/budget.json" --upstream "$upstream" --out "$OUT" \
    --commit "${GITHUB_SHA:-}" \
    --workflow-run "${GITHUB_SERVER_URL:-}/${GITHUB_REPOSITORY:-}/actions/runs/${GITHUB_RUN_ID:-}"
  cat "$OUT/summary.md" >>"${GITHUB_STEP_SUMMARY:-/dev/null}"
  # The recording's pages in the log too, as the recording shows them.
  cat "$OUT"/view/*.txt
  "$VENV/python" -m amp_eval.evidence langfuse --summary "$OUT/summary.json" \
    --key-proxy-log "$OUT/key-proxy.log" --patch "$OUT/outputs/patch.diff"
  cp "$AMP_ROOT/docs/evidence/ci-evidence/coding-task.tape" "$OUT/"
}

case "${1:-} ${2:-}" in
  "run claude" | "run mock") run_scenario "$2" ;;
  "collect claude" | "collect mock") collect "$2" ;;
  *)
    echo "usage: evidence.sh run|collect claude|mock" >&2
    exit 2
    ;;
esac
