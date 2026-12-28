#!/usr/bin/env bash
# Lite mode's sidecar guard (ADR-0016): keeps each sandbox behind its own egress sidecar.
#
# Under `wrangler dev` a sandbox shares the network namespace of its sidecar
# (`cloudflare/proxy-everything`). Two things there are not the agent's to reach, and no rule
# on this machine can tell them apart: the sidecar's control port (over the namespace's own
# loopback), and the egress ports workerd opened for other sandboxes on the bridge's gateway.
# So the rules go into the namespace itself. The guard waits for each sidecar to start and
# runs the sidecar image's own iptables in it, again if that fails, for connections opened
# inside:
#
#   - TCP to the control port (39001) over loopback is refused, over IPv4 and IPv6: the
#     sidecar listens on both, and with IPv6 on this machine the namespace has ::1. workerd
#     reaches it from outside, which is not loopback;
#   - on the bridge's subnet, only TCP to the gateway at the sidecar's own egress port
#     (`--http-egress-port`) and replies to connections from outside pass; the rest is refused.
#
# The IPv4 table is replaced in one transaction, so a control port refused over IPv4 proves
# all of its rules. amp-sandbox-prepare waits in every sandbox until the port is refused over
# IPv4 and IPv6 and fails the start otherwise, before the agent's first command. If this
# guard is not running, no agent runs. A sandbox cannot undo the rules: only the sidecar
# holds NET_ADMIN over the namespace.
#
#   deploy/lite-sidecar-guard.sh <command> [<argument>...]
#
# starts the guard in the background and becomes the command (wrangler dev). Both are in one
# process group; the guard ends with the command. It needs what the command needs: Docker.
# The command gets deploy/lite-docker.sh as its docker program, which keeps wrangler from
# giving sandboxes more privileges than Docker's default (on WSL2). A WRANGLER_DOCKER_BIN of
# the user's own is replaced: it would bring them back.
set -euo pipefail

# The sidecar's control port, as the workerd of the pinned wrangler starts it (also in
# deploy/lite-firewall.sh and workers/sandbox/container/amp-sandbox-prepare).
CONTROL_PORT=39001
# Every egress sidecar of the Worker in workers/sandbox, as workerd names them.
SIDECAR_NAME='-amp-sandbox-RunSandbox-.*-proxy$'
# Every sandbox itself: its container is named as its sidecar, without the end.
SANDBOX_NAME='-amp-sandbox-RunSandbox-[^-]*$'
# How long the guard tries to seal one sidecar: longer than a sandbox waits for it
# (amp-sandbox-prepare: 30 seconds, from a little after its sidecar's start).
SEAL_FOR_S=60
# How long one try may take, so that a command that hangs leaves time for another.
TRY_FOR_S=8

guard_log() { printf '[amp-lite-guard] %s\n' "$*"; }

# The start of both filter tables: no way to the control port over loopback.
guard_rules_control_port() {
  printf '%s\n' \
    '*filter' \
    ':INPUT ACCEPT [0:0]' \
    ':FORWARD ACCEPT [0:0]' \
    ':OUTPUT ACCEPT [0:0]' \
    "-A OUTPUT -o lo -p tcp -m tcp --dport $CONTROL_PORT -j REJECT --reject-with tcp-reset"
}

# The IPv6 filter table of a sidecar's namespace, which has no address but ::1.
guard_rules6() {
  guard_rules_control_port
  echo COMMIT
}

# The IPv4 filter table: guard_rules <gateway> <subnet> <egress port>
guard_rules() {
  guard_rules_control_port
  printf '%s\n' \
    '-A OUTPUT -o lo -j ACCEPT' \
    "-A OUTPUT -d $2 -m conntrack --ctdir REPLY -j ACCEPT" \
    "-A OUTPUT -d $1/32 -p tcp -m tcp --dport $3 -j ACCEPT" \
    "-A OUTPUT -d $2 -j REJECT" \
    'COMMIT'
}

# Try once to seal one sidecar. Its control port answers only after it wrote its own rules
# (mangle table), so nothing here gets in their way.
guard_seal() {
  local id=$1 gateway args port="" subnet="" i status=0
  mapfile -t args < <(timeout "$TRY_FOR_S" docker inspect --type container \
    --format '{{.NetworkSettings.Networks.bridge.Gateway}}{{range .Args}}{{"\n"}}{{.}}{{end}}' "$id")
  gateway=${args[0]:-}
  for ((i = 1; i < ${#args[@]} - 1; i++)); do
    case ${args[i]} in
      --http-egress-port) port=${args[i + 1]} ;;
      --docker-gateway-cidr) subnet=${args[i + 1]} ;;
    esac
  done
  if ! [[ $gateway =~ ^[0-9]+(\.[0-9]+){3}$ && $subnet =~ ^[0-9]+(\.[0-9]+){3}/[0-9]+$ && $port =~ ^[1-9][0-9]*$ ]]; then
    guard_log "NOT sealed: ${id:0:12}: gateway '$gateway', subnet '$subnet', egress port '$port'"
    return 1
  fi
  # shellcheck disable=SC2016 # expanded in the sidecar
  timeout "$TRY_FOR_S" docker exec "$id" sh -c '
    tries=0
    until wget -q -T 2 -O /dev/null "http://127.0.0.1:$1/ca" 2>/dev/null; do
      iptables-save -t filter 2>/dev/null | grep -q -- "--dport $1 " && exit 0
      tries=$((tries + 1))
      [ "$tries" -lt 100 ] || { echo "the control port never answered" >&2; exit 1; }
      sleep 0.1
    done
    if [ -e /proc/net/if_inet6 ]; then printf "%s\n" "$3" | ip6tables-restore || exit 1; fi
    printf "%s\n" "$2" | iptables-restore' \
    sh "$CONTROL_PORT" "$(guard_rules "$gateway" "$subnet" "$port")" "$(guard_rules6)" || status=$?
  if [ "$status" = 0 ]; then
    guard_log "sealed: ${id:0:12}, egress port $port"
  else
    [ "$status" != 124 ] || port+=", nothing after $TRY_FOR_S seconds"
    guard_log "NOT sealed: ${id:0:12}, egress port $port"
    return 1
  fi
}

# Seal one sidecar, again after a failure, which can be Docker's for a moment: its sandbox
# still waits, and does not start before a try succeeds.
guard_keep_sealing() {
  local id=$1 until=$((SECONDS + SEAL_FOR_S)) left
  until guard_seal "$id"; do
    if left=$(timeout "$TRY_FOR_S" docker ps --quiet --no-trunc --filter "id=$id") && [ -z "$left" ]; then
      guard_log "gave up: ${id:0:12} is gone"
      return 1
    elif [ "$SECONDS" -ge "$until" ]; then
      guard_log "gave up: ${id:0:12} after $SEAL_FOR_S seconds"
      return 1
    fi
    sleep 0.5
  done
}

# Give one sandbox the memory and the CPUs that its repository named (.amp.toml, `[limits]`):
# the Worker puts them into the container's environment, because workerd sets no size under
# wrangler dev. amp-sandbox-prepare waits for the memory limit, so both come in one step.
guard_limit() {
  local id=$1 environment memory vcpus cpus try
  for ((try = 0; try < 5; try++)); do
    [ "$try" = 0 ] || sleep 0.5
    environment=$(timeout "$TRY_FOR_S" docker inspect --type container \
      --format '{{range .Config.Env}}{{println .}}{{end}}' "$id") || continue
    memory=$(sed -n 's/^AMP_MEMORY_MIB=//p' <<<"$environment")
    vcpus=$(sed -n 's/^AMP_VCPUS=//p' <<<"$environment")
    [ -n "$memory$vcpus" ] || return 0
    [[ $memory =~ ^[1-9][0-9]{0,6}$ && $vcpus =~ ^[1-9][0-9]{0,2}$ ]] || break
    # Docker refuses more CPUs than there are.
    cpus=$(timeout "$TRY_FOR_S" docker info --format '{{.NCPU}}') || continue
    if timeout "$TRY_FOR_S" docker update --memory "${memory}m" --memory-swap "${memory}m" \
      --cpus "$((vcpus < cpus ? vcpus : cpus))" "$id" >/dev/null; then
      guard_log "limited: ${id:0:12}, $memory MiB, $vcpus CPUs"
      return 0
    fi
  done
  guard_log "NOT limited: ${id:0:12}: memory '${memory:-}' MiB, '${vcpus:-}' CPUs"
  return 1
}

# Seal every sidecar that runs and every one that starts, while process $1 lives.
guard_watch() {
  local parent=$1 id name since events status part line
  while kill -0 "$parent" 2>/dev/null; do
    since=$(date +%s)
    exec 3< <(exec docker events --since "$since" --filter type=container --filter event=start \
      --format '{{.Actor.ID}} {{.Actor.Attributes.name}}')
    events=$!
    # What started before the events do; sealing twice changes nothing.
    for id in $(timeout "$TRY_FOR_S" docker ps --quiet --no-trunc --filter "name=$SIDECAR_NAME"); do
      guard_keep_sealing "$id" &
    done
    for id in $(timeout "$TRY_FOR_S" docker ps --quiet --no-trunc --filter "name=$SANDBOX_NAME"); do
      guard_limit "$id" &
    done
    line=""
    while kill -0 "$parent" 2>/dev/null; do
      status=0
      IFS= read -r -t 2 -u 3 part || status=$?
      # At the time limit `read` has taken what there was of a line, and the next one gives
      # only the rest.
      line+=$part
      if [ "$status" = 0 ]; then
        id=${line%% *} name=${line#* } line=""
        if [[ $name =~ $SIDECAR_NAME ]]; then guard_keep_sealing "$id" & fi
        if [[ $name =~ $SANDBOX_NAME ]]; then guard_limit "$id" & fi
      elif [ "$status" -le 128 ]; then
        guard_log "docker events ended; connecting again"
        break
      fi
    done
    kill "$events" 2>/dev/null || true
    exec 3<&-
    sleep 1
  done
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  [ $# -gt 0 ] || { echo "Usage: deploy/lite-sidecar-guard.sh <command> [<argument>...]" >&2; exit 2; }
  set +e # in the guard only one sidecar's failure ends, never the watch
  guard_watch $$ &
  WRANGLER_DOCKER_BIN="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lite-docker.sh"
  export WRANGLER_DOCKER_BIN
  exec "$@"
fi
