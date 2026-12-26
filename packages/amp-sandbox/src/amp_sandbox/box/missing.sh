#!/bin/sh
# shellcheck disable=SC2016 # the backquotes in the patterns are those of the tools' messages
# missing.sh <pip|npm|npx|cargo> <its arguments>: after the tool has failed. When it was for a
# package that is not in the box, keeps that as a problem of the kind "missing" and tells the
# agent what it can do. For a crate whose build script fails the kind is "broken". Both only
# count when the task fails too.
tool=$1
shift
# What a package's own script tries while it is installed is not the agent's doing.
[ -z "${AMP_INSTALLING:-}" ] || exit 0
package="" version=""
# Whether the problem may be written: what ended the run stays.
is_free() {
  [ ! -e "$AMP_STATE/problem" ] && return
  case $(head -n 1 "$AMP_STATE/problem") in missing | broken) ;; *) return 1 ;; esac
}
case $tool in
  pip)
    package=$(sed -n 's/^.*No matching distribution found for //p' "$PIP_LOG" 2>/dev/null | tail -n 1)
    rm -f "$PIP_LOG"
    case $package in *==*) version=${package##*==} ;; esac
    package=$(printf %s "$package" | sed 's/[^A-Za-z0-9._-].*//')
    ;;
  npm | npx)
    # shellcheck disable=SC2012 # npm names its logs by their time
    log=$(ls "${npm_config_cache:?}"/_logs/*.log 2>/dev/null | tail -n 1)
    package=$(sed -n 's|^.* request to https://registry.npmjs.org/\([^ ]*\) failed: cache mode is .*|\1|p' \
      "$log" 2>/dev/null | head -n 1 | sed 's/%2[fF]/\//')
    for argument in "$@"; do
      case $argument in "$package"@?*) version=${argument#"$package"@} ;; esac
    done
    ;;
  cargo)
    package=$(sed -n 's/^.*no matching package named `\([^`]*\)`.*/\1/p' "$AMP_SAID" | head -n 1)
    if [ -z "$package" ]; then
      wanted=$(sed -n 's/^.*failed to select a version for the requirement `\([^`]*\)`.*/\1/p' \
        "$AMP_SAID" | head -n 1)
      package=${wanted%% *}
      version=$(printf %s "$wanted" | sed -n 's/^[^"]*"\([^"]*\)".*/\1/p')
    fi
    if [ -z "$package" ]; then
      # `cargo add` names it with the version it was asked for.
      package=$(sed -n 's/^.*the crate `\([^`]*\)` could not be found in registry.*/\1/p' \
        "$AMP_SAID" | head -n 1)
      package=${package%%@*}
    fi
    if [ -z "$package" ]; then
      # A crate that is there and whose build script fails; the repository's own has its path
      # behind the version.
      broken=$(sed -n 's/^.*failed to run custom build command for `\([^` ]* v[^` ]*\)`.*/\1/p' \
        "$AMP_SAID" | head -n 1)
      if [ -n "$broken" ] && is_free; then
        { printf 'broken\n%s\n%s\n' "${broken%% *}" "${broken#* v}"; tail -c 2000 "$AMP_SAID"; } \
          >"$AMP_STATE/problem"
      fi
    fi
    for argument in "$@"; do
      case $argument in "$package"@?*) version=${argument#"$package"@} ;; esac
    done
    ;;
esac
[ -n "$package" ] || exit 0
is_free || exit 0
printf 'missing\n%s\n%s\n%s could not install it, and the task failed\n' \
  "$package" "$version" "$tool" >"$AMP_STATE/problem"
cat >&2 <<EOF

\`$package\` cannot be installed: this box has no internet, only the packages that the
repository's lockfiles name. Do without it if you can. If the task cannot be done without it,
end the run and say why, so that a person can add it to the lockfile:

    amp-need-package $package ${version:-<version or "">} "<why the task needs it>"
EOF
