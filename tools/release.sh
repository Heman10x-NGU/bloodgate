#!/usr/bin/env bash
# Builds a release into dist/: the binary, its SHA-256, the exact build command, the toolchain
# version, and the `nm -u` symbol list. Builds twice from a clean cache and reports whether the
# two binaries are identical, because reproducible builds have not been confirmed yet.
#
#   bash tools/release.sh
set -euo pipefail
cd "$(dirname "$0")/.."
export PATH="$HOME/.blood/bin:$PATH"

version=$(sed -n 's/^pub const VERSION: str = "\(.*\)"/\1/p' src/main.blood)
[ -n "$version" ] || { echo "VERSION not found in src/main.blood" >&2; exit 1; }
os=$(uname -s | tr '[:upper:]' '[:lower:]')
arch=$(uname -m)
name="bloodgate-$version-$os-$arch"
build=(blood build bloodgate.main --release --lto full --opt s)
out=dist
rm -rf "$out"
mkdir -p "$out"

bash tests/verify.sh refuse

for n in 1 2; do
  rm -rf .blood
  "${build[@]}" -o "$out/build-$n" | tail -1
done
a=$(shasum -a 256 "$out/build-1" | cut -d' ' -f1)
b=$(shasum -a 256 "$out/build-2" | cut -d' ' -f1)
mv "$out/build-1" "$out/$name"
rm -f "$out/build-2"

(cd "$out" && shasum -a 256 "$name" > "$name.sha256")
nm -u "$out/$name" > "$out/$name.nm-u.txt"
{
  echo "version: $version"
  echo "toolchain: $(blood --version | head -1)"
  echo "command: ${build[*]} -o $name"
  echo "source commit: $(git rev-parse HEAD)$(git diff --quiet || echo ' (working tree has changes)')"
  echo "size: $(wc -c < "$out/$name" | tr -d ' ') bytes"
  if [ "$a" = "$b" ]; then echo "reproducible: yes, two clean builds gave identical bytes ($a)"
  else echo "reproducible: no, two clean builds differ ($a vs $b)"; fi
} > "$out/$name.build.txt"
cat "$out/$name.build.txt"
