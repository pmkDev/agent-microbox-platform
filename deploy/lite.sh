# shellcheck shell=bash
# Lite mode's container backend on this machine (ADR-0003, docs/container-backend.md):
# the Worker in workers/sandbox under `wrangler dev`, with Docker, and its model upstream,
# the mock model, as a Docker container on loopback. Sourced by ./setup and ./teardown
# after deploy/lib.sh.
#
# The Worker listens on k3s's cni0 bridge address, which only pods (and this machine)
# reach; the sandbox service's NetworkPolicy allows exactly that address and port. Its
# API token and its model credential are dummies (ADR-0006): the token is also the
# Secret amp/amp-sandbox-worker-token, the credential exists only on wrangler's command
# line and never in the cluster.

# shellcheck source=deploy/lite-firewall.sh
. "$AMP_ROOT/deploy/lite-firewall.sh"

AMP_LITE_DIR="$AMP_STATE_DIR/lite"
AMP_LITE_WORKER_DIR="$AMP_ROOT/workers/sandbox"
AMP_LITE_WORKER_PORT=8787
AMP_LITE_MODEL_PORT=18080
AMP_LITE_MODEL_CONTAINER=amp-lite-model
AMP_LITE_WORKER_TOKEN="dummy-worker-token-0000"
AMP_LITE_MODEL_CREDENTIAL="dummy-worker-credential-0000"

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

# The mock model the Worker's model handler forwards to, on loopback only.
amp_lite_model() {
  local image=$1 running
  running=$(docker inspect --format '{{.State.Running}} {{.Config.Image}}' "$AMP_LITE_MODEL_CONTAINER" 2>/dev/null || true)
  if [ "$running" = "true $image" ]; then
    amp_already "the Worker's model upstream: $image on 127.0.0.1:$AMP_LITE_MODEL_PORT"
    return
  fi
  docker rm --force "$AMP_LITE_MODEL_CONTAINER" >/dev/null 2>&1 || true
  docker run --detach --name "$AMP_LITE_MODEL_CONTAINER" --restart unless-stopped \
    --label app.kubernetes.io/part-of=amp --read-only --tmpfs /tmp --cap-drop ALL \
    --security-opt no-new-privileges --publish "127.0.0.1:$AMP_LITE_MODEL_PORT:8080" \
    "$image" >/dev/null
  amp_did "the Worker's model upstream: $image on 127.0.0.1:$AMP_LITE_MODEL_PORT"
}

# What the running Worker was started with; a different one restarts it.
amp_lite_fingerprint() {
  local address=$1
  {
    printf '%s %s\n' "$address" "$AMP_LITE_WORKER_PORT"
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

# wrangler dev in the background, in its own process group, logging to the state directory.
amp_lite_worker() {
  local address=$1 fingerprint pid
  # Fail closed: no sandbox runs without the host firewall.
  amp_lite_fw_present || amp_die "lite mode's host firewall is not in place; the Worker does not start" \
    "Run ./setup again, or look: sudo iptables -S | grep $AMP_LITE_FW_TAG"
  fingerprint=$(amp_lite_fingerprint "$address")
  if amp_lite_worker_pid >/dev/null && [ "$(cat "$AMP_LITE_DIR/wrangler.fingerprint" 2>/dev/null)" = "$fingerprint" ] &&
    amp_lite_worker_healthy "$address"; then
    amp_already "the container backend's Worker under wrangler dev on $address:$AMP_LITE_WORKER_PORT"
    return
  fi
  amp_lite_worker_stop || true # returns 1 when none ran: not an error here
  mkdir -p "$AMP_LITE_DIR"
  # wrangler dev is the background job itself, not a `cd && ...` list: a list would run in
  # a forked shell that keeps ./setup's stdout open (a pipe like `./setup | tee` never
  # ends) and $! would be that shell, outside wrangler's own process group.
  (
    cd "$AMP_LITE_WORKER_DIR" || exit 1
    WRANGLER_SEND_METRICS=false CI=true setsid ./node_modules/.bin/wrangler dev \
      --ip "$address" --port "$AMP_LITE_WORKER_PORT" --persist-to "$AMP_LITE_DIR/persist" \
      --var "API_TOKEN:$AMP_LITE_WORKER_TOKEN" --var "MODEL_CREDENTIAL:$AMP_LITE_MODEL_CREDENTIAL" \
      --var "MODEL_UPSTREAM:http://127.0.0.1:$AMP_LITE_MODEL_PORT" \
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
  amp_did "the container backend's Worker under wrangler dev on $address:$AMP_LITE_WORKER_PORT"
}

# Stop wrangler dev (it removes its own containers) and report whether it ran.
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
  if docker inspect "$AMP_LITE_MODEL_CONTAINER" >/dev/null 2>&1; then
    docker rm --force "$AMP_LITE_MODEL_CONTAINER" >/dev/null
    stopped=1
  fi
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
    amp_did "the container backend's Worker, its sandboxes and its model upstream stopped"
  else
    amp_already "no container backend Worker running"
  fi
}
