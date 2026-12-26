#!/usr/bin/env python3
"""Benchmarks bloodgate against a direct connection and LiteLLM, on one machine, with one mock.

    python3 bench/run.py --quick            # about a minute: lane A, one round
    python3 bench/run.py                    # lanes A, B, C, D, 5 rounds, startup, memory, CPU
    python3 bench/run.py --soak --minutes 10

Lanes (PLAN.md section 9.2):
    A  chat completions, master key only, no database       (LiteLLM Python, 1 worker)
    B  one virtual key with limits; LiteLLM uses PostgreSQL 16
    C  /v1/messages against LiteLLM's Rust gateway (LITELLM_RUST_FIRST=true, minimal config)
    D  bloodgate to a TLS mock: what pure-Blood TLS costs

Fairness rules from the plan are implemented here: one models.yaml for both configs, the
x-litellm-gateway header is checked in lane C, targets alternate inside every round, a round whose
direct p99 is over 1 ms is thrown out and rerun, memory is footprint (macOS) or Pss (Linux), and
CPU is reported per 1,000 requests. Raw JSON and both configs go to bench/results/.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import random
import re
import secrets
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BENCH = ROOT / "bench"
VENV = BENCH / ".venv" / "bin"
PG_BIN = Path("/opt/homebrew/opt/postgresql@16/bin")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def get(url: str, key: str | None = None, timeout: float = 1.0) -> int:
    req = urllib.request.Request(url)
    if key:
        req.add_header("Authorization", f"Bearer {key}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            r.read()
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except OSError:
        return 0


def wait_health(port: int, path: str, timeout: float, proc: subprocess.Popen | None = None) -> float:
    t0 = time.time()
    while time.time() - t0 < timeout:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(f"process exited with {proc.returncode} before {path} answered")
        if get(f"http://127.0.0.1:{port}{path}", timeout=0.5) == 200:
            return time.time() - t0
        time.sleep(0.02)
    raise RuntimeError(f"{path} on {port} not healthy after {timeout}s")


# ------------------------------------------------------------------ process measurements

def tree(pid: int) -> list[int]:
    out, todo = [pid], [pid]
    while todo:
        p = todo.pop()
        kids = subprocess.run(["pgrep", "-P", str(p)], capture_output=True, text=True).stdout.split()
        for k in kids:
            out.append(int(k))
            todo.append(int(k))
    return out


def memory_mb(pid: int) -> float:
    """Memory without double counting shared pages: footprint on macOS, Pss on Linux."""
    total = 0.0
    for p in tree(pid):
        if sys.platform == "darwin":
            out = subprocess.run(["footprint", str(p)], capture_output=True, text=True).stdout
            for line in out.splitlines():
                if "phys_footprint:" in line:
                    n, unit = line.split("phys_footprint:")[1].split()[:2]
                    total += float(n) * {"B": 1 / 2**20, "KB": 1 / 1024, "MB": 1, "GB": 1024}[unit]
                    break
        else:
            try:
                for line in Path(f"/proc/{p}/smaps_rollup").read_text().splitlines():
                    if line.startswith("Pss:"):
                        total += int(line.split()[1]) / 1024
            except OSError:
                pass
    return round(total, 2)


def cpu_seconds(pid: int) -> float:
    total = 0.0
    for p in tree(pid):
        t = subprocess.run(["ps", "-o", "time=", "-p", str(p)], capture_output=True, text=True).stdout.strip()
        if not t:
            continue
        days = 0
        if "-" in t:
            d, t = t.split("-")
            days = int(d)
        parts = [float(x) for x in t.split(":")]
        while len(parts) < 3:
            parts.insert(0, 0.0)
        total += days * 86400 + parts[0] * 3600 + parts[1] * 60 + parts[2]
    return total


def tcp_sockets(pid: int) -> int:
    if sys.platform.startswith("linux"):
        n = 0
        for fd in Path(f"/proc/{pid}/fd").iterdir():
            try:
                if os.readlink(fd).startswith("socket:"):
                    n += 1
            except OSError:
                pass
        return n
    out = subprocess.run(["lsof", "-n", "-P", "-a", "-p", str(pid), "-i", "TCP"], capture_output=True, text=True).stdout
    return max(0, len(out.splitlines()) - 1)


# ------------------------------------------------------------------ servers

class Proc:
    def __init__(self, name: str, args: list[str], env: dict | None = None, stdin: str | None = None, log: Path | None = None):
        self.name = name
        e = dict(os.environ)
        e.update(env or {})
        self.log = open(log or os.devnull, "w")
        self.proc = subprocess.Popen(args, env=e, stdin=subprocess.PIPE if stdin is not None else None,
                                     stdout=self.log, stderr=subprocess.STDOUT)
        if stdin is not None:
            self.proc.stdin.write(stdin.encode())
            self.proc.stdin.close()

    @property
    def pid(self) -> int:
        return self.proc.pid

    def stop(self):
        for p in reversed(tree(self.pid)):
            try:
                os.kill(p, 15)
            except OSError:
                pass
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            for p in reversed(tree(self.pid)):
                try:
                    os.kill(p, 9)
                except OSError:
                    pass
            self.proc.wait()


def model_list(mock_port: int, only: str | None = None) -> str:
    out = "model_list:\n"
    entries = re.findall(r"- model_name: (\S+)\n\s+model: (\S+)\n\s+api_base: (\S+)", (BENCH / "models.yaml").read_text())
    for name, model, base in entries:
        if only and name != only:
            continue
        base = base.replace("MOCK_PORT", str(mock_port))
        out += f"  - model_name: {name}\n    litellm_params: {{ model: {model}, api_base: \"{base}\", api_key: os.environ/MOCK_UPSTREAM_KEY }}\n"
    return out


class Bench:
    def __init__(self, a):
        self.a = a
        self.bin = a.bin
        self.mock_bin = a.mock
        self.load_bin = a.load
        self.master = "sk-bench-" + secrets.token_hex(8)
        self.stamp = time.strftime("%Y%m%d-%H%M%S")
        self.out_dir = BENCH / "results" / self.stamp
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.procs: list[Proc] = []
        self.env = {"MOCK_UPSTREAM_KEY": "mock-upstream-key", "BG_MASTER": self.master, "LITELLM_MASTER_KEY": self.master,
                    "LITELLM_LOCAL_MODEL_COST_MAP": "True", "LITELLM_LOG": "ERROR", "LITELLM_TELEMETRY": "False",
                    "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}
        self.result: dict = {"stamp": self.stamp, "machine": machine(), "rounds": [], "servers": {}, "discarded_rounds": 0}

    def start(self, name, args, env=None, stdin=None) -> Proc:
        e = dict(self.env)
        e.update(env or {})
        p = Proc(name, args, e, stdin, self.out_dir / f"{name}.log")
        self.procs.append(p)
        return p

    def stop_all(self):
        for p in reversed(self.procs):
            p.stop()
        self.procs.clear()

    def save(self, name: str, text: str):
        (self.out_dir / name).write_text(text)

    # -------------------------------------------------- one load run
    def load(self, name: str, url: str, key: str, clients: int, seconds: float, stream: bool, model: str = "mock",
             ca: str | None = None, watch: Proc | None = None) -> dict:
        args = [self.load_bin, "-url", url, "-key", key, "-c", str(clients), "-d", f"{seconds}s",
                f"-stream={'true' if stream else 'false'}", "-model", model, "-name", name, "-json"]
        if ca:
            args += ["-ca", ca]
        cpu0 = cpu_seconds(watch.pid) if watch else 0
        peak = [0.0]
        stop = threading.Event()

        def sample():
            while not stop.wait(max(1.0, seconds / 4)):
                peak[0] = max(peak[0], memory_mb(watch.pid))

        th = None
        if watch and stream:
            th = threading.Thread(target=sample, daemon=True)
            th.start()
        r = json.loads(subprocess.run(args, capture_output=True, text=True, timeout=seconds + 120).stdout)
        stop.set()
        if th:
            th.join()
        if watch:
            used = cpu_seconds(watch.pid) - cpu0
            r["cpu_s"] = round(used, 3)
            r["cpu_s_per_1k"] = round(used / max(r["ok"], 1) * 1000, 4)
            if stream:
                r["peak_mem_mb"] = peak[0]
        r["quotable"] = r["failed"] == 0
        print(f"  {name:<26} ok={r['ok']:<7} failed={r['failed']:<4} rps={r['rps']:<9.0f} p50={r['p50_us']:<8.0f} p99={r['p99_us']:<8.0f}"
              + (f" cpu/1k={r.get('cpu_s_per_1k', 0):.3f}s" if watch else "")
              + (f" peak={r.get('peak_mem_mb', 0)}MB" if r.get("peak_mem_mb") else "")
              + (f"  [{r['first_error'][:80]}]" if r.get("first_error") else ""), flush=True)
        return r

    # -------------------------------------------------- servers
    def start_mock(self, tls: bool = False) -> int:
        port = free_port()
        args = [self.mock_bin, "-addr", f"127.0.0.1:{port}"]
        if tls:
            subprocess.run(["bash", str(ROOT / "tests/gen_certs.sh")], check=True, capture_output=True)
            args += ["-tls-cert", str(ROOT / "tests/certs/good.pem"), "-tls-key", str(ROOT / "tests/certs/good.key")]
        self.start("mock-tls" if tls else "mock", args)
        time.sleep(0.3)
        return port

    def start_bloodgate(self, name: str, cfg: str, env: dict | None = None) -> tuple[Proc, int]:
        port = free_port()
        e = {"BLOODGATE_LISTEN": f"127.0.0.1:{port}"}
        e.update(env or {})
        self.save(f"{name}.yaml", cfg)
        p = self.start(name, [self.bin], e, cfg)
        start = wait_health(port, "/health", 10, p.proc)
        self.result["servers"][name] = {"start_s": round(start, 4), "idle_mem_mb": memory_mb(p.pid)}
        return p, port

    def start_litellm(self, name: str, cfg: str, workers: int, env: dict | None = None) -> tuple[Proc, int]:
        port = free_port()
        self.save(f"{name}.yaml", cfg)
        cfg_path = self.out_dir / f"{name}.yaml"
        p = self.start(name, [str(VENV / "litellm"), "--config", str(cfg_path), "--host", "127.0.0.1", "--port", str(port),
                              "--num_workers", str(workers)], env)
        start = wait_health(port, "/health/liveliness", 300, p.proc)
        time.sleep(2)  # let every worker finish importing before measuring memory
        self.result["servers"][name] = {"start_s": round(start, 3), "idle_mem_mb": memory_mb(p.pid), "workers": workers}
        print(f"  {name} ready in {start:.1f}s, {self.result['servers'][name]['idle_mem_mb']} MB", flush=True)
        return p, port

    # -------------------------------------------------- startup (G0.4)
    def startup(self, launches: int) -> dict:
        mock = free_port()
        cfg = model_list(mock) + "general_settings: { master_key: os.environ/BG_MASTER }\n"
        times = []
        for _ in range(launches):
            port = free_port()
            e = dict(self.env)
            e["BLOODGATE_LISTEN"] = f"127.0.0.1:{port}"
            t0 = time.perf_counter()
            p = subprocess.Popen([self.bin], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=e)
            p.stdin.write(cfg.encode())
            p.stdin.close()
            while True:
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.5) as s:
                        s.sendall(b"GET /health HTTP/1.1\r\nConnection: close\r\n\r\n")
                        if s.recv(64).startswith(b"HTTP/1.1 200"):
                            break
                except OSError:
                    time.sleep(0.0002)
            times.append((time.perf_counter() - t0) * 1000)
            p.kill()
            p.wait()
        times.sort()
        r = {"launches": launches, "p50_ms": round(times[len(times) // 2], 2), "p99_ms": round(times[min(len(times) - 1, int(len(times) * 0.99))], 2), "max_ms": round(times[-1], 2)}
        print(f"  startup to /health 200 over {launches} launches: p50 {r['p50_ms']} ms, p99 {r['p99_ms']} ms", flush=True)
        return r


def machine() -> dict:
    load = os.getloadavg() if hasattr(os, "getloadavg") else None
    return {"platform": platform.platform(), "cpus": os.cpu_count(), "python": platform.python_version(),
            "load_avg_at_start": [round(x, 2) for x in load] if load else None}


# ------------------------------------------------------------------ PostgreSQL for lane B

class Postgres:
    def __init__(self, port: int = 5544):
        self.port = port
        self.data = BENCH / "pgdata"
        self.sock = tempfile.mkdtemp(prefix="bgpg")
        self.ok = False

    def start(self) -> bool:
        if not (PG_BIN / "pg_ctl").exists():
            print("  PostgreSQL 16 not found; lane B skipped", flush=True)
            return False
        env = dict(os.environ, LC_ALL="C")
        if not self.data.exists():
            subprocess.run([str(PG_BIN / "initdb"), "-D", str(self.data), "-U", "bench", "-A", "trust"], capture_output=True, env=env)
        r = subprocess.run([str(PG_BIN / "pg_ctl"), "-D", str(self.data), "-o", f"-p {self.port} -c listen_addresses=127.0.0.1 -k {self.sock}",
                            "-l", str(BENCH / "pg.log"), "-w", "start"], capture_output=True, env=env)
        if r.returncode != 0:
            print("  PostgreSQL did not start; lane B skipped", flush=True)
            return False
        subprocess.run([str(PG_BIN / "createdb"), "-h", "127.0.0.1", "-p", str(self.port), "-U", "bench", "litellm"], capture_output=True, env=env)
        self.ok = True
        return True

    @property
    def url(self) -> str:
        return f"postgresql://bench@127.0.0.1:{self.port}/litellm"

    def stop(self):
        if self.ok:
            subprocess.run([str(PG_BIN / "pg_ctl"), "-D", str(self.data), "-m", "fast", "stop"], capture_output=True)
        shutil.rmtree(self.sock, ignore_errors=True)


def litellm_key(port: int, master: str) -> str:
    body = json.dumps({"models": ["mock", "claude-mock"], "rpm_limit": 100000000, "tpm_limit": 1000000000}).encode()
    req = urllib.request.Request(f"http://127.0.0.1:{port}/key/generate", data=body, method="POST")
    req.add_header("Authorization", f"Bearer {master}")
    req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read())["key"]


# ------------------------------------------------------------------ the benchmark

def added(target: dict, direct: dict) -> dict:
    return {k: round(target[k] - direct[k], 1) for k in ("p50_us", "p90_us", "p99_us", "ttft_p50_us")}


def run_bench(a) -> int:
    b = Bench(a)
    quick = a.quick
    rounds = 1 if quick else a.rounds
    s_dur, ns_dur = (3, 2) if quick else (6, 4)
    lanes = set("A" if quick else a.lanes)
    print(f"results: {b.out_dir}\nload average at start: {b.result['machine']['load_avg_at_start']}", flush=True)
    try:
        if not quick:
            b.result["startup"] = b.startup(50)
        mock = b.start_mock()
        cfg = model_list(mock) + "general_settings: { master_key: os.environ/BG_MASTER }\n"
        bg, bg_port = b.start_bloodgate("bloodgate", cfg)
        targets = {"direct": (None, mock, b.master), "bloodgate": (bg, bg_port, b.master)}
        if "A" in lanes or "C" in lanes:
            ll_cfg = model_list(mock) + "general_settings: { master_key: os.environ/LITELLM_MASTER_KEY }\nlitellm_settings: { telemetry: false, drop_params: true }\n"
            ll, ll_port = b.start_litellm("litellm-py1", ll_cfg, 1)
            targets["litellm-py1"] = (ll, ll_port, b.master)
            if a.py_workers > 1:
                lw, lw_port = b.start_litellm(f"litellm-py{a.py_workers}", ll_cfg, a.py_workers)
                targets[f"litellm-py{a.py_workers}"] = (lw, lw_port, b.master)
        if "C" in lanes:
            rust_cfg = model_list(mock, only="claude-mock") + "general_settings: { master_key: os.environ/LITELLM_MASTER_KEY }\n"
            lr, lr_port = b.start_litellm("litellm-rust", rust_cfg, 1, {"LITELLM_RUST_FIRST": "true"})
        if "B" in lanes:
            pg = Postgres()
            if pg.start():
                b.procs.append(type("PG", (), {"stop": pg.stop, "pid": 0})())
                k_bg = "sk-bench-vk-" + secrets.token_hex(8)
                vk_cfg = cfg + ("bloodgate:\n  keys:\n    - { name: bench, hash: \"sha256:%s\", models: [ mock, claude-mock ], rpm: 100000000, tpm: 1000000000 }\n"
                                % hashlib.sha256(k_bg.encode()).hexdigest())
                bgb, bgb_port = b.start_bloodgate("bloodgate-vk", vk_cfg)
                llb_cfg = (model_list(mock) + "general_settings: { master_key: os.environ/LITELLM_MASTER_KEY, database_url: os.environ/DATABASE_URL }\n"
                           "litellm_settings: { telemetry: false, drop_params: true }\n")
                try:
                    llb, llb_port = b.start_litellm("litellm-py1-pg", llb_cfg, 1, {"DATABASE_URL": pg.url})
                    k_ll = litellm_key(llb_port, b.master)
                    targets["bloodgate-vk"] = (bgb, bgb_port, k_bg)
                    targets["litellm-py1-pg"] = (llb, llb_port, k_ll)
                except Exception as e:  # noqa: BLE001 - record and continue without lane B
                    print(f"  lane B LiteLLM failed: {e}", flush=True)
                    b.result["lane_b_error"] = str(e)
        if "D" in lanes:
            tmock = b.start_mock(tls=True)
            ca = str(ROOT / "tests/certs/ca.pem")
            tcfg = model_list(tmock).replace("http://127.0.0.1", "https://localhost") + "general_settings: { master_key: os.environ/BG_MASTER }\n"
            bgt, bgt_port = b.start_bloodgate("bloodgate-tls", tcfg, {"BLOODGATE_EXTRA_CA_PEM": Path(ca).read_text()})

        done = 0
        attempts = 0
        while done < rounds and attempts < rounds * 3:
            attempts += 1
            print(f"round {done + 1} (attempt {attempts}), load average {os.getloadavg()[0]:.2f}", flush=True)
            rd: dict = {"load_avg": round(os.getloadavg()[0], 2), "stream200": {}, "json64": {}}
            names = [n for n in targets if n != "direct"]
            random.shuffle(names)
            order = ["direct"] + names
            for n in order:
                proc, port, key = targets[n]
                rd["stream200"][n] = b.load(f"{n} stream c200", f"http://127.0.0.1:{port}/v1/chat/completions", key, 200, s_dur, True, watch=proc)
            if rd["stream200"]["direct"]["p99_us"] > 1000:
                b.result["discarded_rounds"] += 1
                print("  direct p99 over 1 ms: round thrown out", flush=True)
                continue
            for n in order:
                proc, port, key = targets[n]
                rd["json64"][n] = b.load(f"{n} json c64", f"http://127.0.0.1:{port}/v1/chat/completions", key, 64, ns_dur, False, watch=proc)
            if "C" in lanes:
                rd["messages200"] = {}
                for n, (port, proc) in {"direct": (mock, None), "bloodgate": (bg_port, bg), "litellm-rust": (lr_port, lr)}.items():
                    rd["messages200"][n] = b.load(f"{n} messages c200", f"http://127.0.0.1:{port}/v1/messages", b.master, 200, s_dur, True, "claude-mock", watch=proc)
                gw = rd["messages200"]["litellm-rust"].get("gateway_header", "")
                rd["rust_gateway_header"] = gw
                if "rust" not in gw.lower():
                    print(f"  WARNING: x-litellm-gateway is '{gw}', so lane C did not run on the Rust engine", flush=True)
                rd["messages_json64"] = {}
                for n, (port, proc) in {"direct": (mock, None), "bloodgate": (bg_port, bg), "litellm-rust": (lr_port, lr)}.items():
                    rd["messages_json64"][n] = b.load(f"{n} messages json c64", f"http://127.0.0.1:{port}/v1/messages", b.master, 64, ns_dur, False, "claude-mock", watch=proc)
            if "D" in lanes:
                rd["tls200"] = {
                    "direct": b.load("direct-tls stream c200", f"https://localhost:{tmock}/v1/chat/completions", b.master, 200, s_dur, True, ca=ca),
                    "bloodgate": b.load("bloodgate-tls stream c200", f"http://127.0.0.1:{bgt_port}/v1/chat/completions", b.master, 200, s_dur, True, watch=bgt),
                }
                rd["tls500"] = {"bloodgate": b.load("bloodgate-tls stream c500", f"http://127.0.0.1:{bgt_port}/v1/chat/completions", b.master, 500, s_dur, True, watch=bgt)}
                rd["tls_json64"] = {"bloodgate": b.load("bloodgate-tls json c64", f"http://127.0.0.1:{bgt_port}/v1/chat/completions", b.master, 64, ns_dur, False, watch=bgt)}
            if not quick:
                rd["stream500"] = {n: b.load(f"{n} stream c500", f"http://127.0.0.1:{targets[n][1]}/v1/chat/completions", targets[n][2], 500, s_dur, True, watch=targets[n][0])
                                   for n in ("direct", "bloodgate")}
            b.result["rounds"].append(rd)
            done += 1
        b.result["summary"] = summarize(b.result)
        (b.out_dir / "results.json").write_text(json.dumps(b.result, indent=1))
        print_table(b.result)
    finally:
        b.stop_all()
    return 0


def median_round(rounds: list[dict], section: str, target: str, field: str) -> tuple[float, float, float]:
    vals = [r[section][target][field] for r in rounds if section in r and target in r[section]]
    if not vals:
        return (float("nan"),) * 3
    return statistics.median(vals), min(vals), max(vals)


def summarize(res: dict) -> dict:
    rs = res["rounds"]
    out: dict = {}
    for section in ("stream200", "json64", "messages200", "messages_json64", "stream500", "tls200", "tls500", "tls_json64"):
        if not any(section in r for r in rs):
            continue
        out[section] = {}
        targets = set().union(*[r[section].keys() for r in rs if section in r])
        for t in sorted(targets):
            row = {}
            for f in ("rps", "p50_us", "p99_us", "ttft_p50_us", "cpu_s_per_1k", "peak_mem_mb", "failed"):
                if any(f in r[section].get(t, {}) for r in rs if section in r):
                    row[f] = median_round(rs, section, t, f)
            if "direct" in targets and t != "direct":
                for f in ("p50_us", "p99_us"):
                    adds = [r[section][t][f] - r[section]["direct"][f] for r in rs if section in r and t in r[section] and "direct" in r[section]]
                    row["added_" + f] = (statistics.median(adds), min(adds), max(adds))
            row["any_failed"] = any(r[section][t]["failed"] for r in rs if section in r and t in r[section])
            out[section][t] = row
    return out


def print_table(res: dict):
    s = res["summary"]
    print(f"\nmedian of {len(res['rounds'])} rounds (range in brackets); {res['discarded_rounds']} rounds thrown out")
    for section, rows in s.items():
        print(f"\n{section}")
        print(f"  {'target':<18} {'rps':>9} {'p50 us':>9} {'p99 us':>9} {'added p50':>10} {'added p99':>10} {'cpu s/1k':>9} {'peak MB':>8} failed")
        for t, row in rows.items():
            def f(k, w=9):
                return f"{row[k][0]:>{w}.1f}" if k in row else " " * w
            print(f"  {t:<18} {f('rps')} {f('p50_us')} {f('p99_us')} {f('added_p50_us', 10)} {f('added_p99_us', 10)} {f('cpu_s_per_1k')} {f('peak_mem_mb', 8)} {'YES' if row['any_failed'] else 'no'}")
    print("\nservers:", json.dumps(res["servers"]))
    if "startup" in res:
        print("startup:", json.dumps(res["startup"]))


# ------------------------------------------------------------------ soak

def run_soak(a) -> int:
    b = Bench(a)
    end = time.time() + a.minutes * 60
    try:
        mock = b.start_mock()
        cfg = model_list(mock) + "general_settings: { master_key: os.environ/BG_MASTER }\n"
        bg, port = b.start_bloodgate("bloodgate-soak", cfg)
        base_sock = tcp_sockets(bg.pid)
        stop = threading.Event()
        cut = [0]

        def disconnector():
            body = json.dumps({"model": "mock", "stream": True, "messages": [{"role": "user", "content": "hi"}]}).encode()
            head = f"POST /v1/chat/completions HTTP/1.1\r\nAuthorization: Bearer {b.master}\r\nContent-Length: {len(body)}\r\n\r\n".encode()
            while not stop.is_set():
                try:
                    s = socket.create_connection(("127.0.0.1", port), timeout=5)
                    s.sendall(head + body)
                    time.sleep(random.uniform(0, 0.8))
                    s.close()
                    cut[0] += 1
                except OSError:
                    time.sleep(0.05)

        threads = [threading.Thread(target=disconnector, daemon=True) for _ in range(20)]
        for t in threads:
            t.start()
        samples = []
        first_idle = None
        while time.time() < end:
            r = b.load("soak stream c200", f"http://127.0.0.1:{port}/v1/chat/completions", b.master, 200, min(30, max(5, end - time.time())), True, watch=bg)
            samples.append({"t": round(time.time(), 1), "ok": r["ok"], "failed": r["failed"], "peak_mem_mb": r.get("peak_mem_mb"), "p99_us": r["p99_us"],
                            "first_error": r.get("first_error", "")})
            if first_idle is None:
                first_idle = memory_mb(bg.pid)
        stop.set()
        for t in threads:
            t.join()
        # Idle upstream connections stay pooled for up to 50 s (IDLE_POOL_TTL), so wait that out.
        settle = time.time()
        while time.time() - settle < 70 and tcp_sockets(bg.pid) > base_sock + 1:
            time.sleep(1)
        settled_s = round(time.time() - settle, 1)
        final_mem = memory_mb(bg.pid)
        final_sock = tcp_sockets(bg.pid)
        failed = sum(s["failed"] for s in samples)
        res = {"minutes": a.minutes, "samples": samples, "disconnects": cut[0], "base_sockets": base_sock, "final_sockets": final_sock, "settled_s": settled_s,
               "mem_after_first_cycle_mb": first_idle, "final_mem_mb": final_mem, "failed": failed,
               "metrics": urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/metrics", headers={"Authorization": f"Bearer {b.master}"}), timeout=5).read().decode()}
        (b.out_dir / "soak.json").write_text(json.dumps(res, indent=1))
        ok = failed == 0 and final_sock <= base_sock + 1 and final_mem <= (first_idle or 0) + 5
        print(f"\nsoak: {a.minutes} min, {sum(s['ok'] for s in samples)} streams, {cut[0]} random disconnects, {failed} failed")
        print(f"sockets {base_sock} -> {final_sock} (settled after {settled_s} s); memory after first cycle {first_idle} MB -> final {final_mem} MB")
        for e in sorted({s["first_error"] for s in samples if s["first_error"]}):
            print(f"load error: {e}")
        print("PASS" if ok else "FAIL")
        return 0 if ok else 1
    finally:
        b.stop_all()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--soak", action="store_true")
    ap.add_argument("--minutes", type=float, default=10)
    ap.add_argument("--rounds", type=int, default=5)
    ap.add_argument("--lanes", default="ABCD")
    ap.add_argument("--py-workers", type=int, default=1, help="also run LiteLLM Python with this many workers")
    ap.add_argument("--bin", default=str(ROOT / "bloodgate"))
    ap.add_argument("--mock", default=str(BENCH / "bin/mock"))
    ap.add_argument("--load", default=str(BENCH / "bin/load"))
    a = ap.parse_args()
    # tests/verify.sh builds mock and load into one folder and passes only --mock to the soak.
    if not Path(a.load).exists() and (Path(a.mock).parent / "load").exists():
        a.load = str(Path(a.mock).parent / "load")
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_NOFILE, (65536, 65536))
    except (ImportError, ValueError, OSError):
        pass
    return run_soak(a) if a.soak else run_bench(a)


if __name__ == "__main__":
    sys.exit(main())
