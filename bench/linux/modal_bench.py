"""Runs the verifier and the benchmark on Linux in a Modal container (PLAN.md section 9.5).

    pip install modal && modal setup
    modal run bench/linux/modal_bench.py

The mock, the load generator, and both proxies run inside one 8-CPU container and talk over
loopback. Modal runs containers under gVisor (a user-space kernel), which slows network calls, so
compare ratios between targets here and do not quote the absolute microseconds.

Not run yet: this file was written on macOS without Modal access.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import modal

ROOT = Path(__file__).resolve().parents[2]

image = (
    modal.Image.from_registry("debian:trixie-slim", add_python="3.12")
    .apt_install("binutils", "ca-certificates", "clang", "curl", "git", "golang-go", "openssl", "procps")
    .run_commands(
        "curl -fsSL https://github.com/anomalyco/blood/raw/v0.0.22/tools/install/install.sh -o /tmp/install.sh"
        " && sh /tmp/install.sh --version 0.0.22",
        "curl -LsSf https://astral.sh/uv/install.sh | sh",
    )
    .env({"PATH": "/root/.blood/bin:/root/.local/bin:/usr/local/bin:/usr/bin:/bin"})
    .add_local_dir(
        ROOT,
        "/src",
        copy=True,
        ignore=[".blood", "bench/.venv", "bench/bin", "bench/results", "bench/pgdata", "bloodgate", ".git"],
    )
    .run_commands(
        "cd /src && blood pkg lock && blood build bloodgate.main --release --lto full --opt s -o bloodgate",
        "cd /src/bench && go build -o bin/mock ./mock && go build -o bin/load ./load",
        "cd /src && uv venv --python 3.12 bench/.venv"
        " && uv pip install --python bench/.venv/bin/python 'litellm[proxy]==1.115.1' openai anthropic",
    )
)

app = modal.App("bloodgate-bench", image=image)


@app.function(cpu=8, memory=8192, timeout=3600)
def bench(rounds: int = 3) -> str:
    script = (
        "set -e; ulimit -n 65536; nproc; uptime; "
        "bash tests/verify.sh m4; "
        "nm -u bloodgate | tr '\\n' ' '; echo; wc -c < bloodgate; "
        f"python3 bench/run.py --rounds {rounds} --lanes ACD; "
        "cat bench/results/*/results.json"
    )
    r = subprocess.run(["bash", "-c", script], cwd="/src", capture_output=True, text=True)
    return r.stdout + r.stderr + f"\nexit status {r.returncode}\n"


@app.local_entrypoint()
def main(rounds: int = 3):
    print(bench.remote(rounds))
