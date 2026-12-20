#!/usr/bin/env bash
# Every Dockerfile that builds Rust uses the toolchain rust-toolchain.toml pins, so the
# images are built with the same compiler as CI and the developer machine.
# Run from the repository root.
set -euo pipefail

channel=$(sed -n 's/^channel = "\([^"]*\)"$/\1/p' rust-toolchain.toml)
if [ -z "$channel" ]; then
  echo "::error::rust-toolchain.toml has no channel"
  exit 1
fi
status=0
found=0
while IFS= read -r line; do
  found=1
  case "$line" in
    *"/rust:$channel-"*) ;;
    *)
      echo "::error::not the pinned toolchain $channel: $line"
      status=1
      ;;
  esac
done < <(git ls-files -z -- '*Dockerfile*' | xargs -0 --no-run-if-empty grep -H '^FROM .*/rust:' || true)
if [ "$found" = 0 ]; then
  echo "::error::no Dockerfile builds from the rust image"
  exit 1
fi
[ "$status" = 0 ] && echo "every Rust Dockerfile builds with $channel"
exit "$status"
