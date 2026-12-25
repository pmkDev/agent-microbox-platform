#!/bin/sh
# amp-need-package <package> [<version>] <reason>: ends the run, whose message then names the
# package and the reason.
case $# in
  2) package=$1 version="" reason=$2 ;;
  3) package=$1 version=$2 reason=$3 ;;
  *) echo 'usage: amp-need-package <package> [<version>] "<why the task needs it>"' >&2; exit 2 ;;
esac
line() { printf %s "$1" | tr '\n' ' '; echo; }
{ echo needed; line "$package"; line "$version"; line "$reason"; } >"$AMP_STATE/problem.new" &&
  mv "$AMP_STATE/problem.new" "$AMP_STATE/problem" || exit 1
echo "The run ends now, with \`$package\` as the package it needs." >&2
# Everything between the platform's shell and this script: the agent. From the top, so that the
# task's shell does not go on when the agent is gone.
shell=$(cat "$AMP_STATE/shell" 2>/dev/null) || exit 0
process=$PPID above=
while [ "$process" -gt 1 ] && [ "$process" != "$shell" ]; do
  above="$process $above"
  process=$(sed 's/^.*) [A-Za-z] \([0-9]*\) .*/\1/' "/proc/$process/stat" 2>/dev/null) || exit 0
done
if [ "$process" = "$shell" ]; then
  # shellcheck disable=SC2086 # a list of process ids
  kill -KILL $above
fi
