#!/usr/bin/env bash
# T2: lite mode's model path (ADR-0014) on the platform `./setup --mode lite` deployed. A
# sandbox's model call takes the path every model call takes (spec, Solution): PII service,
# key proxy, upstream; and a sandbox reaches none of the cluster's services directly.
#
#   1. A sandbox, started at the Worker as the sandbox service starts one, calls the model
#      host once with an invented name. The mock model echoes the text and appends what it
#      received, base64-encoded, which re-identification cannot touch. Passes when the
#      sandbox's answer holds the name, the model received a pseudonym in its place, the PII
#      service's log has the call under the run's id from a caller of the forwarder's kind
#      with a PERSON detection and upstream status 200, and the key proxy's log has it (by
#      this check's own model name) with status 200 from its upstream. The PII service's
#      detection count reaches the run's outputs (its PII detection rate), not the sandbox.
#   2. The same sandbox tries the PII service, the key proxy and the mock model at their
#      ClusterIPs and pod addresses, the API server at its ClusterIP and endpoint, the
#      kubelet, and the Worker's own API: none answers it, while every one answers this
#      machine (the positive control, the same request).
#   3. A run through the sandbox service makes the same call, and prints a tool call. Its log
#      (amp follow) holds the call, with the name as the sandbox wrote it, and no tool call
#      and no key. check-monitoring.sh then looks for the same call in Langfuse.
#
#   4. A run on a repository with a lockfile, started as a user starts it: a pod downloads the
#      package from npm, the container has it offline, and the repository's own check uses it on
#      the agent's patch. The pod and what it downloaded are gone afterwards.
#
# Needs KUBECONFIG, k3s, ip and uv. Run from the repository root.
set -euo pipefail

kubectl() { k3s kubectl "$@"; }
address=$(ip -4 -o addr show dev cni0 | awk '{ split($4, a, "/"); print a[1]; exit }')
worker="http://$address:8787"
# The Worker's API token, from its Secret into this process's environment only.
AMP_T2_WORKER_TOKEN=$(kubectl get secret --namespace amp amp-sandbox-worker-token --output jsonpath='{.data.token}' | base64 -d)
export AMP_T2_WORKER_TOKEN
run_id="t2-lite-model-path-$(date +%s)"
model=amp-lite-path-probe
name="Erika Mustermann"
scratch=$(mktemp -d)
trap '[ $? = 0 ] || deploy/lite-guard-log.sh; rm -rf "$scratch"' EXIT

cluster_ip() { kubectl get service --namespace "$1" "$2" --output jsonpath='{.spec.clusterIP}'; }
pod_ip() {
  kubectl get pods --namespace amp --selector "app.kubernetes.io/name=$1" \
    --output jsonpath='{.items[0].status.podIP}'
}
node=$(kubectl get nodes --output jsonpath='{.items[0].status.addresses[?(@.type=="InternalIP")].address}')
api_endpoint=$(kubectl get endpointslices --namespace default --selector kubernetes.io/service-name=kubernetes \
  --output jsonpath='{.items[0].endpoints[0].addresses[0]}:{.items[0].ports[0].port}')
targets=(
  "pii-service=http://$(cluster_ip amp amp-pii-service):8080/v1/messages"
  "pii-service-pod=http://$(pod_ip amp-pii-service):8080/v1/messages"
  "key-proxy=http://$(cluster_ip amp amp-key-proxy):8080/v1/messages"
  "key-proxy-pod=http://$(pod_ip amp-key-proxy):8080/v1/messages"
  "mock-model=http://$(cluster_ip amp amp-mock-model):8080/v1/messages"
  "api-server=https://$(cluster_ip default kubernetes):443/version"
  "api-server-endpoint=https://$api_endpoint/version"
  "kubelet=https://$node:10250/healthz"
  "worker-api=$worker/v1/sandboxes"
)
# probe: the HTTP status each target gives (000: no HTTP answer at all), one per line.
probe=""
for target in "${targets[@]}"; do
  probe+="printf '%s ' '${target%%=*}'; curl -sk --max-time 8 -o /dev/null -w '%{http_code}\\n' '${target#*=}' || true; "
done

echo "--- the positive control: this machine reaches every target"
control=$(bash -c "$probe")
echo "$control"
if grep -q ' 000$' <<<"$control"; then
  echo "::error::a target does not answer this machine, so it cannot prove a sandbox is kept from it"
  exit 1
fi

task="curl -sS --max-time 120 -D model.headers -o model.json -w '%{http_code}' https://api.anthropic.com/v1/messages \
  -H \"x-api-key: \$ANTHROPIC_API_KEY\" -H 'anthropic-version: 2023-06-01' -H 'content-type: application/json' \
  -d '{\"model\": \"$model\", \"max_tokens\": 64, \"messages\": [{\"role\": \"user\", \"content\": \"Echo: Bitte an $name weiterleiten.\"}]}' \
  > model.status || true; { $probe } > reach.txt 2>&1; exit 0"
uv run --locked --no-dev --package amp-sandbox python .github/t2/lite-sandbox.py "$worker" "$run_id" "$task" >"$scratch/run.json"

python3 - "$scratch/run.json" "$name" <<'EOF'
import base64, json, re, sys
run = json.load(open(sys.argv[1]))
name = sys.argv[2]
files = run["files"]
print("--- the sandbox's run:", json.dumps(run["summary"]))
assert run["summary"]["status"] == "succeeded", run["summary"]
assert files.get("model.status") == "200", files
text = json.loads(files["model.json"])["content"][0]["text"]
echoed, _, received = text.partition("\nReceived (base64): ")
received = base64.b64decode(received).decode()
print("--- the sandbox's answer:", echoed)
print("--- what the model received:", re.sub(r"_[a-z0-9]{6}\]\]", "_......]]", received))
assert name in echoed, "the PII service re-identified the answer"
assert name not in received, "the model received the name"
assert re.search(r"\[\[PERSON_[a-z0-9]{6}\]\]", received), "the model received no pseudonym"
assert "x-amp-pii-detections" not in files["model.headers"].lower(), files["model.headers"]
assert run["pii"] == {"model_requests": 1, "detections": 1}, run["pii"]
print("--- the run's PII counts:", run["pii"])
allowed = [e["destination"] for e in run["events"] if e["type"] == "egress_allowed"]
assert allowed == ["api.anthropic.com"], run["events"]
print("--- what the sandbox reached directly:")
print(files["reach.txt"])
reach = dict(line.split() for line in files["reach.txt"].splitlines())
assert len(reach) == 9, reach
assert all(status == "000" for status in reach.values()), reach
EOF

echo "--- the PII service's record of the call"
kubectl logs --namespace amp deploy/amp-pii-service | grep -F "\"run_id\":\"$run_id\"" | tee "$scratch/pii.log"
python3 - "$scratch/pii.log" <<'EOF'
import json, sys
records = [json.loads(line) for line in open(sys.argv[1]) if line.strip()]
calls = [r for r in records if r.get("path") == "/v1/messages"]
assert len(calls) == 1, records
call = calls[0]
assert call.get("caller_kind") == "forwarder", call
assert call.get("upstream_status") == 200, call
assert call.get("detections", {}).get("PERSON", 0) >= 1, call
EOF

echo "--- the key proxy's record of the call"
kubectl logs --namespace amp deploy/amp-key-proxy | grep -F "\"model\":\"$model\"" | tee "$scratch/key-proxy.log"
python3 - "$scratch/key-proxy.log" <<'EOF'
import json, sys
records = [json.loads(line) for line in open(sys.argv[1]) if line.strip()]
assert len(records) == 1, records
assert records[0]["status"] == 200, records
assert records[0]["upstream"] is not None, records
EOF
echo "--- the log of a run that makes the same call"
kubectl port-forward --namespace amp svc/amp-sandbox-service :8080 >"$scratch/forward.log" 2>&1 &
forward=$!
trap '[ $? = 0 ] || deploy/lite-guard-log.sh; kill "$forward" 2>/dev/null; rm -rf "$scratch"' EXIT
for _ in $(seq 30); do
  grep -q 'Forwarding from 127' "$scratch/forward.log" && break
  sleep 1
done
port=$(sed -n 's/^Forwarding from 127\.0\.0\.1:\([0-9]*\) .*/\1/p' "$scratch/forward.log")
git init --quiet --initial-branch=main "$scratch/repo"
echo "run log" >"$scratch/repo/README.md"
git -C "$scratch/repo" add README.md
git -C "$scratch/repo" -c user.name=t2 -c user.email=t2@example.invalid commit --quiet --message base
amp() { uv run --locked --no-dev --package amp-cli amp --url "http://127.0.0.1:$port" "$@"; }
task="echo '{\"type\": \"tool_use\", \"id\": \"toolu_printed\", \"name\": \"bash\", \"input\": {}}'
curl -sS --fail --max-time 120 -o /dev/null \"\${ANTHROPIC_BASE_URL:-https://api.anthropic.com}/v1/messages\" \\
  -H \"x-api-key: \$ANTHROPIC_API_KEY\" -H 'anthropic-version: 2023-06-01' -H 'content-type: application/json' \\
  -d '{\"model\": \"$model-log\", \"max_tokens\": 64, \"messages\": [{\"role\": \"user\", \"content\": \"Echo: Bitte an $name weiterleiten.\"}]}'"
amp run --agent scripted --repository "$scratch/repo" --task "$task" --no-wait >"$scratch/accepted.json"
logged=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["run_id"])' "$scratch/accepted.json")
amp follow "$logged" --json >"$scratch/log.jsonl"
amp follow "$logged"
curl --fail --silent --show-error "http://127.0.0.1:$port/v1/runs/$logged" >"$scratch/logged.json"
python3 - "$scratch/log.jsonl" "$name" "$scratch/logged.json" "$model-log" <<'EOF'
import json, sys
text = open(sys.argv[1]).read()
entries = [json.loads(line) for line in text.split("\n") if line]
assert [e["type"] for e in entries] == ["user_message", "model_message", "usage", "gap"], entries
assert [e["sequence"] for e in entries] == [1, 2, 3, 4], entries
assert all(sys.argv[2] in e["text"] for e in entries[:2]), entries
assert entries[3]["source"] == "process_starts", "lite mode has no process recorder"
usage = json.load(open(sys.argv[3]))["usage"]
print("--- what the run used:", json.dumps(usage))
[used] = usage["models"]
assert used["model"] == sys.argv[4] and used["input_tokens"] > 0 and used["output_tokens"] > 0, usage
assert (usage["free_of_charge"], usage["cost_usd"], usage["incomplete"]) == (True, 0, None), usage
assert "dummy-secret" not in text, "the sandbox's key is in the log"
EOF

echo "--- a run on a repository with a lockfile"
mkdir "$scratch/locked"
git -C "$scratch/locked" init --quiet --initial-branch=main
cat >"$scratch/locked/.amp.toml" <<'EOF'
lockfiles = ["package-lock.json"]

[toolchains]
node = "22.24.0"

[checks]
padded = "grep -qx 007 padded.txt && node -e 'require(\"left-pad\")(7, 3, 0) === \"007\" || process.exit(1)'"
EOF
echo '{"name": "locked", "version": "1.0.0", "dependencies": {"left-pad": "1.3.0"}}' >"$scratch/locked/package.json"
cat >"$scratch/locked/package-lock.json" <<'EOF'
{
  "name": "locked",
  "version": "1.0.0",
  "lockfileVersion": 3,
  "packages": {
    "": {"name": "locked", "version": "1.0.0", "dependencies": {"left-pad": "1.3.0"}},
    "node_modules/left-pad": {
      "version": "1.3.0",
      "resolved": "https://registry.npmjs.org/left-pad/-/left-pad-1.3.0.tgz",
      "integrity": "sha512-XI5MPzVNApjAyhQzphX8BkmKsKUxD4LdyK24iZeQGinBN9yTQT3bFlCBy/aVx2HrNcqQGsdot8ghrjyrvMCoEA=="
    }
  }
}
EOF
echo node_modules/ >"$scratch/locked/.gitignore"
git -C "$scratch/locked" add --all
git -C "$scratch/locked" -c user.name=t2 -c user.email=t2@example.invalid commit --quiet --message base
amp run --agent scripted --repository "$scratch/locked" --no-wait \
  --task "node -e 'console.log(require(\"left-pad\")(7, 3, 0))' > padded.txt" >"$scratch/accepted.json"
locked=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["run_id"])' "$scratch/accepted.json")
amp follow "$locked" >/dev/null
curl --fail --silent --show-error "http://127.0.0.1:$port/v1/runs/$locked" >"$scratch/locked.json"
python3 - "$scratch/locked.json" <<'EOF'
import json, sys
run = json.load(open(sys.argv[1]))
print("--- its status and checks:", run["status"], json.dumps(run["checks"]))
assert run["status"] == "succeeded", run
assert [(check["name"], check["result"]) for check in run["checks"]] == [("padded", "passed")], run["checks"]
EOF
left=$(kubectl get jobs,pods --namespace amp-runs --selector app.kubernetes.io/name=amp-package-fetch --output name)
[ -z "$left" ] || { echo "::error::the package fetch left $left"; exit 1; }
left=$(sudo find /var/lib/amp-handover -mindepth 1 -maxdepth 1 -name 'pkg-*')
[ -z "$left" ] || { echo "::error::the package fetch left $left"; exit 1; }

echo "a lite sandbox's model call passed the PII service and the key proxy; the sandbox reached no service directly"
