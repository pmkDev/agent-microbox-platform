#!/usr/bin/env bash
# Prove the NetworkPolicies of the spec against a deployed platform (T2). Probe pods with
# the labels of a run pod, the PII service, the key proxy, or of no AMP component try to
# open TCP connections; each connection must be open or closed exactly as listed below.
#
#   run pod (amp-runs)    -> PII service only
#   microVM run pod       -> PII service only: its images come from the image store (full
#                            mode, ADR-0022)
#   pod of a check box    -> nothing: no way to a model, and no way out
#   the image store's job -> HTTPS to public addresses, to download the images and check
#                            their signatures; nothing in the cluster
#   pod of a package fetch -> HTTPS to public addresses; not the PII service, no other service
#                            of the cluster, not the API server, not the node's metadata
#                            address (ADR-0020)
#   PII service           -> key proxy, its Redis, the API server (and Langfuse's web server
#                            with monitoring); not the mock, not the sandbox service, not out
#   sandbox service       -> the PII service, for the runs' logs, and what its backend needs
#                            (the API server in full and in lite mode); not the PII
#                            service's Redis, not the key proxy, not out
#   key proxy             -> its upstream (the mock, Ollama on the host, or with real Claude
#                            HTTPS to public addresses) only
#   RAG agent             -> the PII service and its Postgres (and Langfuse's web server
#                            with monitoring); not the key proxy, not out
#   anything else         -> nothing (not the PII service, the key proxy, Redis, Postgres,
#                            the sandbox service, Ollama or out)
#
# The key proxy's upstream is read from its deployed configuration. With Ollama (./setup
# --upstream ollama) the key proxy must reach Ollama's address and port and no longer
# the mock, and no other pod may reach Ollama.
#
# With monitoring deployed (namespace amp-monitoring):
#
#   Prometheus            -> AMP's metrics targets on their metrics ports and Alertmanager;
#                            not their APIs, not out
#   Alertmanager          -> HTTPS outside the cluster (any public HTTPS host: a policy
#                            cannot name the Slack webhook's); not plain HTTP, not
#                            Langfuse's stores, not AMP's services
#
# T1 evaluates the same table on the rendered charts (packages/amp-charts).
#   Langfuse web          -> its four stores; not AMP's services, not out
#   Grafana               -> Prometheus and Alertmanager only
#   anything else         -> nothing (not Langfuse's stores, Prometheus, Alertmanager)
#
# A probe pod never becomes Ready, so it never joins the Service of the labels it wears. It
# waits before it probes: k3s's policy controller filters a new pod's traffic only once
# it has programmed the pod's rules, a few seconds after the pod starts. All probe pods are
# started first and read afterwards, so this wait passes once and not once per pod.
# Usage: deploy/check-network-policies.sh   (KUBECTL defaults to "kubectl")
set -euo pipefail

read -r -a kubectl <<<"${KUBECTL:-kubectl}"
image=$("${kubectl[@]}" get configmap amp-smoke --namespace amp-runs --output jsonpath='{.data.image}')
api=$("${kubectl[@]}" get endpointslices --namespace default --selector kubernetes.io/service-name=kubernetes \
  --output jsonpath='{.items[0].endpoints[0].addresses[0]}:{.items[0].ports[0].port}')

pii=amp-pii-service.amp.svc:8080
key_proxy=amp-key-proxy.amp.svc:8080
mock=amp-mock-model.amp.svc:8080
redis=amp-pii-redis.amp.svc:6379
postgres=amp-rag-postgres.amp.svc:5432
# The run interface: no pod may start or read runs, least of all a run pod.
sandbox=amp-sandbox-service.amp.svc:8080
# Outside the cluster: a public resolver's HTTPS port, and its plain HTTP port.
outside=1.1.1.1:443
outside_http=1.1.1.1:80
# Where a cloud's machines ask for their own credentials.
metadata=169.254.169.254:80
# The API server once more, as a service of the cluster on the port that is open to the public.
api_service=kubernetes.default.svc:443
# The key proxy's upstream as deployed: the mock, or Ollama at <pod-network gateway>:<port>.
upstream_url=$("${kubectl[@]}" get configmap amp-key-proxy --namespace amp --output jsonpath='{.data.config\.toml}' |
  sed -n 's/^url = "\(.*\)"$/\1/p')
ollama=()
upstream=$mock
outside_from_key_proxy=closed
case $upstream_url in
  http://amp-mock-model.*) ;;
  # deploy/upstream.sh claude: a policy cannot name Anthropic's host (docs/limits.md).
  https://api.anthropic.com)
    upstream=api.anthropic.com:443
    outside_from_key_proxy=open
    ;;
  http://*:11434)
    upstream=${upstream_url#http://}
    ollama=("$upstream=closed")
    ;;
  *) echo "unknown key proxy upstream: $upstream_url" >&2; exit 1 ;;
esac
# Not the upstream: the mock, when the upstream is another one.
others=()
[ "$upstream" != "$mock" ] && others=("$mock=closed")
echo "key proxy upstream: $upstream_url"
monitoring=""
if "${kubectl[@]}" get configmap amp-monitoring-alert-test --namespace amp-monitoring >/dev/null 2>&1; then
  monitoring=on
fi
langfuse=amp-langfuse-web.amp-monitoring.svc:3000
lf_postgres=amp-langfuse-postgres.amp-monitoring.svc:5432
lf_redis=amp-langfuse-redis.amp-monitoring.svc:6379
lf_clickhouse=amp-langfuse-clickhouse.amp-monitoring.svc:8123
lf_minio=amp-langfuse-minio.amp-monitoring.svc:9000
prometheus=amp-prom-prometheus.amp-monitoring.svc:9090
alertmanager=amp-prom-alertmanager.amp-monitoring.svc:9093
pii_metrics=amp-pii-service.amp.svc:9090
exporter_metrics=amp-exporter.amp.svc:9464
rag_metrics=amp-rag-agent.amp.svc:9090
failures=0
# The API server, which the microVM and the container backend need.
api_from_sandbox=closed
if [ "$("${kubectl[@]}" get deployment amp-sandbox-service --namespace amp \
  --output jsonpath='{.spec.template.spec.automountServiceAccountToken}')" = true ]; then
  api_from_sandbox=open
fi

# The probe pods started so far, and what each has to see: one entry per pod in each list.
names=()
namespaces=()
expectations=()
remove_probes() {
  local i
  for i in "${!names[@]}"; do
    "${kubectl[@]}" delete pod --namespace "${namespaces[i]}" "${names[i]}" \
      --ignore-not-found --wait=false >/dev/null || true
  done
}
trap remove_probes EXIT

# probe <name> <namespace> <labels as k=v,k=v> <host:port=open|closed>...
# Starts the probe pod; read_probes reads what it saw.
probe() {
  local name=$1 namespace=$2 labels=$3
  shift 3
  local targets=() label key value
  for pair in "$@"; do
    targets+=("${pair%=*}")
  done
  names+=("$name")
  namespaces+=("$namespace")
  expectations+=("$*")
  {
    cat <<EOF
apiVersion: v1
kind: Pod
metadata:
  name: $name
  namespace: $namespace
  labels:
    amp.pmkdev.github.io/probe: network-policy
EOF
    IFS=, read -r -a label <<<"$labels"
    for pair in "${label[@]}"; do
      key=${pair%%=*} value=${pair#*=}
      printf '    %s: "%s"\n' "$key" "$value"
    done
    cat <<EOF
spec:
  restartPolicy: Never
  automountServiceAccountToken: false
  securityContext:
    runAsNonRoot: true
    runAsUser: 65532
    seccompProfile: {type: RuntimeDefault}
  containers:
    - name: probe
      image: $image
      imagePullPolicy: Never
      command: ["/opt/amp/venv/bin/python", "-c"]
      args:
        - |
          import socket, sys, time
          # The policy controller programs a new pod's rules a few seconds after it
          # starts; until then the pod's traffic is not filtered yet.
          time.sleep(20)
          results = []
          for target in sys.argv[1:]:
              host, port = target.rsplit(":", 1)
              try:
                  socket.create_connection((host, int(port)), timeout=3).close()
                  results.append(f"{target}=open")
              except OSError:
                  results.append(f"{target}=closed")
          open("/dev/termination-log", "w").write(" ".join(results))
$(printf '        - "%s"\n' "${targets[@]}")
      # An error (not a result) still reaches the termination message.
      terminationMessagePolicy: FallbackToLogsOnError
      readinessProbe:
        exec: {command: ["/bin/false"]}
      securityContext:
        allowPrivilegeEscalation: false
        readOnlyRootFilesystem: true
        capabilities: {drop: ["ALL"]}
EOF
  } | "${kubectl[@]}" apply --filename - >/dev/null
}

# Every started pod gets until 180 seconds after the last one was started.
read_probes() {
  local deadline=$((SECONDS + 180)) i name namespace expected got phase
  for i in "${!names[@]}"; do
    name=${names[i]} namespace=${namespaces[i]} expected=${expectations[i]}
    while true; do
      phase=$("${kubectl[@]}" get pod --namespace "$namespace" "$name" --output jsonpath='{.status.phase}')
      case $phase in Succeeded | Failed) break ;; esac
      [ "$SECONDS" -lt "$deadline" ] || break
      sleep 2
    done
    got=$("${kubectl[@]}" get pod --namespace "$namespace" "$name" \
      --output jsonpath='{.status.containerStatuses[0].state.terminated.message}')
    if [ "$phase" = Succeeded ] && [ "$got" = "$expected" ]; then
      echo "ok    $name: $got"
    else
      echo "FAIL  $name: expected $expected" >&2
      echo "      got      $got (pod $phase)" >&2
      failures=$((failures + 1))
    fi
  done
}

probe probe-run-pod amp-runs app.kubernetes.io/component=run \
  "$pii=open" "$key_proxy=closed" "$mock=closed" "$redis=closed" "$postgres=closed" "$sandbox=closed" \
  "$outside=closed" ${ollama[@]+"${ollama[@]}"}
if "${kubectl[@]}" get configmap amp-forwarder --namespace amp-runs >/dev/null 2>&1; then
  probe probe-microvm-run-pod amp-runs app.kubernetes.io/component=run,app.kubernetes.io/name=amp-microvm-run \
    "$pii=open" "$outside=closed" "$outside_http=closed" "$key_proxy=closed" "$mock=closed" "$redis=closed" \
    "$sandbox=closed" "$api=closed" ${ollama[@]+"${ollama[@]}"}
  probe probe-check-pod amp-runs app.kubernetes.io/component=check,app.kubernetes.io/name=amp-microvm-run \
    "$pii=closed" "$outside=closed" "$outside_http=closed" "$key_proxy=closed" "$mock=closed" "$redis=closed" \
    "$sandbox=closed" "$api=closed" ${ollama[@]+"${ollama[@]}"}
  probe probe-image-store amp-runs app.kubernetes.io/component=image-store,app.kubernetes.io/name=amp-image-store \
    "$outside=open" "$outside_http=closed" "$pii=closed" "$key_proxy=closed" "$mock=closed" "$redis=closed" \
    "$postgres=closed" "$sandbox=closed" "$api=closed" "$api_service=closed" "$metadata=closed" ${ollama[@]+"${ollama[@]}"}
fi
probe probe-package-fetch amp-runs app.kubernetes.io/component=package-fetch,app.kubernetes.io/name=amp-package-fetch \
  "$outside=open" "$outside_http=closed" "$pii=closed" "$key_proxy=closed" "$mock=closed" "$redis=closed" \
  "$postgres=closed" "$sandbox=closed" "$api=closed" "$api_service=closed" "$metadata=closed" ${ollama[@]+"${ollama[@]}"}
probe probe-runs-unlabelled amp-runs app.kubernetes.io/component=other \
  "$pii=closed" "$key_proxy=closed"
probe probe-as-pii-service amp app.kubernetes.io/name=amp-pii-service,app.kubernetes.io/instance=amp-pii-service \
  "$key_proxy=open" "$redis=open" "$api=open" "$mock=closed" "$sandbox=closed" "$outside=closed" \
  ${monitoring:+"$langfuse=open"} ${ollama[@]+"${ollama[@]}"}
probe probe-as-sandbox-service amp app.kubernetes.io/name=amp-sandbox-service,app.kubernetes.io/instance=amp-sandbox-service \
  "$pii=open" "$api=$api_from_sandbox" "$key_proxy=closed" "$redis=closed" "$mock=closed" "$outside=closed" \
  ${ollama[@]+"${ollama[@]}"}
probe probe-as-key-proxy amp app.kubernetes.io/name=amp-key-proxy,app.kubernetes.io/instance=amp-key-proxy \
  "$upstream=open" ${others[@]+"${others[@]}"} "$pii=closed" "$redis=closed" "$api=closed" \
  "$outside=$outside_from_key_proxy" "$outside_http=closed"
if [ -z "$monitoring" ]; then
  probe probe-as-rag-agent amp app.kubernetes.io/name=amp-rag-agent,app.kubernetes.io/instance=amp-rag-agent \
    "$pii=open" "$postgres=open" "$key_proxy=closed" "$mock=closed" "$redis=closed" "$outside=closed" \
    ${ollama[@]+"${ollama[@]}"}
  probe probe-stranger amp app.kubernetes.io/name=stranger \
    "$pii=closed" "$key_proxy=closed" "$mock=closed" "$redis=closed" "$postgres=closed" "$sandbox=closed" \
    "$api=closed" "$outside=closed" ${ollama[@]+"${ollama[@]}"}
else
  probe probe-as-rag-agent amp app.kubernetes.io/name=amp-rag-agent,app.kubernetes.io/instance=amp-rag-agent \
    "$pii=open" "$postgres=open" "$langfuse=open" "$key_proxy=closed" "$mock=closed" "$redis=closed" \
    "$lf_postgres=closed" "$prometheus=closed" "$outside=closed" ${ollama[@]+"${ollama[@]}"}
  probe probe-stranger amp app.kubernetes.io/name=stranger \
    "$pii=closed" "$key_proxy=closed" "$mock=closed" "$redis=closed" "$postgres=closed" "$sandbox=closed" \
    "$api=closed" "$langfuse=closed" "$outside=closed" ${ollama[@]+"${ollama[@]}"}
  probe probe-as-prometheus amp-monitoring app.kubernetes.io/name=prometheus \
    "$pii_metrics=open" "$exporter_metrics=open" "$rag_metrics=open" "$alertmanager=open" "$api=open" \
    "$pii=closed" "$key_proxy=closed" "$lf_postgres=closed" "$outside=closed"
  probe probe-as-alertmanager amp-monitoring app.kubernetes.io/name=alertmanager \
    "$outside=open" "$outside_http=closed" "$lf_postgres=closed" "$lf_redis=closed" "$prometheus=closed" "$pii=closed" \
    "$api=closed"
  probe probe-as-langfuse-web amp-monitoring \
    app.kubernetes.io/name=langfuse,app.kubernetes.io/instance=amp-langfuse,app.kubernetes.io/component=web \
    "$lf_postgres=open" "$lf_redis=open" "$lf_clickhouse=open" "$lf_minio=open" "$pii=closed" \
    "$prometheus=closed" "$outside=closed"
  probe probe-as-grafana amp-monitoring app.kubernetes.io/name=grafana \
    "$prometheus=open" "$alertmanager=open" "$langfuse=closed" "$lf_postgres=closed" "$api=closed" \
    "$outside=closed"
  probe probe-monitoring-stranger amp-monitoring app.kubernetes.io/name=stranger \
    "$lf_postgres=closed" "$lf_redis=closed" "$lf_clickhouse=closed" "$lf_minio=closed" "$langfuse=closed" \
    "$prometheus=closed" "$alertmanager=closed" "$pii_metrics=closed" "$outside=closed"
fi

read_probes
if [ "$failures" -gt 0 ]; then
  echo "FAILED: $failures probe(s) saw another network than the spec's" >&2
  exit 1
fi
echo "every NetworkPolicy holds"
