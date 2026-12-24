# shellcheck shell=bash
# Monitoring's steps for ./setup and ./teardown (Langfuse, Prometheus, Grafana,
# Alertmanager in namespace amp-monitoring). Sourced after deploy/lib.sh.
#
# Monitoring's data is on volumes (docs/setup.md, Monitoring): it outlives restarts and a
# further ./setup, and goes with ./teardown. It opens only with the credentials it was
# written with.
#
# Secrets are created here, never by Helm, so no value passes through Helm values or
# release records. Generated ones (Langfuse's keys and its stores' passwords, the
# Grafana login) are random, made on this machine, and live only in the cluster; an
# existing one is never overwritten. The Slack webhook comes from AMP_SLACK_WEBHOOK_URL or
# a prompt, else a placeholder that keeps delivery disabled.

AMP_MONITORING_NAMESPACE=amp-monitoring
# Where Alertmanager posts while no webhook is configured: nothing listens there, so every
# notification fails at once and nothing leaves the machine.
AMP_SLACK_PLACEHOLDER="http://127.0.0.1:9/amp-slack-webhook-disabled"
# Marker: this setup installed the Prometheus operator's CRDs, so teardown removes them.
AMP_PROMETHEUS_CRDS_MARKER="$AMP_STATE_DIR/prometheus-crds-installed-by-setup"
AMP_ALERT_EVIDENCE="$AMP_ROOT/docs/evidence/setup/alert-test.json"
# Set when this run replaced an existing webhook URL: Alertmanager reads the URL from its
# mounted Secret, which the kubelet refreshes only after a sync period (a minute or more),
# so the alert test restarts Alertmanager first.
AMP_SLACK_WEBHOOK_CHANGED=0

# amp_monitoring_mode <requested: on|off|""> — prints on or off: the request, else the
# last run's choice, else on. Saves it for the next run.
amp_monitoring_mode() {
  local requested=$1 saved choice
  saved=$(cat "$AMP_STATE_DIR/monitoring" 2>/dev/null || true)
  choice=${requested:-${saved:-on}}
  mkdir -p "$AMP_STATE_DIR"
  [ "$saved" = "$choice" ] || printf '%s\n' "$choice" >"$AMP_STATE_DIR/monitoring"
  printf '%s\n' "$choice"
}

amp_random_hex() { od -An -N"$1" -tx1 /dev/urandom | tr -d ' \n'; }

# amp_secret_value <namespace> <secret> <key>: the decoded value, empty when absent.
amp_secret_value() {
  amp_kubectl get secret --namespace "$1" "$2" \
    --output go-template="{{with index .data \"$3\"}}{{. | base64decode}}{{end}}" 2>/dev/null || true
}

# Before generating a Secret: fail when a volume written with an earlier one is still there.
# amp_monitoring_new_credentials <secret> <pattern of the claims it opens>
amp_monitoring_new_credentials() {
  local ns=$AMP_MONITORING_NAMESPACE claims
  claims=$(amp_kubectl get persistentvolumeclaims --namespace "$ns" --output name)
  claims=$(grep -E -- "$2" <<<"$claims" | tr '\n' ' ' || true)
  [ -z "$claims" ] ||
    amp_die "Secret $ns/$1 is gone, but the data written with it is not: ${claims% }" \
      "New credentials would not open it. Restore the Secret, or remove everything with ./teardown."
}

# Before helmfile apply: the Secrets the monitoring releases and the RAG agent mount.
amp_monitoring_secrets() {
  local ns=$AMP_MONITORING_NAMESPACE public secret url current kind
  if amp_kubectl get secret --namespace "$ns" amp-langfuse >/dev/null 2>&1; then
    amp_already "Secret $ns/amp-langfuse (Langfuse's keys, app secrets and store passwords)"
  else
    amp_monitoring_new_credentials amp-langfuse '-langfuse-(postgres|clickhouse|minio)'
    amp_secret_apply "$ns" amp-langfuse \
      salt "$(amp_random_hex 32)" \
      encryption-key "$(amp_random_hex 32)" \
      nextauth-secret "$(amp_random_hex 32)" \
      public-key "pk-lf-$(cat /proc/sys/kernel/random/uuid)" \
      secret-key "sk-lf-$(cat /proc/sys/kernel/random/uuid)" \
      admin-password "$(amp_random_hex 16)" \
      postgres-password "$(amp_random_hex 16)" \
      clickhouse-password "$(amp_random_hex 16)" \
      s3-user amp-langfuse \
      s3-password "$(amp_random_hex 16)"
    amp_did "Secret $ns/amp-langfuse, generated (Langfuse's keys, app secrets and store passwords)"
  fi
  # The RAG agent's copy of the project keys, in its own namespace.
  public=$(amp_secret_value "$ns" amp-langfuse public-key)
  secret=$(amp_secret_value "$ns" amp-langfuse secret-key)
  if [ "$(amp_secret_value amp amp-langfuse-keys public-key)" = "$public" ] &&
    [ "$(amp_secret_value amp amp-langfuse-keys secret-key)" = "$secret" ]; then
    amp_already "Secret amp/amp-langfuse-keys (the RAG agent's Langfuse project keys)"
  else
    amp_secret_apply amp amp-langfuse-keys public-key "$public" secret-key "$secret"
    amp_did "Secret amp/amp-langfuse-keys (the RAG agent's Langfuse project keys)"
  fi
  if amp_kubectl get secret --namespace "$ns" amp-grafana-admin >/dev/null 2>&1; then
    amp_already "Secret $ns/amp-grafana-admin (Grafana's login)"
  else
    amp_monitoring_new_credentials amp-grafana-admin '/amp-grafana$'
    amp_secret_apply "$ns" amp-grafana-admin admin-user admin admin-password "$(amp_random_hex 16)"
    amp_did "Secret $ns/amp-grafana-admin, generated (Grafana's login)"
  fi

  # The Slack webhook: AMP_SLACK_WEBHOOK_URL, else a prompt when there is none yet, else
  # the placeholder. Never printed.
  current=$(amp_secret_value "$ns" amp-slack-webhook url)
  url=${AMP_SLACK_WEBHOOK_URL:-}
  if [ -z "$url" ] && [ -z "$current" ] && [ "$AMP_NON_INTERACTIVE" != 1 ] && [ -t 0 ]; then
    read -r -s -p "    Slack incoming webhook URL for alerts (Enter: none, alerts stay disabled): " url
    echo
  fi
  if [ -n "$url" ] && ! [[ $url =~ ^https?://[^[:space:]]+$ ]]; then
    amp_die "the Slack webhook URL is not an http(s) URL" "Set AMP_SLACK_WEBHOOK_URL to the incoming webhook's URL."
  fi
  url=${url:-${current:-$AMP_SLACK_PLACEHOLDER}}
  kind=configured
  [ "$url" = "$AMP_SLACK_PLACEHOLDER" ] && kind="a disabled placeholder"
  if [ "$current" = "$url" ]; then
    amp_already "Secret $ns/amp-slack-webhook ($kind)"
  else
    amp_secret_apply "$ns" amp-slack-webhook url "$url"
    [ -n "$current" ] && AMP_SLACK_WEBHOOK_CHANGED=1
    amp_did "Secret $ns/amp-slack-webhook ($kind)"
  fi
  if [ "$kind" != configured ]; then
    amp_info "Alerts reach Alertmanager but not Slack. To deliver them: AMP_SLACK_WEBHOOK_URL=<incoming" \
      "webhook URL> ./setup (the URL stays in the cluster, never in the repository)."
  fi
}

# Before helmfile apply: an installation from before monitoring's data was on volumes.
# Kubernetes cannot add a claim to a StatefulSet, nor turn a RollingUpdate Deployment into a
# Recreate one, so both are deleted and created anew. They lose nothing they would have
# kept: until now every restart lost their data.
amp_monitoring_replace_ephemeral() {
  local ns=$AMP_MONITORING_NAMESPACE found
  found=$(amp_kubectl get statefulset --namespace "$ns" amp-langfuse-postgres --ignore-not-found \
    --output jsonpath='{.metadata.name} {.spec.volumeClaimTemplates[*].metadata.name}')
  if [ "$found" = "amp-langfuse-postgres " ]; then
    amp_kubectl delete statefulset --namespace "$ns" amp-langfuse-postgres --wait=true --timeout=5m >/dev/null
    amp_did "Langfuse's Postgres without a volume removed, to be created with one"
  fi
  found=$(amp_kubectl get deployment --namespace "$ns" amp-grafana --ignore-not-found \
    --output jsonpath='{.metadata.name} {.spec.strategy.type}')
  if [ "$found" = "amp-grafana RollingUpdate" ]; then
    amp_kubectl delete deployment --namespace "$ns" amp-grafana --wait=true --timeout=5m >/dev/null
    amp_did "Grafana without a volume removed, to be created with one"
  fi
}

# Before helmfile apply: remember whether the Prometheus operator's CRDs are ours.
amp_monitoring_crds_marker() {
  if [ -e "$AMP_PROMETHEUS_CRDS_MARKER" ]; then
    return
  fi
  if ! amp_kubectl get crd prometheuses.monitoring.coreos.com >/dev/null 2>&1; then
    touch "$AMP_PROMETHEUS_CRDS_MARKER"
  fi
}

# --- Langfuse on its stores' volumes ------------------------------------------------------
# Langfuse migrates its stores, and creates its organization, project, keys and login in
# them, only when its web container starts. A web or worker pod older than a store's volume
# has not done that for it: the first ./setup after monitoring's data moved to volumes
# leaves Langfuse's release as it was, and so does its rerun after a failure.
amp_monitoring_start_langfuse() {
  local ns=$AMP_MONITORING_NAMESPACE claimed started deployment restarted=0
  claimed=$(amp_kubectl get persistentvolumeclaims --namespace "$ns" \
    data-amp-langfuse-postgres-0 amp-langfuse-clickhouse amp-langfuse-minio \
    --output jsonpath='{range .items[*]}{.metadata.creationTimestamp}{"\n"}{end}' | sort | tail -n 1)
  # Only what runs counts: an evicted pod stays listed, and one on its way out has a
  # deletionTimestamp.
  started=$(amp_kubectl get pods --namespace "$ns" --selector app.kubernetes.io/instance=amp-langfuse \
    --field-selector status.phase=Running \
    --output jsonpath='{range .items[*]}{.metadata.creationTimestamp} {.metadata.deletionTimestamp}{"\n"}{end}' |
    awk 'NF == 1' | sort | sed -n 1p)
  if [ -n "$started" ] && [[ $started < $claimed ]]; then
    amp_kubectl rollout restart --namespace "$ns" \
      deployment/amp-langfuse-web deployment/amp-langfuse-worker >/dev/null
    restarted=1
  fi
  # Ready, the web server has migrated: the tables the retention step bounds exist.
  for deployment in amp-langfuse-web amp-langfuse-worker; do
    amp_kubectl rollout status --namespace "$ns" "deployment/$deployment" --timeout=15m >/dev/null ||
      amp_die "$deployment did not start on its stores' volumes" \
        "Look: KUBECONFIG=$AMP_KUBECONFIG k3s kubectl logs --namespace $ns deploy/$deployment"
  done
  if [ "$restarted" = 1 ]; then
    amp_did "Langfuse restarted to set up its stores' new volumes"
  else
    amp_already "Langfuse runs on its stores' volumes"
  fi
}

# --- The disk use of monitoring's data ----------------------------------------------------
# k3s's local-path storage does not enforce a volume's size. What bounds Langfuse's stores is
# the age of their data (Langfuse itself deletes by age only with an enterprise licence), a
# hard quota on MinIO's bucket, and ClickHouse refusing rows on a nearly full disk
# (deploy/charts/amp-clickhouse). Its migrations create the tables, so their TTL is set after
# the platform is up, and a further ./setup covers tables a newer Langfuse adds.
AMP_TRACE_RETENTION_DAYS=${AMP_TRACE_RETENTION_DAYS:-90}
# The size of MinIO's claim (deploy/values/langfuse-minio.yaml), which nothing else enforces.
AMP_MINIO_QUOTA_GIB=5

amp_clickhouse() {
  amp_kubectl exec --namespace "$AMP_MONITORING_NAMESPACE" deploy/amp-langfuse-clickhouse -- \
    clickhouse-client "$@"
}

# Langfuse's tables, one per line: name, the column that dates its rows ("-" without one: an
# empty field would be lost, a tab is whitespace to read), and the table's engine clause,
# which holds its TTL.
amp_clickhouse_tables() {
  amp_clickhouse --query "SELECT t.name,
    multiIf(has(c.names, 'start_time'), 'start_time', has(c.names, 'timestamp'), 'timestamp',
      has(c.names, 'unit_start_time'), 'unit_start_time', has(c.names, 'created_at'), 'created_at',
      has(c.names, 'ingested_at'), 'ingested_at', '-'),
    t.engine_full
    FROM system.tables AS t INNER JOIN (SELECT table, groupArray(name) AS names
      FROM system.columns WHERE database = 'default' GROUP BY table) AS c ON c.table = t.name
    WHERE t.database = 'default' AND t.engine LIKE '%MergeTree' AND t.name != 'schema_migrations'
    ORDER BY t.name"
}

# amp_clickhouse_keeps_ttl <engine clause>: the table has a TTL to leave as it is, either
# one of another form than ./setup's (Langfuse's own) or ./setup's of today's days.
amp_clickhouse_keeps_ttl() {
  [[ $1 == *" TTL "* ]] || return 1
  [[ $1 != *" TTL toDateTime("*") + toIntervalDay("* ]] ||
    [[ $1 == *"toIntervalDay($AMP_TRACE_RETENTION_DAYS)"* ]]
}

amp_clickhouse_retention() {
  local days=$AMP_TRACE_RETENTION_DAYS tables table column engine set=0
  tables=$(amp_clickhouse_tables)
  [ -n "$tables" ] || amp_die "Langfuse's ClickHouse has no table: its migrations have not run" \
    "Look: KUBECONFIG=$AMP_KUBECONFIG k3s kubectl logs --namespace $AMP_MONITORING_NAMESPACE deploy/amp-langfuse-web"
  while IFS=$'\t' read -r table column engine; do
    amp_clickhouse_keeps_ttl "$engine" && continue
    if [ "$column" = - ]; then
      amp_warn "Langfuse's table $table has no column that dates its rows: it grows without bound"
      continue
    fi
    amp_clickhouse --query \
      "ALTER TABLE default.\`$table\` MODIFY TTL toDateTime(\`$column\`) + INTERVAL $days DAY" </dev/null
    set=$((set + 1))
  done <<<"$tables"
  if [ "$set" = 0 ]; then
    amp_already "Langfuse's rows in ClickHouse are deleted after $days days"
  else
    amp_did "Langfuse's rows in ClickHouse are deleted after $days days ($set tables)"
  fi
}

# mc in MinIO's own pod, with the login from its environment (never on a command line here).
amp_minio_mc() {
  # shellcheck disable=SC2016 # expanded in the pod
  amp_kubectl exec --namespace "$AMP_MONITORING_NAMESPACE" deploy/amp-langfuse-minio -- sh -c \
    'MC_HOST_local="http://$MINIO_ROOT_USER:$MINIO_ROOT_PASSWORD@127.0.0.1:9000" exec mc --config-dir /tmp/mc "$@"' \
    mc "$@"
}

# The bucket's lifecycle rule expires objects after the days of AMP_TRACE_RETENTION_DAYS.
amp_minio_expires() {
  local rules
  # export fails while the bucket has no rule.
  rules=$(amp_minio_mc ilm rule export local/langfuse 2>/dev/null | tr -d ' \n' || true)
  [[ $rules =~ \"Days\":${AMP_TRACE_RETENTION_DAYS}[^0-9] ]]
}

# The bucket the chart's bucket-init Job creates. On the first ./setup after monitoring's
# data moved to volumes, the Job can reach the pod that is about to be replaced.
amp_minio_bucket() {
  amp_minio_mc ls local/langfuse >/dev/null 2>&1 && return 0
  amp_minio_mc mb --ignore-existing local/langfuse >/dev/null
  amp_did "Langfuse's bucket created in MinIO"
}

# Beyond the quota MinIO refuses uploads. It counts from its scanner's last look, so it can
# be passed by what arrives between two looks.
amp_minio_quota() {
  local bytes=$((AMP_MINIO_QUOTA_GIB * 1024 * 1024 * 1024)) quota
  quota=$(amp_minio_mc quota info local/langfuse --json 2>/dev/null | tr -d ' \n' || true)
  if [[ $quota =~ \"quota\":${bytes}[^0-9] ]]; then
    amp_already "Langfuse's uploads in MinIO are refused beyond $AMP_MINIO_QUOTA_GIB GiB"
    return
  fi
  amp_minio_mc quota set local/langfuse --size "${AMP_MINIO_QUOTA_GIB}GiB" >/dev/null
  amp_did "Langfuse's uploads in MinIO are refused beyond $AMP_MINIO_QUOTA_GIB GiB"
}

# The raw events and media Langfuse uploads.
amp_minio_retention() {
  local days=$AMP_TRACE_RETENTION_DAYS
  if amp_minio_expires; then
    amp_already "Langfuse's uploads in MinIO expire after $days days"
    return
  fi
  # A rule of other days goes first; there may be none.
  amp_minio_mc ilm rule remove --all --force local/langfuse >/dev/null 2>&1 || true
  amp_minio_mc ilm rule add --expire-days "$days" local/langfuse >/dev/null
  amp_did "Langfuse's uploads in MinIO expire after $days days"
}

# After helmfile apply and amp_monitoring_start_langfuse.
amp_monitoring_retention() {
  [[ $AMP_TRACE_RETENTION_DAYS =~ ^[1-9][0-9]*$ ]] ||
    amp_die "AMP_TRACE_RETENTION_DAYS is not a number of days: $AMP_TRACE_RETENTION_DAYS"
  amp_clickhouse_retention
  amp_minio_bucket
  amp_minio_quota
  amp_minio_retention
}

# When monitoring is off: say so, and whether an earlier run's monitoring is still there.
amp_monitoring_off() {
  amp_info "Monitoring is off (--no-monitoring): no Langfuse, Prometheus, Grafana or Alertmanager;" \
    "the RAG agent traces nothing. ./setup --monitoring turns it on again."
  if helm list --namespace "$AMP_MONITORING_NAMESPACE" --short 2>/dev/null | grep -q .; then
    amp_warn "monitoring releases of an earlier run are still installed in $AMP_MONITORING_NAMESPACE;" \
      "./teardown removes everything"
  fi
}

# amp_wait_ready <label selector> <what>: wait for the pods (created by an operator, which
# helm does not wait for) to exist and be Ready.
amp_wait_ready() {
  local selector=$1 what=$2 ready
  for _ in $(seq 150); do
    ready=$(amp_kubectl get pods --namespace "$AMP_MONITORING_NAMESPACE" --selector "$selector" \
      --output jsonpath='{range .items[*]}{.status.conditions[?(@.type=="Ready")].status}{"\n"}{end}' 2>/dev/null)
    if [ -n "$ready" ] && ! grep -qv '^True$' <<<"$ready"; then
      return 0
    fi
    sleep 2
  done
  amp_die "$what did not become ready" \
    "Look: KUBECONFIG=$AMP_KUBECONFIG k3s kubectl get pods --namespace $AMP_MONITORING_NAMESPACE"
}

# After the smoke test: `amp alert test` next to Alertmanager. With a configured webhook
# the alert must be delivered; with the placeholder it must be routed to the Slack
# receiver and attempted. The result goes to docs/evidence/setup/alert-test.json.
# amp_monitoring_alert_test <mode> <image tag> <rerun: 0|1>
amp_monitoring_alert_test() {
  local mode=$1 image_tag=$2 rerun=$3 ns=$AMP_MONITORING_NAMESPACE pod=amp-monitoring-alert-test
  local url webhook fingerprint result status checks
  url=$(amp_secret_value "$ns" amp-slack-webhook url)
  webhook=configured
  [ "$url" = "$AMP_SLACK_PLACEHOLDER" ] && webhook=placeholder
  # A new webhook URL is a new route to prove: its digest is part of the fingerprint.
  fingerprint="$mode $(amp_k3s_version) $image_tag $(printf '%s' "$url" | sha256sum | cut -c1-16) $(
    git -C "$AMP_ROOT" ls-files -z --cached --others --exclude-standard -- deploy | sort -z | xargs -0 sha256sum | sha256sum | cut -c1-16
  )"
  if [ "$rerun" = 0 ] && [ "$(cat "$AMP_STATE_DIR/alert-test-passed" 2>/dev/null)" = "$fingerprint" ] &&
    [ -s "$AMP_ALERT_EVIDENCE" ]; then
    amp_already "passed for this deployment and webhook; evidence in ${AMP_ALERT_EVIDENCE#"$AMP_ROOT"/}"
    return
  fi
  rm -f "$AMP_STATE_DIR/alert-test-passed"
  if [ "$AMP_SLACK_WEBHOOK_CHANGED" = 1 ]; then
    # Its StatefulSet recreates it with the new URL mounted.
    amp_kubectl delete pods --namespace "$ns" --selector app.kubernetes.io/name=alertmanager \
      --wait=true --timeout=2m >/dev/null
    amp_info "Alertmanager restarted to read the new webhook URL"
  fi
  amp_wait_ready app.kubernetes.io/name=alertmanager Alertmanager
  set +e
  helm test amp-monitoring --namespace "$ns" --timeout 5m >"$AMP_STATE_DIR/alert-test.log" 2>&1
  status=$?
  set -e
  result=$(amp_kubectl get pod --namespace "$ns" "$pod" \
    --output jsonpath='{.status.containerStatuses[0].state.terminated.message}' 2>/dev/null || true)
  [ -n "$result" ] || amp_die "the alert test reported nothing" "Look: $AMP_STATE_DIR/alert-test.log" \
    "and: KUBECONFIG=$AMP_KUBECONFIG k3s kubectl logs --namespace $ns $pod"
  checks=$(printf '%s' "$result" | tr -d ' ')
  if [ "$webhook" = configured ]; then
    { [ "$status" = 0 ] && [[ $checks == *'"passed":true'* ]]; } ||
      amp_die "the test alert was not delivered to the Slack webhook" "result: $result" \
        "Check the webhook URL (AMP_SLACK_WEBHOOK_URL=<url> ./setup replaces it), and look:" \
        "KUBECONFIG=$AMP_KUBECONFIG k3s kubectl logs --namespace $ns statefulset/alertmanager-amp-prom"
  else
    [[ $checks == *'"routed_to_slack":true'* && $checks == *'"notification_sent":true'* ]] ||
      amp_die "the test alert did not reach the Slack receiver" "result: $result" \
        "Look: $AMP_STATE_DIR/alert-test.log"
  fi
  mkdir -p "$(dirname "$AMP_ALERT_EVIDENCE")"
  cat >"$AMP_ALERT_EVIDENCE" <<EOF
{
  "evidence": "./setup alert test: a synthetic alert through Alertmanager to its Slack receiver",
  "command": "amp alert test (in a pod next to Alertmanager)",
  "recorded_at": "$(date -u +%Y-%m-%dT%H:%M:%SZ)",
  "mode": "$mode",
  "k3s": "$(amp_k3s_version)",
  "images": "$image_tag",
  "webhook": "$webhook",
  "result": $result
}
EOF
  printf '%s\n' "$fingerprint" >"$AMP_STATE_DIR/alert-test-passed"
  if [ "$webhook" = configured ]; then
    amp_did "delivered to the Slack webhook; evidence in ${AMP_ALERT_EVIDENCE#"$AMP_ROOT"/}"
  else
    amp_did "routed to the Slack receiver, not delivered (placeholder webhook); evidence in ${AMP_ALERT_EVIDENCE#"$AMP_ROOT"/}"
  fi
}

# What runs in amp-monitoring and how to look at it.
amp_monitoring_look() {
  local ns=$AMP_MONITORING_NAMESPACE k="KUBECONFIG=$AMP_KUBECONFIG k3s kubectl"
  amp_info "Now running in namespace $ns: Langfuse (web, worker, Postgres, Redis, MinIO," \
    "ClickHouse), Prometheus, Alertmanager (Slack receiver), Grafana, the Prometheus operator."
  amp_look "$k port-forward --namespace $ns svc/amp-grafana 3001:80, then http://localhost:3001" \
    "  (user admin; password: $k get secret --namespace $ns amp-grafana-admin -o jsonpath='{.data.admin-password}' | base64 -d)" \
    "$k port-forward --namespace $ns svc/amp-langfuse-web 3000:3000, then http://localhost:3000" \
    "  (admin@amp.localhost; password: $k get secret --namespace $ns amp-langfuse -o jsonpath='{.data.admin-password}' | base64 -d)" \
    "$k port-forward --namespace $ns svc/amp-prom-alertmanager 9093:9093, then amp alert test"
}

# ./teardown, k3s that was there before setup: the CRDs Helm leaves behind, if ours.
amp_monitoring_teardown_crds() {
  local crds
  if [ ! -e "$AMP_PROMETHEUS_CRDS_MARKER" ]; then
    return
  fi
  crds=$(amp_kubectl get crds --output name 2>/dev/null | grep '\.monitoring\.coreos\.com$' || true)
  if [ -n "$crds" ]; then
    # shellcheck disable=SC2086 # one name per word
    amp_kubectl delete $crds --wait --timeout=2m >/dev/null
    amp_did "the Prometheus operator's CRDs deleted (setup installed them)"
  else
    amp_already "no Prometheus operator CRD"
  fi
  rm -f "$AMP_PROMETHEUS_CRDS_MARKER"
}
