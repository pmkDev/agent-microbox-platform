#!/usr/bin/env bash
# Runner preparation for the CI evidence jobs (.github/workflows/ci-evidence.yml), as in
# t2-microvm-backend.yml.
#
#   runner.sh kvm    /dev/kvm must be there (a KVM run fails, never skips); open it to
#                    every user, as agent-microbox's l2.yml does, so the run pods' UID can.
#   runner.sh disk   Remove toolchains the run does not use: k3s, the images and a box
#                    need the space.
set -euo pipefail

case "${1:-}" in
  kvm)
    test -e /dev/kvm || {
      echo "::error::/dev/kvm missing: the CI evidence of full mode needs KVM"
      exit 1
    }
    echo 'KERNEL=="kvm", GROUP="kvm", MODE="0666", OPTIONS+="static_node=kvm"' |
      sudo tee /etc/udev/rules.d/99-kvm4all.rules >/dev/null
    sudo udevadm control --reload-rules
    sudo udevadm trigger --name-match=kvm
    sleep 1
    test -r /dev/kvm -a -w /dev/kvm
    ls -l /dev/kvm
    ;;
  disk)
    sudo rm -rf /usr/local/lib/android /usr/share/dotnet /opt/ghc /usr/local/.ghcup
    df -h /
    ;;
  *)
    echo "usage: runner.sh kvm|disk" >&2
    exit 2
    ;;
esac
