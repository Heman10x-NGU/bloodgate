#!/usr/bin/env python3
"""Parity: the same requests through LiteLLM 1.115.1 and bloodgate, against the same mock.

    bench/.venv/bin/python tests/parity.py --bin ./bloodgate --mock bench/bin/mock

Replies are normalized (ids and timestamps removed) and compared field by field. Differences we
chose on purpose are listed in INTENDED and in docs/PARITY.md; any other difference fails.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import itest as T  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
LITELLM = ROOT / "bench/.venv/bin/litellm"

# (case, field): why the two gateways differ on purpose. Mirrors docs/PARITY.md.
INTENDED = {
    ("unknown_model", "status"): "bloodgate answers 404 for an unknown model; LiteLLM answers 400",
}


def no_ts(text: str) -> str:
    """The mock stamps each chunk with its send time; that part always differs."""
    return re.sub(r"ts:\d+;", "ts:N;", text)


def norm_chat(body: bytes) -> dict:
    d = json.loads(body)
    ch = d["choices"][0]
    u = d.get("usage") or {}
    return {"object": d.get("object"), "role": ch["message"].get("role"), "content": ch["message"].get("content"),
            "finish_reason": ch.get("finish_reason"), "tool_calls": ch["message"].get("tool_calls"),
            "prompt_tokens": u.get("prompt_tokens"), "completion_tokens": u.get("completion_tokens"), "total_tokens": u.get("total_tokens")}


def norm_stream(body: bytes) -> dict:
    data = T.sse_data(body)
    chunks = [json.loads(x) for x in data if x != "[DONE]"]
    usage = [x for x in chunks if x.get("usage")]
    return {"done": "[DONE]" in data, "object": sorted({x.get("object") for x in chunks}),
            "content": no_ts("".join((x["choices"][0]["delta"].get("content") or "") for x in chunks if x.get("choices"))),
            "finish": [x["choices"][0]["finish_reason"] for x in chunks if x.get("choices") and x["choices"][0].get("finish_reason")],
            "usage_chunk": bool(usage),
            "usage_chunk_choices": usage[-1].get("choices") if usage else None,
            "usage_tokens": (usage[-1]["usage"]["prompt_tokens"], usage[-1]["usage"]["completion_tokens"]) if usage else None}


def norm_messages(body: bytes) -> dict:
    d = json.loads(body)
    return {"type": d.get("type"), "role": d.get("role"), "text": "".join(b.get("text", "") for b in d.get("content", [])),
            "stop_reason": d.get("stop_reason"), "input": d.get("usage", {}).get("input_tokens"), "output": d.get("usage", {}).get("output_tokens")}


def norm_messages_stream(body: bytes) -> dict:
    lines = body.decode().splitlines()
    events = [l[7:] for l in lines if l.startswith("event: ") and l[7:] != "ping"]
    text = ""
    for l in lines:
        if l.startswith("data: ") and '"text_delta"' in l:
            text += json.loads(l[6:])["delta"]["text"]
    return {"events": events, "text": no_ts(text)}


def norm_error(st: int, body: bytes) -> dict:
    try:
        d = json.loads(body)
        has_msg = bool((d.get("error") or {}).get("message"))
    except ValueError:
        has_msg = False
    return {"status": st, "has_message": has_msg}


def cases(master: str) -> list:
    hi = [{"role": "user", "content": "hi"}]
    return [
        ("chat", "/v1/chat/completions", {"model": "mock", "messages": hi}, norm_chat),
        ("chat_stream_no_usage", "/v1/chat/completions", {"model": "mock", "messages": hi, "stream": True}, norm_stream),
        ("chat_stream_usage", "/v1/chat/completions", {"model": "mock", "messages": hi, "stream": True, "stream_options": {"include_usage": True}}, norm_stream),
        ("claude_chat", "/v1/chat/completions", {"model": "claude-mock", "messages": hi, "max_tokens": 16}, norm_chat),
        ("claude_stream_no_usage", "/v1/chat/completions", {"model": "claude-mock", "messages": hi, "max_tokens": 16, "stream": True}, norm_stream),
        ("claude_stream_usage", "/v1/chat/completions", {"model": "claude-mock", "messages": hi, "max_tokens": 16, "stream": True, "stream_options": {"include_usage": True}}, norm_stream),
        ("messages", "/v1/messages", {"model": "claude-mock", "messages": hi, "max_tokens": 16}, norm_messages),
        ("messages_stream", "/v1/messages", {"model": "claude-mock", "messages": hi, "max_tokens": 16, "stream": True}, norm_messages_stream),
        ("unknown_model", "/v1/chat/completions", {"model": "nope", "messages": hi}, None),
        ("bad_key", "/v1/chat/completions", {"model": "mock", "messages": hi}, None),
    ]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bin", default=str(ROOT / "bloodgate"))
    ap.add_argument("--mock", default=str(ROOT / "bench/bin/mock"))
    a = ap.parse_args()
    master = "sk-parity-" + secrets.token_hex(8)
    mock = T.Mock(a.mock, chunks=5, interval="5ms")
    cfg = ("model_list:\n"
           f"  - model_name: mock\n    litellm_params: {{ model: openai/mock, api_base: \"http://127.0.0.1:{mock.port}/v1\", api_key: os.environ/MOCK_KEY }}\n"
           f"  - model_name: claude-mock\n    litellm_params: {{ model: anthropic/claude-mock, api_base: \"http://127.0.0.1:{mock.port}\", api_key: os.environ/MOCK_KEY }}\n"
           "general_settings: { master_key: os.environ/BG_MASTER }\n")
    env = {"MOCK_KEY": "mock-upstream-key", "BG_MASTER": master}
    g = T.Gate(a.bin, cfg, env)
    tmp = tempfile.mkdtemp(prefix="parity-")
    ll_cfg = Path(tmp, "litellm.yaml")
    ll_cfg.write_text(cfg.replace("BG_MASTER", "LITELLM_MASTER_KEY") + "litellm_settings: { telemetry: false }\n")
    port = T.free_port()
    e = dict(os.environ, MOCK_KEY="mock-upstream-key", LITELLM_MASTER_KEY=master, LITELLM_LOCAL_MODEL_COST_MAP="True",
             LITELLM_LOG="ERROR", LITELLM_TELEMETRY="False", NO_PROXY="127.0.0.1,localhost")
    ll = subprocess.Popen([str(LITELLM), "--config", str(ll_cfg), "--host", "127.0.0.1", "--port", str(port)],
                          env=e, stdout=open(Path(tmp, "litellm.log"), "w"), stderr=subprocess.STDOUT)
    unexpected = 0
    try:
        end = time.time() + 120
        while not (_up(port) and T.http(port, "GET", "/health/liveliness")[0] == 200):
            if time.time() > end or ll.poll() is not None:
                print("LiteLLM did not start; see", tmp)
                return 1
            time.sleep(0.2)
        for name, path, body, fn in cases(master):
            key = "sk-wrong" if name == "bad_key" else master
            hdr = {"x-api-key": key, "anthropic-version": "2023-06-01"} if path == "/v1/messages" else {}
            res = {}
            for who, p in (("litellm", port), ("bloodgate", g.port)):
                st, _, out = T.http(p, "POST", path, body, key=None if hdr else key, headers=hdr, timeout=30)
                res[who] = fn(out) if (fn and st == 200) else norm_error(st, out)
            fields = sorted(set(res["litellm"]) | set(res["bloodgate"]))
            for f in fields:
                lv, bv = res["litellm"].get(f), res["bloodgate"].get(f)
                if lv == bv:
                    continue
                why = INTENDED.get((name, f))
                if why:
                    print(f"  intended  {name}.{f}: litellm={lv!r} bloodgate={bv!r} ({why})")
                else:
                    unexpected += 1
                    print(f"  DIFFERENT {name}.{f}: litellm={lv!r} bloodgate={bv!r}")
            print(f"{'same' if all(res['litellm'].get(f) == res['bloodgate'].get(f) or (name, f) in INTENDED for f in fields) else 'DIFF'}  {name}")
    finally:
        ll.terminate()
        ll.wait()
        g.stop()
        mock.stop()
    print(f"\n{unexpected} unexpected difference(s)")
    return 1 if unexpected else 0


def _up(port: int) -> bool:
    import socket
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
            return True
    except OSError:
        return False


if __name__ == "__main__":
    sys.exit(main())
