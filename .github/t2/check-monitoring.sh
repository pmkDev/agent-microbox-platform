#!/usr/bin/env bash
# T2: after one question to the RAG agent, Langfuse holds its trace, Prometheus scrapes
# the three services with metrics and saw the model call, and Grafana serves the AMP
# dashboard. Every check runs; on a failure it prints what it saw and the components'
# state, then exits 1. Needs KUBECONFIG and k3s; run from the repository root.
set -uo pipefail

kubectl() { k3s kubectl "$@"; }
failures=0
fail() {
  echo "FAIL  $*" >&2
  failures=$((failures + 1))
}
secret() { kubectl get secret --namespace "$1" "$2" --output "go-template={{index .data \"$3\" | base64decode}}"; }
forward() { kubectl port-forward --namespace "$1" "svc/$2" "$3" >/dev/null 2>&1 & }
json() { python3 -c "import json, sys; d = json.load(sys.stdin); print($1)" 2>/dev/null; }

forward amp amp-rag-agent 8081:8080
forward amp-monitoring amp-langfuse-web 3000:3000
forward amp-monitoring amp-prom-prometheus 9090:9090
forward amp-monitoring amp-grafana 3001:80
sleep 5
trap 'kill $(jobs -p) 2>/dev/null' EXIT

curl --fail --silent --show-error localhost:8081/ask -d '{"session": "t2-monitoring", "question": "Wie hoch ist das Gehalt für die Stelle Projektleiter:in Tiefbau (m/w/d) bei Kranichsand Logistik AG in Ostwaldenau?"}' ||
  fail "the RAG agent did not answer"
echo

# Prometheus: three targets up in amp, and the RAG agent's model call.
query() { curl --silent --get localhost:9090/api/v1/query --data-urlencode "query=$1"; }
value() { query "$1" | json 'int(float(d["data"]["result"][0]["value"][1])) if d["data"]["result"] else 0' || echo 0; }
up=0 calls=0
for _ in $(seq 30); do
  up=$(value 'sum(up{namespace="amp"})')
  calls=$(value 'sum(amp_rag_model_call_seconds_count{outcome="ok"})')
  [ "$up" -ge 3 ] && [ "$calls" -ge 1 ] && break
  sleep 10
done
echo "Prometheus: $up target(s) up in amp, $calls model call(s) of the RAG agent"
if [ "$up" -lt 3 ] || [ "$calls" -lt 1 ]; then
  fail "Prometheus does not scrape AMP's services"
  curl --silent localhost:9090/api/v1/targets?state=any |
    json '"\n".join(t["labels"].get("job", "?") + " " + t["health"] + " " + str(t.get("lastError")) for t in d["data"]["activeTargets"]) or "no active target"'
  curl --silent localhost:9090/api/v1/status/config | json 'd["data"]["yaml"]' | grep -E 'job_name|namespaces:|names:|- amp' | head -20
  curl --silent localhost:9090/api/v1/targets?state=any |
    json 'str(len(d["data"]["droppedTargets"])) + " dropped target(s); first: " + str(d["data"]["droppedTargets"][:1])'
  curl --silent localhost:9090/metrics |
    grep -E '^prometheus_sd_(discovered_targets|kubernetes_failures_total|kubernetes_events_total|kubernetes_http_request_total|kubernetes_workqueue_depth)' |
    grep -v ' 0$' | head -40
  curl --silent localhost:9090/api/v1/status/config | json 'd["data"]["yaml"]' |
    sed -n '/job_name: serviceMonitor\/amp-monitoring\/amp-pii-service/,/job_name/p' | head -60
  kubectl get endpointslices,endpoints,services --namespace amp --show-labels
  kubectl auth can-i list endpointslices --namespace amp \
    --as=system:serviceaccount:amp-monitoring:amp-prom-prometheus
  kubectl auth can-i list endpoints --namespace amp \
    --as=system:serviceaccount:amp-monitoring:amp-prom-prometheus
  kubectl get pod --namespace amp-monitoring prometheus-amp-prom-0 --output jsonpath='{.spec.serviceAccountName}'
  echo
  kubectl logs --namespace amp-monitoring prometheus-amp-prom-0 --container prometheus | grep -iv 'level=INFO' | tail -20
  kubectl get servicemonitors,prometheusrules --all-namespaces
  kubectl get prometheus --namespace amp-monitoring --output yaml | grep -A4 -i 'selector:'
  kubectl logs --namespace amp-monitoring statefulset/prometheus-amp-prom --container prometheus --tail=30
  kubectl logs --namespace amp-monitoring deploy/amp-prom-operator --tail=30
fi

# Grafana: the dashboard, provisioned from the ConfigMap.
title=$(curl --silent --user "admin:$(secret amp-monitoring amp-grafana-admin admin-password)" \
  localhost:3001/api/dashboards/uid/amp-platform | json 'd["dashboard"]["title"]')
echo "Grafana: ${title:-no dashboard}"
[ "$title" = "AMP platform" ] || fail "Grafana does not serve the AMP platform dashboard"

# Langfuse 4 (events only): the question's root observation, through the v2 API.
public=$(secret amp amp-langfuse-keys public-key)
private=$(secret amp amp-langfuse-keys secret-key)
found=0
for _ in $(seq 40); do
  curl --silent --user "$public:$private" --output "$RUNNER_TEMP/langfuse.json" \
    --write-out '%{http_code}' 'localhost:3000/api/public/v2/observations?name=rag-question&limit=5' \
    >"$RUNNER_TEMP/langfuse.status"
  found=$(json 'len(d.get("data", []))' <"$RUNNER_TEMP/langfuse.json" || echo 0)
  [ "${found:-0}" -gt 0 ] && break
  sleep 5
done
echo "Langfuse: ${found:-0} observation(s) named rag-question"
if [ "${found:-0}" -lt 1 ]; then
  fail "Langfuse holds no trace of the question"
  echo "last answer: HTTP $(cat "$RUNNER_TEMP/langfuse.status") $(head -c 600 "$RUNNER_TEMP/langfuse.json")"
  curl --silent --user "$public:$private" 'localhost:3000/api/public/v2/observations?limit=5' | head -c 600
  echo
  kubectl logs --namespace amp deploy/amp-rag-agent --tail=30
  kubectl logs --namespace amp-monitoring deploy/amp-langfuse-web --tail=30
  kubectl logs --namespace amp-monitoring deploy/amp-langfuse-worker --tail=30
fi

if [ "$failures" -gt 0 ]; then
  echo "FAILED: $failures monitoring check(s)" >&2
  exit 1
fi
echo "monitoring holds the RAG agent's trace and the services' metrics"
