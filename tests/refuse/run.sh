#!/usr/bin/env bash
# Builds every case in tests/refuse/ against the product's live `caps` lines and prints
# one line per case: NAME STATUS FIRST-DIAGNOSTIC. STATUS is "refused" or "COMPILED".
# Usage: tests/refuse/run.sh REPO_ROOT WORK_DIR
set -u
root=$1; work=$2
appcaps=$(grep -E '^\s*caps:' "$root/src/package.blood" | head -1)
corecaps=$(grep -E '^\s*caps:' "$root/core/package.blood" | head -1)
[ -n "$appcaps" ] && [ -n "$corecaps" ] || { echo "no caps line found" >&2; exit 2; }
for dir in "$root"/tests/refuse/[0-9][0-9]-*/; do
  name=$(basename "$dir"); kind=$(cat "$dir/kind"); w="$work/$name"
  rm -rf "$w"; mkdir -p "$w"
  if [ "$kind" = app ]; then
    mkdir -p "$w/src"; cp "$dir/main.blood" "$w/src/main.blood"
    printf 'Package {\n    name: "refuse"\n    src: "src"\n    entry: "refuse.main"\n%s\n}\n' "$appcaps" > "$w/package.blood"
  else
    if [ "$kind" = dep ]; then libcaps="    caps: $(cat "$dir/libcaps")"; else libcaps=$corecaps; fi
    depcaps=$(echo "$libcaps" | sed 's/^ *caps: *//')
    mkdir -p "$w/app" "$w/lib"
    cp "$dir/main.blood" "$w/app/main.blood"; cp "$dir/lib.blood" "$w/lib/lib.blood"
    printf 'Workspace { members: ["app", "lib"] }\n' > "$w/workspace.blood"
    printf 'Package {\n    name: "refuse"\n    src: "."\n    entry: "refuse.main"\n%s\n    deps: [Dep { name: "leftpad", caps: %s }]\n}\n' "$appcaps" "$depcaps" > "$w/app/package.blood"
    printf 'Package {\n    name: "leftpad"\n%s\n    batches: [Batch { name: "leftpad", include: ["lib/*.blood"] }]\n}\n' "$libcaps" > "$w/lib/package.blood"
  fi
  out=$(cd "$w" && blood check 2>&1); rc=$?
  first=$(echo "$out" | grep -v '^\s*$' | head -3 | tr '\n' ' ' | cut -c1-400)
  if [ $rc -eq 0 ]; then echo "$name COMPILED $first"; else echo "$name refused $first"; fi
done
