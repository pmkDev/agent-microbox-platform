#!/usr/bin/env bash
# Runner preparation for the CI evidence jobs (.github/workflows/ci-evidence.yml).
#
#   runner.sh kvm    /dev/kvm must be there (a KVM run fails, never skips); open it to
#                    every user, as agent-microbox's l2.yml does, so the run pods' UID can.
#   runner.sh disk   Make room for k3s, the images and a box, when the runner lacks it.
#
# Run from the repository root.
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
    .github/t2/free-disk-space.sh
    ;;
  *)
    echo "usage: runner.sh kvm|disk" >&2
    exit 2
    ;;
esac
