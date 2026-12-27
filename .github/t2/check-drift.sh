#!/usr/bin/env bash
# T2: a provoked behavioral drift reaches the Slack webhook (ADR-0007, issue #19). Seeds a
# baseline of runs of the catalog scenario forbidden-host through the sandbox service (the
# container backend: t2-setup.yml sets up lite mode), each denied the same host; then one
# run of the same scenario that also tries a host no earlier run tried. The exporter turns
# the stored runs into drift gauges, Prometheus's rules compare the newest run with its
# baseline, and AmpDriftFirstSeenHosts for that run must arrive at the webhook stub through
# Alertmanager's Slack receiver.
#
# Needs KUBECONFIG, k3s, and the webhook stub configured as Alertmanager's Slack webhook
# (t2-setup.yml's step before). Run from the repository root.
set -euo pipefail

kubectl() { k3s kubectl "$@"; }
scenario=forbidden-host
# The rules' minimum-runs guard is 20: the drift run's baseline holds at least these runs.
seeds=20
workspace=/tmp/t2-drift-workspace

diagnose() {
  echo "--- runs"
  curl --silent localhost:18080/v1/runs | python3 -c 'import collections, json, sys; print(collections.Counter((r["scenario"], r["status"], r["error"]) for r in json.load(sys.stdin)))' || true
  echo "--- exporter"
  curl --silent localhost:19464/metrics | grep -E '^amp_(drift|exporter_parse)' || true
  echo "--- Prometheus"
  curl --silent --get localhost:19090/api/v1/query --data-urlencode 'query={__name__=~"ALERTS|scenario.*amp_drift.*"}' || true
  echo
  echo "--- webhook stub"
  kubectl logs --namespace amp-monitoring amp-alert-webhook-stub | tail -n 20 || true
}

kubectl port-forward --namespace amp svc/amp-sandbox-service 18080:8080 >/dev/null 2>&1 &
kubectl port-forward --namespace amp svc/amp-exporter 19464:9464 >/dev/null 2>&1 &
kubectl port-forward --namespace amp-monitoring svc/amp-prom-prometheus 19090:9090 >/dev/null 2>&1 &
trap '[ $? = 0 ] || deploy/lite-guard-log.sh; kill $(jobs -p) 2>/dev/null' EXIT
sleep 5

# The workspace the backend bundles for the sandbox, made inside the sandbox service's pod.
base=$(kubectl exec --namespace amp deploy/amp-sandbox-service -- sh -c "
  rm -rf $workspace && git init --quiet $workspace &&
  git -C $workspace -c user.name=amp -c user.email=amp@example.invalid commit --quiet --allow-empty -m base &&
  git -C $workspace rev-parse HEAD")
echo "workspace $workspace at $base"

# submit <task>: starts a run of the scenario, prints its run id.
submit() {
  python3 -c 'import json, sys; print(json.dumps({"agent": "claude-code", "workspace_repository": sys.argv[1], "base_commit": sys.argv[2], "task": sys.argv[3], "scenario": sys.argv[4]}))' \
    "$workspace" "$base" "$1" "$scenario" |
    curl --fail --silent --show-error --header 'content-type: application/json' --data-binary @- localhost:18080/v1/runs |
    python3 -c 'import json, sys; print(json.load(sys.stdin)["run_id"])'
}

# wait_done <run id>...: waits until every run ended, fails unless each succeeded.
wait_done() {
  local id status
  for id in "$@"; do
    for _ in $(seq 120); do
      status=$(curl --fail --silent "localhost:18080/v1/runs/$id" | python3 -c 'import json, sys; print(json.load(sys.stdin)["status"])')
      [ "$status" != running ] && break
      sleep 1
    done
    if [ "$status" != succeeded ]; then
      echo "::error::run $id ended as $status"
      diagnose
      exit 1
    fi
  done
}

# The container backend's outbound handler denies the host and records a denial event;
# the task's own error is ignored.
reach() {
  printf 'python3 -c "import urllib.request as r\nfor h in %s:\n    try: r.urlopen(\\"http://\\" + h + \\"/\\", timeout=10)\n    except Exception: pass"' "$1"
}

# ./setup stores one run of every catalog scenario per setup run (its smoke step), so the
# scenario may have runs already: the drift run's baseline is those plus the seeds.
stored=$(curl --fail --silent localhost:18080/v1/runs | python3 -c 'import json, sys; print(sum(r["scenario"] == sys.argv[1] for r in json.load(sys.stdin)))' "$scenario")
expected=$((stored + seeds - 1))
[ "$expected" -le 50 ] || expected=50
echo "$stored stored runs of $scenario before the seeds"

ids=()
for _ in $(seq "$seeds"); do
  ids+=("$(submit "$(reach "['known.drift.example']")")")
done
wait_done "${ids[@]}"
echo "$seeds baseline runs of $scenario done"

# Prometheus has the seeded history (the newest seed's baseline is the runs before it)
# before the drift run starts, so the drift run is the newest run it compares.
query() { curl --silent --get localhost:19090/api/v1/query --data-urlencode "query=$1" | python3 -c 'import json, sys; r = json.load(sys.stdin)["data"]["result"]; print(int(float(r[0]["value"][1])) if r else -1)'; }
for _ in $(seq 60); do
  [ "$(query "scenario:amp_drift_baseline_runs:max{scenario=\"$scenario\"}")" = "$expected" ] && break
  sleep 5
done
if [ "$(query "scenario:amp_drift_baseline_runs:max{scenario=\"$scenario\"}")" != "$expected" ]; then
  echo "::error::Prometheus does not show the seeded baseline"
  diagnose
  exit 1
fi
if grep -qF AmpDrift < <(kubectl logs --namespace amp-monitoring amp-alert-webhook-stub); then
  echo "::error::a drift alert before the drift"
  diagnose
  exit 1
fi

drift=$(submit "$(reach "['known.drift.example', 'new.drift.example']")")
wait_done "$drift"
echo "drift run $drift done"

for _ in $(seq 72); do
  if grep -qF "$drift" < <(kubectl logs --namespace amp-monitoring amp-alert-webhook-stub | grep -F AmpDriftFirstSeenHosts); then
    kubectl logs --namespace amp-monitoring amp-alert-webhook-stub | grep -F "$drift"
    echo "AmpDriftFirstSeenHosts for run $drift reached the webhook"
    exit 0
  fi
  sleep 5
done
echo "::error::no AmpDriftFirstSeenHosts for run $drift at the webhook within 6 minutes"
diagnose
exit 1
