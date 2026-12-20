#!/usr/bin/env bash
# The image scan (spec, Supply chain): every image ./setup built, scanned with Grype.
# Fails on a HIGH or CRITICAL vulnerability that has a fix available. Exceptions live in
# .github/image-scan-ignore.json, Grype's ignore rules as JSON, and every entry must name
# its vulnerability and say why in "reason"; the file is checked before the scan.
#
#   .github/t2/scan-images.sh <file listing image references, one per line>
#
# Needs grype and docker (the images are read from docker). Run from the repository root.
set -euo pipefail

images_file=$1
ignore_file=.github/image-scan-ignore.json

python3 - "$ignore_file" <<'PY'
import json
import sys

ALLOWED = {"vulnerability", "reason", "package", "fix-state", "namespace", "match-type",
           "include-aliases"}
path = sys.argv[1]
with open(path, encoding="utf-8") as file:
    config = json.load(file)
problems = []
if not isinstance(config, dict) or set(config) != {"ignore"} or not isinstance(config["ignore"], list):
    problems.append('the file must be {"ignore": [...]} and nothing else')
else:
    for number, rule in enumerate(config["ignore"], start=1):
        if not isinstance(rule, dict):
            problems.append(f"entry {number} is not an object")
            continue
        unknown = sorted(set(rule) - ALLOWED)
        if unknown:
            problems.append(f"entry {number}: unknown keys {unknown}")
        for key in ("vulnerability", "reason"):
            value = rule.get(key)
            if not isinstance(value, str) or not value.strip():
                problems.append(f"entry {number}: {key!r} must be a non-empty string")
for problem in problems:
    print(f"::error file={path}::{problem}")
if problems:
    sys.exit(1)
print(f"{path}: {len(config['ignore'])} ignore rule(s), each with a reason")
PY

mapfile -t images < <(grep -v '^[[:space:]]*$' "$images_file")
if [ "${#images[@]}" = 0 ]; then
  echo "::error::no image to scan in $images_file"
  exit 1
fi
grype version
grype db update
failed=()
for image in "${images[@]}"; do
  echo "--- $image"
  # --only-fixed: a finding without a fix cannot be acted on and does not fail the scan.
  if ! grype "docker:$image" --config "$ignore_file" --only-fixed --fail-on high --output table; then
    failed+=("$image")
  fi
done
if [ "${#failed[@]}" != 0 ]; then
  echo "::error::HIGH or CRITICAL vulnerabilities with a fix in: ${failed[*]} (fix them, or add an ignore rule with a reason to $ignore_file)"
  exit 1
fi
echo "${#images[@]} image(s) without a fixable HIGH or CRITICAL vulnerability"
