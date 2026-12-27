# shellcheck shell=bash
# shellcheck disable=SC2034 # the variables are for ./setup and ./teardown, which source this
# Shared by ./setup and ./teardown: output, machine state, the pinned tools, the cluster.
# The caller sets AMP_ROOT (the repository checkout) before sourcing this file.

# shellcheck source=deploy/pins.env
. "$AMP_ROOT/deploy/pins.env"

# Everything setup creates on this machine outside the cluster and the checkout lives here,
# so teardown removes it in one place: the pinned tools, the kubeconfig, markers.
AMP_STATE_DIR="${AMP_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/amp}"
AMP_TOOLS_DIR="$AMP_STATE_DIR/tools"
AMP_KUBECONFIG="$AMP_STATE_DIR/kubeconfig"
# Marker: this setup installed k3s, so teardown uninstalls it.
AMP_K3S_MARKER="$AMP_STATE_DIR/k3s-installed-by-setup"
# The images setup built or began to build with docker, one reference per line, for
# teardown.
AMP_BUILT_IMAGES="$AMP_STATE_DIR/built-images"
# Where k3s writes its kubeconfig (root-only). Overridable for a k3s started by hand.
AMP_K3S_KUBECONFIG="${AMP_K3S_KUBECONFIG:-/etc/rancher/k3s/k3s.yaml}"
AMP_HELMFILE="$AMP_ROOT/deploy/helmfile.yaml"
AMP_NAMESPACES=(amp amp-runs amp-monitoring)
# The dummy credential: all a local cluster holds, unless its user switches on real Claude
# (AGENTS.md).
AMP_DUMMY_CREDENTIAL="dummy-secret-0000"

export KUBECONFIG="$AMP_KUBECONFIG"
export PATH="$AMP_TOOLS_DIR/bin:$PATH"
# Helm keeps its plugins, cache and repositories with the tools, not in the user's home.
export HELM_CACHE_HOME="$AMP_TOOLS_DIR/helm/cache"
export HELM_CONFIG_HOME="$AMP_TOOLS_DIR/helm/config"
export HELM_DATA_HOME="$AMP_TOOLS_DIR/helm/data"
export HELM_PLUGINS="$AMP_TOOLS_DIR/helm/plugins"
export HELMFILE_UPGRADE_NOTICE_DISABLED=1

AMP_NON_INTERACTIVE="${AMP_NON_INTERACTIVE:-0}"
AMP_COUNT_DONE=0
AMP_COUNT_ALREADY=0

# --- Output -----------------------------------------------------------------------------
# Every step prints a heading and ends with one status line: [already done] when its
# target state was there, [done] when it changed something, [ok] for a check.

amp_step() { printf '\n==> %s\n' "$*"; }
amp_already() {
  printf '    [already done] %s\n' "$*"
  AMP_COUNT_ALREADY=$((AMP_COUNT_ALREADY + 1))
}
amp_did() {
  printf '    [done] %s\n' "$*"
  AMP_COUNT_DONE=$((AMP_COUNT_DONE + 1))
}
amp_ok() { printf '    [ok] %s\n' "$*"; }
amp_info() { printf '    %s\n' "$@"; }
# What now runs and how to look at it (spec user story 5).
amp_look() { printf '    look: %s\n' "$@"; }
amp_warn() { printf '    [warning] %s\n' "$*" >&2; }
# amp_die <problem> [<line of the fix>...]
amp_die() {
  printf '    [failed] %s\n' "$1" >&2
  shift
  local line
  for line in "$@"; do printf '      %s\n' "$line" >&2; done
  exit 1
}

# --- Privileges -------------------------------------------------------------------------

amp_is_root() { [ "$(id -u)" -eq 0 ]; }

# Run a command as root: directly when root, else through sudo (non-interactive with
# --non-interactive, so a missing sudo rule fails instead of waiting for a password).
amp_sudo() {
  if amp_is_root; then
    "$@"
  elif [ "$AMP_NON_INTERACTIVE" = 1 ]; then
    sudo -n "$@"
  else
    sudo "$@"
  fi
}

# amp_record_image <ref>: teardown removes this image from docker.
amp_record_image() {
  grep -qxF "$1" "$AMP_BUILT_IMAGES" 2>/dev/null || printf '%s\n' "$1" >>"$AMP_BUILT_IMAGES"
}

# --- The cluster ------------------------------------------------------------------------

amp_kubectl() { k3s kubectl "$@"; }

# True when the k3s API answers with the state kubeconfig.
amp_cluster_reachable() {
  command -v k3s >/dev/null 2>&1 && [ -s "$AMP_KUBECONFIG" ] &&
    amp_k3s_answers
}

amp_k3s_answers() { amp_kubectl get --raw /readyz >/dev/null 2>&1; }

# amp_find_kubeconfig <file>: into that file the kubeconfig by which the k3s here answers:
# the state directory's copy, else the one k3s wrote (root-only), as when the copy is lost or
# of an earlier k3s. Returns 1 when k3s answers by neither, 2 when the second cannot be tried
# because sudo refuses.
amp_find_kubeconfig() {
  if [ -s "$AMP_KUBECONFIG" ] && cat "$AMP_KUBECONFIG" >"$1" &&
    KUBECONFIG=$1 amp_k3s_answers; then
    return 0
  fi
  amp_sudo true || return 2
  amp_sudo cat "$AMP_K3S_KUBECONFIG" >"$1" 2>/dev/null && KUBECONFIG=$1 amp_k3s_answers
}

# amp_secret_apply <namespace> <secret> <key> <value> [<key> <value>...]: create or
# replace an Opaque Secret, its values passed on stdin, never on a command line (and not
# with `kubectl apply`, which would keep a second copy in an annotation).
amp_secret_apply() {
  local namespace=$1 name=$2 verb=create
  shift 2
  amp_kubectl get secret --namespace "$namespace" "$name" >/dev/null 2>&1 && verb=replace
  {
    printf 'apiVersion: v1\nkind: Secret\ntype: Opaque\nmetadata:\n'
    printf '  name: %s\n  namespace: %s\n' "$name" "$namespace"
    printf '  labels:\n    app.kubernetes.io/part-of: amp\ndata:\n'
    while [ $# -gt 1 ]; do
      printf '  %s: %s\n' "$1" "$(printf '%s' "$2" | base64 -w0)"
      shift 2
    done
  } | amp_kubectl "$verb" --filename - >/dev/null
}

# amp_upstream_field name|leaving: the deployed key proxy's upstream, and the one that a
# switch has not left yet (deploy/upstream.sh). Empty when there is none, no platform yet, or
# one older than the ConfigMap. Fails when the cluster cannot say, which is not the same.
amp_upstream_field() {
  amp_kubectl get configmap --namespace amp amp-key-proxy-upstream --ignore-not-found \
    --output "jsonpath={.data.$1}"
}

# How long a run's patch, its log and what its checks printed are kept, in days or "forever"
# (docs/sandbox-service.md, What stays of a run): what is asked for, else the last run's
# choice, else 90, and remembered, because what a forgotten option deletes does not come back.
amp_keep_outputs() {
  local file="$AMP_STATE_DIR/keep-outputs" choice
  choice=$(amp_choose_keep_outputs "$1") || exit 1
  # Renamed only when it is whole, so that a full disk leaves the last choice.
  [ "$(cat "$file" 2>/dev/null)" = "$choice" ] ||
    { mkdir -p "$AMP_STATE_DIR" && printf '%s\n' "$choice" >"$file.new" && mv -fT "$file.new" "$file"; } ||
    amp_die "cannot remember how long to keep outputs in $file" \
      "Free some space or repair the directory, then run ./setup again with the same options."
  printf '%s\n' "$choice"
}

# The choice alone; changes nothing. Stops when nothing is remembered and none is asked for, but
# the deployed release has another time than 90 days. When there is a k3s, it must answer.
amp_choose_keep_outputs() {
  local asked=$1 file="$AMP_STATE_DIR/keep-outputs" saved="" deployed choice
  # Every failure is handled here: called in $(...), this function runs without set -e. A
  # choice that is there but lost is not the same as none.
  if [ -e "$file" ] || [ -L "$file" ]; then
    { saved=$(tr -d '\0' <"$file") && [ -n "$saved" ]; } || [ -n "$asked" ] ||
      amp_die "how long to keep outputs was chosen before, but $file is empty or cannot be read" \
        "Name it again: ./setup --keep-outputs <days from 1 to 36500>|forever"
  fi
  choice=${asked:-${saved:-90}}
  amp_is_time_to_keep "$choice" ||
    amp_die "not a time to keep outputs: '$choice'" \
      "Name it: ./setup --keep-outputs <days from 1 to 36500>|forever"
  if [ -z "$asked$saved" ] && command -v k3s >/dev/null 2>&1; then
    deployed=$(amp_deployed_keep_outputs) ||
      amp_die "cannot tell how long the installed AMP keeps outputs, and $file does not say" \
        "Name it: ./setup --keep-outputs <days from 1 to 36500>|forever"
    [ "${deployed:-90}" = 90 ] ||
      amp_die "the installed AMP does not delete outputs after 90 days, and $file does not say how long to keep them" \
        "To keep them as before: ./setup --keep-outputs $deployed" \
        "With a shorter time, the older ones are deleted for good."
  fi
  printf '%s\n' "$choice"
}

# The time the deployed sandbox service has, in days or "forever". Empty when there is none, no
# platform yet, or one from before the option. Fails when the cluster cannot say.
amp_deployed_keep_outputs() {
  local args days
  args=$(amp_kubectl get deployment --namespace amp amp-sandbox-service --ignore-not-found \
    --output 'jsonpath={.spec.template.spec.containers[?(@.name=="sandbox-service")].args}') || return 1
  [[ $args =~ --keep-outputs-days=([0-9]+) ]] || return 0
  days=${BASH_REMATCH[1]}
  if [ "$days" = 0 ]; then echo forever; else printf '%s\n' "$days"; fi
}

amp_is_time_to_keep() {
  [ "$1" = forever ] || { [[ $1 =~ ^[1-9][0-9]{0,4}$ ]] && [ "$1" -le 36500 ]; }
}

# The commit of this checkout, which each run records as AMP's configuration (docs/run-interface.md,
# Factory state): with "+changes" when what AMP is built and installed from differs from it,
# empty when git does not say, as outside a git checkout.
amp_source_commit() {
  local commit changes
  commit=$(git -C "$AMP_ROOT" rev-parse --verify --quiet HEAD) || return 0
  changes=$(git -C "$AMP_ROOT" status --porcelain --untracked-files=all -- setup deploy workers \
    crates packages Cargo.toml Cargo.lock pyproject.toml uv.lock .python-version) || return 0
  [ -z "$changes" ] || commit+=+changes
  printf '%s\n' "$commit"
}

# amp_json_field <name>: that field of each flat JSON object on stdin, one per line,
# whatever the order of the fields; a string without its quotes. For values without a quote,
# a comma or a brace in them: the token refresher's log lines and the probe below.
amp_json_field() { sed -n 's/.*"'"$1"'": *"\{0,1\}\([^",}]*\).*/\1/p'; }

# One count_tokens request from the PII service's pod (the key proxy's only allowed
# caller) through the key proxy to its upstream: free, and no model runs. Prints the
# status, the error type and the count as JSON, never a body or a header.
amp_probe_key_proxy() {
  amp_kubectl exec --namespace amp deploy/amp-pii-service --container pii-service -- python -c '
import json, urllib.error, urllib.request
body = json.dumps({"model": "claude-haiku-5-5",
                   "messages": [{"role": "user", "content": "Say hello."}]}).encode()
request = urllib.request.Request(
    "http://amp-key-proxy.amp.svc:8080/v1/messages/count_tokens", data=body, method="POST",
    headers={"content-type": "application/json", "anthropic-version": "2023-06-01"})
status, answer = None, {}
try:
    with urllib.request.urlopen(request, timeout=30) as response:
        status, answer = response.status, json.load(response)
except urllib.error.HTTPError as error:
    status = error.code
    try:
        answer = json.load(error)
    except ValueError:
        pass
except OSError as error:
    answer = {"error": {"type": type(error).__name__}}
error = answer.get("error") if isinstance(answer, dict) else None
print(json.dumps({"status": status,
                  "error": error.get("type") if isinstance(error, dict) else None,
                  "input_tokens": answer.get("input_tokens") if isinstance(answer, dict) else None}))
'
}

amp_k3s_version() { k3s --version 2>/dev/null | awk 'NR == 1 { print $3 }'; }

# --- Pinned tools -----------------------------------------------------------------------

# amp_fetch <url> <file> <sha256>: download and refuse anything but the pinned bytes. A host
# that is out for a moment is asked again for about two minutes (curl waits 1, 2, 4, ...
# seconds). One that does not answer or stops sending counts as out, and takes up to four; a
# missing file fails at once.
amp_fetch() {
  local url=$1 file=$2 sha256=$3
  curl --fail --silent --show-error --location --connect-timeout 10 --speed-limit 1 --speed-time 15 \
    --retry 7 --retry-connrefused --retry-max-time 150 --output "$file" "$url" ||
    amp_die "cannot download $url"
  if ! printf '%s  %s\n' "$sha256" "$file" | sha256sum --check --status; then
    rm -f "$file"
    amp_die "$url does not match its pinned SHA-256 (deploy/pins.env)" \
      "A version bump needs the new SHA-256 in deploy/pins.env too."
  fi
}

amp_tools_current() {
  [ "$(helm version --template '{{.Version}}' 2>/dev/null)" = "$HELM_VERSION" ] &&
    [ "$(helmfile --version 2>/dev/null)" = "helmfile version ${HELMFILE_VERSION#v}" ] &&
    grep -qx "version: \"${HELM_DIFF_VERSION#v}\"" "$HELM_PLUGINS/diff/plugin.yaml" 2>/dev/null
}

# helm, helmfile and the helm-diff plugin, pinned, into the state directory.
amp_install_tools() {
  if amp_tools_current; then
    amp_already "helm $HELM_VERSION, helmfile $HELMFILE_VERSION, helm-diff $HELM_DIFF_VERSION in $AMP_TOOLS_DIR"
    return
  fi
  local scratch
  scratch=$(mktemp -d)
  mkdir -p "$AMP_TOOLS_DIR/bin" "$HELM_PLUGINS"
  amp_fetch "https://get.helm.sh/helm-$HELM_VERSION-linux-amd64.tar.gz" "$scratch/helm.tgz" "$HELM_SHA256"
  tar -xzf "$scratch/helm.tgz" -C "$scratch" linux-amd64/helm
  install -m 0755 "$scratch/linux-amd64/helm" "$AMP_TOOLS_DIR/bin/helm"
  amp_fetch "https://github.com/helmfile/helmfile/releases/download/$HELMFILE_VERSION/helmfile_${HELMFILE_VERSION#v}_linux_amd64.tar.gz" \
    "$scratch/helmfile.tgz" "$HELMFILE_SHA256"
  tar -xzf "$scratch/helmfile.tgz" -C "$scratch" helmfile
  install -m 0755 "$scratch/helmfile" "$AMP_TOOLS_DIR/bin/helmfile"
  # The plugin's release archive holds its binary, so its install hook (a second
  # download) is not needed: unpacking it into HELM_PLUGINS is the installation.
  amp_fetch "https://github.com/databus23/helm-diff/releases/download/$HELM_DIFF_VERSION/helm-diff-linux-amd64.tgz" \
    "$scratch/helm-diff.tgz" "$HELM_DIFF_SHA256"
  rm -rf "$HELM_PLUGINS/diff"
  tar -xzf "$scratch/helm-diff.tgz" -C "$HELM_PLUGINS"
  rm -rf "$scratch"
  amp_tools_current || amp_die "the installed tools do not report the pinned versions"
  amp_did "helm $HELM_VERSION, helmfile $HELMFILE_VERSION, helm-diff $HELM_DIFF_VERSION in $AMP_TOOLS_DIR"
}

# --- Releases ---------------------------------------------------------------------------

# Stops when a release of AMP is stuck: helm killed in the middle of a change leaves it
# "pending-…" and refuses every later one. Its user frees it, not ./setup: the same state means
# that another helm is at work right now.
amp_no_stuck_release() {
  local pending name namespace revision _ helm="KUBECONFIG=$AMP_KUBECONFIG $AMP_TOOLS_DIR/bin/helm"
  local commands=()
  pending=$(helm list --all-namespaces --filter '^amp-' --pending --no-headers) ||
    amp_die "helm cannot list AMP's releases" "Look: $helm list --all-namespaces"
  while read -r name namespace revision _; do
    [ -n "$name" ] || continue
    if [ "$revision" = 1 ]; then
      # Its first installation: there is nothing to go back to.
      commands+=("  $helm uninstall $name --namespace $namespace")
    else
      commands+=("  $helm rollback $name --namespace $namespace")
    fi
  done <<<"$pending"
  [ ${#commands[@]} = 0 ] ||
    amp_die "helm was interrupted in the middle of a change and refuses the next one" \
      "If no other ./setup or helm is running, free what it left, then run ./setup again:" \
      "${commands[@]}"
}

# --- Volumes ----------------------------------------------------------------------------

# For ./teardown: the persistent volumes of AMP's namespaces that are still there, one per
# line, after up to two minutes: their provisioner deletes a volume, with its data, a
# moment after its claim.
amp_volumes_left() {
  local volumes found=""
  for _ in $(seq 60); do
    if ! volumes=$(amp_kubectl get persistentvolumes --output \
      jsonpath='{range .items[*]}{.metadata.name} {.spec.claimRef.namespace}{"\n"}{end}'); then
      printf 'persistent volumes: not checked, they could not be listed\n'
      return 0
    fi
    found=$(awk -v of=" ${AMP_NAMESPACES[*]} " \
      'index(of, " " $2 " ") { print "persistent volume " $1 }' <<<"$volumes")
    [ -z "$found" ] && return 0
    sleep 2
  done
  printf '%s\n' "$found"
}
