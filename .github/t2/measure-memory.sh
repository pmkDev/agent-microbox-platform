#!/usr/bin/env bash
# Temporary (issue 197): measures ./setup's memory use on a GitHub-hosted runner.
# Called from free-disk-space.sh on this branch only; removed again before review.
set -uo pipefail
root=$(cd "$(dirname "$0")/../.." && pwd)
cd "$root" || exit 1
export AMP_STATE_DIR=${AMP_STATE_DIR:-$root/../amp-state}
samples=$(mktemp) phase_file=$(mktemp)

say() { echo "MEM| $*"; }
field() { awk -v f="$1:" '$1 == f { print $2 }' /proc/meminfo; }

# 8 GB machine: what WSL2 gives a 16 GB PC by default (half), with swap of a quarter.
reserve_gb=0
combos="lite:off lite:on full:off full:on"
if [ "${GITHUB_WORKFLOW:-}" = t2-setup ]; then
  reserve_gb=8
  sudo swapoff -a
  sudo fallocate -l 4G /swap-amp && sudo chmod 600 /swap-amp && sudo mkswap /swap-amp >/dev/null && sudo swapon /swap-amp
  sudo sysctl -w vm.nr_hugepages=$((reserve_gb * 512))
fi

test -e /dev/kvm && sudo chmod 666 /dev/kvm
want_node=$(cat workers/sandbox/.node-version)
if [ "$(node --version 2>/dev/null)" != "v${want_node#v}" ]; then
  mkdir -p /tmp/node
  curl -fsSL "https://nodejs.org/dist/v${want_node#v}/node-v${want_node#v}-linux-x64.tar.gz" | tar -xz -C /tmp/node --strip-components=1
  export PATH=/tmp/node/bin:$PATH
fi

say "kernel $(uname -r), $(nproc) cores, MemTotal $(field MemTotal) kB, MemAvailable $(field MemAvailable) kB, SwapTotal $(field SwapTotal) kB"
say "reserved as huge pages: $(field HugePages_Total) x 2 MiB; node $(node --version); commit $(git rev-parse --short HEAD)"

(
  while true; do
    awk -v p="$(cat "$phase_file")" -v t="$(date +%s)" '
      /^(MemTotal|MemAvailable|SwapTotal|SwapFree|HugePages_Total):/ { v[$1] = $2 }
      END { printf "%d %s %d %d\n", t, p,
        (v["MemTotal:"] - v["MemAvailable:"] - v["HugePages_Total:"] * 2048) / 1024,
        (v["SwapTotal:"] - v["SwapFree:"]) / 1024 }' /proc/meminfo >>"$samples"
    sleep 0.5
  done
) &
sampler=$!
trap 'kill $sampler 2>/dev/null' EXIT

phase() { echo "$1" >"$phase_file"; }
report() { # <phase>
  awk -v p="$1" '$2 == p { n++; s += $3; if ($3 > u) u = $3; if ($4 > w) w = $4 }
    END { if (n) printf "MEM| %-22s peak %5d MiB, mean %5d MiB, peak swap %5d MiB, %d samples\n", p, u, s / n, w, n }' "$samples"
}
cluster() {
  export KUBECONFIG="$AMP_STATE_DIR/kubeconfig"
  [ -s "$KUBECONFIG" ] || return 0
  timeout 60 k3s kubectl top pods --all-namespaces 2>&1 | sed 's/^/MEM|   /'
  timeout 60 k3s kubectl top nodes 2>&1 | sed 's/^/MEM|   /'
  timeout 60 k3s kubectl get pods --all-namespaces 2>&1 | sed 's/^/MEM|   /'
}
failures() {
  export KUBECONFIG="$AMP_STATE_DIR/kubeconfig"
  sudo dmesg | grep -iE 'out of memory|oom-kill|oom_reaper|Killed process' | tail -n 15 | sed 's/^/MEM|   dmesg: /'
  [ -s "$KUBECONFIG" ] || return 0
  timeout 60 k3s kubectl get events --all-namespaces --field-selector type=Warning 2>&1 | tail -n 25 | sed 's/^/MEM|   event: /'
}

one_run() { # <mode>
  local mode=$1 tag port="" forward base workspace=/tmp/amp-measure-workspace status
  export KUBECONFIG="$AMP_STATE_DIR/kubeconfig"
  tag=$(docker image ls --format '{{.Tag}}' localhost/amp/cli | head -n 1)
  k3s kubectl port-forward --namespace amp svc/amp-sandbox-service :8080 --address 127.0.0.1 >/tmp/pf.log 2>&1 &
  forward=$!
  for _ in $(seq 60); do
    port=$(sed -n 's/^Forwarding from 127\.0\.0\.1:\([0-9]*\) -> 8080$/\1/p' /tmp/pf.log | head -n 1)
    [ -n "$port" ] && break
    sleep 1
  done
  base=$(k3s kubectl exec --namespace amp deploy/amp-sandbox-service -- sh -c "
    rm -rf $workspace && git init --quiet $workspace &&
    git -C $workspace -c user.name=amp -c user.email=amp@example.invalid commit --quiet --allow-empty -m base &&
    git -C $workspace rev-parse HEAD")
  phase "$mode-run"
  timeout 600 docker run --rm --network host "localhost/amp/cli:$tag" --url "http://127.0.0.1:$port" \
    run --agent claude-code --workspace "$workspace" --base "$base" \
    --task 'claude -p "Add a file hello.txt that says hello." </dev/null' --timeout 500 >/tmp/run.log 2>&1
  status=$?
  phase between
  say "run ($mode): exit $status"
  tail -n 25 /tmp/run.log | sed 's/^/MEM|   /'
  kill "$forward" 2>/dev/null
}

run_combo() {
  local combo=$1 name mode monitoring flag status started
  mode=${combo%:*} monitoring=${combo#*:}
  name="$mode-monitoring-$monitoring"
  say "===== $name ====="
  sync; echo 3 | sudo tee /proc/sys/vm/drop_caches >/dev/null
  sudo dmesg --clear
  phase "$name-before"; sleep 20; report "$name-before"
  flag=--monitoring
  [ "$monitoring" = off ] && flag=--no-monitoring
  phase "$name-setup"
  started=$SECONDS
  timeout 1500 ./setup --non-interactive --mode "$mode" "$flag" --allow-undersized >/tmp/setup.log 2>&1
  status=$?
  phase between
  say "setup $name: exit $status after $((SECONDS - started)) s"
  report "$name-setup"
  if [ "$status" = 0 ]; then
    sleep 60
    phase "$name-idle"; sleep 60; phase between
    report "$name-idle"
    cluster
    one_run "$name"
    report "$name-run"
  else
    tail -n 40 /tmp/setup.log | sed 's/^/MEM|   /'
    cluster
  fi
  failures
  timeout 600 ./teardown --non-interactive >/tmp/teardown.log 2>&1
  say "teardown $name: exit $?"
}
for combo in $combos; do run_combo "$combo"; done
if [ "$reserve_gb" != 0 ]; then
  # Less than a 16 GB PC gives WSL2, to see what fails first.
  reserve_gb=11
  sudo swapoff -a && sudo swapon /swap-amp
  sudo sysctl -w vm.nr_hugepages=$((reserve_gb * 512))
  say "now reserved as huge pages: $(field HugePages_Total) x 2 MiB, MemAvailable $(field MemAvailable) kB"
  for combo in lite:on full:on; do run_combo "$combo"; done
fi
say "done"
