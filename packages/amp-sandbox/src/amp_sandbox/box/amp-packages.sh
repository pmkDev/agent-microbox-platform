#!/bin/sh
# Sourced in the box by the shell that starts the agent's task or a repository's checks, in the
# workspace, before either (amp_sandbox.package_folder, ADR-0020). $AMP_PACKAGES is the folder of
# prepared packages, $AMP_STATE a directory of its own outside the workspace.
#
# A "problem" is what ends a run because of a package: the file $AMP_STATE/problem, whose lines
# are its kind (failed, late, needed, missing or broken), the package, its version or nothing, and the
# reason; of a late installation, the seconds it had.

# Installs the packages, within $1 seconds, and puts them where every later program finds them.
# Not a problem's end: that is for the caller to look at.
amp_install() {
  export AMP_PACKAGES AMP_STATE
  mkdir -p "$AMP_STATE"
  amp_began=$(date +%s)
  timeout -k 10 "$1" sh "$AMP_PACKAGES/amp/install.sh" >"$AMP_STATE/install.log" 2>&1 </dev/null
  amp_status=$?
  amp_took=$(($(date +%s) - amp_began))
  case $amp_status in
    124 | 137)
      # What it was doing when its time was up is not the reason.
      [ "$amp_took" -lt "$1" ] || printf 'late\n\n\n%s\n' "$1" >"$AMP_STATE/problem"
      ;;
  esac
  if [ "$amp_status" != 0 ] && [ ! -e "$AMP_STATE/problem" ]; then
    {
      printf 'failed\n\n\n'
      echo "the installation ended with status $amp_status: $(tail -c 1000 "$AMP_STATE/install.log")"
    } >"$AMP_STATE/problem"
  fi
  [ "$amp_status" = 0 ] || return 1
  # shellcheck source=/dev/null
  . "$AMP_STATE/environment"
  # A login shell, which an agent may start its commands with, sets PATH anew.
  for amp_profile in "$HOME/.profile" "$HOME/.bash_profile"; do
    if [ "$amp_profile" = "$HOME/.profile" ] || [ -e "$amp_profile" ]; then
      printf '\n. "%s"\n' "$AMP_STATE/environment" >>"$amp_profile"
    fi
  done
}

# For the agent's box: keeps the workspace as it is now, and installs.
amp_before_task() {
  mkdir -p "$AMP_STATE" && cp -a . "$AMP_STATE/workspace" || return 1
  # Whom amp-need-package may end, and what it ends for.
  echo "$$" >"$AMP_STATE/shell"
  amp_install "$1"
}

# For the agent's box, after a task that ended with status $1: ends this shell. With a problem,
# the box's patch becomes the file $2/problem alone, which is how it gets out (INV-31).
amp_after_task() {
  if [ ! -e "$AMP_STATE/problem" ]; then
    exit "$1"
  fi
  case "$1 $(head -n 1 "$AMP_STATE/problem")" in
    "0 missing" | "0 broken") exit 0 ;; # The agent did without it.
  esac
  chmod -R u+rwX . 2>/dev/null
  find . -mindepth 1 -delete
  find "$AMP_STATE/workspace" -mindepth 1 -maxdepth 1 -exec mv -t . -- {} + || exit 1
  # Whatever the repository ignores.
  rm -rf "$PWD/.gitignore"
  echo '!*' >"$PWD/.gitignore"
  mkdir "$2" && head -c 8000 "$AMP_STATE/problem" >"$2/problem" || exit 1
  exit 0
}
