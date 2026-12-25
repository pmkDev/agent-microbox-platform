#!/usr/bin/env bash
# The docker program wrangler dev uses in lite mode (WRANGLER_DOCKER_BIN, set by
# deploy/lite-sidecar-guard.sh): docker, except for one question it does not answer.
#
# On WSL2, on macOS and with rootless Docker, wrangler's miniflare gives every sandbox
# container SYS_ADMIN, /dev/fuse and AppArmor "unconfined", for FUSE mounts AMP does not use
# (containerPrivilegesAllowed in wrangler 4.173.1; there is no option against it). Before
# that it asks `docker --host <socket> info --format '{{json .SecurityOptions}}'`, and only
# for that. Without an answer it grants nothing. T2 proves it with a simulated WSL2 kernel
# (test_a_sandbox_gets_no_extra_privileges_under_wsl2) and fails if a new wrangler asks
# differently.
set -euo pipefail

if [ "$#" -eq 5 ] && [ "$1" = --host ] && [ "$3" = info ] && [[ $5 == *.SecurityOptions* ]]; then
  echo "AMP: not answered, so that sandboxes get no extra privileges (deploy/lite-docker.sh)" >&2
  exit 1
fi
exec docker "$@"
