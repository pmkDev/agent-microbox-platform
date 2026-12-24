#!/usr/bin/env bash
# T2: metrics and traces survive a restart (ticket #61). One question to the RAG agent
# writes a metric and a trace; a Grafana annotation, a Langfuse dataset (Postgres) and the
# uploaded events (MinIO) are what one store alone holds. Every pod of amp-monitoring is
# deleted and all of it is found again; then ./setup runs once more, changes nothing, and
# all of it is found a third time. Last, what grows with use is bounded on the running
# stores, and ClickHouse and MinIO refuse writes at their limits. That ./teardown removes
# the data is shown by the job's teardown steps. Needs a lite mode platform with monitoring,
# setup's AMP_STATE_DIR and RUNNER_TEMP; run from the repository root.
set -euo pipefail

AMP_ROOT=$PWD
export AMP_NON_INTERACTIVE=1
# shellcheck source=deploy/lib.sh
. "$AMP_ROOT/deploy/lib.sh"
# shellcheck source=deploy/monitoring.sh
. "$AMP_ROOT/deploy/monitoring.sh"
ns=$AMP_MONITORING_NAMESPACE

json() { python3 -c "import json, sys; d = json.load(sys.stdin); print($1)"; }
get() { curl --fail --silent --show-error --max-time 30 "$@"; }

# eventually <what> <command>...: up to ten minutes.
eventually() {
  local what=$1
  shift
  for _ in $(seq 120); do
    "$@" 2>/dev/null && return 0
    sleep 5
  done
  "$@" || true
  amp_kubectl get pods,persistentvolumeclaims --namespace "$ns" >&2
  amp_die "not found: $what"
}

# A port-forward ends with its pod, so they are opened anew after every restart.
forwards=()
close_forwards() {
  [ ${#forwards[@]} = 0 ] || kill "${forwards[@]}" 2>/dev/null || true
  forwards=()
}
trap close_forwards EXIT
forward() {
  k3s kubectl port-forward --namespace "$1" "svc/$2" "$3" >/dev/null 2>&1 &
  forwards+=($!)
}
open_forwards() {
  forward amp amp-rag-agent 18081:8080
  forward "$ns" amp-langfuse-web 13000:3000
  forward "$ns" amp-prom-prometheus 19090:9090
  forward "$ns" amp-grafana 13001:80
  eventually "Prometheus to answer" get --output /dev/null localhost:19090/-/ready
  eventually "Grafana to answer" get --output /dev/null localhost:13001/api/health
  eventually "Langfuse to answer" get --output /dev/null localhost:13000/api/public/health
}

# value_at <Prometheus API> <time> [curl option...]: the metric as it was then.
metric='sum(amp_rag_model_call_seconds_count{outcome="ok"})'
value_at() {
  local api=$1 time=$2
  shift 2
  get "$@" --get "$api/api/v1/query" --data-urlencode "query=$metric" --data-urlencode "time=$time" |
    json 'd["data"]["result"][0]["value"][1] if d["data"]["result"] else ""'
}
observations() {
  get --user "$public:$private" 'localhost:13000/api/public/v2/observations?limit=100&fields=core' |
    json '"\n".join(o["id"] for o in d["data"])' | sort
}
uploads() { amp_minio_mc find local/langfuse | sort; }
# all_of <expected lines> <actual lines>, both sorted
all_of() { [ -z "$(comm -23 <(printf '%s\n' "$1") <(printf '%s\n' "$2"))" ]; }

# --- Write ------------------------------------------------------------------------------
public=$(amp_secret_value amp amp-langfuse-keys public-key)
private=$(amp_secret_value amp amp-langfuse-keys secret-key)
password=$(amp_secret_value "$ns" amp-grafana-admin admin-password)
mark="amp-persistence-$(date +%s)"
open_forwards

earlier=$(observations)
eventually "an answer of the RAG agent" get --output /dev/null localhost:18081/ask --header 'content-type: application/json' -d '{"session": "t2-persistence", "question": "Wie hoch ist das Gehalt für die Stelle Data Scientist (w/m/d) Prognosemodelle bei Blauwalden Analytics GmbH in Altkiefern?"}'
traced() { [ -n "$(comm -13 <(printf '%s\n' "$earlier") <(observations))" ]; }
eventually "the question's trace in Langfuse" traced
measured() {
  at=$(($(date +%s) - 5))
  value=$(value_at localhost:19090 "$at")
  [ "${value:-0}" -ge 1 ]
}
eventually "the RAG agent's model call in Prometheus" measured
get --output /dev/null --user "admin:$password" --header 'Content-Type: application/json' \
  localhost:13001/api/annotations -d "{\"text\": \"$mark\", \"tags\": [\"amp-persistence\"]}"
get --output /dev/null --user "$public:$private" --header 'Content-Type: application/json' \
  localhost:13000/api/public/v2/datasets -d "{\"name\": \"$mark\"}"
# The rest of the trace arrives in the background.
sleep 30
traces=$(observations)
files=$(uploads)
[ -n "$files" ] || amp_die "Langfuse uploaded nothing to MinIO"
echo "written: $metric = $value at $at, $(wc -l <<<"$traces") observation(s)," \
  "$(wc -l <<<"$files") upload(s), annotation and dataset $mark"
close_forwards
amp_kubectl get persistentvolumeclaims --namespace "$ns"

# --- Find -------------------------------------------------------------------------------
same_value() { [ "$(value_at "$@")" = "$value" ]; }
annotated() {
  local annotations
  annotations=$(get --user "admin:$password" 'localhost:13001/api/annotations?tags=amp-persistence')
  [[ $annotations == *"$mark"* ]]
}
still_traced() { all_of "$traces" "$(observations)"; }
dataset_there() {
  get --output /dev/null --user "$public:$private" "localhost:13000/api/public/v2/datasets/$mark"
}
still_uploaded() { all_of "$files" "$(uploads)"; }
find_all() {
  open_forwards
  eventually "the metric of before in Prometheus" same_value localhost:19090 "$at"
  eventually "the metric of before, through Grafana" same_value \
    localhost:13001/api/datasources/proxy/uid/prometheus "$at" --user "admin:$password"
  eventually "Grafana's annotation" annotated
  eventually "the trace of before in Langfuse" still_traced
  eventually "Langfuse's dataset (Postgres)" dataset_there
  eventually "Langfuse's uploads (MinIO)" still_uploaded
  close_forwards
  echo "found $1: metric (Prometheus and Grafana), annotation, trace, dataset, uploads"
}

# --- Restart ----------------------------------------------------------------------------
# The pods of Deployments and StatefulSets: name, uid, Ready.
workload_pods() {
  amp_kubectl get pods --namespace "$ns" --output jsonpath='{range .items[*]}{.metadata.ownerReferences[0].kind} {.metadata.name} {.metadata.uid} {.status.conditions[?(@.type=="Ready")].status}{"\n"}{end}' |
    awk '$1 == "ReplicaSet" || $1 == "StatefulSet" { print $2, $3, $4 }'
}
old=$(workload_pods)
# shellcheck disable=SC2046 # one name per word
amp_kubectl delete pods --namespace "$ns" $(awk '{ print $1 }' <<<"$old") --wait=true --timeout=5m
replaced() {
  local now
  now=$(workload_pods)
  [ "$(wc -l <<<"$now")" = "$(wc -l <<<"$old")" ] && ! grep -qv ' True$' <<<"$now" &&
    ! grep -qFf <(awk '{ print $2 }' <<<"$old") <<<"$now"
}
eventually "new pods, all ready" replaced
find_all "after every pod was replaced"

./setup --non-interactive --allow-undersized 2>&1 | tee "$RUNNER_TEMP/setup-persistence.log"
if grep -F '[done]' "$RUNNER_TEMP/setup-persistence.log"; then
  amp_die "./setup changed something after the restart (lines above)"
fi
find_all "after a further ./setup"

# --- Bounded ----------------------------------------------------------------------------
unbounded=$(amp_clickhouse --query "SELECT concat(database, '.', name) FROM system.tables
  WHERE database IN ('default', 'system') AND engine LIKE '%MergeTree'
    AND name != 'schema_migrations' AND create_table_query NOT LIKE '%TTL %'")
[ -z "$unbounded" ] || amp_die "ClickHouse tables that grow without bound: $unbounded"
amp_minio_expires || amp_die "MinIO's bucket has no expiry"
echo "bounded: every ClickHouse table has a TTL, MinIO's uploads expire"

# Another number of days reaches ClickHouse's own rendering of ./setup's TTLs, and back.
tables_with_days() {
  amp_clickhouse --query "SELECT count() FROM system.tables
    WHERE database = 'default' AND engine_full LIKE '%toIntervalDay($1)%'"
}
ours=$(tables_with_days 90)
[ "$ours" -gt 0 ] || amp_die "no ClickHouse table has a TTL of 90 days"
AMP_TRACE_RETENTION_DAYS=30 amp_clickhouse_retention
[ "$(tables_with_days 30) $(tables_with_days 90)" = "$ours 0" ] ||
  amp_die "a retention of 30 days did not reach every table that had 90"
amp_clickhouse_retention
[ "$(tables_with_days 90)" = "$ours" ] || amp_die "the retention of 90 days did not come back"

# A nearly full disk. ClickHouse: the reserve is set, and a table that asks for more free
# space than any disk has takes no row. MinIO: a bucket over its hard quota takes no upload.
reserve=$(amp_clickhouse --query "SELECT value FROM system.merge_tree_settings
  WHERE name = 'min_free_disk_ratio_to_perform_insert'")
[ "$reserve" = 0.1 ] || amp_die "ClickHouse's reserve of free disk is $reserve, not 0.1"
amp_clickhouse --query "CREATE TABLE default.amp_full (n UInt8) ENGINE = MergeTree ORDER BY n
  SETTINGS min_free_disk_ratio_to_perform_insert = 1"
if refusal=$(amp_clickhouse --query "INSERT INTO default.amp_full VALUES (1)" 2>&1); then
  amp_die "ClickHouse took a row beyond its reserve"
fi
[[ $refusal == *NOT_ENOUGH_SPACE* ]] || amp_die "ClickHouse refused for another reason: $refusal"
amp_clickhouse --query "DROP TABLE default.amp_full SYNC"
amp_minio_mc mb --ignore-existing local/amp-full >/dev/null
amp_minio_mc quota set local/amp-full --size 1B >/dev/null
if refusal=$(amp_minio_mc cp /tmp/mc/config.json local/amp-full/object 2>&1); then
  amp_die "MinIO took an upload beyond its quota"
fi
[[ $refusal == *[Qq]uota* ]] || amp_die "MinIO refused for another reason: $refusal"
amp_minio_mc rb --force local/amp-full >/dev/null
echo "refused: a row beyond ClickHouse's reserve, an upload beyond MinIO's quota"
# What the volumes hold on the host, for docs/setup.md.
amp_sudo sh -c 'du -sh /var/lib/rancher/k3s/storage/*' || true
