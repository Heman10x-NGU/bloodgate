#!/usr/bin/env python3
"""Integration tests: real sockets, the real bloodgate binary, and the Go mock provider.

    python3 tests/itest.py --stage m2 --bin ./bloodgate --mock bench/bin/mock --load bench/bin/load
    bench/.venv/bin/python tests/itest.py --sdk openai --bin ...

`--stage mN` runs every case from m0 up to mN, and fails if stage mN has no cases of its own.
Keys used here are random tokens made at run time. No provider key is ever read or written.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CASES: list[tuple[int, str, object]] = []


def case(stage: int):
    def wrap(fn):
        CASES.append((stage, fn.__name__, fn))
        return fn
    return wrap


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_port(port: int, timeout: float = 5.0) -> None:
    end = time.time() + timeout
    while time.time() < end:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.02)
    raise RuntimeError(f"port {port} never opened")


class Mock:
    def __init__(self, binary: str, tls: tuple[str, str] | None = None, chunks: int = 50, interval: str = "20ms"):
        self.port = free_port()
        args = [binary, "-addr", f"127.0.0.1:{self.port}", "-chunks", str(chunks), "-interval", interval]
        if tls:
            args += ["-tls-cert", tls[0], "-tls-key", tls[1]]
        self.proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        wait_port(self.port)
        self.scheme = "https" if tls else "http"

    def get(self, path: str):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=5) as r:
            return json.loads(r.read() or b"null")

    def stop(self):
        self.proc.kill()
        self.proc.wait()


class Gate:
    """One bloodgate process. Spend lines from stdout and warnings from stderr are kept."""

    def __init__(self, binary: str, config: str, env: dict[str, str] | None = None, args: list[str] | None = None):
        self.port = free_port()
        self.dir = tempfile.mkdtemp(prefix="bg-itest-")
        self.out = open(os.path.join(self.dir, "out"), "w+")
        self.err = open(os.path.join(self.dir, "err"), "w+")
        e = {"PATH": os.environ.get("PATH", ""), "BLOODGATE_LISTEN": f"127.0.0.1:{self.port}"}
        e.update(env or {})
        self.proc = subprocess.Popen([binary] + (args or []), stdin=subprocess.PIPE, stdout=self.out, stderr=self.err, env=e)
        self.proc.stdin.write(config.encode())
        self.proc.stdin.close()
        wait_port(self.port)
        # /health answers before the first DNS lookups finish; a model request sent then gets 502.
        end = time.time() + 5
        while time.time() < end:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health/readiness", timeout=1) as r:
                    if r.status == 200:
                        break
            except (urllib.error.URLError, OSError):
                pass
            time.sleep(0.01)

    def spend(self) -> list[dict]:
        time.sleep(0.25)  # the logger flushes every 100 ms
        self.out.flush()
        return [json.loads(l) for l in Path(self.out.name).read_text().splitlines() if l.strip()]

    def stderr(self) -> str:
        self.err.flush()
        return Path(self.err.name).read_text()

    def stop(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait()


def raw(port: int, data: bytes, read_timeout: float = 3.0, chunks: list[bytes] | None = None, delay: float = 0) -> bytes:
    """Sends `data` (or `chunks`, `delay` apart) on one connection and reads until close or timeout."""
    s = socket.create_connection(("127.0.0.1", port), timeout=read_timeout)
    try:
        for c in chunks or [data]:
            s.sendall(c)
            if delay:
                time.sleep(delay)
        out = b""
        while True:
            try:
                b = s.recv(65536)
            except socket.timeout:
                break
            if not b:
                break
            out += b
        return out
    finally:
        s.close()


def http(port: int, method: str, path: str, body: bytes | dict | None = None, key: str | None = None,
         headers: dict[str, str] | None = None, timeout: float = 10) -> tuple[int, dict[str, str], bytes]:
    if isinstance(body, dict):
        body = json.dumps(body).encode()
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=body, method=method)
    req.add_header("Content-Type", "application/json")
    if key:
        req.add_header("Authorization", f"Bearer {key}")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read()


def sse_data(body: bytes) -> list[str]:
    return [l[6:] for l in body.decode().replace("\r\n", "\n").split("\n") if l.startswith("data: ")]


def chat(model: str = "mock", stream: bool = False, **extra) -> dict:
    d = {"model": model, "messages": [{"role": "user", "content": "hello"}], "stream": stream}
    d.update(extra)
    return d


def key_pair() -> tuple[str, str]:
    k = "sk-itest-" + secrets.token_hex(12)
    return k, "sha256:" + hashlib.sha256(k.encode()).hexdigest()


def config(mock: Mock, extra_models: str = "", keys: str = "", tail: str = "", price: bool = False) -> str:
    info = "    model_info: { input_cost_per_token: 0.000001, output_cost_per_token: 0.000002 }\n" if price else ""
    return (
        "model_list:\n"
        "  - model_name: mock\n"
        f"    litellm_params: {{ model: openai/mock, api_base: \"{mock.scheme}://localhost:{mock.port}/v1\", api_key: os.environ/MOCK_KEY }}\n"
        + info
        + "  - model_name: other\n"
        f"    litellm_params: {{ model: openai/other, api_base: \"{mock.scheme}://localhost:{mock.port}/v1\", api_key: os.environ/MOCK_KEY }}\n"
        + extra_models
        + "general_settings: { master_key: os.environ/BG_MASTER }\n"
        + (f"bloodgate:\n  keys:\n{keys}" if keys else "")
        + tail
    )


class Ctx:
    def __init__(self, a):
        self.bin, self.mock_bin, self.load_bin = a.bin, a.mock, a.load
        self.master = "sk-master-" + secrets.token_hex(8)
        self.env = {"MOCK_KEY": "mock-upstream-key", "BG_MASTER": self.master}
        self._stop: list = []

    def mock(self, **kw) -> Mock:
        m = Mock(self.mock_bin, **kw)
        self._stop.append(m)
        return m

    def gate(self, cfg: str, env: dict | None = None, args: list[str] | None = None) -> Gate:
        e = dict(self.env)
        e.update(env or {})
        g = Gate(self.bin, cfg, e, args)
        self._stop.append(g)
        return g

    def run(self, args: list[str], cfg: str, env: dict | None = None) -> subprocess.CompletedProcess:
        e = {"PATH": os.environ.get("PATH", "")}
        e.update(self.env)
        e.update(env or {})
        return subprocess.run([self.bin] + args, input=cfg.encode(), capture_output=True, env=e, timeout=10)

    def cleanup(self):
        for x in reversed(self._stop):
            x.stop()
        self._stop.clear()


def certs() -> tuple[str, str, str, str, str]:
    subprocess.run(["bash", str(ROOT / "tests/gen_certs.sh")], check=True, capture_output=True)
    d = ROOT / "tests/certs"
    return str(d / "ca.pem"), str(d / "good.pem"), str(d / "good.key"), str(d / "expired.pem"), str(d / "expired.key")


# ------------------------------------------------------------------------------------------ m0

@case(0)
def health_needs_no_key(c: Ctx):
    g = c.gate(config(c.mock()))
    st, _, body = http(g.port, "GET", "/health")
    assert st == 200 and json.loads(body)["status"] == "healthy", body


@case(0)
def unknown_or_missing_key_is_401(c: Ctx):
    g = c.gate(config(c.mock()))
    assert http(g.port, "POST", "/v1/chat/completions", chat())[0] == 401
    st, _, body = http(g.port, "POST", "/v1/chat/completions", chat(), key="sk-wrong")
    assert st == 401 and json.loads(body)["error"]["type"] == "authentication_error", body


@case(0)
def non_streaming_chat_and_its_spend_line(c: Ctx):
    m = c.mock()
    g = c.gate(config(m, price=True))
    st, h, body = http(g.port, "POST", "/v1/chat/completions", chat(), key=c.master)
    assert st == 200, body
    assert json.loads(body)["choices"][0]["message"]["content"] == "ok"
    seen = m.get("/_mock/last")
    assert seen["headers"]["authorization"] == "Bearer mock-upstream-key", "upstream key not swapped in"
    assert c.master not in json.dumps(seen), "the client's key leaked upstream"
    rec = g.spend()[-1]
    assert rec["key"] == "master" and rec["status"] == 200 and rec["input_tokens"] == 10 and rec["output_tokens"] == 2, rec
    # 10 * $0.000001 + 2 * $0.000002
    assert rec["cost_usd"] == "0.000014000" and rec["priced"] is True, rec


@case(0)
def streaming_chat_counts_usage_without_showing_it(c: Ctx):
    m = c.mock(chunks=5, interval="5ms")
    g = c.gate(config(m))
    st, h, body = http(g.port, "POST", "/v1/chat/completions", chat(stream=True), key=c.master)
    data = sse_data(body)
    assert st == 200 and h["content-type"].startswith("text/event-stream")
    assert data[-1] == "[DONE]" and len(data) == 7, data
    assert not any('"usage"' in d for d in data), "client did not ask for usage but got it"
    assert json.loads(m.get("/_mock/last")["body"])["stream_options"]["include_usage"] is True
    rec = g.spend()[-1]
    assert rec["stream"] and rec["output_tokens"] == 5 and not rec["estimated"], rec


@case(0)
def usage_event_when_asked_has_empty_choices(c: Ctx):
    g = c.gate(config(c.mock(chunks=3, interval="5ms")))
    _, _, body = http(g.port, "POST", "/v1/chat/completions", chat(stream=True, stream_options={"include_usage": True}), key=c.master)
    usage = [json.loads(d) for d in sse_data(body) if '"usage"' in d]
    assert len(usage) == 1 and usage[0]["choices"] == [] and usage[0]["usage"]["completion_tokens"] == 3, usage


@case(0)
def usage_text_inside_a_message_does_not_change_spend(c: Ctx):
    g = c.gate(config(c.mock()))
    body = {"model": "mock", "messages": [{"role": "user", "content": '"usage":{"prompt_tokens":999}'}]}
    assert http(g.port, "POST", "/v1/chat/completions", body, key=c.master)[0] == 200
    assert g.spend()[-1]["input_tokens"] == 10


@case(0)
def virtual_key_is_limited_to_its_models(c: Ctx):
    k, h = key_pair()
    g = c.gate(config(c.mock(), keys=f"    - {{ name: team-a, hash: \"{h}\", models: [ mock ] }}\n"))
    assert http(g.port, "POST", "/v1/chat/completions", chat(), key=k)[0] == 200
    st, _, body = http(g.port, "POST", "/v1/chat/completions", chat("other"), key=k)
    assert st == 403, body
    assert g.spend()[-1]["key"] == "team-a"


@case(0)
def tls_upstream_streams_and_bad_certs_fail(c: Ctx):
    ca, good, gkey, exp, ekey = certs()
    m = c.mock(tls=(good, gkey), chunks=5, interval="5ms")
    bad = c.mock(tls=(exp, ekey))
    extra = ("  - model_name: expired\n"
             f"    litellm_params: {{ model: openai/mock, api_base: \"https://localhost:{bad.port}/v1\" }}\n")
    g = c.gate(config(m, extra_models=extra), env={"BLOODGATE_EXTRA_CA_PEM": Path(ca).read_text()})
    assert "PRE-ALPHA" in g.stderr(), "TLS warning missing"
    st, _, body = http(g.port, "POST", "/v1/chat/completions", chat(stream=True), key=c.master)
    assert st == 200 and sse_data(body)[-1] == "[DONE]", body
    assert http(g.port, "POST", "/v1/chat/completions", chat("expired"), key=c.master)[0] == 502


@case(0)
def tls_needs_the_extra_ca(c: Ctx):
    _, good, gkey, _, _ = certs()
    g = c.gate(config(c.mock(tls=(good, gkey))))
    assert http(g.port, "POST", "/v1/chat/completions", chat(), key=c.master)[0] == 502


@case(0)
def no_tls_warning_for_plain_upstreams(c: Ctx):
    g = c.gate(config(c.mock()))
    assert "PRE-ALPHA" not in g.stderr()


@case(0)
def two_hundred_streams_without_errors(c: Ctx):
    m = c.mock(chunks=20, interval="20ms")
    g = c.gate(config(m))
    out = subprocess.run([c.load_bin, "-url", f"http://127.0.0.1:{g.port}/v1/chat/completions", "-key", c.master,
                          "-c", "200", "-d", "3s", "-json"], capture_output=True, timeout=60)
    r = json.loads(out.stdout)
    assert r["failed"] == 0 and r["ok"] >= 200, r


# ------------------------------------------------------------------------------------------ m1

@case(1)
def smuggling_shapes_are_refused(c: Ctx):
    g = c.gate(config(c.mock()))
    a = f"Authorization: Bearer {c.master}\r\n"
    shapes = {
        f"POST /v1/chat/completions HTTP/1.1\r\n{a}Content-Length: 4\r\nTransfer-Encoding: chunked\r\n\r\n": 400,
        f"POST /v1/chat/completions HTTP/1.1\r\n{a}Content-Length: 4\r\nContent-Length: 5\r\n\r\n": 400,
        f"POST /v1/chat/completions HTTP/1.1\r\n{a}X-A: 1\r\n folded\r\n\r\n": 400,
        f"POST /v1/chat/completions HTTP/1.1\r\n{a}Transfer-Encoding: gzip, chunked\r\n\r\n": 501,
        f"POST /v1/chat/completions HTTP/1.1\n{a}\r\n": 400,
        f"POST /v1/chat/completions HTTP/2.0\r\n{a}\r\n": 505,
        f"POST /v1/chat/completions HTTP/1.1\r\n{a}Content-Length: -1\r\n\r\n": 400,
    }
    for req, want in shapes.items():
        got = raw(g.port, req.encode(), read_timeout=2)
        assert got.startswith(f"HTTP/1.1 {want} ".encode()), (req, got[:80])
        assert b"Connection: close" in got, "a refused request must close the connection"


@case(1)
def chunked_request_body_and_expect_continue(c: Ctx):
    g = c.gate(config(c.mock()))
    body = json.dumps(chat()).encode()
    head = (f"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {c.master}\r\n"
            "Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n").encode()
    framed = b"%x\r\n%s\r\n0\r\n\r\n" % (len(body), body)
    got = raw(g.port, head + framed)
    assert got.startswith(b"HTTP/1.1 200 "), got[:200]
    head = (f"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {c.master}\r\n"
            f"Content-Length: {len(body)}\r\nExpect: 100-continue\r\nConnection: close\r\n\r\n").encode()
    got = raw(g.port, b"", chunks=[head, body], delay=0.3)
    assert got.startswith(b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 200 "), got[:200]


@case(1)
def bad_key_is_refused_before_the_body_arrives(c: Ctx):
    g = c.gate(config(c.mock()))
    got = raw(g.port, b"POST /v1/chat/completions HTTP/1.1\r\nAuthorization: Bearer nope\r\nContent-Length: 1000000\r\n\r\n", read_timeout=2)
    assert got.startswith(b"HTTP/1.1 401 "), got[:80]


@case(1)
def one_byte_at_a_time(c: Ctx):
    g = c.gate(config(c.mock()))
    body = json.dumps(chat()).encode()
    req = (f"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {c.master}\r\n"
           f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n").encode() + body
    got = raw(g.port, b"", chunks=[req[i:i + 1] for i in range(len(req))], delay=0.001, read_timeout=5)
    assert got.startswith(b"HTTP/1.1 200 "), got[:120]


@case(1)
def pipelined_requests_answer_in_order(c: Ctx):
    g = c.gate(config(c.mock()))
    body = json.dumps(chat()).encode()
    one = (f"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {c.master}\r\n"
           f"Content-Length: {len(body)}\r\n\r\n").encode() + body
    got = raw(g.port, one + one + b"GET /health HTTP/1.1\r\nConnection: close\r\n\r\n", read_timeout=5)
    assert got.count(b"HTTP/1.1 200 ") == 3, got[:400]
    assert got.rstrip().endswith(b'{"status":"healthy"}')


@case(1)
def body_over_the_limit_is_413(c: Ctx):
    g = c.gate(config(c.mock()), env={"BLOODGATE_MAX_BODY_MB": "1"})
    got = raw(g.port, f"POST /v1/chat/completions HTTP/1.1\r\nAuthorization: Bearer {c.master}\r\nContent-Length: 2000000\r\n\r\n".encode(), read_timeout=2)
    assert got.startswith(b"HTTP/1.1 413 "), got[:80]


@case(1)
def bad_json_and_missing_model_are_400(c: Ctx):
    g = c.gate(config(c.mock()))
    assert http(g.port, "POST", "/v1/chat/completions", b"{not json", key=c.master)[0] == 400
    assert http(g.port, "POST", "/v1/chat/completions", {"messages": []}, key=c.master)[0] == 400
    assert http(g.port, "POST", "/v1/chat/completions", chat("nope"), key=c.master)[0] == 404
    dup = b'{"model":"mock","model":"other","messages":[]}'
    assert http(g.port, "POST", "/v1/chat/completions", dup, key=c.master)[0] == 400


@case(1)
def upstream_connections_are_reused(c: Ctx):
    # Each reactor keeps its own pool, so one reactor makes the count exact.
    g = c.gate(config(c.mock()), env={"BLOODGATE_REACTORS": "1"})
    for _ in range(10):
        assert http(g.port, "POST", "/v1/chat/completions", chat(), key=c.master)[0] == 200
    _, _, m = http(g.port, "GET", "/metrics", key=c.master)
    text = m.decode()
    vals = {l.split()[0]: l.split()[1] for l in text.splitlines() if l and not l.startswith("#")}
    new = int(vals["bloodgate_upstream_connections_new_total"])
    reused = int(vals["bloodgate_upstream_connections_reused_total"])
    assert new <= 2 and reused >= 8, (new, reused)


@case(1)
def a_client_that_stops_reading_does_not_stall_others(c: Ctx):
    m = c.mock(chunks=400, interval="1ms")
    g = c.gate(config(m))
    body = json.dumps(chat(stream=True)).encode()
    s = socket.create_connection(("127.0.0.1", g.port))
    s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    s.sendall((f"POST /v1/chat/completions HTTP/1.1\r\nAuthorization: Bearer {c.master}\r\nContent-Length: {len(body)}\r\n\r\n").encode() + body)
    time.sleep(1.0)
    st, _, _ = http(g.port, "POST", "/v1/chat/completions", chat(), key=c.master, timeout=3)
    assert st == 200
    s.close()


@case(1)
def a_closing_client_that_stops_reading_is_cut_off(c: Ctx):
    # About 700 KB: more than the socket buffers hold, less than the 1 MB backpressure limit, so
    # the upstream finishes and the slot waits in C_CLOSING with unsent bytes.
    m = c.mock(chunks=4000, interval="10us")
    g = c.gate(config(m), env={"BLOODGATE_REACTORS": "1"})
    body = json.dumps(chat(stream=True)).encode()
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    s.connect(("127.0.0.1", g.port))
    s.sendall((f"POST /v1/chat/completions HTTP/1.1\r\nAuthorization: Bearer {c.master}\r\nConnection: close\r\n"
               f"Content-Length: {len(body)}\r\n\r\n").encode() + body)
    time.sleep(6.5)  # the close deadline is 5 s
    s.settimeout(3)
    got = b""
    try:
        while (b := s.recv(65536)):
            got += b
    except socket.timeout:
        raise AssertionError(f"slot still open after the close deadline ({len(got)} bytes read)")
    finally:
        s.close()
    assert b"[DONE]" not in got and len(got) < 700_000, len(got)
    assert "bloodgate_upstream_connections_new_total 1" in http(g.port, "GET", "/metrics", key=c.master)[2].decode()


@case(1)
def client_disconnect_mid_stream_is_noticed(c: Ctx):
    m = c.mock(chunks=200, interval="10ms")
    g = c.gate(config(m))
    body = json.dumps(chat(stream=True)).encode()
    s = socket.create_connection(("127.0.0.1", g.port))
    s.sendall((f"POST /v1/chat/completions HTTP/1.1\r\nAuthorization: Bearer {c.master}\r\nContent-Length: {len(body)}\r\n\r\n").encode() + body)
    s.recv(1000)
    s.close()
    time.sleep(0.5)
    text = http(g.port, "GET", "/metrics", key=c.master)[2].decode()
    assert "bloodgate_client_disconnects_total 1" in text, text
    assert "bloodgate_open_streams 0" in text


@case(1)
def idle_client_is_closed_after_the_head_timeout(c: Ctx):
    g = c.gate(config(c.mock()))
    t = time.time()
    got = raw(g.port, b"POST /v1/chat/completions HTTP/1.1\r\n", read_timeout=15)
    took = time.time() - t
    assert 9 <= took <= 13, took
    assert got.startswith(b"HTTP/1.1 408 ") or got == b"", got[:80]


# ------------------------------------------------------------------------------------------ m2

@case(2)
def check_prints_a_table_and_masks_keys(c: Ctx):
    m = c.mock()
    cfg = config(m).replace("api_key: os.environ/MOCK_KEY", "api_key: sk-written-in-config-1234")
    r = c.run(["check"], cfg)
    out = r.stdout.decode()
    assert r.returncode == 0, r.stderr
    assert "sk-written-in-config" not in out and "****1234" in out, out
    assert "prefer `os.environ/NAME`" in r.stderr.decode()


@case(2)
def config_errors_exit_2_with_a_message(c: Ctx):
    r = c.run(["check"], "model_list: []\n")
    assert r.returncode == 2 and b"non-empty" in r.stderr, r.stderr
    r = c.run(["check"], "model_list:\n  - model_name: m\n    litellm_params: { model: openai/m }\nlitellm_settings: { callbacks: [ x ] }\n")
    assert r.returncode == 2 and b"changes safety behavior" in r.stderr, r.stderr
    r = c.run(["check"], "model_list:\n  - model_name: m\n    litellm_params: { model: openai/m }\ngeneral_settings: { master_key: os.environ/NOT_SET_ANYWHERE }\n")
    assert r.returncode == 2 and b"NOT_SET_ANYWHERE" in r.stderr, r.stderr


@case(2)
def keygen_prints_a_key_and_its_hash(c: Ctx):
    r = subprocess.run([c.bin, "keygen"], capture_output=True, timeout=5)
    lines = r.stdout.decode().splitlines()
    key = lines[0].split()[1]
    hsh = lines[1].split()[1]
    assert key.startswith("sk-bg-") and hsh == "sha256:" + hashlib.sha256(key.encode()).hexdigest()


@case(2)
def key_rpm_limit_gives_429_with_retry_after(c: Ctx):
    k, h = key_pair()
    g = c.gate(config(c.mock(), keys=f"    - {{ name: slow, hash: \"{h}\", rpm: 3 }}\n"))
    codes = [http(g.port, "POST", "/v1/chat/completions", chat(), key=k) for _ in range(4)]
    assert [x[0] for x in codes] == [200, 200, 200, 429], [x[0] for x in codes]
    assert int(codes[3][1]["retry-after"]) >= 1


@case(2)
def budget_stops_a_key_and_spend_offset_counts(c: Ctx):
    k, h = key_pair()
    k2, h2 = key_pair()
    keys = (f"    - {{ name: tiny, hash: \"{h}\", max_budget: 0.00002 }}\n"
            f"    - {{ name: spent, hash: \"{h2}\", max_budget: 1, spend_offset: 1 }}\n")
    g = c.gate(config(c.mock(), keys=keys, price=True))
    assert http(g.port, "POST", "/v1/chat/completions", chat(), key=k)[0] == 200
    assert http(g.port, "POST", "/v1/chat/completions", chat(), key=k)[0] == 200
    st, _, body = http(g.port, "POST", "/v1/chat/completions", chat(), key=k)
    # Plan section 8: a spent budget is 429, without Retry-After (waiting will not help).
    assert st == 429 and b"budget" in body.lower(), (st, body)
    assert http(g.port, "POST", "/v1/chat/completions", chat(), key=k2)[0] == 429
    spend = json.loads(http(g.port, "GET", "/admin/spend", key=c.master)[2])
    tiny = [x for x in spend["keys"] if x["name"] == "tiny"][0]
    assert tiny["spend_usd"] == "0.000028000", tiny


@case(2)
def models_list_follows_the_key(c: Ctx):
    k, h = key_pair()
    g = c.gate(config(c.mock(), keys=f"    - {{ name: a, hash: \"{h}\", models: [ other ] }}\n"))
    ids = [m["id"] for m in json.loads(http(g.port, "GET", "/v1/models", key=k)[2])["data"]]
    assert ids == ["other"], ids
    ids = [m["id"] for m in json.loads(http(g.port, "GET", "/v1/models", key=c.master)[2])["data"]]
    assert ids == ["mock", "other"], ids


@case(2)
def admin_routes_need_the_master_key(c: Ctx):
    k, h = key_pair()
    g = c.gate(config(c.mock(), keys=f"    - {{ name: a, hash: \"{h}\" }}\n"))
    assert http(g.port, "GET", "/admin/spend", key=k)[0] == 403
    assert http(g.port, "GET", "/metrics", key=k)[0] == 403
    assert http(g.port, "GET", "/metrics", key=c.master)[0] == 200


@case(2)
def embeddings_and_responses_relay(c: Ctx):
    m = c.mock()
    g = c.gate(config(m))
    st, _, body = http(g.port, "POST", "/v1/embeddings", {"model": "mock", "input": "hi"}, key=c.master)
    assert st == 200 and json.loads(body)["data"][0]["embedding"] == [0.1, 0.2, 0.3], body
    assert m.get("/_mock/last")["path"] == "/v1/embeddings"
    st, _, body = http(g.port, "POST", "/v1/responses", {"model": "mock", "input": "hi"}, key=c.master)
    assert st == 200 and json.loads(body)["status"] == "completed", body
    rec = g.spend()[-1]
    assert rec["input_tokens"] == 10 and rec["output_tokens"] == 2, rec


@case(2)
def upstream_model_name_is_rewritten(c: Ctx):
    m = c.mock()
    extra = ("  - model_name: alias\n"
             f"    litellm_params: {{ model: openai/real-name, api_base: \"http://localhost:{m.port}/v1\" }}\n")
    g = c.gate(config(m, extra_models=extra))
    assert http(g.port, "POST", "/v1/chat/completions", chat("alias"), key=c.master)[0] == 200
    assert json.loads(m.get("/_mock/last")["body"])["model"] == "real-name"


# ------------------------------------------------------------------------------------------ m3

def anthropic_config(m: Mock, extra: str = "") -> str:
    return (
        "model_list:\n"
        "  - model_name: claude\n"
        f"    litellm_params: {{ model: anthropic/claude-mock, api_base: \"http://localhost:{m.port}\", api_key: os.environ/MOCK_KEY }}\n"
        "    model_info: { input_cost_per_token: 0.000003, output_cost_per_token: 0.000015 }\n"
        + extra
        + "general_settings: { master_key: os.environ/BG_MASTER }\n"
    )


@case(3)
def chat_to_anthropic_request_is_translated(c: Ctx):
    m = c.mock()
    g = c.gate(anthropic_config(m))
    body = {"model": "claude", "messages": [{"role": "system", "content": "be brief"}, {"role": "user", "content": "hi"}],
            "max_tokens": 33, "stop": ["X"], "seed": 4}
    st, _, out = http(g.port, "POST", "/v1/chat/completions", body, key=c.master)
    assert st == 400 and b"drop_params" in out, (st, out)  # seed is refused without drop_params
    del body["seed"]
    st, _, out = http(g.port, "POST", "/v1/chat/completions", body, key=c.master)
    assert st == 200, out
    seen = m.get("/_mock/last")
    sent = json.loads(seen["body"])
    assert seen["path"] == "/v1/messages" and seen["headers"]["x-api-key"] == "mock-upstream-key"
    assert seen["headers"]["anthropic-version"] == "2023-06-01" and "authorization" not in seen["headers"]
    assert sent == {"model": "claude-mock", "max_tokens": 33, "system": [{"type": "text", "text": "be brief"}],
                    "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}], "stop_sequences": ["X"]}, sent
    reply = json.loads(out)
    assert reply["object"] == "chat.completion" and reply["model"] == "claude"
    assert reply["choices"][0]["message"] == {"role": "assistant", "content": "ok"} and reply["choices"][0]["finish_reason"] == "stop"
    assert reply["usage"]["prompt_tokens"] == 10 and reply["usage"]["completion_tokens"] == 2
    rec = g.spend()[-1]
    assert rec["input_tokens"] == 10 and rec["output_tokens"] == 2 and rec["cost_usd"] == "0.000060000", rec


@case(3)
def anthropic_stream_becomes_chat_chunks(c: Ctx):
    m = c.mock(chunks=4, interval="5ms")
    g = c.gate(anthropic_config(m))
    st, h, out = http(g.port, "POST", "/v1/chat/completions", chat("claude", stream=True, stream_options={"include_usage": True}), key=c.master)
    assert st == 200 and h["content-type"].startswith("text/event-stream")
    data = sse_data(out)
    assert data[-1] == "[DONE]", data[-3:]
    chunks = [json.loads(d) for d in data[:-1]]
    assert all(x["object"] == "chat.completion.chunk" and x["model"] == "claude" for x in chunks)
    assert chunks[0]["choices"][0]["delta"]["role"] == "assistant"
    text = "".join(x["choices"][0]["delta"].get("content", "") for x in chunks if x["choices"])
    assert text.count("ts:") == 4, text
    assert [x["choices"][0]["finish_reason"] for x in chunks if x["choices"] and x["choices"][0]["finish_reason"]] == ["stop"]
    usage = chunks[-1]
    assert usage["choices"] == [] and usage["usage"]["completion_tokens"] == 4 and usage["usage"]["prompt_tokens"] == 10, usage
    assert json.loads(m.get("/_mock/last")["body"])["stream"] is True
    rec = g.spend()[-1]
    assert rec["stream"] and rec["output_tokens"] == 4 and rec["input_tokens"] == 10, rec


@case(3)
def anthropic_errors_reach_the_client_in_openai_form(c: Ctx):
    m = c.mock()
    extra = ("  - model_name: busy\n"
             f"    litellm_params: {{ model: anthropic/claude-mock-errevent, api_base: \"http://localhost:{m.port}\" }}\n")
    g = c.gate(anthropic_config(m, extra))
    st, _, out = http(g.port, "POST", "/v1/chat/completions", chat("busy", stream=True), key=c.master)
    err = json.loads(out)["error"]
    assert st == 502 and err["code"] == "502", (st, out)
    st, _, out = http(g.port, "POST", "/v1/chat/completions", {"model": "claude", "messages": [{"role": "wizard", "content": "x"}]}, key=c.master)
    assert st == 400 and "unknown message role" in json.loads(out)["error"]["message"], out


@case(3)
def a_cut_translated_stream_ends_with_an_error_and_no_done(c: Ctx):
    m = c.mock(interval="5ms")
    extra = ("  - model_name: cut\n"
             f"    litellm_params: {{ model: anthropic/claude-mock-cut, api_base: \"http://localhost:{m.port}\" }}\n")
    g = c.gate(anthropic_config(m, extra))
    body = json.dumps(chat("cut", stream=True)).encode()
    out = raw(g.port, (f"POST /v1/chat/completions HTTP/1.1\r\nAuthorization: Bearer {c.master}\r\n"
                       f"Content-Length: {len(body)}\r\n\r\n").encode() + body, read_timeout=5)
    # The connection closes without the final empty chunk, so no client can take this for a full answer.
    assert not out.endswith(b"0\r\n\r\n"), out[-40:]
    data = [l for l in out.decode().split("\r\n") if l.startswith("data: ")]
    assert not any("[DONE]" in d for d in data) and '"error"' in data[-1], data[-2:]
    rec = g.spend()[-1]
    assert rec["status"] == 502 and rec["stream"], rec


@case(3)
def messages_relay_keeps_the_clients_version_header(c: Ctx):
    m = c.mock()
    g = c.gate(anthropic_config(m))
    st, _, out = http(g.port, "POST", "/v1/messages", {"model": "claude", "max_tokens": 5, "messages": [{"role": "user", "content": "hi"}]},
                      headers={"x-api-key": c.master, "anthropic-version": "2023-06-01", "anthropic-beta": "tools-2024"})
    assert st == 200 and json.loads(out)["type"] == "message", out
    seen = m.get("/_mock/last")
    assert seen["headers"]["anthropic-beta"] == "tools-2024" and json.loads(seen["body"])["model"] == "claude-mock"


# ------------------------------------------------------------------------------------------ m4
# v1 relays Gemini through Google's OpenAI-compatible endpoint and does not translate
# /v1/messages to OpenAI-format upstreams (PLAN.md section 11, cuts 2 and 3).

def gemini_config(m: Mock, base: bool = True) -> str:
    api_base = f", api_base: \"http://localhost:{m.port}/v1beta/openai\"" if base else ""
    return (
        "model_list:\n"
        "  - model_name: flash\n"
        f"    litellm_params: {{ model: gemini/gemini-2.5-flash{api_base}, api_key: os.environ/MOCK_KEY }}\n"
        "general_settings: { master_key: os.environ/BG_MASTER }\n"
    )


@case(4)
def gemini_prefix_defaults_to_googles_openai_endpoint(c: Ctx):
    r = c.run(["check"], gemini_config(c.mock(), base=False))
    out = r.stdout.decode()
    assert r.returncode == 0, r.stderr
    assert "gemini/gemini-2.5-flash at https://generativelanguage.googleapis.com:443/v1beta/openai" in out, out
    assert "$0.300000000 in / $2.500000000 out per 1M tokens" in out, out


@case(4)
def gemini_chat_is_relayed_with_a_bearer_key_and_priced(c: Ctx):
    m = c.mock()
    g = c.gate(gemini_config(m))
    st, _, out = http(g.port, "POST", "/v1/chat/completions", chat("flash"), key=c.master)
    assert st == 200 and json.loads(out)["choices"][0]["message"]["content"], out
    seen = m.get("/_mock/last")
    assert seen["path"] == "/v1beta/openai/chat/completions", seen["path"]
    assert seen["headers"]["authorization"] == "Bearer mock-upstream-key" and "x-goog-api-key" not in seen["headers"]
    assert json.loads(seen["body"])["model"] == "gemini-2.5-flash"
    rec = g.spend()[-1]
    assert rec["model"] == "flash" and rec["priced"] and rec["cost_usd"] == "0.000008000", rec
    st, _, out = http(g.port, "POST", "/v1/chat/completions", chat("flash", stream=True), key=c.master)
    data = sse_data(out)
    assert st == 200 and data[-1] == "[DONE]" and len(data) > 2, data[-3:]
    assert g.spend()[-1]["output_tokens"] > 0


@case(4)
def messages_to_an_openai_format_model_is_a_clear_400(c: Ctx):
    g = c.gate(config(c.mock()))
    st, _, out = http(g.port, "POST", "/v1/messages", {"model": "mock", "max_tokens": 5, "messages": [{"role": "user", "content": "hi"}]},
                      headers={"x-api-key": c.master, "anthropic-version": "2023-06-01"})
    assert st == 400 and b"supports this endpoint" in out, (st, out)


# ------------------------------------------------------------------------------------------ m5

def pair_config(m: Mock, bad: str, extra: str = "", tail: str = "") -> str:
    """Group `rel`: a failing deployment tried first (order 1), then a good one (order 2)."""
    return (
        "model_list:\n"
        "  - model_name: rel\n"
        f"    litellm_params: {{ model: openai/{bad}, api_base: \"http://localhost:{m.port}/v1\", order: 1, timeout: 1 }}\n"
        "  - model_name: rel\n"
        f"    litellm_params: {{ model: openai/mock, api_base: \"http://localhost:{m.port}/v1\", order: 2 }}\n"
        + extra
        + "general_settings: { master_key: os.environ/BG_MASTER }\n"
        + tail
    )


def metric(g: Gate, master: str, name: str) -> int:
    _, _, out = http(g.port, "GET", "/metrics", key=master)
    for line in out.decode().splitlines():
        if line.startswith(f"bloodgate_{name} "):
            return int(line.split()[1])
    raise AssertionError(f"metric {name} missing")


def one_clean_stream(out: bytes) -> list[dict]:
    data = sse_data(out)
    assert data[-1] == "[DONE]" and data.count("[DONE]") == 1, data[-3:]
    chunks = [json.loads(d) for d in data[:-1]]
    assert not any("error" in ch for ch in chunks), chunks[:2]
    return chunks


@case(5)
def each_upstream_failure_falls_back_to_one_clean_answer(c: Ctx):
    m = c.mock(chunks=5, interval="5ms")
    dead = free_port()  # nothing listens here
    modes = {"mock-429": None, "mock-500": None, "mock-slow": None, "mock-errevent": None, "refused": dead}
    for bad, port in modes.items():
        cfg = pair_config(m, bad)
        if port:
            cfg = cfg.replace(f"model: openai/{bad}, api_base: \"http://localhost:{m.port}/v1\"",
                              f"model: openai/mock, api_base: \"http://localhost:{port}/v1\"")
        g = c.gate(cfg)
        m.get("/_mock/reset")
        st, h, out = http(g.port, "POST", "/v1/chat/completions", chat("rel", stream=True), key=c.master)
        assert st == 200, (bad, st, out)
        chunks = one_clean_stream(out)
        assert sum(ch["choices"][0]["delta"].get("content", "").count("ts:") for ch in chunks if ch["choices"]) == 5, bad
        hits = m.get("/_mock/hits")
        assert hits.get("mock") == 1 and (port or hits.get(bad) == 1), (bad, hits)
        if bad != "mock-errevent":
            st, _, out = http(g.port, "POST", "/v1/chat/completions", chat("rel"), key=c.master)
            assert st == 200 and json.loads(out)["choices"][0]["message"]["content"] == "ok", (bad, st, out)
        assert metric(g, c.master, "retries_total") >= 1, bad
        g.stop()


@case(5)
def every_deployment_429_returns_429_with_retry_after(c: Ctx):
    m = c.mock()
    cfg = config(m, extra_models="  - model_name: busy\n"
                 f"    litellm_params: {{ model: openai/mock-429, api_base: \"http://localhost:{m.port}/v1\" }}\n")
    g = c.gate(cfg)
    st, h, out = http(g.port, "POST", "/v1/chat/completions", chat("busy"), key=c.master)
    assert st == 429 and int(h["retry-after"]) >= 1, (st, h, out)
    assert json.loads(out)["error"]["message"], out


@case(5)
def fallbacks_move_to_another_group(c: Ctx):
    m = c.mock()
    extra = ("  - model_name: broken\n"
             f"    litellm_params: {{ model: openai/mock-500, api_base: \"http://localhost:{m.port}/v1\" }}\n")
    g = c.gate(config(m, extra_models=extra, tail="router_settings: { fallbacks: [ { broken: [ mock ] } ] }\n"))
    st, h, out = http(g.port, "POST", "/v1/chat/completions", chat("broken"), key=c.master)
    assert st == 200 and json.loads(out)["choices"][0]["message"]["content"] == "ok", (st, out)
    assert h.get("x-litellm-attempted-fallbacks") == "1", h
    assert metric(g, c.master, "fallbacks_total") == 1
    rec = g.spend()[-1]
    assert rec["model"] == "broken" and rec["upstream_model"] == "mock" and rec["status"] == 200, rec


@case(5)
def breaker_opens_after_allowed_fails_then_lets_one_probe_through(c: Ctx):
    m = c.mock()
    extra = ("  - model_name: flaky\n"
             f"    litellm_params: {{ model: openai/mock-500, api_base: \"http://localhost:{m.port}/v1\" }}\n")
    g = c.gate(config(m, extra_models=extra, tail="router_settings: { allowed_fails: 2, cooldown_time: 2, num_retries: 0 }\n"))
    m.get("/_mock/reset")
    codes = [http(g.port, "POST", "/v1/chat/completions", chat("flaky"), key=c.master)[0] for _ in range(4)]
    assert codes[:2] == [500, 500] or codes[:2] == [502, 502], codes
    assert codes[2:] == [503, 503], codes
    assert m.get("/_mock/hits").get("mock-500") == 2, m.get("/_mock/hits")
    time.sleep(2.2)
    http(g.port, "POST", "/v1/chat/completions", chat("flaky"), key=c.master)
    assert m.get("/_mock/hits").get("mock-500") == 3  # the probe


@case(5)
def a_cut_stream_ends_with_an_error_no_done_and_an_estimated_spend(c: Ctx):
    m = c.mock(interval="5ms")
    extra = ("  - model_name: cut\n"
             f"    litellm_params: {{ model: openai/mock-cut, api_base: \"http://localhost:{m.port}/v1\" }}\n")
    g = c.gate(config(m, extra_models=extra))
    body = json.dumps(chat("cut", stream=True)).encode()
    out = raw(g.port, (f"POST /v1/chat/completions HTTP/1.1\r\nAuthorization: Bearer {c.master}\r\n"
                       f"Content-Length: {len(body)}\r\n\r\n").encode() + body, read_timeout=5)
    assert not out.endswith(b"0\r\n\r\n"), out[-40:]
    data = [l for l in out.decode().split("\r\n") if l.startswith("data: ")]
    assert sum("ts:" in d for d in data) == 5, data
    assert not any("[DONE]" in d for d in data) and '"error"' in data[-1], data[-2:]
    rec = g.spend()[-1]
    assert rec["estimated"] is True and rec["output_tokens"] > 0 and rec["stream"], rec
    assert metric(g, c.master, "broken_streams_total") == 1 and metric(g, c.master, "estimated_usage_total") == 1


@case(5)
def drain_finishes_open_streams_then_exits(c: Ctx):
    m = c.mock(chunks=20, interval="25ms")  # about half a second per stream
    g = c.gate(config(m))
    import threading
    got: dict = {}
    def stream():
        got["r"] = http(g.port, "POST", "/v1/chat/completions", chat(stream=True), key=c.master)
    t = threading.Thread(target=stream)
    t.start()
    time.sleep(0.15)
    st, _, out = http(g.port, "GET", "/admin/drain", key=c.master)
    assert st == 200 and json.loads(out)["draining"] is True
    t.join(5)
    st, _, out = got["r"]
    assert st == 200 and sse_data(out)[-1] == "[DONE]", out[-80:]
    assert g.proc.wait(timeout=5) == 0
    try:
        socket.create_connection(("127.0.0.1", g.port), timeout=0.5).close()
        raise AssertionError("still accepting after drain")
    except OSError:
        pass


@case(5)
def drain_needs_the_master_key(c: Ctx):
    k, h = key_pair()
    g = c.gate(config(c.mock(), keys=f"    - {{ name: app, hash: \"{h}\" }}\n"))
    assert http(g.port, "GET", "/admin/drain", key=k)[0] == 403
    assert http(g.port, "GET", "/health/readiness")[0] == 200


@case(5)
def metrics_count_requests_errors_and_connection_reuse(c: Ctx):
    m = c.mock()
    g = c.gate(config(m), env={"BLOODGATE_REACTORS": "1"})
    for _ in range(3):
        http(g.port, "POST", "/v1/chat/completions", chat(), key=c.master)
    http(g.port, "POST", "/v1/chat/completions", chat("nope"), key=c.master)
    assert metric(g, c.master, "requests_total") >= 3
    assert metric(g, c.master, "errors_total") >= 1
    assert metric(g, c.master, "upstream_connections_new_total") == 1
    assert metric(g, c.master, "upstream_connections_reused_total") == 2


# ------------------------------------------------------------------------------------------ main

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", default="")
    ap.add_argument("--sdk", default="")
    ap.add_argument("--bin", default=str(ROOT / "bloodgate"))
    ap.add_argument("--mock", default=str(ROOT / "bench/bin/mock"))
    ap.add_argument("--load", default=str(ROOT / "bench/bin/load"))
    ap.add_argument("-k", default="")
    a = ap.parse_args()
    if a.sdk:
        sys.path.insert(0, str(ROOT / "tests"))
        import sdk_tests  # noqa: E402
        picked = [(0, n, f) for n, f in sdk_tests.cases(a.sdk)]
        if not picked:
            print(f"no SDK cases for {a.sdk}")
            return 1
    else:
        if not a.stage.startswith("m"):
            ap.error("--stage m0..m6 or --sdk openai|anthropic")
        top = int(a.stage[1:])
        if not any(s == top for s, _, _ in CASES):
            print(f"FAIL: stage m{top} has no integration cases")
            return 1
        picked = [x for x in CASES if x[0] <= top and a.k in x[1]]
    c = Ctx(a)
    failed = 0
    for stage, name, fn in picked:
        t = time.time()
        try:
            fn(c)
            print(f"pass  m{stage} {name} ({time.time() - t:.2f}s)")
        except Exception:
            failed += 1
            print(f"FAIL  m{stage} {name}")
            traceback.print_exc(limit=3)
        finally:
            c.cleanup()
    print(f"\n{len(picked) - failed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
