#!/usr/bin/env bash
# shellcheck shell=bash
# Lite mode's host firewall (docs/limits.md#lite-mode-limits): rules that close what
# `wrangler dev`'s egress sidecar leaves open to a sandbox.
#
# Every sandbox shares the network namespace of a `cloudflare/proxy-everything` sidecar
# on Docker's default bridge (workerd creates both there and nowhere else). The sidecar
# intercepts TCP and DNS, but exempts the bridge's own subnet, which it must reach workerd
# through, and lets UDP other than DNS pass. So, for traffic from that bridge:
#
#   AMP-LITE-INPUT   (from INPUT: to any of this machine's own addresses)
#     - replies of connections this machine opened pass;
#     - new TCP to the bridge gateway passes only to a listener bound to the gateway
#       address itself (`-m socket`, which ignores listeners bound to all addresses):
#       workerd binds each sidecar's egress port, `--http-egress-port`, exactly there;
#     - everything else is dropped: the host's services, the kubelet, k3s's API server,
#       Ollama and the Worker on cni0, over TCP, UDP or ICMP.
#   AMP-LITE-FORWARD (from DOCKER-USER: forwarded anywhere else)
#     - replies pass;
#     - private (RFC 1918), link-local and CGNAT destinations are dropped, which covers
#       the other containers on the bridge;
#     - UDP is dropped except DNS to public resolvers (a sandbox's own DNS never gets here:
#       its sidecar answers it; the bridge's other containers keep theirs).
#   and, for traffic forwarded *to* the bridge from anywhere (DOCKER-USER):
#     - new TCP to port 39001 is dropped: each sidecar's control listener
#       (`--http-ingress-address 0.0.0.0:39001`: CA, `PUT /egress` to reconfigure the
#       sandbox's egress, and `CONNECT` into the sandbox's network), which Docker publishes
#       on every address of this machine. workerd reaches it from this machine itself, which
#       is not forwarded traffic; a LAN neighbour, a pod or another Docker network is.
#   AMP-LITE-PORTS   (from INPUT, IPv4; one rule in ip6tables' INPUT for IPv6)
#     - new TCP to the port range Docker publishes random ports from (the kernel's
#       ip_local_port_range) is dropped unless it comes over loopback, or from the bridge
#       (whose own rules above apply). Docker's userland proxy (docker-proxy) listens on
#       every published port and relays what reaches it as this machine, past the rule
#       above: every IPv6 client of the control port, and on some Docker versions clients
#       on other Docker networks. workerd reaches the control port over IPv4 loopback.
#
# What a sandbox reaches inside the namespace it shares with its sidecar, and which of the
# gateway's egress ports, is not visible or not decidable here: deploy/lite-sidecar-guard.sh
# (ADR-0016) decides it in that namespace.
#
# The bridge is derived from Docker, never assumed; IPv6 must be off on it (it is unless
# the daemon was configured otherwise) and the sidecar runs with --disable-ipv6. Every
# rule carries the comment `amp-lite`; `remove` deletes exactly these chains and jumps.
#
# Sourced by deploy/lite.sh, or run directly (the T2 workflow):
#   deploy/lite-firewall.sh install|check|remove

AMP_LITE_FW_TAG="amp-lite"
AMP_LITE_FW_INPUT="AMP-LITE-INPUT"
AMP_LITE_FW_FORWARD="AMP-LITE-FORWARD"
AMP_LITE_FW_PORTS="AMP-LITE-PORTS"
AMP_LITE_FW_BLOCKED=(10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 169.254.0.0/16 100.64.0.0/10)
# The egress sidecar's control port inside its container, as the workerd of the pinned
# wrangler (workers/sandbox/package-lock.json) starts it. The egress test fails if it moves.
AMP_LITE_FW_SIDECAR_PORT=39001

# Docker's default bridge: sets AMP_LITE_FW_IF, AMP_LITE_FW_SUBNET, AMP_LITE_FW_GATEWAY.
amp_lite_fw_bridge() {
  local info name ipv6 subnet gateway rest
  info=$(docker network inspect bridge --format \
    '{{index .Options "com.docker.network.bridge.name"}} {{.EnableIPv6}} {{range .IPAM.Config}}{{.Subnet}} {{.Gateway}} {{end}}' 2>/dev/null) ||
    amp_die "cannot inspect Docker's default bridge network" "Look: docker network inspect bridge"
  read -r name ipv6 subnet gateway rest <<<"$info"
  [ -n "$name" ] || name=docker0
  if [ "$ipv6" != false ] || [ -n "$rest" ]; then
    amp_die "IPv6 is on for Docker's default bridge ($info)" \
      "Lite mode's firewall covers IPv4 only. Turn it off: remove \"ipv6\" and \"fixed-cidr-v6\"" \
      "from /etc/docker/daemon.json, then restart docker."
  fi
  if [ -z "$gateway" ]; then
    gateway=$(ip -4 -o addr show dev "$name" 2>/dev/null | awk '{ split($4, a, "/"); print a[1]; exit }')
  fi
  [[ $subnet =~ ^[0-9]+(\.[0-9]+){3}/[0-9]+$ ]] && [[ $gateway =~ ^[0-9]+(\.[0-9]+){3}$ ]] &&
    [[ $name =~ ^[A-Za-z0-9_.-]+$ ]] ||
    amp_die "cannot read Docker's default bridge: interface '$name', subnet '$subnet', gateway '$gateway'"
  AMP_LITE_FW_IF=$name
  AMP_LITE_FW_SUBNET=$subnet
  AMP_LITE_FW_GATEWAY=$gateway
}

# The rules, one per line as `<chain> <rule>`; the jumps first.
amp_lite_fw_rules() {
  local tag="-m comment --comment $AMP_LITE_FW_TAG" range
  printf '%s\n' \
    "INPUT -i $AMP_LITE_FW_IF -s $AMP_LITE_FW_SUBNET $tag -j $AMP_LITE_FW_INPUT" \
    "DOCKER-USER -i $AMP_LITE_FW_IF -s $AMP_LITE_FW_SUBNET $tag -j $AMP_LITE_FW_FORWARD" \
    "DOCKER-USER -o $AMP_LITE_FW_IF -p tcp -m tcp --dport $AMP_LITE_FW_SIDECAR_PORT -m conntrack --ctstate NEW $tag -j DROP" \
    "$AMP_LITE_FW_INPUT -m conntrack --ctstate RELATED,ESTABLISHED $tag -j RETURN" \
    "$AMP_LITE_FW_INPUT -d $AMP_LITE_FW_GATEWAY/32 -p tcp -m socket $tag -j RETURN" \
    "$AMP_LITE_FW_INPUT $tag -j DROP" \
    "INPUT -p tcp -m tcp --dport $(amp_lite_fw_port_range) -m conntrack --ctstate NEW $tag -j $AMP_LITE_FW_PORTS" \
    "$AMP_LITE_FW_PORTS -i lo $tag -j RETURN" \
    "$AMP_LITE_FW_PORTS -i $AMP_LITE_FW_IF $tag -j RETURN" \
    "$AMP_LITE_FW_PORTS $tag -j DROP" \
    "$AMP_LITE_FW_FORWARD -m conntrack --ctstate RELATED,ESTABLISHED $tag -j RETURN"
  for range in "${AMP_LITE_FW_BLOCKED[@]}"; do
    printf '%s\n' "$AMP_LITE_FW_FORWARD -d $range $tag -j DROP"
  done
  printf '%s\n' \
    "$AMP_LITE_FW_FORWARD -p udp -m udp --dport 53 $tag -j RETURN" \
    "$AMP_LITE_FW_FORWARD -p udp $tag -j DROP"
}

amp_lite_fw_iptables() { amp_sudo iptables -w 10 "$@"; }
amp_lite_fw_ip6tables() { amp_sudo ip6tables -w 10 "$@"; }

# True when this machine has IPv6 (and so docker-proxy listens on [::] for published ports).
amp_lite_fw_ipv6() { [ -e /proc/net/if_inet6 ]; }

# The kernel's local port range as `low:high`: where Docker picks published ports from.
amp_lite_fw_port_range() {
  local low high
  read -r low high </proc/sys/net/ipv4/ip_local_port_range
  printf '%s:%s\n' "$low" "$high"
}

# The IPv6 rules, one per line as `<chain> <rule>`: Docker's random published ports only
# over loopback (the bridge has no IPv6).
amp_lite_fw6_rules() {
  local tag="-m comment --comment $AMP_LITE_FW_TAG"
  printf '%s\n' "INPUT ! -i lo -p tcp -m tcp --dport $(amp_lite_fw_port_range) -m conntrack --ctstate NEW $tag -j DROP"
}

# True when every rule is in place and AMP's own chains hold nothing else.
amp_lite_fw_present() {
  local chain rule own
  declare -A expected=(["$AMP_LITE_FW_INPUT"]=0 ["$AMP_LITE_FW_FORWARD"]=0 ["$AMP_LITE_FW_PORTS"]=0)
  while read -r chain rule; do
    # shellcheck disable=SC2086 # a rule is words
    amp_lite_fw_iptables -C "$chain" $rule 2>/dev/null || return 1
    [ -n "${expected[$chain]+set}" ] && expected[$chain]=$((expected[$chain] + 1))
  done < <(amp_lite_fw_rules)
  if amp_lite_fw_ipv6; then
    while read -r chain rule; do
      # shellcheck disable=SC2086 # a rule is words
      amp_lite_fw_ip6tables -C "$chain" $rule 2>/dev/null || return 1
    done < <(amp_lite_fw6_rules)
  fi
  # `-S <chain>` prints the chain's -N line, then one line per rule.
  for own in "${!expected[@]}"; do
    [ "$(amp_lite_fw_iptables -S "$own" 2>/dev/null | wc -l)" = $((expected[$own] + 1)) ] || return 1
  done
}

# Delete the jumps and the chains; report whether there was anything to delete.
amp_lite_fw_delete() {
  local chain removed=1 jump
  for chain in INPUT DOCKER-USER; do
    while IFS= read -r jump; do
      # shellcheck disable=SC2086 # a rule is words
      amp_lite_fw_iptables ${jump/#-A/-D} && removed=0
    done < <(amp_lite_fw_iptables -S "$chain" 2>/dev/null | grep -F -- "--comment $AMP_LITE_FW_TAG" || true)
  done
  for chain in "$AMP_LITE_FW_INPUT" "$AMP_LITE_FW_FORWARD" "$AMP_LITE_FW_PORTS"; do
    if amp_lite_fw_iptables -S "$chain" >/dev/null 2>&1; then
      amp_lite_fw_iptables -F "$chain"
      amp_lite_fw_iptables -X "$chain"
      removed=0
    fi
  done
  if command -v ip6tables >/dev/null 2>&1; then
    while IFS= read -r jump; do
      # shellcheck disable=SC2086 # a rule is words
      amp_lite_fw_ip6tables ${jump/#-A/-D} && removed=0
    done < <(amp_lite_fw_ip6tables -S INPUT 2>/dev/null | grep -F -- "--comment $AMP_LITE_FW_TAG" || true)
  fi
  return "$removed"
}

# Install the rules, or fail: lite mode does not start without them.
amp_lite_fw_install() {
  local chain rule where
  command -v iptables >/dev/null 2>&1 ||
    amp_die "lite mode needs iptables for its host firewall, and there is none"
  amp_lite_fw_bridge
  amp_lite_fw_iptables -S DOCKER-USER >/dev/null 2>&1 ||
    amp_die "Docker's DOCKER-USER chain does not exist: Docker does not manage iptables here" \
      "Lite mode needs it for its host firewall; check \"iptables\" in /etc/docker/daemon.json."
  if amp_lite_fw_present; then
    amp_already "host firewall for the sandboxes' network $AMP_LITE_FW_SUBNET ($AMP_LITE_FW_IF; rules tagged $AMP_LITE_FW_TAG)"
    return
  fi
  amp_lite_fw_delete || true
  amp_lite_fw_iptables -N "$AMP_LITE_FW_INPUT"
  amp_lite_fw_iptables -N "$AMP_LITE_FW_FORWARD"
  amp_lite_fw_iptables -N "$AMP_LITE_FW_PORTS"
  # The jumps go first in their chains; the chains' own rules in order.
  while read -r chain rule; do
    where=(-A "$chain")
    case $chain in INPUT | DOCKER-USER) where=(-I "$chain" 1) ;; esac
    # shellcheck disable=SC2086 # a rule is words
    amp_lite_fw_iptables "${where[@]}" $rule
  done < <(amp_lite_fw_rules)
  if amp_lite_fw_ipv6; then
    command -v ip6tables >/dev/null 2>&1 ||
      amp_die "this machine has IPv6, and lite mode needs ip6tables for its host firewall, which is missing"
    while read -r chain rule; do
      # shellcheck disable=SC2086 # a rule is words
      amp_lite_fw_ip6tables -I "$chain" 1 $rule
    done < <(amp_lite_fw6_rules)
  fi
  amp_lite_fw_present ||
    amp_die "the host firewall for lite mode did not take effect" "Look: sudo iptables -S | grep $AMP_LITE_FW_TAG"
  amp_did "host firewall for the sandboxes' network $AMP_LITE_FW_SUBNET ($AMP_LITE_FW_IF; rules tagged $AMP_LITE_FW_TAG)"
}

amp_lite_fw_remove() {
  if ! command -v iptables >/dev/null 2>&1; then
    amp_already "no iptables, so no lite-mode firewall rule"
  elif amp_lite_fw_delete; then
    amp_did "lite mode's host firewall rules (tagged $AMP_LITE_FW_TAG) removed"
  else
    amp_already "no lite-mode firewall rule"
  fi
}

# Anything tagged amp-lite still in the firewall, for ./teardown's final check.
amp_lite_fw_left() {
  command -v iptables >/dev/null 2>&1 || return 0
  amp_lite_fw_iptables -S 2>/dev/null | grep -F -- "$AMP_LITE_FW_TAG" || true
  if command -v ip6tables >/dev/null 2>&1; then
    amp_lite_fw_ip6tables -S 2>/dev/null | grep -F -- "$AMP_LITE_FW_TAG" || true
  fi
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  set -euo pipefail
  AMP_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
  # shellcheck source=deploy/lib.sh
  . "$AMP_ROOT/deploy/lib.sh"
  case ${1:-} in
    install) amp_lite_fw_install ;;
    check)
      amp_lite_fw_bridge
      amp_lite_fw_present || amp_die "lite mode's host firewall is not in place" \
        "Install it: deploy/lite-firewall.sh install (./setup --mode lite does)"
      amp_ok "host firewall for the sandboxes' network $AMP_LITE_FW_SUBNET is in place"
      ;;
    remove) amp_lite_fw_remove ;;
    *) echo "Usage: deploy/lite-firewall.sh install|check|remove" >&2; exit 2 ;;
  esac
fi
