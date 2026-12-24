#!/usr/bin/env bash
# Assert that no real model key exists anywhere in the deployed cluster (spec user stories
# 10 and 24: locally, every credential is a dummy by default). Two checks:
#
#   1. Every value of every Opaque Secret in AMP's namespaces is an obvious dummy
#      (dummy-<letters, digits, dashes>). The key proxy's credential is one of them. One
#      exception, by name and shape: amp/amp-langfuse-keys holds the local Langfuse
#      project's keys, which ./setup generates (pk-lf-<uuid>, sk-lf-<uuid>); they open
#      nothing outside the cluster. So do lite mode's two tokens for the Worker, which
#      ./setup generates too (amp-lite-<64 hex>, deploy/lite.sh): the sandbox service's for
#      the Worker and the Worker's for the PII service. Full mode's amp-runs/amp-forwarder-tls is a
#      kubernetes.io/tls Secret, the forwarder's server certificate and key, not a
#      credential: it is not checked here.
#   2. No Secret, ConfigMap, Helm release record or pod spec anywhere in the cluster holds
#      something shaped like an Anthropic API key (sk-ant-...).
#
# With real Claude (deploy/upstream.sh claude) both still hold: the short-lived token is
# only in the memory of the key proxy's pod, which no API object shows (docs/real-claude.md).
#
# With one's own API key (deploy/upstream.sh claude-key) neither holds, and this check fails on
# purpose: it names the one Secret that has the key, amp/amp-own-api-key. Anything else it
# lists then is a leak.
#
# It prints names and counts, never a value. Exit 0 when both hold, 1 otherwise.
# Usage: deploy/check-no-real-key.sh   (KUBECTL defaults to "kubectl"; ./setup passes
# "k3s kubectl"; KUBECONFIG as usual)
# shellcheck disable=SC2016 # the single-quoted {{...}} are Go templates for kubectl, not shell
set -euo pipefail

read -r -a kubectl <<<"${KUBECTL:-kubectl}"
namespaces=(amp amp-runs)
dummy='^dummy-[A-Za-z0-9-]+$'
uuid='[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
# <namespace>/<secret>/<key> whose value may have a generated shape instead of a dummy.
declare -A generated=(
  [amp/amp-langfuse-keys/public-key]="^pk-lf-$uuid\$"
  [amp/amp-langfuse-keys/secret-key]="^sk-lf-$uuid\$"
  [amp/amp-sandbox-worker-token/token]='^amp-lite-[0-9a-f]{64}$'
  [amp/amp-pii-worker-token/token]='^amp-lite-[0-9a-f]{64}$'
)
# amp_common.keys.ANTHROPIC_KEY_SHAPE (packages/amp-common/tests/test_keys.py keeps them equal).
real_key='sk-ant-[A-Za-z0-9_-]{8,}'
problems=0
own_key=amp/amp-own-api-key/credential
own_key_found=0

# 1. AMP's Secrets hold dummies only. Each line is <secret>/<key>=<value>; a value with a
# line break breaks the line format and so fails too.
values=0
for namespace in "${namespaces[@]}"; do
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    values=$((values + 1))
    name=${line%%=*}
    shape=${generated[$namespace/$name]:-$dummy}
    if ! [[ ${line#*=} =~ $shape ]]; then
      echo "not a dummy: Secret $namespace/$name" >&2
      problems=$((problems + 1))
      [ "$namespace/$name" != "$own_key" ] || own_key_found=1
    fi
  done < <("${kubectl[@]}" get secrets --namespace "$namespace" --output go-template='{{range .items}}{{if eq .type "Opaque"}}{{$name := .metadata.name}}{{range $key, $value := .data}}{{$name}}/{{$key}}={{$value | base64decode}}{{"\n"}}{{end}}{{end}}{{end}}')
done
echo "AMP Secrets: $values value(s) in ${namespaces[*]}, every one a dummy (or a generated Langfuse key or lite-mode token) unless listed above"

# 2. Nothing shaped like a real key, cluster-wide.
matches() { grep -Ec -e "$real_key" || true; }
found=$("${kubectl[@]}" get secrets --all-namespaces --output go-template='{{range .items}}{{range $key, $value := .data}}{{$value | base64decode}}{{"\n"}}{{end}}{{end}}' | matches)
if [ "$found" -gt 0 ]; then
  echo "a real-looking key in $found Secret value(s)" >&2
  problems=$((problems + found))
fi
found=$("${kubectl[@]}" get configmaps --all-namespaces --output go-template='{{range .items}}{{range $key, $value := .data}}{{$value}}{{"\n"}}{{end}}{{end}}' | matches)
if [ "$found" -gt 0 ]; then
  echo "a real-looking key in $found ConfigMap value(s)" >&2
  problems=$((problems + found))
fi
found=$("${kubectl[@]}" get pods --all-namespaces --output yaml | matches)
if [ "$found" -gt 0 ]; then
  echo "a real-looking key in $found line(s) of pod specs" >&2
  problems=$((problems + found))
fi
# Helm keeps each release's values and manifests gzipped in a Secret of its own type.
releases=0
while read -r namespace name; do
  [ -n "$name" ] || continue
  releases=$((releases + 1))
  found=$("${kubectl[@]}" get secret --namespace "$namespace" "$name" \
    --output go-template='{{.data.release | base64decode}}' | base64 -d | gzip -dc | matches)
  if [ "$found" -gt 0 ]; then
    echo "a real-looking key in Helm release record $namespace/$name" >&2
    problems=$((problems + found))
  fi
done < <("${kubectl[@]}" get secrets --all-namespaces --field-selector type=helm.sh/release.v1 \
  --output go-template='{{range .items}}{{.metadata.namespace}} {{.metadata.name}}{{"\n"}}{{end}}')
echo "Cluster-wide: Secrets, ConfigMaps, pod specs and $releases Helm release record(s) searched for real-looking keys"

if [ "$problems" -gt 0 ]; then
  echo "FAILED: $problems problem(s): a real key, or a value that is no dummy, is in the cluster" >&2
  [ "$own_key_found" = 0 ] ||
    echo "Secret $own_key is your own API key, which deploy/upstream.sh mock removes (docs/real-claude.md)" >&2
  exit 1
fi
echo "no real key in the cluster"
