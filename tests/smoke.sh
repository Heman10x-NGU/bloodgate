#!/usr/bin/env bash
# Live tests against real servers (PLAN.md section 9.4).
#
#   bash tests/smoke.sh ollama   # a real streamed answer from a local Ollama model
#   bash tests/smoke.sh reach    # a TLS handshake and an auth error from OpenAI, Anthropic, Gemini; no keys needed
#   bash tests/smoke.sh cloud    # one 16-token request per provider whose key is set in the environment
#
# Keys are only ever passed through the environment, by name. Nothing here prints a key.
set -euo pipefail
cd "$(dirname "$0")/.."
bin=${BLOODGATE_BIN:-./bloodgate}
[ -x "$bin" ] || { echo "build first: blood build bloodgate.main --release --lto full --opt s -o bloodgate" >&2; exit 2; }
work=$(mktemp -d "${TMPDIR:-/tmp}/bg-smoke.XXXXXX")
port=$((20000 + RANDOM % 20000))
master="sk-smoke-$RANDOM$RANDOM"
pids=()
cleanup() { for p in "${pids[@]:-}"; do [ -n "$p" ] && kill "$p" 2>/dev/null || true; done; rm -rf "$work"; }
trap cleanup EXIT

start_gate() {  # config on stdin of this function
  cat > "$work/cfg.yaml"
  BG_MASTER=$master BLOODGATE_LISTEN=127.0.0.1:$port "$bin" < "$work/cfg.yaml" > "$work/spend.log" 2> "$work/err.log" &
  pids+=($!)
  # Readiness turns 200 once the first DNS lookups are done; /health answers before that.
  for _ in $(seq 1 200); do [ "$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$port/health/readiness")" = 200 ] && return 0; sleep 0.05; done
  cat "$work/err.log" >&2; return 1
}

chat() {  # model, stream(true|false), path
  curl -s -m 60 -N "http://127.0.0.1:$port${3:-/v1/chat/completions}" -H "Authorization: Bearer $master" \
    -H 'content-type: application/json' -H 'anthropic-version: 2023-06-01' \
    -d "{\"model\":\"$1\",\"stream\":$2,\"max_tokens\":16,\"messages\":[{\"role\":\"user\",\"content\":\"Say hello in three words.\"}]}"
}

case "${1:-}" in
ollama)
  started=""
  if ! curl -s -m 1 -o /dev/null http://127.0.0.1:11434/api/tags; then
    ollama serve > "$work/ollama.log" 2>&1 &
    started=$!; pids+=($started)
    for _ in $(seq 1 100); do curl -s -m 1 -o /dev/null http://127.0.0.1:11434/api/tags && break; sleep 0.1; done
  fi
  model=${OLLAMA_MODEL:-$(curl -s http://127.0.0.1:11434/api/tags | python3 -c 'import json,sys; m=sorted(json.load(sys.stdin)["models"], key=lambda x: x["size"]); print(m[0]["name"] if m else "")')}
  [ -n "$model" ] || { echo "no Ollama model on disk: run ollama pull qwen3:0.6b" >&2; exit 1; }
  echo "ollama model: $model"
  start_gate <<EOF
model_list:
  - model_name: local
    litellm_params: { model: ollama_chat/$model, api_base: "http://127.0.0.1:11434" }
general_settings: { master_key: os.environ/BG_MASTER }
EOF
  out=$(chat local true)
  echo "$out" | grep '^data: ' | tail -3
  echo "$out" | grep -q '^data: \[DONE\]' || { echo "FAIL: no [DONE]"; exit 1; }
  n=$(echo "$out" | grep -c '"content"' || true)
  [ "$n" -ge 2 ] || { echo "FAIL: fewer than two content chunks"; exit 1; }
  sleep 0.3; echo "spend line: $(tail -1 "$work/spend.log")"
  echo "PASS ollama: a real stream of $n chunks"
  ;;
reach)
  # No keys: each provider must answer over TLS with its own auth error. That proves the handshake,
  # certificate check, and HTTP framing work against the real endpoints.
  start_gate <<EOF
model_list:
  - model_name: openai
    litellm_params: { model: openai/gpt-4o-mini }
  - model_name: anthropic
    litellm_params: { model: anthropic/claude-haiku-4-5 }
  - model_name: gemini
    litellm_params: { model: gemini/gemini-2.5-flash }
general_settings: { master_key: os.environ/BG_MASTER }
EOF
  grep -q 'PRE-ALPHA' "$work/err.log" || { echo "FAIL: TLS warning missing"; exit 1; }
  fail=0
  for m in openai:/v1/chat/completions anthropic:/v1/messages gemini:/v1/chat/completions; do
    name=${m%%:*}; path=${m#*:}
    status=$(curl -s -m 30 -o "$work/body" -w '%{http_code}' "http://127.0.0.1:$port$path" -H "Authorization: Bearer $master" \
      -H 'content-type: application/json' -H 'anthropic-version: 2023-06-01' \
      -d "{\"model\":\"$name\",\"max_tokens\":16,\"messages\":[{\"role\":\"user\",\"content\":\"hi\"}]}")
    msg=$(head -c 160 "$work/body" | tr '\n' ' ')
    echo "$name: HTTP $status $msg"
    # The provider's own auth refusal passes; a gateway-made 502/504 (handshake, connect, DNS) fails.
    case "$status" in 400|401|403) ;; *) fail=1 ;; esac
    case "$msg" in *handshake*|*"could not connect"*|*"not resolved"*) fail=1 ;; esac
  done
  [ $fail -eq 0 ] && echo "PASS reach: TLS to all three providers, each answered with an auth error" || { echo "FAIL reach"; exit 1; }
  ;;
cloud)
  cfg="model_list:\n"; any=""
  [ -n "${OPENAI_API_KEY:-}" ] && { cfg+="  - model_name: openai\n    litellm_params: { model: openai/gpt-4o-mini, api_key: os.environ/OPENAI_API_KEY }\n"; any+=" openai"; }
  [ -n "${ANTHROPIC_API_KEY:-}" ] && { cfg+="  - model_name: anthropic\n    litellm_params: { model: anthropic/claude-haiku-4-5, api_key: os.environ/ANTHROPIC_API_KEY }\n"; any+=" anthropic"; }
  [ -n "${GEMINI_API_KEY:-}" ] && { cfg+="  - model_name: gemini\n    litellm_params: { model: gemini/gemini-2.5-flash, api_key: os.environ/GEMINI_API_KEY }\n"; any+=" gemini"; }
  [ -n "$any" ] || { echo "SKIP cloud: no OPENAI_API_KEY, ANTHROPIC_API_KEY, or GEMINI_API_KEY in the environment"; exit 0; }
  printf "${cfg}general_settings: { master_key: os.environ/BG_MASTER }\n" | start_gate
  for name in $any; do
    path=/v1/chat/completions; [ "$name" = anthropic ] && path=/v1/messages
    out=$(chat "$name" true "$path")
    echo "$out" | grep -qE '^data: \[DONE\]|"message_stop"' && echo "PASS $name" || { echo "FAIL $name: $(echo "$out" | head -c 200)"; exit 1; }
  done
  ;;
*) echo "usage: $0 ollama|reach|cloud" >&2; exit 2 ;;
esac
