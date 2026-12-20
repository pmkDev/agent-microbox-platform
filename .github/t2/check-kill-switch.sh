#!/usr/bin/env bash
# T2: amp kill halts the deployed platform, and amp kill --release resumes it (spec,
# "Local kill switch"). amp kill sets the key proxy's kill-switch ConfigMap with kubectl
# and ends every run through the sandbox service: the key proxy then refuses a model call
# with 503 and forwards nothing, a running run ends as killed and no new run starts.
# After the release the same call reaches the mock model again and runs start.
#
# Needs KUBECONFIG, k3s and uv (for the amp CLI). Run from the repository root.
set -euo pipefail

kubectl() { k3s kubectl "$@"; }
amp() { AMP_KUBECTL="k3s kubectl" uv run --locked --no-dev --package amp-cli amp --url http://127.0.0.1:18081 "$@"; }
workspace=/tmp/t2-kill-workspace

kubectl port-forward --namespace amp svc/amp-sandbox-service 18081:8080 >/dev/null 2>&1 &
kubectl port-forward --namespace amp svc/amp-key-proxy 18082:8080 >/dev/null 2>&1 &
trap 'kill $(jobs -p) 2>/dev/null' EXIT
sleep 5

diagnose() {
  echo "--- kill switch"
  kubectl get configmap --namespace amp amp-key-proxy-kill-switch --output yaml || true
  echo "--- key proxy"
  kubectl logs --namespace amp deploy/amp-key-proxy --tail=20 || true
}

# ask: the HTTP status of a model call straight to the key proxy (a port-forward does not
# pass through NetworkPolicies); the answer's body goes to $answer.
answer=$(mktemp)
ask() {
  curl --silent --output "$answer" --write-out '%{http_code}' \
    --header 'content-type: application/json' --header 'anthropic-version: 2023-06-01' \
    --data '{"model": "claude-haiku-5-5", "max_tokens": 16, "messages": [{"role": "user", "content": "Echo: kill switch"}]}' \
    localhost:18082/v1/messages || true
}

# until_status <code>: waits (up to 2 minutes) until a model call gets <code>.
until_status() {
  local status=""
  for _ in $(seq 60); do
    status=$(ask)
    [ "$status" = "$1" ] && return 0
    sleep 2
  done
  echo "::error::a model call through the key proxy got $status, not $1: $(cat "$answer")"
  diagnose
  exit 1
}

submit() {
  python3 -c 'import json, sys; print(json.dumps({"agent": "claude-code", "workspace_repository": sys.argv[1], "base_commit": sys.argv[2], "task": sys.argv[3]}))' \
    "$workspace" "$base" "$1" |
    curl --silent --output "$answer" --write-out '%{http_code}' \
      --header 'content-type: application/json' --data-binary @- localhost:18081/runs
}

run_status() { curl --fail --silent "localhost:18081/runs/$1" | python3 -c 'import json, sys; print(json.load(sys.stdin)["status"])'; }

until_status 200
echo "before amp kill: the key proxy forwards"

base=$(kubectl exec --namespace amp deploy/amp-sandbox-service -- sh -c "
  rm -rf $workspace && git init --quiet $workspace &&
  git -C $workspace -c user.name=amp -c user.email=amp@example.invalid commit --quiet --allow-empty -m base &&
  git -C $workspace rev-parse HEAD")
[ "$(submit 'sleep 600')" = 202 ]
running=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["run_id"])' "$answer")
echo "run $running started"

amp kill
until_status 503
grep -qF 'kill switch' "$answer"
echo "after amp kill: the key proxy refuses: $(cat "$answer")"
if ! grep -qF '"upstream":null' < <(kubectl logs --namespace amp deploy/amp-key-proxy | grep -F '"status":503'); then
  echo "::error::the key proxy did not log the refused call as not forwarded"
  diagnose
  exit 1
fi
for _ in $(seq 30); do
  [ "$(run_status "$running")" = killed ] && break
  sleep 1
done
if [ "$(run_status "$running")" != killed ]; then
  echo "::error::run $running is $(run_status "$running"), not killed"
  exit 1
fi
echo "run $running was killed"
status=$(submit true)
if [ "$status" != 503 ]; then
  echo "::error::a run was accepted ($status) while the platform is killed"
  exit 1
fi
echo "no run starts while the platform is killed"

amp kill --release
until_status 200
echo "after amp kill --release: the key proxy forwards again"
[ "$(submit true)" = 202 ]
echo "runs start again"
