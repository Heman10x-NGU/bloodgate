# Linux build, verifier, and quick benchmark for bloodgate.
#
#   docker build -f bench/linux/Dockerfile -t bloodgate-linux .
#   docker run --rm --init --ulimit nofile=65536:65536 bloodgate-linux
#
# On a Mac, Docker runs inside a virtual machine: use this for correctness, and a real Linux machine
# for latency numbers you plan to publish. Blood needs an x86-64-v3 (AVX2) or arm64 CPU, glibc 2.27
# or later, and Clang 16 or later; Debian trixie ships Clang 19.
FROM debian:trixie-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends binutils ca-certificates clang curl git golang-go openssl procps python3 \
 && rm -rf /var/lib/apt/lists/*

# The installer from the pinned tag, asked for the pinned version.
RUN curl -fsSL https://github.com/anomalyco/blood/raw/v0.0.22/tools/install/install.sh -o /tmp/install.sh \
 && sh /tmp/install.sh --version 0.0.22 \
 && rm /tmp/install.sh
RUN curl -LsSf https://astral.sh/uv/install.sh | sh
ENV PATH=/root/.blood/bin:/root/.local/bin:$PATH

WORKDIR /src
COPY . .
RUN rm -rf .blood bench/.venv bench/bin bench/results bench/pgdata bloodgate \
 && blood pkg lock \
 && blood build bloodgate.main --release --lto full --opt s -o bloodgate \
 && (cd bench && go build -o bin/mock ./mock && go build -o bin/load ./load) \
 && uv venv --python 3.12 bench/.venv \
 && uv pip install --python bench/.venv/bin/python 'litellm[proxy]==1.115.1' openai anthropic

# Lane B needs PostgreSQL 16 at a macOS path, so the Linux run covers lanes A, C, and D.
CMD ["bash", "-c", "ulimit -n 65536; nproc; uptime; bash tests/verify.sh m4 && nm -u bloodgate | tr '\\n' ' ' && echo && wc -c < bloodgate && python3 bench/run.py --rounds 3 --lanes ACD"]
