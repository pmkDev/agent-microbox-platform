#!/usr/bin/env bash
# Which model answers: the mock model (the default) or real Claude, on a platform ./setup
# has deployed (docs/real-claude.md).
#
#   deploy/upstream.sh [status]   name the active upstream
#   deploy/upstream.sh claude     switch to real Claude, without a stored key: from then on
#                                 every run costs money
#   deploy/upstream.sh claude-key switch to real Claude with your own API key, which it asks
#                                 for: quicker to set up, and less secure
#   deploy/upstream.sh mock       switch back to the mock model
#   deploy/upstream.sh identity   print this cluster's identity for the one-time setup at
#                                 Anthropic, and again after a new cluster
#
# With `claude` the key proxy's pod gets a second container, the token refresher
# (crates/token-refresher), which exchanges the pod's own identity for short-lived
# Anthropic tokens. A token lives only in that pod's memory: never on this machine's disk,
# in a Secret, in Helm's records or in this script. Switching back removes the pod and the
# token with it.
#
# With `claude-key` the key is in one Secret, amp/amp-own-api-key, which only the key proxy's
# pod mounts, until the switch back deletes it (ADR-0006). This script holds it from the
# prompt until it is in the Secret: in a variable that no other process gets, and on its way
# through pipes. Never pass it as an argument or in the environment.
#
# A switch to real Claude that fails, or is interrupted before it says that real Claude is on,
# goes back to the mock model. Nothing can do that after a kill -9 or a power loss: then
# `status` tells what is left, and `mock` cleans up.
set -euo pipefail

AMP_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
# shellcheck source=deploy/lib.sh
. "$AMP_ROOT/deploy/lib.sh"

# The federation's IDs, which are not secrets, and the key ID of the cluster they were set
# up for. In the ignored folder local/, so that it outlives ./teardown.
AMP_CLAUDE_ENV="${AMP_CLAUDE_ENV:-$AMP_ROOT/local/claude.env}"
WAIT_SECONDS="${AMP_UPSTREAM_WAIT_SECONDS:-180}"
# The label of every pod that holds a real credential, and its value with `claude`.
REAL=amp.pmkdev.github.io/credential
FEDERATED=$REAL=federated
OWN_KEY_SECRET=amp-own-api-key
GUIDE=docs/real-claude.md
CONSOLE=https://platform.claude.com/keys/workload-identity
KEYS_CONSOLE=https://platform.claude.com/settings/keys

require_platform() {
  amp_cluster_reachable ||
    amp_die "no AMP platform answers on this machine" "Run ./setup first."
}

# The active upstream, from the key proxy's release.
active_upstream() {
  local name
  name=$(amp_upstream_field name) || amp_die "cannot read which upstream the platform has"
  [ -n "$name" ] || amp_die "the deployed platform does not name its upstream" \
    "It is older than this checkout: run ./setup again."
  printf '%s' "$name"
}

# A pod that ended as Failed (evicted, for example) stays listed, but its containers, and the
# credential with them, are gone.
NOT_ENDED="status.phase!=Failed"

# The pods that hold a real credential, one per line; there is none with another upstream.
real_pods() {
  amp_kubectl get pods --namespace amp --selector "$REAL" --field-selector "$NOT_ENDED" --output name
}

# The Secret with the user's own API key, when there is one.
own_key_secret() {
  amp_kubectl get secret --namespace amp "$OWN_KEY_SECRET" --ignore-not-found --output name
}

# mark_leaving '"anthropic"'|null: from before a switch back changes anything until the pod
# with the credential is gone, the ConfigMap that names the upstream also names the one that may
# still answer. In the same object, so that nobody reads "mock" without it (amp run, ./setup).
# The chart does not render the key, so an upgrade leaves it alone, as with the kill switch.
mark_leaving() {
  amp_kubectl patch configmap --namespace amp amp-key-proxy-upstream --type merge \
    --patch "{\"data\":{\"leaving\":$1}}" >/dev/null
}

describe() {
  case $1 in
    mock) echo "the mock model (scripted answers, no cost)" ;;
    ollama) echo "Ollama on this machine (a local model, no cost)" ;;
    anthropic) echo "real Claude (anthropic): every run costs money" ;;
    *) echo "$1" ;;
  esac
}

# --- The settings file ------------------------------------------------------------------

setting() { sed -n "s/^$1=//p" "$AMP_CLAUDE_ENV" 2>/dev/null | tail -n 1 | tr -d "\"'[:space:]"; }

# save_setting <name> <value>: replaces the line, keeps the rest of the file.
save_setting() {
  local rest
  rest=$(grep -v "^$1=" "$AMP_CLAUDE_ENV" || true)
  printf '%s\n%s=%s\n' "$rest" "$1" "$2" >"$AMP_CLAUDE_ENV"
}

# --- The cluster's identity -------------------------------------------------------------

# The IDs of the keys this cluster signs its service-account tokens with, comma-separated.
cluster_key_ids() {
  amp_kubectl get --raw /openid/v1/jwks | grep -o '"kid":"[^"]*"' | cut -d'"' -f4 | sort | paste -sd, -
}

print_identity() {
  local issuer jwks keys
  require_platform
  issuer=$(amp_kubectl get --raw /.well-known/openid-configuration | sed -n 's/.*"issuer":"\([^"]*\)".*/\1/p')
  jwks=$(amp_kubectl get --raw /openid/v1/jwks)
  # The Console takes the array, without the {"keys": ...} around it.
  keys=$(sed 's/^{"keys"://; s/}$//' <<<"$jwks")
  if [ ! -e "$AMP_CLAUDE_ENV" ]; then
    mkdir -p "$(dirname "$AMP_CLAUDE_ENV")"
    cat >"$AMP_CLAUDE_ENV" <<'SETTINGS'
# Real Claude on the local cluster (docs/real-claude.md). IDs from the Claude Console, no
# secret; never committed.
# The federation rule, fdrl_...
ANTHROPIC_FEDERATION_RULE_ID=
# The organization's UUID
ANTHROPIC_ORGANIZATION_ID=
# The service account the rule targets, svac_...
ANTHROPIC_SERVICE_ACCOUNT_ID=
# Only if the rule covers more than one workspace, wrkspc_...
ANTHROPIC_WORKSPACE_ID=
# Written by deploy/upstream.sh identity: the cluster the setup at Anthropic is for
SETTINGS
  fi
  save_setting AMP_CLUSTER_KEY_ID "$(cluster_key_ids)"
  cat <<IDENTITY
This cluster's identity, for the Claude Console (Workload identity, $CONSOLE).
Nothing here is secret. The steps are in $GUIDE.

Issuer URL:      $issuer
JWKS source:     inline
Keys (one line):
$keys

Subject:         system:serviceaccount:amp:amp-key-proxy
Audience:        https://api.anthropic.com
Token lifetime:  1 hour (Anthropic caps it: 20 minutes at most)

A new cluster has new keys: then replace the keys of the issuer you registered with the
ones above. The federation rule, the service account and the IDs stay as they are.
The IDs go into $AMP_CLAUDE_ENV.
IDENTITY
}

# --- Switching --------------------------------------------------------------------------

# key_proxy_release <values file> [<helm argument>...]. --reset-then-reuse-values: a chart
# newer than the release brings its own defaults, and ./setup's values stay.
key_proxy_release() {
  local values=$1 problem
  shift
  problem=$(helm upgrade amp-key-proxy "$AMP_ROOT/deploy/charts/amp-key-proxy" --namespace amp \
    --reset-then-reuse-values --values "$values" "$@" 2>&1 >/dev/null) && return 0
  printf '%s\n' "$problem" >&2
  case $problem in
    # A helm that was killed, or a machine that lost power, leaves the release locked.
    *"another operation"*)
      amp_warn "an earlier switch was cut off. Make sure that no helm runs any more, then:"
      amp_info "  KUBECONFIG=$AMP_KUBECONFIG $AMP_TOOLS_DIR/bin/helm rollback amp-key-proxy --namespace amp" \
        "  deploy/upstream.sh mock" >&2
      ;;
  esac
  return 1
}

rolled_out() {
  amp_kubectl rollout status --namespace amp deploy/amp-key-proxy --timeout "$1" >/dev/null 2>&1
}

# The sandbox service shows the upstream before a run: wait until it has the new name, and no
# mark any more.
announce() {
  amp_info "waiting until the sandbox service shows it, two minutes at most"
  amp_kubectl annotate pods --namespace amp --selector app.kubernetes.io/name=amp-sandbox-service \
    --overwrite "amp/upstream-sync=$(date +%s%N)" >/dev/null 2>&1 || true
  for _ in $(seq 60); do
    [ "$(amp_kubectl exec --namespace amp deploy/amp-sandbox-service -- \
      sh -c 'cat /etc/amp-upstream/name /etc/amp-upstream/leaving' 2>/dev/null || true)" = "$1" ] && return 0
    sleep 2
  done
  amp_warn "the sandbox service does not show the new upstream yet; amp run may name the old one for a minute"
}

# Every step's failure is this function's: its callers test it, so `set -e` is off in here.
apply_mock() {
  local pods
  if [ "$(amp_upstream_field name)" != mock ] || ! pods=$(real_pods) || [ -n "$pods" ]; then
    mark_leaving '"anthropic"' || return 1
  fi
  # Before anything that can hang: a pod that still runs keeps its copy until it is gone.
  amp_kubectl delete secret --namespace amp "$OWN_KEY_SECRET" --ignore-not-found >/dev/null || return 1
  # The mock's credential, whatever was there.
  amp_secret_apply amp amp-model-credential credential "$AMP_DUMMY_CREDENTIAL" || return 1
  key_proxy_release "$AMP_ROOT/deploy/values/key-proxy-mock.yaml" || return 1
  rolled_out 180s || return 1
  # The credential goes with the pod that holds it, so wait until that is gone.
  for _ in $(seq 60); do
    if pods=$(real_pods) && [ -z "$pods" ]; then
      mark_leaving null
      return
    fi
    sleep 2
  done
  return 1
}

# --- The way out ------------------------------------------------------------------------

# What an exit would cut off now: nothing, a switch "to-claude", or a switch "back".
switching=""

# The script's own output. A trap runs with the output of the call it interrupts, and many
# calls here throw theirs away: way_out has to go back to this, or nobody learns how it ended.
# A closed one (`>&-`) counts as thrown away.
[ -e /dev/fd/1 ] || exec >/dev/null
[ -e /dev/fd/2 ] || exec 2>/dev/null
exec {OUT}>&1 {ERR}>&2

# tell <command>...: what it prints goes to stderr and, when that is not the terminal, to the
# terminal too, if there is one. Always, because nothing here can know whether a pipe is still
# read: Ctrl-C ends the `tee` of `2>&1 | tee log` too, and what the pipe takes just before is lost.
tell() {
  [ -t 2 ] || { "$@" >/dev/tty 2>&1; } 2>/dev/null || true
  "$@" >&2 || true
}

not_back() {
  tell amp_warn "$1: real Claude may still answer, which can cost money, and an API key of your" \
    "own may still be stored"
  tell amp_info "Look: deploy/upstream.sh status" "Finish it: deploy/upstream.sh mock"
}

# On every exit, whatever its reason. First of all, signals are ignored: another Ctrl-C must not
# stop the way back halfway and leave real Claude on. For the same reason the switch back runs
# in a session of its own, which a terminal's Ctrl-C does not reach (helm and kubectl would
# handle it even when it is ignored). TTOU would stop a background job that writes to the terminal.
way_out() {
  trap '' INT TERM HUP QUIT PIPE TTOU
  exec 1>&"$OUT" 2>&"$ERR"
  local was=$switching line
  switching=""
  case $was in
    to-claude)
      tell amp_warn "switching back to the mock model; this takes up to a few minutes"
      if setsid --wait "$AMP_ROOT/deploy/upstream.sh" mock 2>&1 |
        while IFS= read -r line; do tell echo "$line"; done; then
        tell amp_info "The mock model is the upstream now."
      else
        not_back "could not switch back to the mock model"
      fi
      ;;
    back) not_back "the switch back to the mock model is not complete" ;;
  esac
}
trap way_out EXIT
# Each calls it itself: an `exit` that arrives while EXIT's trap starts would end that trap.
trap 'way_out; exit 129' HUP
trap 'way_out; exit 130' INT TERM
trap 'way_out; exit 131' QUIT
trap 'way_out; exit 141' PIPE
# Ctrl-Z would leave a switch half done for as long as nobody types fg, and give the terminal
# its echo back while the key is asked for.
trap '' TSTP

to_mock() {
  local name own_key
  require_platform
  name=$(active_upstream)
  own_key=$(own_key_secret) || amp_die "cannot tell whether your own API key is stored"
  case $name in
    ollama) amp_die "the upstream is Ollama" "Run ./setup --upstream mock." ;;
  esac
  # Whoever closes the terminal now still wants real Claude off.
  trap '' HUP PIPE
  switching=back
  apply_mock || exit 1 # way_out says that it is not complete
  switching=""
  # It is done, also when nobody reads this any more.
  {
    amp_did "the upstream is $(describe mock); the credential is $AMP_DUMMY_CREDENTIAL again"
    [ -z "$own_key" ] ||
      amp_info "Your API key is out of the cluster, which does not end it. If you do not need it any" \
        "more, delete it: $KEYS_CONSOLE"
    announce mock
  } || true
}

# check_settings: every ID that is missing or not of its kind, at once.
check_settings() {
  local name shape what problems=()
  while IFS='|' read -r name shape what; do
    [[ $(setting "$name") =~ $shape ]] || problems+=("  $name  ($what)")
  done <<'IDS'
ANTHROPIC_FEDERATION_RULE_ID|^fdrl_[A-Za-z0-9]+$|the federation rule, fdrl_...
ANTHROPIC_ORGANIZATION_ID|^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$|the organization's UUID
ANTHROPIC_SERVICE_ACCOUNT_ID|^svac_[A-Za-z0-9]+$|the service account, svac_...
IDS
  [[ $(setting ANTHROPIC_WORKSPACE_ID) =~ ^(wrkspc_[A-Za-z0-9]+)?$ ]] ||
    problems+=("  ANTHROPIC_WORKSPACE_ID  (wrkspc_..., or empty)")
  [ ${#problems[@]} -eq 0 ] ||
    amp_die "real Claude is not set up; missing or malformed in $AMP_CLAUDE_ENV:" \
      "${problems[@]}" "The one-time setup at Anthropic, step by step: $GUIDE" \
      "deploy/upstream.sh identity prints what it asks for and creates the file."
}

# This cluster must be the one whose keys were registered: k3s makes new ones with every
# new cluster, and Anthropic then refuses its tokens without a reason.
check_cluster() {
  local registered now
  registered=$(setting AMP_CLUSTER_KEY_ID)
  now=$(cluster_key_ids)
  [ -n "$registered" ] || amp_die "the setup at Anthropic is for no known cluster" \
    "Run deploy/upstream.sh identity and register the keys it prints ($GUIDE)."
  [ "$registered" = "$now" ] ||
    amp_die "this is a new cluster with a new identity (key $now, set up for $registered)" \
      "Run deploy/upstream.sh identity and replace the keys of the issuer in the Console" \
      "with the ones it prints: $CONSOLE" \
      "The rule, the service account and the IDs stay ($GUIDE, A new cluster)."
}

# The refresher's last failure to get a token, as "<status> <error>"; nothing without one.
last_refusal() {
  local pod line
  pod=$(amp_kubectl get pods --namespace amp --selector "$FEDERATED" --field-selector "$NOT_ENDED" \
    --output name 2>/dev/null | head -n 1)
  [ -n "$pod" ] || return 0
  line=$(amp_kubectl logs --namespace amp "$pod" --container token-refresher 2>/dev/null |
    grep '"refresh_failed"' | tail -n 1 || true)
  [ -n "$line" ] || return 0
  printf '%s %s' "$(amp_json_field status <<<"$line")" "$(amp_json_field error <<<"$line")"
}

# begin_switch: from here on, every exit but the one after claude_is_on goes back.
begin_switch() {
  amp_info "If this is cut off by a kill -9 or a power loss, real Claude may stay on: look with" \
    "deploy/upstream.sh status, switch back with deploy/upstream.sh mock."
  switching=to-claude
}

# What Anthropic answers the key proxy: a status, None without an answer, old-pod while a pod
# with the mock model's dummy is still ending, which would answer in Anthropic's place, nothing
# when the cluster cannot say.
probe_status() {
  local others
  others=$(amp_kubectl get pods --namespace amp \
    --selector "app.kubernetes.io/name=amp-key-proxy,!$REAL" --field-selector "$NOT_ENDED" \
    --output name 2>/dev/null) || return 0
  if [ -n "$others" ]; then
    echo old-pod
  else
    amp_probe_key_proxy 2>/dev/null | amp_json_field status || true
  fi
}

# Before anyone blames Anthropic for a missing answer.
old_pod_ended() {
  [ "$1" != old-pod ] ||
    amp_die "the key proxy's old pod did not end within ${WAIT_SECONDS}s, so Anthropic was not asked" \
      "Look: KUBECONFIG=$AMP_KUBECONFIG k3s kubectl get pods --namespace amp"
}

# The end of a switch to real Claude, once Anthropic has accepted the credential. Until it has
# said that real Claude is on, an interrupt goes back: nobody knows yet that runs cost money.
claude_is_on() {
  # Set before a switch, or left by a switch back that failed; with this name it says
  # nothing any more.
  mark_leaving null || true
  announce anthropic
  amp_did "the upstream is $(describe anthropic)"
  amp_info "Back to the mock model: deploy/upstream.sh mock"
  switching=""
}

to_claude() {
  local name own_key refusal="" deadline status=""
  require_platform
  name=$(active_upstream)
  case $name in
    ollama) amp_die "the upstream is Ollama" "Run ./setup --upstream mock first, then this again." ;;
  esac
  own_key=$(own_key_secret) || amp_die "cannot tell whether your own API key is stored"
  [ -z "$own_key" ] || amp_die "real Claude is on with your own API key" \
    "Switch back first, which removes the key: deploy/upstream.sh mock"
  check_settings
  check_cluster
  begin_switch
  amp_info "asking Anthropic for a token with this cluster's identity"
  key_proxy_release "$AMP_ROOT/deploy/values/key-proxy-anthropic.yaml" \
    --set federation.enabled=true \
    --set-string "federation.ruleId=$(setting ANTHROPIC_FEDERATION_RULE_ID)" \
    --set-string "federation.organizationId=$(setting ANTHROPIC_ORGANIZATION_ID)" \
    --set-string "federation.serviceAccountId=$(setting ANTHROPIC_SERVICE_ACCOUNT_ID)" \
    --set-string "federation.workspaceId=$(setting ANTHROPIC_WORKSPACE_ID)"
  deadline=$((SECONDS + WAIT_SECONDS))
  until rolled_out 3s; do
    refusal=$(last_refusal)
    # 4xx is an answer about this setup; anything else may pass.
    case $refusal in
      429*) ;;
      # Refused before it looked at the identity.
      400*)
        amp_die "Anthropic refused the IDs in $AMP_CLAUDE_ENV ($refusal)" \
          "Compare each one with the Console: $CONSOLE"
        ;;
      4*)
        amp_die "Anthropic refused this cluster's identity ($refusal)" \
          "It gives the reason only in the Console: $CONSOLE?tab=history" \
          "Usual reasons:" \
          "- the issuer has other keys than deploy/upstream.sh identity prints" \
          "- the rule's subject or audience differs from what it prints" \
          "- the rule's ID in $AMP_CLAUDE_ENV has a typo, or the rule is archived" \
          "- the rule covers several workspaces and ANTHROPIC_WORKSPACE_ID is empty" \
          "- the service account is not a member of the workspace"
        ;;
    esac
    [ "$SECONDS" -lt "$deadline" ] ||
      amp_die "no token from Anthropic within ${WAIT_SECONDS}s (${refusal:-no answer yet})" \
        "Is https://api.anthropic.com reachable from this machine?" \
        "Look: KUBECONFIG=$AMP_KUBECONFIG k3s kubectl get pods --namespace amp"
    sleep 1
  done
  # Free, and no model runs: Anthropic accepts the token for the API itself. A 401 can also
  # be a token that expired while the machine slept, when real Claude was on already: the
  # refresher replaces it as soon as the kubelet has a new identity token, so wait for that.
  while :; do
    status=$(probe_status)
    [ "$status" = 200 ] && break
    if [ "$SECONDS" -ge "$deadline" ] || ! [[ $status =~ ^(401|None|null|old-pod|)$ ]]; then
      old_pod_ended "$status"
      amp_die "Anthropic gave a token but does not accept it for the API (HTTP ${status:-no answer})" \
        "Check the rule's scope (workspace:developer), the workspace and its spend limit."
    fi
    sleep 2
  done
  claude_is_on
}

to_own_key() {
  # Neither a trace (bash -x) nor every child's environment (allexport) may get the key,
  # whatever the shell this was started from has set.
  set +ax
  local +x key=""
  local name pods leaving deadline status=""
  [ $# -eq 0 ] || amp_die "claude-key takes no argument: it asks for the key" \
    "If that was your key, it is in your shell's history now. Delete it in the Console and" \
    "create a new one: $KEYS_CONSOLE"
  require_platform
  name=$(active_upstream)
  case $name in
    ollama) amp_die "the upstream is Ollama" "Run ./setup --upstream mock first, then this again." ;;
    anthropic) amp_die "real Claude is on already" "Switch back first: deploy/upstream.sh mock" ;;
  esac
  { pods=$(real_pods) && leaving=$(amp_upstream_field leaving); } ||
    amp_die "cannot tell whether real Claude may still answer"
  [ -z "$pods$leaving" ] ||
    amp_die "an earlier switch is not complete" "Finish it first: deploy/upstream.sh mock"

  # The terminal itself, not standard input: a key that was piped in has been somewhere else.
  { exec 3</dev/tty; } 2>/dev/null ||
    amp_die "the key is read from a terminal only, and there is none here"
  amp_info "Your API key from $KEYS_CONSOLE, best one of a workspace" \
    "with a spend limit. It is stored in this cluster until deploy/upstream.sh mock removes it," \
    "and until then every run costs money. More, and the way without a stored key: $GUIDE"
  # Nothing can ignore a SIGSTOP, after which the shell takes the terminal, with echo: off again.
  trap 'stty -echo <&3 || true' CONT
  read -rs -u 3 -p "    API key (not shown): " key || true
  trap - CONT
  echo
  exec 3<&-
  [ -n "$key" ] || amp_die "no key was entered; nothing is changed"
  # An API key only. Its shape is also what deploy/check-no-real-key.sh finds.
  [[ $key =~ ^sk-ant-api[0-9]{2}-[A-Za-z0-9_-]{8,}$ ]] ||
    amp_die "this is not an Anthropic API key (sk-ant-api...); nothing is changed" \
      "The login of a subscription (sk-ant-oat...) does not work here: $GUIDE"

  begin_switch
  # From here on a cut-off switch is visible, and nobody promises "no cost" or runs ./setup.
  mark_leaving '"anthropic"'
  amp_secret_apply amp "$OWN_KEY_SECRET" credential "$key"
  key=""
  amp_info "asking Anthropic whether it accepts the key"
  key_proxy_release "$AMP_ROOT/deploy/values/key-proxy-anthropic.yaml" \
    --set ownKey.enabled=true --set-string credential.header=x-api-key
  deadline=$((SECONDS + WAIT_SECONDS))
  rolled_out "${WAIT_SECONDS}s" ||
    amp_die "the key proxy did not start with the key within ${WAIT_SECONDS}s" \
      "Look: KUBECONFIG=$AMP_KUBECONFIG k3s kubectl get pods --namespace amp"
  # Free, and no model runs. Only Anthropic's word about the request ends this early: right
  # after its start the pod may not reach the network yet, which the key proxy answers with 502.
  while :; do
    status=$(probe_status)
    case $status in
      200) break ;;
      401)
        amp_die "Anthropic does not accept this key (HTTP 401)" \
          "Was it copied completely? Is it disabled or deleted? $KEYS_CONSOLE"
        ;;
      400 | 403 | 404)
        amp_die "Anthropic refuses a test call with this key (HTTP $status)" \
          "Check the key's workspace, its limits and the credit: $KEYS_CONSOLE"
        ;;
    esac
    if [ "$SECONDS" -ge "$deadline" ]; then
      old_pod_ended "$status"
      amp_die "Anthropic did not confirm the key within ${WAIT_SECONDS}s (HTTP ${status:-no answer})" \
        "503: is the kill switch pulled (amp kill --release)? Otherwise:" \
        "Is https://api.anthropic.com reachable from this machine?"
    fi
    sleep 2
  done
  claude_is_on
}

case ${1:-status} in
  status)
    require_platform
    name=$(active_upstream)
    { pods=$(real_pods) && leaving=$(amp_upstream_field leaving) && own_key=$(own_key_secret); } ||
      amp_die "cannot tell whether real Claude may still answer"
    if [ "$name" != anthropic ] && [ -n "$pods$leaving$own_key" ]; then
      amp_warn "the switch to $name is not complete: real Claude may still answer, which can cost money"
      [ -z "$pods" ] || amp_info "$(tr '\n' ' ' <<<"$pods")still holds a real credential."
      amp_info "Finish it: deploy/upstream.sh mock"
    else
      amp_info "model upstream: $name, $(describe "$name")"
      [ -z "$own_key" ] ||
        amp_info "with your own API key, stored in this cluster (Secret amp/$OWN_KEY_SECRET)"
    fi
    ;;
  claude) to_claude ;;
  claude-key) shift && to_own_key "$@" ;;
  mock) to_mock ;;
  identity) print_identity ;;
  -h | --help) sed -n '2,/^set -euo/p' "${BASH_SOURCE[0]}" | sed '$d; s/^# \{0,1\}//' ;;
  *)
    echo "Usage: deploy/upstream.sh [status|claude|claude-key|mock|identity]" >&2
    exit 2
    ;;
esac
