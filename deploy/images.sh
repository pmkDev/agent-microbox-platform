# shellcheck shell=bash
# Building AMP's images with docker and importing them into k3s, sourced by ./setup.
# Needs deploy/lib.sh.

# How many images build at the same time: enough for the slow Rust, Go and Python builds to
# overlap, and moderate for lite mode's minimum machine (6 cores, 24 GB).
# shellcheck disable=SC2034 # for ./setup, which sources this
AMP_PARALLEL_BUILDS=4

# amp_import_image <ref> <where it came from>: from docker into k3s, without a registry.
amp_import_image() {
  docker save "$1" | amp_sudo k3s ctr --namespace k8s.io images import - >/dev/null ||
    amp_die "cannot import $1 into k3s"
  amp_did "$1 imported into k3s ($2)"
}

# The builds that run, process ID -> image name.
declare -A AMP_BUILDS=()

# Stops every running build: docker cancels a build when its client is told to stop.
amp_stop_builds() {
  [ "${#AMP_BUILDS[@]}" -gt 0 ] || return 0
  kill "${!AMP_BUILDS[@]}" 2>/dev/null || true
  wait "${!AMP_BUILDS[@]}" 2>/dev/null || true
  AMP_BUILDS=()
}

# The process ID of a build that has ended, or nothing.
amp_finished_build() {
  local pid
  for pid in "${!AMP_BUILDS[@]}"; do
    if ! kill -0 "$pid" 2>/dev/null; then
      echo "$pid"
      return
    fi
  done
}

# The network of the build steps. Lite mode's host firewall (deploy/lite-firewall.sh) closes
# every private address to Docker's default bridge, also to a build step, and so the DNS server
# of many machines. Docker's builder offers no other network than the machine's own; build steps
# get it only while that firewall is in place, whichever mode is being set up.
amp_build_network() {
  if amp_sudo iptables -w 10 -S AMP-LITE-FORWARD >/dev/null 2>&1; then echo host; else echo default; fi
}

# amp_build_images <how many at once> "<name> <dockerfile> <ref>"...: builds the images in
# parallel and imports each into k3s when it is built. The first build that fails stops
# the others and setup, with its image's name and the end of its log.
amp_build_images() {
  local limit=$1 name dockerfile ref pid status log network=default
  shift
  [ $# = 0 ] || network=$(amp_build_network)
  local -A refs=() started=()
  # Also when setup is interrupted or an import fails.
  trap amp_stop_builds EXIT
  while [ $# -gt 0 ] || [ "${#AMP_BUILDS[@]}" -gt 0 ]; do
    if [ $# -gt 0 ] && [ "${#AMP_BUILDS[@]}" -lt "$limit" ]; then
      read -r name dockerfile ref <<<"$1"
      shift
      amp_info "building $ref (the first build downloads base images, crates and wheels)"
      # Before the build, so that teardown finds the image however setup ends.
      amp_record_image "$ref"
      docker build --provenance=false --sbom=false --network "$network" --file "$AMP_ROOT/$dockerfile" --tag "$ref" \
        "$AMP_ROOT" >"$AMP_STATE_DIR/build-$name.log" 2>&1 &
      AMP_BUILDS[$!]=$name
      refs[$name]=$ref started[$name]=$SECONDS
      continue
    fi
    # Not `wait -n`: bash 5.2 forgets a build that ended before the call.
    pid=$(amp_finished_build)
    if [ -z "$pid" ]; then
      sleep 0.2
      continue
    fi
    status=0
    wait "$pid" || status=$?
    name=${AMP_BUILDS[$pid]}
    unset "AMP_BUILDS[$pid]"
    if [ "$status" != 0 ]; then
      amp_stop_builds
      log="$AMP_STATE_DIR/build-$name.log"
      tail -n 40 "$log" >&2
      amp_die "the image $name did not build (above: the end of its log)" "Look: $log"
    fi
    amp_import_image "${refs[$name]}" "built in $((SECONDS - started[$name])) s"
  done
  trap - EXIT
}
