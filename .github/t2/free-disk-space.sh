#!/usr/bin/env bash
# Makes room on a GitHub-hosted runner, only when it is short of it: removes preinstalled
# SDKs that no AMP job uses, which takes one to two minutes. ./setup's images (k3s keeps a
# second copy of each) and boxes need about 15 GB; runners have come with much more.
set -euo pipefail

# It deletes system directories: never on anyone's own machine.
if [ "${GITHUB_ACTIONS:-}" != true ] || [ "${RUNNER_ENVIRONMENT:-}" != github-hosted ]; then
  echo "free-disk-space.sh runs on GitHub-hosted runners only" >&2
  exit 1
fi

needed_gb=40
free_gb=$(df --output=avail --block-size=1G / | tail -n 1 | tr -d ' ')
echo "$free_gb GB free, $needed_gb GB wanted"
if [ "$free_gb" -lt "$needed_gb" ]; then
  sudo rm -rf /usr/local/lib/android /usr/share/dotnet /opt/ghc /usr/local/.ghcup
fi
df -h /
# Temporary (issue 197): measure memory instead of the job.
if [ "${GITHUB_EVENT_NAME:-}" = workflow_dispatch ]; then
  "$(dirname "$0")/measure-memory.sh"
  exit 1
fi
