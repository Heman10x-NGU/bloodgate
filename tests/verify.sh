#!/usr/bin/env bash
# The milestone verifier. FROZEN after M0: its checksum is in docs/FROZEN.sha256.
#
#   bash tests/verify.sh refuse   # G0.1 and G0.2 only: refusals, purity scan, symbol audit
#   bash tests/verify.sh m0 .. m6 # every stage up to and including the one named
#
# Each stage runs the stages before it. Exit status 0 means every check passed. A check that
# cannot run (a missing tool, say) fails the stage; nothing is skipped silently.
set -euo pipefail

stage=${1:-}
case "$stage" in refuse|m0|m1|m2|m3|m4|m5|m6) ;; *) echo "usage: $0 refuse|m0|m1|m2|m3|m4|m5|m6" >&2; exit 2 ;; esac
root=$(cd "$(dirname "$0")/.." && pwd)
cd "$root"
export PATH="$HOME/.blood/bin:$PATH"
work=$(mktemp -d "${TMPDIR:-/tmp}/bloodgate-verify.XXXXXX")
trap 'rm -rf "$work"' EXIT
if [ "$stage" = refuse ]; then level=-1; else level=${stage#m}; fi

step() { printf '\n== %s\n' "$*"; }
die() { echo "FAIL: $*" >&2; exit 1; }

# ---------------------------------------------------------------- refuse (G0.1, G0.2)
step "blood --version"
blood --version | grep -q '0\.0\.22' || die "blood 0.0.22 is required"

step "blood check (whole workspace)"
blood check

step "refusal programs (caps copied live from src/package.blood and core/package.blood)"
out=$(bash tests/refuse/run.sh "$root" "$work/refuse")
echo "$out"
for dir in tests/refuse/[0-9][0-9]-*/; do
  name=$(basename "$dir"); want=$(cat "$dir/expect")
  line=$(echo "$out" | grep "^$name ") || die "$name produced no result"
  if [ "$want" = COMPILED ]; then
    echo "$line" | grep -q "^$name COMPILED" || die "$name is the control case and must compile"
  else
    echo "$line" | grep -q "^$name refused" || die "$name compiled but must be refused"
    echo "$line" | grep -qF -- "$want" || die "$name was refused for the wrong reason (want: $want)"
  fi
done
n=$(ls -d tests/refuse/[0-9][0-9]-*/ | wc -l | tr -d ' ')
[ "$n" -ge 11 ] || die "expected the control case and 10 refusal cases, found $n"

step "purity scan: no needs/provide in core, pkg/tls, or the cached yaml source"
yaml_hash=$(grep -A6 'name: "yaml"' package.lock | sed -n 's/.*hash: "blake3:\([0-9a-f]*\)".*/\1/p')
yaml_dir="$HOME/.cache/blood/pkgs/$yaml_hash"
[ -d "$yaml_dir" ] || die "cached yaml source not found at $yaml_dir (run blood pkg lock)"
hits=$( { grep -rlE '\b(needs|provide)[[:space:]]*\{' --include='*.blood' core pkg/tls | grep -v '^pkg/tls/io/' || true
          grep -rlE '\b(needs|provide)[[:space:]]*\{' --include='*.blood' "$yaml_dir" | grep -v '_tests\.blood$' || true; } )
[ -z "$hits" ] || die "service use found where none is allowed: $hits"
! grep -rn 'std\.sys\.Unix' --include='*.blood' src core pkg || die "product source mentions std.sys.Unix"
grep -qE '^\s*caps: \[\]' pkg/tls/package.blood || die "pkg/tls must declare caps: []"
grep -qE '^\s*caps: \[\.Net\]' pkg/tls/io/package.blood || die "pkg/tls/io must declare caps: [.Net]"
grep -qE '^\s*caps: \[\]' core/package.blood || die "core must declare caps: []"
grep -qE '^\s*caps: \[\.Clock, \.Env, \.Net, \.Random, \.Scheduler, \.Stdio\]' src/package.blood || die "src caps changed: update SECURITY.md and this verifier together"
echo "clean"

step "release build"
blood build bloodgate.main --release --lto full --opt s -o "$work/bloodgate" | tail -1

step "symbol audit (G0.2): nm -u"
syms=$(nm -u "$work/bloodgate" | sed 's/^_//')
echo "$syms" | tr '\n' ' '; echo
bad=$(echo "$syms" | grep -E '^(open|open64|openat|openat64|creat|stat|stat64|lstat|fstatat|unlink|unlinkat|exec[a-z]*|posix_spawn[a-z_]*|fork|vfork|system|popen|dlopen)$' || true)
[ -z "$bad" ] || die "forbidden symbols linked: $bad"
echo "none of the forbidden symbols are linked"
[ "$level" -ge 0 ] || { echo; echo "PASS: refuse"; exit 0; }

# ---------------------------------------------------------------- m0
step "core unit tests"
blood test core

step "binary size (G0.3): at most 1.5 MB (1,500,000 bytes)"
size=$(wc -c < "$work/bloodgate" | tr -d ' ')
echo "$size bytes"
[ "$size" -le 1500000 ] || die "binary is $size bytes"

step "Go harness builds"
(cd bench && go build -o "$work/mock" ./mock && go build -o "$work/load" ./load)

step "integration tests, stage m0"
python3 tests/itest.py --stage m0 --bin "$work/bloodgate" --mock "$work/mock" --load "$work/load"
[ "$level" -ge 1 ] || { echo; echo "PASS: m0"; exit 0; }

# ---------------------------------------------------------------- m1
step "split and garbage fuzzing, 200 seeds"
blood test core --seeds 200
step "integration tests, stage m1"
python3 tests/itest.py --stage m1 --bin "$work/bloodgate" --mock "$work/mock" --load "$work/load"
[ "$level" -ge 2 ] || { echo; echo "PASS: m1"; exit 0; }

# ---------------------------------------------------------------- m2
step "integration tests, stage m2"
python3 tests/itest.py --stage m2 --bin "$work/bloodgate" --mock "$work/mock" --load "$work/load"
[ "$level" -ge 3 ] || { echo; echo "PASS: m2"; exit 0; }

# ---------------------------------------------------------------- m3
step "golden translation tests"
blood test core -k golden
step "integration tests, stage m3"
python3 tests/itest.py --stage m3 --bin "$work/bloodgate" --mock "$work/mock" --load "$work/load"
step "OpenAI SDK"
bench/.venv/bin/python tests/itest.py --sdk openai --bin "$work/bloodgate" --mock "$work/mock" --load "$work/load"
step "parity with LiteLLM"
bench/.venv/bin/python tests/parity.py --bin "$work/bloodgate" --mock "$work/mock"
[ "$level" -ge 4 ] || { echo; echo "PASS: m3"; exit 0; }

# ---------------------------------------------------------------- m4
step "integration tests, stage m4"
python3 tests/itest.py --stage m4 --bin "$work/bloodgate" --mock "$work/mock" --load "$work/load"
step "Anthropic SDK"
bench/.venv/bin/python tests/itest.py --sdk anthropic --bin "$work/bloodgate" --mock "$work/mock" --load "$work/load"
[ "$level" -ge 5 ] || { echo; echo "PASS: m4"; exit 0; }

# ---------------------------------------------------------------- m5
step "integration tests, stage m5 (failure cases)"
python3 tests/itest.py --stage m5 --bin "$work/bloodgate" --mock "$work/mock" --load "$work/load"
step "soak: ${SOAK_MINUTES:-10} minutes at 200 streams with random disconnects"
python3 bench/run.py --soak --minutes "${SOAK_MINUTES:-10}" --bin "$work/bloodgate" --mock "$work/mock"
[ "$level" -ge 6 ] || { echo; echo "PASS: m5"; exit 0; }

# ---------------------------------------------------------------- m6
step "release documents"
for f in README.md SECURITY.md THIRD_PARTY.md LICENSE docs/GATE0.md docs/FROZEN.sha256 bench/linux/Dockerfile bench/linux/modal_bench.py bench/windows/run.ps1 tools/release.sh; do
  [ -s "$f" ] || die "missing $f"
done
grep -q 'PRE-ALPHA' SECURITY.md || die "SECURITY.md must disclose the pre-alpha TLS"
grep -q 'dlsym' SECURITY.md || die "SECURITY.md must disclose dlsym"
grep -qF -- "$(grep -E '^\s*caps:' src/package.blood | head -1 | sed 's/^ *//')" SECURITY.md || die "SECURITY.md does not list the current src caps line"
! grep -rn $'\u2014' README.md SECURITY.md THIRD_PARTY.md docs/*.md || die "em dash in docs"
step "frozen files are unchanged"
shasum -a 256 -c docs/FROZEN.sha256
step "a fresh clone of HEAD builds"
git clone -q "$root" "$work/clone"
(cd "$work/clone" && blood pkg lock >/dev/null 2>&1 || true; cd "$work/clone" && blood build bloodgate.main --release --lto full --opt s -o "$work/clone-bin" | tail -1)
echo; echo "PASS: m6"
