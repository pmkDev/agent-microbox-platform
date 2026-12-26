#!/bin/sh
# Installs the prepared packages of $AMP_PACKAGES in the box, offline, as the agent's user. This
# is the first time that code of a package can run (ADR-0020). Runs in the workspace; the first
# package that cannot be installed ends it, with $AMP_STATE/problem saying which one and why.
set -u
packages=$AMP_PACKAGES
state=$AMP_STATE
export AMP_INSTALLING=1

# fail <package> <version> <file with the output>
fail() {
  { printf 'failed\n%s\n%s\n' "$1" "$2"; tail -c 2000 "$3"; } >"$state/problem"
  exit 1
}

{
  echo "export AMP_PACKAGES='$packages' AMP_STATE='$state'"
  # npm, npx and cargo here first look for the real one, and explain a missing package.
  echo "export PATH='$packages/amp/bin':\"\$PATH\""
} >"$state/environment"

if [ -e "$packages/python/requirements.txt" ]; then
  python3 -m venv "$state/python" >"$state/output" 2>&1 || fail "" "" "$state/output"
  {
    echo "export VIRTUAL_ENV='$state/python' PATH='$state/python/bin':\"\$PATH\""
    echo "export PIP_NO_INDEX=1 PIP_FIND_LINKS='$packages/python' PIP_LOG='$state/pip.log'"
    echo "export PIP_DISABLE_PIP_VERSION_CHECK=1"
  } >>"$state/environment"
  # shellcheck source=/dev/null
  . "$state/environment"
  # The lockfile has resolved them already, so nothing is looked up again.
  install() { python3 -m pip install --no-deps --require-hashes -r "$1" >"$state/output" 2>&1; }
  if ! install "$packages/python/requirements.txt"; then
    # pip does not always say which one it was.
    cp "$state/output" "$state/all"
    while read -r requirement; do
      echo "$requirement" >"$state/one.txt"
      if ! install "$state/one.txt"; then
        pinned=${requirement%% *}
        fail "${pinned%%==*}" "${pinned#*==}" "$state/output"
      fi
    done <"$packages/python/requirements.txt"
    fail "" "" "$state/all"
  fi
  # `pip` and `python3 -m pip` explain a missing package, like the programs in amp/bin.
  site=$(python3 -c 'import pip, os; print(os.path.dirname(pip.__file__))') || exit 1
  cp "$packages/amp/pip_main.py" "$site/__main__.py" || exit 1
  for pip in "$state"/python/bin/pip*; do
    # shellcheck disable=SC2016 # for the program's own shell
    printf '#!/bin/sh\nexec "%s" -m pip "$@"\n' "$state/python/bin/python3" >"$pip"
  done
fi

if [ -e "$packages/rust/crates.txt" ]; then
  mkdir -p "$state/crates" "$HOME/.cargo"
  unpack() {
    # Each in a directory of its own, so that no archive can change another crate's files.
    mkdir "$state/crate" &&
      tar -xzf "$packages/rust/$1-$2.crate" -C "$state/crate" --no-same-owner &&
      mv "$state/crate/$1-$2" "$state/crates/" &&
      printf '{"files":{},"package":"%s"}' "$3" >"$state/crates/$1-$2/.cargo-checksum.json" &&
      rm -rf "$state/crate"
  }
  while read -r name version checksum; do
    unpack "$name" "$version" "$checksum" >"$state/output" 2>&1 ||
      fail "$name" "$version" "$state/output"
  done <"$packages/rust/crates.txt"
  printf '[source.crates-io]\nreplace-with = "amp"\n[source.amp]\ndirectory = "%s"\n' \
    "$state/crates" >>"$HOME/.cargo/config.toml"
  echo "export CARGO_NET_OFFLINE=true" >>"$state/environment"
fi

if [ -e "$packages/node/projects.txt" ]; then
  {
    echo "export npm_config_offline=true npm_config_cache='$packages/node/cache'"
    echo "export npm_config_audit=false npm_config_fund=false npm_config_update_notifier=false"
  } >>"$state/environment"
  # shellcheck source=/dev/null
  . "$state/environment"
  root=$PWD
  while read -r project; do
    cd "$root/$project" || exit 1
    if ! npm ci >"$state/output" 2>&1 </dev/null; then
      # Of a package whose own script failed, npm names the directory.
      path=$(sed -n 's/^npm error path //p' "$state/output" | head -n 1)
      case $path in
        */node_modules/*)
          # shellcheck disable=SC2016 # for node
          version=$(node -p 'const l = require("./package-lock.json").packages;
            (l[process.argv[1]] ?? {}).version ?? ""' "${path#"$PWD/"}" 2>/dev/null)
          fail "${path##*/node_modules/}" "$version" "$state/output"
          ;;
      esac
      fail "" "" "$state/output"
    fi
  done <"$packages/node/projects.txt"
fi
exit 0
