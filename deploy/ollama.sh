# shellcheck shell=bash
# shellcheck disable=SC2034 # the variables are for ./setup and ./teardown, which source this
# The key proxy's upstream for ./setup and ./teardown: the mock model (the default), or
# Ollama on the host when an NVIDIA GPU is here (spec, Setup and teardown: the Ollama step).
# Sourced after deploy/lib.sh.
#
# Ollama runs on the host, outside k3s, and listens only on the gateway address of k3s's
# pod-network bridge (cni0, e.g. 10.42.0.1): pods reach it, the LAN-facing interfaces do
# not carry it. The key proxy calls exactly that address and port, and its NetworkPolicy
# allows exactly them (deploy/values/key-proxy-upstream.yaml.gotmpl). On WSL2 k3s runs in
# the WSL VM, so cni0 is local there just the same. Everything setup changes on the host is undone by
# teardown: the systemd drop-in, and Ollama itself and the model only if setup installed
# or pulled them.

# The first Ollama with the Anthropic Messages API (/v1/messages, streaming, tool use).
OLLAMA_MIN_VERSION="0.14.0"
OLLAMA_PORT=11434
# Claude Code's system prompt and tool definitions alone are some 20k tokens, and Ollama
# recommends at least 64k for it. Ollama's own default for a 16 GB card is 4k, which cuts
# them off without an error. gpt-oss:20b at 64k needs about 13 GB for the weights and
# 1.5 GB for the cache (half its layers attend to a window of 128 tokens only), so it stays
# on a 16 GB GPU; 128k would not.
OLLAMA_CONTEXT_LENGTH=65536
# One request at a time: every parallel slot gets a cache of its own, which a 16 GB card
# does not have room for at 64k.
OLLAMA_NUM_PARALLEL=1
# Below this much GPU memory the model and its cache spill to the CPU (slow, but it works).
OLLAMA_MIN_VRAM_MIB=15500

AMP_UPSTREAM_FILE="$AMP_STATE_DIR/upstream"
# The state values file ./setup passes to helmfile (deploy/helmfile.yaml, `upstream`).
AMP_UPSTREAM_VALUES="$AMP_STATE_DIR/upstream-values.yaml"
# Markers: setup installed Ollama, setup pulled the model; teardown undoes only those.
AMP_OLLAMA_MARKER="$AMP_STATE_DIR/ollama-installed-by-setup"
AMP_OLLAMA_MODEL_MARKER="$AMP_STATE_DIR/ollama-model-pulled-by-setup"
# setup's only change to an Ollama it did not install: listen beyond loopback, the
# context length and one parallel request. Teardown removes it.
AMP_OLLAMA_DROPIN=/etc/systemd/system/ollama.service.d/amp.conf
AMP_OLLAMA_UNIT=/etc/systemd/system/ollama.service
# Where an Ollama setup installs goes, as Ollama's own installer does it.
AMP_OLLAMA_PREFIX=/usr/local
AMP_OLLAMA_HOME=/usr/share/ollama
# k3s's pod-network bridge (flannel's). It exists once k3s runs its first pod.
AMP_POD_BRIDGE=cni0
AMP_POD_BRIDGE_WAIT_SECONDS=180

AMP_UPSTREAM="${AMP_UPSTREAM:-}"

# "name, memory in MiB" of the first NVIDIA GPU, or nothing. On WSL2 nvidia-smi comes
# from the Windows driver, in /usr/lib/wsl/lib.
amp_nvidia_gpu() {
  local smi
  smi=$(command -v nvidia-smi || true)
  [ -z "$smi" ] && [ -x /usr/lib/wsl/lib/nvidia-smi ] && smi=/usr/lib/wsl/lib/nvidia-smi
  [ -n "$smi" ] || return 0
  "$smi" --query-gpu=name,memory.total --format=csv,noheader,nounits 2>/dev/null | head -n 1 || true
}

# The upstream: --upstream, else the last run's, else asked when a GPU is here, else mock.
# amp_upstream_choose <the --upstream flag, may be empty>
amp_upstream_choose() {
  local flag=$1 saved gpu answer
  saved=$(cat "$AMP_UPSTREAM_FILE" 2>/dev/null || true)
  gpu=$(amp_nvidia_gpu)
  if [ -n "$gpu" ]; then
    amp_info "NVIDIA GPU: $gpu MiB"
  else
    amp_info "no NVIDIA GPU (nvidia-smi): the mock model is the only upstream here"
  fi
  AMP_UPSTREAM=${flag:-$saved}
  if [ -z "$AMP_UPSTREAM" ]; then
    AMP_UPSTREAM=mock
    if [ -n "$gpu" ] && [ "$AMP_NON_INTERACTIVE" != 1 ] && [ -t 0 ]; then
      amp_info "With the GPU, Ollama on this machine can be the model upstream instead of the" \
        "mock model: coding agents and the RAG agent then run against $OLLAMA_MODEL, with no key." \
        "Setup installs Ollama if it is missing, pulls the model (about 14 GB), and makes" \
        "Ollama listen only on k3s's pod-network bridge (not on loopback any more; docs/limits.md)."
      read -r -p "    Model upstream, mock or ollama [mock]: " answer
      AMP_UPSTREAM=${answer:-mock}
    fi
  fi
  case $AMP_UPSTREAM in
    mock | ollama) ;;
    *) amp_die "unknown upstream '$AMP_UPSTREAM'; choose mock or ollama" ;;
  esac
  if [ "$AMP_UPSTREAM" = ollama ] && [ -z "$gpu" ]; then
    amp_die "the Ollama upstream needs an NVIDIA GPU, and nvidia-smi finds none" \
      "On WSL2 the GPU comes from the Windows NVIDIA driver (no Linux driver in WSL);" \
      "'nvidia-smi' must work in this distribution. Or run ./setup --upstream mock."
  fi
  if [ "$AMP_UPSTREAM" = ollama ]; then
    local vram=${gpu##*, }
    if [ "${vram%%[!0-9]*}" -lt "$OLLAMA_MIN_VRAM_MIB" ] 2>/dev/null; then
      amp_warn "$OLLAMA_MODEL with a ${OLLAMA_CONTEXT_LENGTH}-token context needs about 15 GB of GPU memory;" \
        "with $vram MiB Ollama runs part of it on the CPU, which is much slower"
    fi
  fi
  mkdir -p "$AMP_STATE_DIR"
  if [ "$saved" = "$AMP_UPSTREAM" ]; then
    amp_already "upstream $AMP_UPSTREAM"
  else
    printf '%s\n' "$AMP_UPSTREAM" >"$AMP_UPSTREAM_FILE"
    amp_did "upstream $AMP_UPSTREAM"
  fi
}

# The k3s node's InternalIP, the LAN-facing address Ollama must not answer on.
amp_node_address() {
  amp_kubectl get nodes --output jsonpath='{.items[0].status.addresses[?(@.type=="InternalIP")].address}' || true
}

# An IPv4 address as a number.
amp_ipv4_number() {
  local a b c d
  IFS=. read -r a b c d <<<"$1"
  echo $(((a << 24) + (b << 16) + (c << 8) + d))
}

# True when IPv4 address $1 lies in CIDR $2.
amp_ipv4_in() {
  local net=${2%/*} bits=${2#*/} mask
  mask=$(((0xffffffff << (32 - bits)) & 0xffffffff))
  [ $(($(amp_ipv4_number "$1") & mask)) = $(($(amp_ipv4_number "$net") & mask)) ]
}

# The host's address on k3s's pod-network bridge (cni0), which the node's pod CIDR must
# contain: the address pods reach the host at without leaving the pod network. cni0 is
# created with the first pod, so this waits for it (k3s's own pods come right after the
# node is Ready). No fallback to another address: without cni0 there is no Ollama upstream.
amp_pod_gateway() {
  command -v ip >/dev/null 2>&1 ||
    amp_die "the 'ip' command (iproute2) is missing; setup reads the pod-network bridge with it" \
      "On Debian or Ubuntu: sudo apt-get install -y iproute2"
  local cidr gateway=""
  cidr=$(amp_kubectl get nodes --output jsonpath='{.items[0].spec.podCIDR}' || true)
  case $cidr in
    [0-9]*.*/*) ;;
    *) amp_die "the k3s node has no IPv4 pod CIDR ('$cidr')" "Look: k3s kubectl get nodes -o yaml" ;;
  esac
  for _ in $(seq "$AMP_POD_BRIDGE_WAIT_SECONDS"); do
    gateway=$(ip -4 -o addr show dev "$AMP_POD_BRIDGE" 2>/dev/null | awk '{ split($4, a, "/"); print a[1]; exit }')
    [ -n "$gateway" ] && break
    sleep 1
  done
  [ -n "$gateway" ] ||
    amp_die "k3s's pod-network bridge $AMP_POD_BRIDGE has no IPv4 address after ${AMP_POD_BRIDGE_WAIT_SECONDS}s" \
      "Ollama listens only there, and nowhere else. It exists once a pod runs:" \
      "k3s kubectl get pods -n kube-system. A k3s without flannel (another CNI) has no $AMP_POD_BRIDGE;" \
      "the Ollama upstream needs k3s's default flannel network."
  amp_ipv4_in "$gateway" "$cidr" ||
    amp_die "$AMP_POD_BRIDGE's address $gateway is not in the node's pod CIDR $cidr" \
      "Look: ip addr show $AMP_POD_BRIDGE; k3s kubectl get nodes -o yaml"
  echo "$gateway"
}

# The address setup's drop-in binds Ollama to, or nothing.
amp_ollama_dropin_address() {
  sed -n 's/^Environment="OLLAMA_HOST=\(.*\):[0-9]*"$/\1/p' "$AMP_OLLAMA_DROPIN" 2>/dev/null | head -n 1 || true
}

# The Ollama version the client reports, e.g. 0.14.0, or nothing.
amp_ollama_version() {
  command -v ollama >/dev/null 2>&1 || return 0
  ollama --version 2>&1 | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | tail -n 1 || true
}

# True when version $1 is at least $2.
amp_version_at_least() {
  [ "$(printf '%s\n%s\n' "$2" "$1" | sort -V | head -n 1)" = "$2" ]
}

# Ollama as its own installer sets it up: the archive under /usr/local, a system user
# ollama, a systemd unit. Only when no Ollama is here.
amp_ollama_install() {
  if [ -z "$OLLAMA_SHA256" ]; then
    amp_die "Ollama is not installed, and its download is not pinned yet (OLLAMA_SHA256 in deploy/pins.env is empty)" \
      "Install Ollama $OLLAMA_MIN_VERSION or newer yourself (https://ollama.com/download/linux), then run ./setup again;" \
      "or pin the archive: download $OLLAMA_ASSET of $OLLAMA_VERSION, check it against the release's" \
      "sha256sum.txt, and put its SHA-256 into OLLAMA_SHA256."
  fi
  local scratch
  scratch=$(mktemp -d)
  amp_info "downloading Ollama $OLLAMA_VERSION (about 2 GB with its CUDA libraries)"
  amp_fetch "https://github.com/ollama/ollama/releases/download/$OLLAMA_VERSION/$OLLAMA_ASSET" \
    "$scratch/$OLLAMA_ASSET" "$OLLAMA_SHA256"
  case $OLLAMA_ASSET in
    *.tar.zst) amp_sudo tar --zstd -xf "$scratch/$OLLAMA_ASSET" -C "$AMP_OLLAMA_PREFIX" ;;
    *) amp_sudo tar -xzf "$scratch/$OLLAMA_ASSET" -C "$AMP_OLLAMA_PREFIX" ;;
  esac
  rm -rf "$scratch"
  if ! id ollama >/dev/null 2>&1; then
    amp_sudo useradd --system --shell /bin/false --user-group --create-home --home-dir "$AMP_OLLAMA_HOME" ollama
  fi
  local group
  for group in render video; do
    getent group "$group" >/dev/null && amp_sudo usermod -a -G "$group" ollama
  done
  amp_sudo tee "$AMP_OLLAMA_UNIT" >/dev/null <<EOF
# Installed by agent-microbox-platform's ./setup; ./teardown removes it.
[Unit]
Description=Ollama
After=network-online.target

[Service]
ExecStart=$AMP_OLLAMA_PREFIX/bin/ollama serve
User=ollama
Group=ollama
Restart=always
RestartSec=3
Environment="PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

[Install]
WantedBy=default.target
EOF
  touch "$AMP_OLLAMA_MARKER"
  amp_sudo systemctl daemon-reload
  amp_sudo systemctl enable ollama >/dev/null 2>&1
}

# The drop-in's content: what setup changes in Ollama's configuration. $1 is the gateway
# address of k3s's pod-network bridge.
amp_ollama_dropin() {
  cat <<EOF
# Written by agent-microbox-platform's ./setup (the Ollama upstream); ./teardown removes it.
# Ollama listens only on k3s's pod-network bridge ($AMP_POD_BRIDGE), where pods reach it and
# the LAN does not (docs/limits.md). That address exists only while k3s has set up its pod
# network, so at boot Ollama fails to bind until then: it starts after k3s and retries
# without a limit until the bridge is there.
[Unit]
After=k3s.service
StartLimitIntervalSec=0

[Service]
Restart=always
RestartSec=5
Environment="OLLAMA_HOST=$1:$OLLAMA_PORT"
Environment="OLLAMA_CONTEXT_LENGTH=$OLLAMA_CONTEXT_LENGTH"
Environment="OLLAMA_NUM_PARALLEL=$OLLAMA_NUM_PARALLEL"
EOF
}

# True when Ollama answers at the base URL $1.
amp_ollama_answers() {
  curl --fail --silent --max-time 5 --output /dev/null "$1/api/version"
}

# The manifest digest of the pulled model, from the model list of the Ollama at base URL
# $1; nothing if absent.
amp_ollama_model_digest() {
  curl --fail --silent --max-time 10 "$1/api/tags" |
    grep -oE "\"name\":\"$OLLAMA_MODEL\"[^}]*\"digest\":\"[0-9a-f]+\"" |
    grep -oE '[0-9a-f]{64}' | head -n 1 || true
}

# The target state for the chosen upstream, and the state values file for helmfile.
amp_upstream_configure() {
  if [ "$AMP_UPSTREAM" = mock ]; then
    amp_ollama_unconfigure
    printf 'upstream:\n  name: mock\n' >"$AMP_UPSTREAM_VALUES"
    amp_ok "the key proxy's upstream is the mock model (in the cluster)"
    return
  fi

  # Ollama itself.
  local version
  version=$(amp_ollama_version)
  if [ -z "$version" ]; then
    amp_ollama_install
    version=$(amp_ollama_version)
    amp_did "Ollama $version installed ($AMP_OLLAMA_PREFIX/bin/ollama, unit ollama); teardown uninstalls it"
  elif [ -e "$AMP_OLLAMA_MARKER" ]; then
    amp_already "Ollama $version installed by setup; teardown uninstalls it"
  else
    amp_already "Ollama $version was here before setup; teardown leaves it installed"
  fi
  amp_version_at_least "$version" "$OLLAMA_MIN_VERSION" ||
    amp_die "Ollama $version has no Anthropic Messages API; it needs $OLLAMA_MIN_VERSION or newer" \
      "Upgrade it (https://ollama.com/download/linux), then run ./setup again."
  amp_sudo systemctl cat ollama >/dev/null 2>&1 ||
    amp_die "Ollama has no systemd unit 'ollama', so setup cannot configure it" \
      "Setup configures Ollama through a drop-in for its unit, as Ollama's installer sets it up." \
      "Run it as the service 'ollama' (https://ollama.com/download/linux), then run ./setup again."

  # Its configuration: the drop-in, binding it to the pod-network bridge's gateway.
  local gateway wanted restart=0
  gateway=$(amp_pod_gateway)
  local url="http://$gateway:$OLLAMA_PORT"
  wanted=$(mktemp)
  amp_ollama_dropin "$gateway" >"$wanted"
  if amp_sudo cmp -s "$wanted" "$AMP_OLLAMA_DROPIN"; then
    amp_already "Ollama listens only on $gateway:$OLLAMA_PORT ($AMP_POD_BRIDGE), context $OLLAMA_CONTEXT_LENGTH tokens ($AMP_OLLAMA_DROPIN)"
  else
    amp_sudo install -D -m 0644 "$wanted" "$AMP_OLLAMA_DROPIN"
    amp_sudo systemctl daemon-reload
    restart=1
    amp_did "Ollama listens only on $gateway:$OLLAMA_PORT ($AMP_POD_BRIDGE), context $OLLAMA_CONTEXT_LENGTH tokens ($AMP_OLLAMA_DROPIN); teardown removes it"
    amp_info "Ollama no longer answers on loopback; for your own ollama commands:" \
      "  export OLLAMA_HOST=$gateway:$OLLAMA_PORT"
  fi
  rm -f "$wanted"
  if [ "$restart" = 1 ] || ! amp_sudo systemctl is-active --quiet ollama; then
    amp_sudo systemctl restart ollama
  fi
  local effective
  effective=$(amp_sudo systemctl show ollama --property=Environment --value)
  case " $effective " in
    *" OLLAMA_CONTEXT_LENGTH=$OLLAMA_CONTEXT_LENGTH "*) ;;
    *) amp_warn "another drop-in of the unit ollama overrides the context length (systemctl cat ollama):" \
      "agents may lose the start of long prompts" ;;
  esac

  # Reachable where the key proxy will call it, and not where the LAN could.
  for _ in $(seq 30); do amp_ollama_answers "$url" && break; sleep 1; done
  amp_ollama_answers "$url" ||
    amp_die "Ollama does not answer at $url, the pod-network bridge" \
      "Another drop-in may set OLLAMA_HOST: systemctl cat ollama" \
      "Look: sudo journalctl -u ollama"
  amp_ok "Ollama answers at $url, the pod-network bridge"
  local address
  address=$(amp_node_address)
  if [ -n "$address" ] && amp_ollama_answers "http://$address:$OLLAMA_PORT"; then
    amp_die "Ollama also answers at the node address $address:$OLLAMA_PORT, which the LAN can reach" \
      "Something else listens there, or another drop-in binds Ollama wider: systemctl cat ollama;" \
      "sudo ss -ltnp 'sport = :$OLLAMA_PORT'"
  fi
  if amp_ollama_answers "http://127.0.0.1:$OLLAMA_PORT"; then
    amp_warn "something answers on 127.0.0.1:$OLLAMA_PORT besides setup's Ollama (sudo ss -ltnp 'sport = :$OLLAMA_PORT')"
  fi
  amp_ok "Ollama does not answer at the node address ${address:-?} or on loopback"

  # The model.
  local digest
  digest=$(amp_ollama_model_digest "$url")
  if [ -n "$digest" ]; then
    if [ -e "$AMP_OLLAMA_MODEL_MARKER" ]; then
      amp_already "model $OLLAMA_MODEL pulled by setup; teardown removes it"
    else
      amp_already "model $OLLAMA_MODEL was here before setup; teardown leaves it"
    fi
  else
    amp_info "pulling $OLLAMA_MODEL (about 14 GB)"
    OLLAMA_HOST="$gateway:$OLLAMA_PORT" ollama pull "$OLLAMA_MODEL" ||
      amp_die "ollama pull $OLLAMA_MODEL failed" "Look: sudo journalctl -u ollama"
    touch "$AMP_OLLAMA_MODEL_MARKER"
    digest=$(amp_ollama_model_digest "$url")
    amp_did "model $OLLAMA_MODEL pulled; teardown removes it"
  fi
  if [ -z "$OLLAMA_MODEL_DIGEST" ]; then
    amp_warn "the model's digest is not pinned yet; pin the one pulled here in deploy/pins.env:" \
      "OLLAMA_MODEL_DIGEST=\"$digest\""
  elif [ "$digest" != "$OLLAMA_MODEL_DIGEST" ]; then
    amp_die "$OLLAMA_MODEL here is $digest, not the pinned $OLLAMA_MODEL_DIGEST" \
      "The tag moved, or another model has this name. 'ollama rm $OLLAMA_MODEL', then run ./setup again;" \
      "a new pin needs review in deploy/pins.env."
  fi

  cat >"$AMP_UPSTREAM_VALUES" <<EOF
upstream:
  name: ollama
  ollama:
    address: "$gateway"
    port: $OLLAMA_PORT
    model: "$OLLAMA_MODEL"
EOF
  amp_ok "the key proxy's upstream is Ollama at $url, the only address its NetworkPolicy lets it reach"
  amp_look "curl -s $url/api/ps   (what Ollama has loaded, and how much of it on the GPU)"
}

# Remove setup's drop-in and restart an Ollama that runs, so it is back to its own
# configuration. A no-op when there is no drop-in.
amp_ollama_unconfigure() {
  [ -e "$AMP_OLLAMA_DROPIN" ] || return 0
  amp_sudo rm -f "$AMP_OLLAMA_DROPIN"
  amp_sudo rmdir --ignore-fail-on-non-empty "$(dirname "$AMP_OLLAMA_DROPIN")"
  amp_sudo systemctl daemon-reload
  if amp_sudo systemctl is-active --quiet ollama; then
    amp_sudo systemctl restart ollama
  fi
  amp_did "Ollama is back to its own configuration (removed $AMP_OLLAMA_DROPIN)"
}

# One model call through the deployed chain, as a run's forwarder makes it: PII service
# (TokenReview of a forwarder token) -> key proxy -> Ollama. Replaces the mock's PII round
# trip, which needs the mock's echo. The full suite is the reference-machine test
# (docs/setup.md).
amp_ollama_smoke() {
  local scratch pf port status
  scratch=$(mktemp -d)
  # The token goes to curl in a file, never on a command line.
  {
    printf 'authorization: Bearer '
    amp_kubectl create token forwarder --namespace amp-runs --audience amp-pii-service --duration 10m
  } >"$scratch/headers"
  chmod 0600 "$scratch/headers"
  amp_kubectl port-forward --namespace amp svc/amp-pii-service :8080 >"$scratch/port-forward" 2>&1 &
  pf=$!
  port=""
  for _ in $(seq 50); do
    port=$(sed -n 's/^Forwarding from 127\.0\.0\.1:\([0-9]*\) .*/\1/p' "$scratch/port-forward" | head -n 1)
    [ -n "$port" ] && break
    sleep 0.2
  done
  if [ -z "$port" ]; then
    kill "$pf" 2>/dev/null || true
    amp_die "cannot port-forward to the PII service" "$(cat "$scratch/port-forward")"
  fi
  set +e
  status=$(curl --silent --show-error --max-time 600 --output "$AMP_STATE_DIR/ollama-smoke.json" \
    --write-out '%{http_code}' --header @"$scratch/headers" \
    --header 'x-run-id: setup-ollama-smoke' --header 'anthropic-version: 2023-06-01' \
    --header 'content-type: application/json' \
    --data "{\"model\": \"$OLLAMA_MODEL\", \"max_tokens\": 2048, \"messages\": [{\"role\": \"user\", \"content\": \"Answer in one word: what colour is the sky on a clear day?\"}]}" \
    "http://127.0.0.1:$port/v1/messages")
  set -e
  kill "$pf" 2>/dev/null || true
  wait "$pf" 2>/dev/null || true
  rm -rf "$scratch"
  if [ "$status" != 200 ] || ! grep -qE '"type": ?"message"' "$AMP_STATE_DIR/ollama-smoke.json"; then
    amp_die "the model call through PII service and key proxy to Ollama failed (HTTP $status)" \
      "Answer: $AMP_STATE_DIR/ollama-smoke.json" \
      "Look: KUBECONFIG=$AMP_KUBECONFIG k3s kubectl logs --namespace amp deploy/amp-key-proxy"
  fi
  amp_ok "a model call through PII service and key proxy reached Ollama ($OLLAMA_MODEL) and came back"
  amp_look "the answer: $AMP_STATE_DIR/ollama-smoke.json" \
    "the conformance suite against Ollama: docs/setup.md, The Ollama option"
}

# Teardown: the drop-in, and Ollama and the model where setup installed or pulled them.
amp_ollama_teardown() {
  if [ -e "$AMP_OLLAMA_MODEL_MARKER" ]; then
    # Before the cluster goes: Ollama listens on the pod-network bridge, which goes with k3s.
    local bound
    bound=$(amp_ollama_dropin_address)
    if command -v ollama >/dev/null 2>&1 && [ -n "$bound" ] &&
      amp_ollama_answers "http://$bound:$OLLAMA_PORT" &&
      [ -n "$(amp_ollama_model_digest "http://$bound:$OLLAMA_PORT")" ]; then
      OLLAMA_HOST="$bound:$OLLAMA_PORT" ollama rm "$OLLAMA_MODEL" >/dev/null
      amp_did "model $OLLAMA_MODEL removed (setup pulled it)"
    else
      amp_warn "setup pulled $OLLAMA_MODEL, but Ollama does not answer to remove it: 'ollama rm $OLLAMA_MODEL'"
    fi
    rm -f "$AMP_OLLAMA_MODEL_MARKER"
  fi
  if [ -e "$AMP_OLLAMA_MARKER" ]; then
    AMP_OLLAMA_WAS_OURS=1
    amp_sudo systemctl disable --now ollama >/dev/null 2>&1 || true
    amp_sudo rm -rf "$AMP_OLLAMA_UNIT" "$(dirname "$AMP_OLLAMA_DROPIN")" \
      "$AMP_OLLAMA_PREFIX/bin/ollama" "$AMP_OLLAMA_PREFIX/lib/ollama"
    amp_sudo systemctl daemon-reload
    if id ollama >/dev/null 2>&1; then
      amp_sudo userdel ollama
      amp_sudo groupdel ollama 2>/dev/null || true
    fi
    amp_sudo rm -rf "$AMP_OLLAMA_HOME"
    rm -f "$AMP_OLLAMA_MARKER"
    amp_did "Ollama uninstalled (setup installed it), with its models"
  elif [ -e "$AMP_OLLAMA_DROPIN" ]; then
    amp_ollama_unconfigure
  else
    amp_already "nothing of setup's in Ollama"
  fi
}

# What teardown checks is gone, one path per line: the drop-in, and all of Ollama when
# setup had installed it.
AMP_OLLAMA_WAS_OURS=0
amp_ollama_left() {
  local path paths=("$AMP_OLLAMA_DROPIN")
  [ "$AMP_OLLAMA_WAS_OURS" = 1 ] &&
    paths+=("$AMP_OLLAMA_UNIT" "$AMP_OLLAMA_PREFIX/bin/ollama" "$AMP_OLLAMA_PREFIX/lib/ollama" "$AMP_OLLAMA_HOME")
  for path in "${paths[@]}"; do
    [ -e "$path" ] && echo "$path"
  done
  return 0
}
