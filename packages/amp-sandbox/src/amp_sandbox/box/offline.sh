#!/bin/sh
# npm, npx and cargo in the box, by the name this is started as: the real one, and when it fails
# for a package that is not in the box, an explanation.
tool=${0##*/}
here=$(dirname "$0")
real=
IFS=:
for directory in $PATH; do
  if [ "$directory" != "$here" ] && [ -x "$directory/$tool" ]; then
    real=$directory/$tool
    break
  fi
done
unset IFS
if [ -z "$real" ]; then
  echo "$tool: not found" >&2
  exit 127
fi
case "$tool ${1:-}" in
  # Only what installs or resolves. A server, say, is better off without a parent in between.
  "npm "[iIaAuUcCeEx]* | "npx "* | "cargo "[abcdftu]*) ;;
  *) exec "$real" "$@" ;;
esac
if [ "$tool" = cargo ]; then
  # What it says on stderr is kept too: cargo has no log to look at afterwards.
  AMP_SAID=$(mktemp) || exit 1
  export AMP_SAID
  { { "$real" "$@" 2>&1 >&3 3>&- 4>&-; echo "$?" >&4; } | tee "$AMP_SAID" >&2; } 3>&1 4>"$AMP_SAID.status"
  status=$(cat "$AMP_SAID.status")
else
  "$real" "$@"
  status=$?
fi
if [ "$status" != 0 ]; then
  "$AMP_PACKAGES/amp/missing.sh" "$tool" "$@"
fi
[ -z "${AMP_SAID:-}" ] || rm -f "$AMP_SAID" "$AMP_SAID.status"
exit "$status"
