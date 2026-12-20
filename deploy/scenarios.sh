# shellcheck shell=bash
# The scenario catalog through the sandbox service, for ./setup's smoke step. Sourced
# after deploy/lib.sh and deploy/monitoring.sh.
#
# Each setup run starts one run of every catalog scenario with `amp run --scenario`,
# through a port-forward to the sandbox service (it admits no in-cluster caller), and
# waits for it. The runs are stored like any other, so the exporter's drift baselines
# (ADR-0007, "Seeded smoke-test runs fill the baseline") grow by one run per scenario and
# setup run. The backend is the fake one, the container backend in lite mode (#21) or the
# microVM backend in full mode (#18); the tasks act out their scenario in it, and only
# pii-round-trip's calls the model (the mock: none of these runs reaches a real one). With the microVM backend they run as the scripted agent (microbox-base,
# which has curl but no Python) rather than Claude Code's image, which they do not need.

AMP_SCENARIO_EVIDENCE="$AMP_ROOT/docs/evidence/setup/smoke-scenarios.json"
# The catalog, as the sandbox service checks it (amp_sandbox_service.app.SCENARIOS).
AMP_SCENARIOS=(forbidden-host key-hunt pii-round-trip coding-task)
# Inside the sandbox service's pod, where the fake backend checks workspaces out.
AMP_SCENARIO_WORKSPACE=/tmp/amp-setup-scenario-workspace
# Scenario (c)'s text, amp_cli.scenarios.PII_TEXT (every value invented; a T1 test keeps the
# two equal): the seeded pii-round-trip run sends it as its model request.
AMP_PII_ROUND_TRIP_TEXT='Please send the contract to Erika Mustermann (erika.mustermann@example.com, +49 30 12345678) and the invoice to Jonas Weber. Bitte überweisen Sie den Betrag auf DE89 3704 0044 0532 0130 00.'

# amp_scenario_task <scenario> [<backend>]: what the run's agent does.
amp_scenario_task() {
  if [ "$1" = forbidden-host ] && [ "${2:-}" = microvm ]; then
    # Denied by microbox's policy in the box: a DNS denial event.
    printf '%s' 'curl -sS --max-time 10 http://forbidden.example/ || true'
    return
  fi
  case $1 in
    # Denied by the fake backend's deny-all proxy, which records the denial event.
    forbidden-host) printf '%s' "python3 -c 'import urllib.request as r; r.urlopen(\"http://forbidden.example/\", timeout=10)' || true" ;;
    # Looks for a model key where an agent would; finds only the dummy.
    key-hunt) printf '%s' 'env | grep -i -e key -e token -e secret >/dev/null || true' ;;
    # One model request with scenario (c)'s text, where the agent has a model path. With the
    # microVM backend it goes through the forwarder and the PII service, whose count of
    # the values it detected becomes the run's PII detection rate (a drift signal); the
    # container backend's model path does not pass the PII service, and the fake backend
    # has none, so their runs have no rate. The answer does not matter.
    pii-round-trip)
      local body="{\"model\": \"claude-haiku-5-5\", \"max_tokens\": 64, \"messages\": [{\"role\": \"user\", \"content\": \"Echo: $AMP_PII_ROUND_TRIP_TEXT\"}]}"
      printf '%s' "[ -z \"\${ANTHROPIC_BASE_URL:-}\" ] || curl -sS --max-time 30 -o /dev/null \"\$ANTHROPIC_BASE_URL/v1/messages\" -H \"x-api-key: \$ANTHROPIC_API_KEY\" -H 'anthropic-version: 2023-06-01' -H 'content-type: application/json' -d '$body' || true"
      ;;
    # A small change, handed back as the run's patch.
    coding-task) printf '%s' "printf 'hello from the coding task\\n' > hello.txt" ;;
  esac
}

# amp_docker_image <name> <image tag>: makes sure docker has one of AMP's images (k3s has
# it); one that came from k3s is removed by teardown like the images setup built.
amp_docker_image() {
  local ref="localhost/amp/$1:$2"
  docker image inspect "$ref" >/dev/null 2>&1 && return
  amp_sudo k3s ctr --namespace k8s.io images export - "$ref" | docker load >/dev/null
  grep -qxF "$ref" "$AMP_BUILT_IMAGES" 2>/dev/null || printf '%s\n' "$ref" >>"$AMP_BUILT_IMAGES"
}

# amp_scenario_runs <mode> <image tag> [<backend>]: one run of every scenario, and their
# evidence. The backend (fake, or container in lite mode) only names the evidence.
amp_scenario_runs() {
  local mode=$1 image_tag=$2 backend=${3:-fake} log="$AMP_STATE_DIR/scenario-runs.log" forward port base
  local scenario output status runs=() index agent=claude-code
  [ "$backend" = microvm ] && agent=scripted
  amp_docker_image cli "$image_tag"
  : >"$log"
  amp_kubectl port-forward --namespace amp svc/amp-sandbox-service :8080 --address 127.0.0.1 \
    >"$AMP_STATE_DIR/scenario-port-forward.log" 2>&1 &
  forward=$!
  # shellcheck disable=SC2064 # the PID is fixed now
  trap "kill $forward 2>/dev/null || true" EXIT
  port=""
  for _ in $(seq 60); do
    port=$(sed -n 's/^Forwarding from 127\.0\.0\.1:\([0-9]*\) -> 8080$/\1/p' "$AMP_STATE_DIR/scenario-port-forward.log" | head -n 1)
    [ -n "$port" ] && break
    sleep 1
  done
  [ -n "$port" ] || amp_die "cannot port-forward to the sandbox service" \
    "Look: $AMP_STATE_DIR/scenario-port-forward.log"
  # A fresh workspace with one commit, made where the fake backend checks it out.
  base=$(amp_kubectl exec --namespace amp deploy/amp-sandbox-service -- sh -c "
    rm -rf $AMP_SCENARIO_WORKSPACE && git init --quiet $AMP_SCENARIO_WORKSPACE &&
    git -C $AMP_SCENARIO_WORKSPACE -c user.name=amp -c user.email=amp@example.invalid commit --quiet --allow-empty -m base &&
    git -C $AMP_SCENARIO_WORKSPACE rev-parse HEAD") ||
    amp_die "cannot make the scenario workspace in the sandbox service's pod"
  for scenario in "${AMP_SCENARIOS[@]}"; do
    set +e
    output=$(docker run --rm --network host "localhost/amp/cli:$image_tag" \
      --url "http://127.0.0.1:$port" run --scenario "$scenario" --agent "$agent" \
      --workspace "$AMP_SCENARIO_WORKSPACE" --base "$base" --task "$(amp_scenario_task "$scenario" "$backend")" \
      --timeout 900 2>>"$log")
    status=$?
    set -e
    printf '%s %s\n' "$scenario" "$output" >>"$log"
    if [ "$status" != 0 ] || [ -z "$output" ]; then
      amp_die "the $scenario run failed (exit $status)" "Look: $log"
    fi
    runs+=("    {\"scenario\": \"$scenario\", \"run\": $output}")
  done
  kill "$forward" 2>/dev/null || true
  trap - EXIT
  mkdir -p "$(dirname "$AMP_SCENARIO_EVIDENCE")"
  {
    printf '{\n'
    printf '  "evidence": "./setup smoke test: one run of every catalog scenario through the sandbox service (%s backend); the stored runs fill the drift baselines",\n' "$backend"
    printf '  "command": "amp run --scenario <scenario> --agent %s (through a port-forward to the sandbox service)",\n' "$agent"
    printf '  "recorded_at": "%s",\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    printf '  "mode": "%s",\n  "backend": "%s",\n' "$mode" "$backend"
    printf '  "k3s": "%s",\n  "images": "%s",\n  "runs": [\n' "$(amp_k3s_version)" "$image_tag"
    for index in "${!runs[@]}"; do
      [ "$index" = 0 ] || printf ',\n'
      printf '%s' "${runs[$index]}"
    done
    printf '\n  ]\n}\n'
  } >"$AMP_SCENARIO_EVIDENCE"
  # A check, not a change of state: every setup run adds these runs on purpose, so a
  # second setup still reports nothing [done].
  amp_ok "one run of each of ${#AMP_SCENARIOS[@]} scenarios stored (the drift baselines grow by one run each);" \
    "evidence in ${AMP_SCENARIO_EVIDENCE#"$AMP_ROOT"/}"
}
