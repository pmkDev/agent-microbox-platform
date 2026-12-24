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
#                            pipeline, with proofs of what a real run relies on and no
#                            model call: the key proxy in the cluster reaches Anthropic
#                            (one count_tokens with the dummy credential, answered 401),
#                            a credential written to the file reaches the key proxy, and
#                            deploy/upstream.sh, the local switch to real Claude, works up
#                            to Anthropic's answer, and with a stand-in for Anthropic
#                            beyond it (docs/real-claude.md): without a stored key, and
#                            with one's own.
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
    answer=$(amp_probe_key_proxy 2>/dev/null || true)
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
  key_proxy_upstream "$AMP_ROOT/deploy/values/key-proxy-anthropic.yaml"
  probe_until 401 "Anthropic through the key proxy, with the dummy credential" 60
  # An answer in Anthropic's error shape, not one from the key proxy or the network.
  jq -e '.error | type == "string"' "$WORK/probe.json" >/dev/null ||
    fail "the 401 is not an error in Anthropic's shape: $(cat "$WORK/probe.json")"
  cp "$WORK/probe.json" "$OUT/probe-anthropic.json"
  amp_kubectl logs --namespace amp deploy/amp-key-proxy >"$WORK/key-proxy-anthropic-probe.log" 2>&1 || true
  helm rollback amp-key-proxy --namespace amp --wait --timeout 5m >/dev/null
  amp_kubectl rollout status --namespace amp deploy/amp-key-proxy --timeout 120s >/dev/null
}

# shown_until <JSON>: waits until the sandbox service shows this upstream (amp run asks it).
shown_until() {
  local shown=""
  for _ in $(seq 60); do
    shown=$(curl --silent --max-time 5 "http://127.0.0.1:$SANDBOX_PORT/v1/upstream" || true)
    [ "$shown" = "$1" ] && { say "the sandbox service shows $shown"; return 0; }
    sleep 3
  done
  fail "the sandbox service shows ${shown:-nothing}, not $1"
}

# 2: the local switch to real Claude (deploy/upstream.sh, docs/real-claude.md) in a real
# cluster, as far as it goes without an account. First the switch itself, with made-up
# IDs: the refresher sends this cluster's identity token to Anthropic, which refuses the
# IDs (400, so it does not come to judge the identity), and the mock model stays. Then a
# whole exchange with a stand-in for Anthropic (token-endpoint-stub.yaml): the kubelet's
# identity token goes in, the token that comes out reaches the upstream through the key
# proxy, the leak check finds no trace of it, and switching back removes it.
prove_the_local_switch() {
  local settings="$WORK/claude.env" output status=0 image stub federated=amp.pmkdev.github.io/credential=federated
  export AMP_CLAUDE_ENV="$settings"
  "$AMP_ROOT/deploy/upstream.sh" identity >/dev/null
  sed -i -e 's/^\(ANTHROPIC_FEDERATION_RULE_ID\)=$/\1=fdrl_dummy0000/' \
    -e 's/^\(ANTHROPIC_ORGANIZATION_ID\)=$/\1=00000000-0000-0000-0000-000000000000/' \
    -e 's/^\(ANTHROPIC_SERVICE_ACCOUNT_ID\)=$/\1=svac_dummy0000/' "$settings"
  output=$("$AMP_ROOT/deploy/upstream.sh" claude 2>&1) || status=$?
  printf '%s\n' "$output"
  { [ "$status" = 1 ] && grep -q "Anthropic refused .* (4" <<<"$output"; } ||
    fail "deploy/upstream.sh claude with made-up IDs: no refusal from Anthropic (exit $status)"
  grep -q "The mock model is the upstream, as before." <<<"$output" ||
    fail "deploy/upstream.sh claude did not switch back after the refusal"
  grep -q mock <<<"$("$AMP_ROOT/deploy/upstream.sh" status)" || fail "the mock model is not back after the refusal"

  image=$(amp_kubectl get configmap amp-smoke --namespace amp-runs --output jsonpath='{.data.image}')
  sed "s|IMAGE|$image|" "$AMP_ROOT/.github/ci-evidence/token-endpoint-stub.yaml" |
    amp_kubectl apply --filename - >/dev/null
  amp_kubectl wait --namespace amp --for=jsonpath='{.status.phase}'=Running \
    pod/amp-token-endpoint-stub --timeout=120s >/dev/null
  stub="http://$(amp_kubectl get pod --namespace amp amp-token-endpoint-stub --output jsonpath='{.status.podIP}'):8080"
  # As in a switch back that hangs: marked before the release names the mock model.
  amp_kubectl patch configmap --namespace amp amp-key-proxy-upstream --type merge \
    --patch '{"data":{"leaving":"anthropic"}}' >/dev/null
  helm upgrade amp-key-proxy "$AMP_ROOT/deploy/charts/amp-key-proxy" --namespace amp \
    --reset-then-reuse-values --values "$AMP_ROOT/deploy/values/key-proxy-mock.yaml" \
    --set-string "upstream.url=$stub" --set-string credential.header=authorization \
    --set federation.enabled=true --set-string "federation.url=$stub" \
    --set-string federation.ruleId=fdrl_dummy0000 \
    --set-string federation.organizationId=00000000-0000-0000-0000-000000000000 >/dev/null
  if ! amp_kubectl rollout status --namespace amp deploy/amp-key-proxy --timeout 180s >/dev/null; then
    amp_kubectl logs --namespace amp --selector "$federated" --container token-refresher || true
    amp_kubectl logs --namespace amp amp-token-endpoint-stub || true
    fail "the key proxy did not start with the token its refresher got"
  fi
  # 4900 tokens is the stand-in's answer, which it gives only for the token it handed out.
  probe_until 200 "the stand-in for Anthropic through the key proxy, with the exchanged token" 60
  [ "$(jq -r .input_tokens "$WORK/probe.json")" = 4900 ] || fail "not the stand-in's answer: $(cat "$WORK/probe.json")"
  # The release says mock, a pod still holds a token: the status must not promise "no cost".
  grep -q "still holds a real credential" <<<"$("$AMP_ROOT/deploy/upstream.sh" status 2>&1)" ||
    fail "deploy/upstream.sh status does not see the pod that holds a token"
  # What amp run shows, from the sandbox service: the mark outlives the upgrade.
  shown_until '{"name":"mock","leaving":"anthropic"}'
  KUBECTL="k3s kubectl" "$AMP_ROOT/deploy/check-no-real-key.sh" ||
    fail "the leak check does not pass while the exchanged token is in use"
  "$AMP_ROOT/deploy/upstream.sh" mock
  [ -z "$(amp_kubectl get pods --namespace amp --selector "$federated" --output name)" ] ||
    fail "a pod with the exchanged token is left after switching back"
  shown_until '{"name":"mock","leaving":null}'
  amp_kubectl delete pod --namespace amp amp-token-endpoint-stub >/dev/null
  probe_until 200 "the mock model through the key proxy, after switching back" 60
  KUBECTL="k3s kubectl" "$AMP_ROOT/deploy/check-no-real-key.sh" || fail "the leak check fails after switching back"
  printf '{"made_up_ids": "refused by Anthropic before it judged the identity, mock model kept", "exchange_with_a_stand_in": "token reached the upstream through the key proxy", "leak_check": "passed in both states"}\n' \
    >"$OUT/probe-local-switch.json"
}

# 3: one's own API key (deploy/upstream.sh claude-key), typed at a terminal as a person does
# (type_key.py, which also watches every process, the terminal and the shell's history).
# First a made-up key at Anthropic itself: refused, and the mock model stays. Then a dummy
# that a stand-in for Anthropic accepts: two runs use it, and it is searched for in
# everything the platform writes. The stand-in's address is in a copy of deploy/, because
# nothing in upstream.sh can send a key anywhere else than to Anthropic.
prove_ones_own_key() {
  local copy="$WORK/own-key-deploy" found="$WORK/own-key-search" patterns="$WORK/own-key-patterns"
  local key wrong output status=0 image stub scenario
  # Put together here, so that the scripts' own text is not what the searches find.
  key=$(printf '%s-' sk ant api03 dummy secret)0000
  wrong=$(printf '%s-' sk ant api03 dummy unknown)0000

  output=$("$AMP_ROOT/.github/ci-evidence/type_key.py" "$AMP_ROOT/deploy/upstream.sh" claude-key \
    < <(printf '%s' "$wrong") 2>&1) || status=$?
  printf '%s\n' "$output"
  { [ "$status" = 1 ] && grep -q "Anthropic does not accept this key (HTTP 401)" <<<"$output"; } ||
    fail "deploy/upstream.sh claude-key with a made-up key: no refusal from Anthropic (exit $status)"
  grep -q "The mock model is the upstream, as before." <<<"$output" ||
    fail "deploy/upstream.sh claude-key did not switch back after the refusal"
  KUBECTL="k3s kubectl" "$AMP_ROOT/deploy/check-no-real-key.sh" || fail "a refused key is left in the cluster"
  probe_until 200 "the mock model through the key proxy, after a refused key" 60

  image=$(amp_kubectl get deployment amp-mock-model --namespace amp \
    --output jsonpath='{.spec.template.spec.containers[0].image}')
  sed "s|IMAGE|$image|" "$AMP_ROOT/.github/ci-evidence/api-key-stub.yaml" |
    amp_kubectl apply --filename - >/dev/null
  amp_kubectl wait --namespace amp --for=jsonpath='{.status.phase}'=Running \
    pod/amp-api-key-stub --timeout=120s >/dev/null
  stub="http://$(amp_kubectl get pod --namespace amp amp-api-key-stub --output jsonpath='{.status.podIP}'):8080"
  mkdir -p "$copy" "$found"
  cp -r "$AMP_ROOT/deploy" "$copy/"
  sed -e 's/^  name: mock$/  name: anthropic/' -e "s|^  url: http://amp-mock-model.*|  url: $stub|" \
    -e '/^federation:/,$d' "$AMP_ROOT/deploy/values/key-proxy-mock.yaml" \
    >"$copy/deploy/values/key-proxy-anthropic.yaml"
  "$AMP_ROOT/.github/ci-evidence/type_key.py" "$copy/deploy/upstream.sh" claude-key < <(printf '%s' "$key") ||
    fail "deploy/upstream.sh claude-key with the stand-in's key (exit $?; 99: the key was seen)"
  shown_until '{"name":"anthropic","leaving":null}'
  # The scripted agent's model call, and an agent that hunts for a key.
  for scenario in coding-task key-hunt; do
    "$VENV/amp" --url "http://127.0.0.1:$SANDBOX_PORT" run "$scenario" \
      --outputs-dir "$found/$scenario" --timeout 1200 >"$found/$scenario.json" 2>"$found/$scenario.err" ||
      { cat "$found/$scenario.json" "$found/$scenario.err"; fail "scenario $scenario with one's own key"; }
    grep -q "this run costs money" "$found/$scenario.err" || fail "amp run did not name the upstream"
    say "scenario $scenario passed with one's own key"
  done
  grep -q 'POST /v1/messages HTTP/1.1" 200' <<<"$(amp_kubectl logs --namespace amp amp-api-key-stub)" ||
    fail "no model call reached the stand-in with the key"

  # Where the key is: in its Secret, which shows that the search works, and nowhere else.
  (umask 077 && printf '%s\n%s\n' "$key" "$(printf '%s' "$key" | base64 -w0)" >"$patterns")
  grep -qF -f "$patterns" < <(amp_kubectl get secret --namespace amp amp-own-api-key --output yaml) ||
    fail "the search does not even find the key in its Secret"
  amp_kubectl get pods --all-namespaces --no-headers --output custom-columns=:.metadata.namespace,:.metadata.name |
    while read -r namespace pod; do
      amp_kubectl logs --namespace "$namespace" "$pod" --all-containers </dev/null || true
    done >"$found/pod-logs" 2>&1
  amp_kubectl get events --all-namespaces --output yaml >"$found/cluster-events"
  amp_kubectl get all,configmaps,jobs --all-namespaces --output yaml >"$found/cluster-objects"
  curl --silent --fail "http://127.0.0.1:$SANDBOX_PORT/v1/runs" >"$found/runs"
  # shellcheck disable=SC2024 # root reads the journal, this user writes the file
  sudo journalctl --unit k3s --no-pager >"$found/k3s-log"
  for file in pod-logs cluster-events cluster-objects runs k3s-log coding-task/events.jsonl key-hunt/events.jsonl; do
    [ -s "$found/$file" ] || fail "nothing to search in $file"
  done
  output=$(grep -rlF -f "$patterns" "$found" "$copy" "$AMP_STATE_DIR" || true)
  output+=$(sudo sh -c 'grep -lF -f "$1" /proc/[0-9]*/environ /proc/[0-9]*/cmdline 2>/dev/null' sh "$patterns" || true)
  [ -z "$output" ] || fail "the key turned up in: $output"
  say "the key is in no log, event, run output, object, process or file"
  # The leak check names its Secret (once as not a dummy, once by its shape) and nothing else.
  output=$(KUBECTL="k3s kubectl" "$AMP_ROOT/deploy/check-no-real-key.sh" 2>&1) &&
    fail "the leak check does not see one's own key"
  printf '%s\n' "$output"
  { grep -q "FAILED: 2 problem(s)" <<<"$output" && grep -q "amp-own-api-key/credential is your own" <<<"$output"; } ||
    fail "the leak check does not name exactly the Secret with one's own key"

  "$AMP_ROOT/deploy/upstream.sh" mock
  shown_until '{"name":"mock","leaving":null}'
  amp_kubectl delete pod --namespace amp amp-api-key-stub >/dev/null
  rm -f "$patterns"
  probe_until 200 "the mock model through the key proxy, after one's own key" 60
  KUBECTL="k3s kubectl" "$AMP_ROOT/deploy/check-no-real-key.sh" || fail "switching back left the key in the cluster"
  printf '{"made_up_key": "refused by Anthropic with 401, mock model kept", "key_a_stand_in_accepts": "coding-task and key-hunt passed", "found_outside_its_secret": "nowhere", "after_switching_back": "leak check passed"}\n' \
    >"$OUT/probe-own-key.json"
}

# 4: a credential written to the file reaches the running key proxy through the Secret
# (credential_sync), as the refresher's tokens do: a rotated dummy, a request, and the
# key proxy's credential_reloaded.
prove_rotation_reaches_the_key_proxy() {
  local reloaded=0
  printf '%s\n' dummy-secret-0001 >"$CREDENTIAL.new"
  chmod 600 "$CREDENTIAL.new"
  mv "$CREDENTIAL.new" "$CREDENTIAL"
  for _ in $(seq 40); do
    amp_probe_key_proxy >/dev/null 2>&1 || true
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
    curl --silent --max-time 2 "http://127.0.0.1:$SANDBOX_PORT/v1/runs" >/dev/null && break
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
    key_proxy_upstream "$AMP_ROOT/deploy/values/key-proxy-anthropic.yaml"
    credential_sync &
    PIDS+=("$!")
    # The token reached the key proxy and Anthropic accepts it: count_tokens, free.
    probe_until 200 "Anthropic through the key proxy, with the federated token" 180
    agent=(--agent claude-code)
  else
    prove_anthropic_is_reachable
    prove_the_local_switch
    prove_ones_own_key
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
