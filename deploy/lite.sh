# shellcheck shell=bash
# Lite mode's container backend on this machine (ADR-0003, docs/container-backend.md):
# the Worker in workers/sandbox under `wrangler dev`, with Docker. Sourced by ./setup and
# ./teardown after deploy/lib.sh.
#
# The Worker listens on k3s's cni0 bridge address, which only pods (and this machine)
# reach; the sandbox service's NetworkPolicy allows exactly that address and port. Its
# model handler plays a run's forwarder (ADR-0014): every sandbox model call goes to the
# PII service in the cluster, at its Service's ClusterIP, and from there through the key
# proxy to its upstream (the mock model, or Ollama), as in full mode. The Worker holds no
# model credential. It holds two tokens, which ./setup generates once and keeps in cluster
# Secrets: API_TOKEN (amp/amp-sandbox-worker-token), which the sandbox service sends it,
# and PII_SERVICE_TOKEN (amp/amp-pii-worker-token), which it sends the PII service. They
# reach wrangler in an env file only this user can read, never on a command line.
#
# wrangler dev starts through deploy/lite-sidecar-guard.sh, which keeps every sandbox off its
# egress sidecar's control port and off other sandboxes' egress ports (ADR-0016).

# shellcheck source=deploy/lite-firewall.sh
. "$AMP_ROOT/deploy/lite-firewall.sh"

AMP_LITE_DIR="$AMP_STATE_DIR/lite"
AMP_LITE_WORKER_DIR="$AMP_ROOT/workers/sandbox"
AMP_LITE_WORKER_PORT=8787
# Starts wrangler dev with the guard of its egress sidecars next to it.
AMP_LITE_GUARD="$AMP_ROOT/deploy/lite-sidecar-guard.sh"
# The docker program the guard gives wrangler dev: no extra privileges for sandboxes.
AMP_LITE_DOCKER="$AMP_ROOT/deploy/lite-docker.sh"
# The Worker's secrets for wrangler dev (--env-file), mode 0600.
AMP_LITE_ENV_FILE="$AMP_LITE_DIR/worker.env"
AMP_LITE_API_TOKEN_SECRET=amp-sandbox-worker-token
AMP_LITE_PII_TOKEN_SECRET=amp-pii-worker-token
# What ./setup generates: 32 random bytes in hex (deploy/check-no-real-key.sh knows the shape).
AMP_LITE_TOKEN_SHAPE='^amp-lite-[0-9a-f]{64}$'
# The PII service as the Worker reaches it: its Service's ClusterIP, from the node.
AMP_LITE_PII_SERVICE=amp-pii-service
AMP_LITE_PII_PORT=8080
# The mock model's container of lite mode before #27, which sent the sandboxes' model calls
# past the PII service and the key proxy. Only removed now, should an older setup have left it.
AMP_LITE_MODEL_CONTAINER=amp-lite-model

# The address pods reach this machine at: k3s's cni0 bridge (flannel creates it with the
# first pod).
amp_lite_worker_address() {
  local address
  address=$(ip -4 -o addr show dev cni0 2>/dev/null | awk '{ split($4, a, "/"); print a[1]; exit }')
  [ -n "$address" ] || amp_die "k3s's cni0 bridge has no address yet" \
    "Look: ip addr show cni0, and KUBECONFIG=$AMP_KUBECONFIG k3s kubectl get pods --all-namespaces"
  printf '%s\n' "$address"
}

amp_lite_tools() {
  local node
  { command -v node >/dev/null 2>&1 && command -v npm >/dev/null 2>&1; } ||
    amp_die "lite mode needs Node.js 22 with npm (wrangler dev runs the container backend)" \
      "Install it from https://nodejs.org/ or your distribution, then run ./setup again."
  node=$(node --version)
  case $node in
    v22.*) ;;
    *) amp_die "lite mode needs Node.js 22, this is $node" "Install Node.js 22, then run ./setup again." ;;
  esac
}

# The Worker's pinned packages, installed from its package-lock.json.
amp_lite_packages() {
  local want
  want=$(sha256sum "$AMP_LITE_WORKER_DIR/package-lock.json" | cut -c1-16)
  if [ -x "$AMP_LITE_WORKER_DIR/node_modules/.bin/wrangler" ] &&
    [ "$(cat "$AMP_LITE_DIR/npm-ci" 2>/dev/null)" = "$want" ]; then
    amp_already "the Worker's packages (wrangler, pinned in workers/sandbox/package-lock.json)"
    return
  fi
  mkdir -p "$AMP_LITE_DIR"
  (cd "$AMP_LITE_WORKER_DIR" && npm ci --no-audit --no-fund >"$AMP_LITE_DIR/npm-ci.log" 2>&1) ||
    amp_die "npm ci in workers/sandbox failed" "Look: $AMP_LITE_DIR/npm-ci.log"
  printf '%s\n' "$want" >"$AMP_LITE_DIR/npm-ci"
  amp_did "the Worker's packages installed (npm ci in workers/sandbox)"
}

# The toolchain bundles that the sandbox image is built with, by digest: every image of
# agent-microbox's that the Dockerfile names.
amp_lite_toolchain_images() {
  grep -oE 'ghcr\.io/pmkdev/microbox-toolchain-[^[:space:]]+' "$AMP_LITE_WORKER_DIR/container/Dockerfile" | sort -u
}

# Check their signatures before wrangler builds the image, as microbox does before a box in full
# mode: signed keyless by agent-microbox's image workflow on its main. Docker takes exactly the
# bytes of a digest, so what was checked once stays checked (ADR-0021).
amp_lite_toolchains() {
  local images image scratch try want
  local identity=https://github.com/pmkDev/agent-microbox/.github/workflows/images.yml@refs/heads/main
  local issuer=https://token.actions.githubusercontent.com
  local cosign="$AMP_TOOLS_DIR/bin/cosign" checked="$AMP_LITE_DIR/toolchains-verified"
  images=$(amp_lite_toolchain_images) || amp_die "workers/sandbox/container/Dockerfile names no toolchains"
  # With another cosign they are checked again: it may be raised for a flaw in its check. With
  # another signer too.
  want="cosign $COSIGN_SHA256 $identity $issuer"$'\n'"$images"
  if [ "$(cat "$checked" 2>/dev/null)" = "$want" ]; then
    amp_already "the signatures of the sandbox image's toolchains"
    return
  fi
  if ! printf '%s  %s\n' "$COSIGN_SHA256" "$cosign" | sha256sum --check --status 2>/dev/null; then
    scratch=$(mktemp -d)
    amp_fetch "https://github.com/sigstore/cosign/releases/download/$COSIGN_VERSION/cosign-linux-amd64" \
      "$scratch/cosign" "$COSIGN_SHA256"
    install -D -m 0755 "$scratch/cosign" "$cosign"
    rm -rf "$scratch"
  fi
  mkdir -p "$AMP_LITE_DIR"
  while IFS= read -r image; do
    # The registry or Sigstore can be out for a moment; a wrong signature stays wrong.
    for try in 1 2 3; do
      TUF_ROOT="$AMP_LITE_DIR/sigstore" "$cosign" verify \
        --certificate-identity "$identity" --certificate-oidc-issuer "$issuer" \
        "$image" </dev/null >"$AMP_LITE_DIR/cosign.log" 2>&1 && continue 2
      [ "$try" = 3 ] || sleep "${AMP_LITE_COSIGN_PAUSE_S:-10}"
    done
    amp_die "the signature of $image could not be verified" "Look: $AMP_LITE_DIR/cosign.log"
  done <<<"$images"
  printf '%s\n' "$want" >"$checked"
  amp_did "the signatures of the sandbox image's toolchains checked (cosign $COSIGN_VERSION)"
}

# Remove the mock model's container an older lite mode ran outside k3s, if it is there.
amp_lite_legacy_model_down() {
  docker inspect "$AMP_LITE_MODEL_CONTAINER" >/dev/null 2>&1 || return 1
  docker rm --force "$AMP_LITE_MODEL_CONTAINER" >/dev/null
}

# A new token: 32 random bytes in hex. The value only passes through a pipe and this
# shell's memory, never a command's arguments.
amp_lite_new_token() {
  printf 'amp-lite-%s\n' "$(od -An -vtx1 -N32 /dev/urandom | tr -d ' \n')"
}

# The token in Secret amp/<name>, or nothing.
amp_lite_secret_token() {
  amp_kubectl get secret --namespace amp "$1" --output jsonpath='{.data.token}' 2>/dev/null |
    base64 -d 2>/dev/null || true
}

# The Worker's two tokens, generated once and kept in the cluster: a Secret that is missing
# or holds anything else (the dummy of lite mode before #27) gets a new one.
amp_lite_tokens() {
  local name what current
  for name in "$AMP_LITE_API_TOKEN_SECRET" "$AMP_LITE_PII_TOKEN_SECRET"; do
    what="the sandbox service's token for the Worker"
    [ "$name" = "$AMP_LITE_PII_TOKEN_SECRET" ] && what="the Worker's token for the PII service"
    current=$(amp_lite_secret_token "$name")
    if [[ $current =~ $AMP_LITE_TOKEN_SHAPE ]]; then
      amp_already "Secret amp/$name ($what, generated by setup)"
    else
      # On stdin, never on a command line (amp_secret_apply).
      amp_secret_apply amp "$name" token "$(amp_lite_new_token)"
      amp_did "Secret amp/$name ($what): a new random token, kept in the cluster and $AMP_LITE_ENV_FILE"
    fi
  done
}

# A SHA-256 prefix of both tokens, for the pods that hold one (a new token restarts them).
amp_lite_token_digest() {
  { amp_lite_secret_token "$AMP_LITE_API_TOKEN_SECRET"; echo; amp_lite_secret_token "$AMP_LITE_PII_TOKEN_SECRET"; } |
    sha256sum | cut -c1-16
}

# The env file wrangler dev reads the Worker's secrets from: created with mode 0600 in the
# state directory, rewritten only when a token changed.
amp_lite_env_file() {
  local api pii wanted
  api=$(amp_lite_secret_token "$AMP_LITE_API_TOKEN_SECRET")
  pii=$(amp_lite_secret_token "$AMP_LITE_PII_TOKEN_SECRET")
  if ! [[ $api =~ $AMP_LITE_TOKEN_SHAPE && $pii =~ $AMP_LITE_TOKEN_SHAPE ]]; then
    amp_die "the Worker's tokens are not in the cluster" \
      "Look: KUBECONFIG=$AMP_KUBECONFIG k3s kubectl get secrets --namespace amp"
  fi
  mkdir -p "$AMP_LITE_DIR"
  wanted=$(umask 077 && mktemp "$AMP_LITE_DIR/worker.env.XXXXXX")
  printf 'API_TOKEN=%s\nPII_SERVICE_TOKEN=%s\n' "$api" "$pii" >"$wanted"
  if cmp -s "$wanted" "$AMP_LITE_ENV_FILE" && [ "$(stat -c %a "$AMP_LITE_ENV_FILE")" = 600 ]; then
    rm -f "$wanted"
    amp_already "the Worker's secrets in $AMP_LITE_ENV_FILE (mode 0600)"
  else
    mv -f "$wanted" "$AMP_LITE_ENV_FILE"
    amp_did "the Worker's secrets in $AMP_LITE_ENV_FILE (mode 0600; wrangler dev reads them from there)"
  fi
}

# The PII service's URL as the Worker reaches it from the node: its ClusterIP.
amp_lite_pii_url() {
  local ip
  ip=$(amp_kubectl get service --namespace amp "$AMP_LITE_PII_SERVICE" --output jsonpath='{.spec.clusterIP}' 2>/dev/null || true)
  [[ $ip =~ ^[0-9]+(\.[0-9]+){3}$ ]] ||
    amp_die "the PII service has no IPv4 ClusterIP ('$ip'); the Worker sends model calls there" \
      "Look: KUBECONFIG=$AMP_KUBECONFIG k3s kubectl get service --namespace amp $AMP_LITE_PII_SERVICE"
  printf 'http://%s:%s\n' "$ip" "$AMP_LITE_PII_PORT"
}

# wrangler dev's arguments, one per line: no secret among them (they are in the env file).
amp_lite_wrangler_args() {
  local address=$1 pii_url=$2
  printf '%s\n' dev --ip "$address" --port "$AMP_LITE_WORKER_PORT" --persist-to "$AMP_LITE_DIR/persist" \
    --env-file "$AMP_LITE_ENV_FILE" --var "MODEL_UPSTREAM:$pii_url"
}

# What the running Worker was started with; a different one restarts it.
amp_lite_fingerprint() {
  local address=$1 pii_url=$2
  {
    amp_lite_wrangler_args "$address" "$pii_url"
    sha256sum "$AMP_LITE_ENV_FILE" 2>/dev/null | cut -c1-64
    sha256sum <"$AMP_LITE_GUARD"
    sha256sum <"$AMP_LITE_DOCKER"
    git -C "$AMP_ROOT" ls-files -z --cached --others --exclude-standard -- workers/sandbox |
      sort -z | xargs -0 sha256sum
  } | sha256sum | cut -c1-16
}

amp_lite_worker_healthy() {
  local address=$1
  curl --silent --fail --max-time 5 "http://$address:$AMP_LITE_WORKER_PORT/healthz" >/dev/null 2>&1
}

amp_lite_worker_pid() {
  local pid
  pid=$(cat "$AMP_LITE_DIR/wrangler.pid" 2>/dev/null || true)
  [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null && printf '%s\n' "$pid"
}

# The sidecar guard runs, in wrangler's process group ($1).
amp_lite_guard_runs() { pgrep --pgroup "$1" --full "$AMP_LITE_GUARD" >/dev/null 2>&1; }

# wrangler dev in the background, in its own process group, logging to the state directory.
# amp_lite_worker <cni0 address> <the PII service's URL>
amp_lite_worker() {
  local address=$1 pii_url=$2 fingerprint pid args
  # Fail closed: no sandbox runs without the host firewall.
  amp_lite_fw_present || amp_die "lite mode's host firewall is not in place; the Worker does not start" \
    "Run ./setup again, or look: sudo iptables -S | grep $AMP_LITE_FW_TAG"
  fingerprint=$(amp_lite_fingerprint "$address" "$pii_url")
  if pid=$(amp_lite_worker_pid) && [ "$(cat "$AMP_LITE_DIR/wrangler.fingerprint" 2>/dev/null)" = "$fingerprint" ] &&
    amp_lite_guard_runs "$pid" && amp_lite_worker_healthy "$address"; then
    amp_already "the container backend's Worker under wrangler dev on $address:$AMP_LITE_WORKER_PORT"
    return
  fi
  amp_lite_worker_stop || true # returns 1 when none ran: not an error here
  mkdir -p "$AMP_LITE_DIR"
  mapfile -t args < <(amp_lite_wrangler_args "$address" "$pii_url")
  # wrangler dev is the background job itself, not a `cd && ...` list: a list would run in
  # a forked shell that keeps ./setup's stdout open (a pipe like `./setup | tee` never
  # ends) and $! would be that shell, outside wrangler's own process group. env, setsid and
  # the guard's script exec in place, so $! is wrangler's pid. No proxy: the Worker's one
  # upstream is the PII service in the cluster, and a model call must not leave this machine
  # on another path.
  (
    cd "$AMP_LITE_WORKER_DIR" || exit 1
    env -u HTTPS_PROXY -u https_proxy -u HTTP_PROXY -u http_proxy -u ALL_PROXY -u all_proxy \
      WRANGLER_SEND_METRICS=false CI=true setsid "$AMP_LITE_GUARD" ./node_modules/.bin/wrangler "${args[@]}" \
      </dev/null >"$AMP_LITE_DIR/wrangler.log" 2>&1 &
    printf '%s\n' "$!" >"$AMP_LITE_DIR/wrangler.pid"
  )
  # The first start builds the sandbox image and pulls the egress sidecar.
  for _ in $(seq 300); do
    amp_lite_worker_healthy "$address" && break
    pid=$(amp_lite_worker_pid || true)
    [ -n "$pid" ] || amp_die "wrangler dev exited" "Look: $AMP_LITE_DIR/wrangler.log"
    sleep 2
  done
  amp_lite_worker_healthy "$address" ||
    amp_die "the Worker did not answer on $address:$AMP_LITE_WORKER_PORT" "Look: $AMP_LITE_DIR/wrangler.log"
  printf '%s\n' "$fingerprint" >"$AMP_LITE_DIR/wrangler.fingerprint"
  amp_did "the container backend's Worker under wrangler dev on $address:$AMP_LITE_WORKER_PORT, model calls to the PII service at $pii_url"
}

# Stop wrangler dev (it removes its own containers) and its guard; report whether it ran.
amp_lite_worker_stop() {
  local pid
  pid=$(amp_lite_worker_pid || true)
  [ -n "$pid" ] || return 1
  kill -INT -- "-$pid" 2>/dev/null || true
  for _ in $(seq 30); do kill -0 "$pid" 2>/dev/null || break; sleep 1; done
  kill -KILL -- "-$pid" 2>/dev/null || true
  rm -f "$AMP_LITE_DIR/wrangler.pid"
  return 0
}

# Everything lite mode started on this machine, for ./teardown.
amp_lite_down() {
  local stopped=0 left
  amp_lite_worker_stop && stopped=1
  amp_lite_legacy_model_down && stopped=1
  # Sandbox containers and egress sidecars wrangler dev left behind (it labels them).
  # wrangler dev may still be removing some of them, so Docker can answer "No such
  # container" or "removal ... already in progress": not errors here. What counts is
  # that Docker lists none of them in the end.
  left=$(docker ps --all --quiet --filter "name=-amp-sandbox-RunSandbox-" 2>/dev/null || true)
  if [ -n "$left" ]; then
    # shellcheck disable=SC2086 # one id per word
    docker rm --force $left >/dev/null 2>&1 || true
    stopped=1
    for _ in $(seq 60); do
      [ -z "$(docker ps --all --quiet --filter "name=-amp-sandbox-RunSandbox-" 2>/dev/null)" ] && break
      sleep 1
    done
    left=$(docker ps --all --quiet --filter "name=-amp-sandbox-RunSandbox-" 2>/dev/null || true)
    [ -z "$left" ] || amp_die "Docker still lists lite mode's sandbox containers after 60 s: ${left//$'\n'/ }" \
      "Look: docker ps --all --filter name=-amp-sandbox-RunSandbox-"
  fi
  if [ "$stopped" = 1 ]; then
    amp_did "the container backend's Worker and its sandboxes stopped"
  else
    amp_already "no container backend Worker running"
  fi
}
