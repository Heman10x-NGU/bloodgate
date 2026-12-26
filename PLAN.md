# bloodgate: engineering plan

Status: design, ready for review. No product code exists yet.
Date: 2026-12-26. Toolchain: Blood `0.0.22`.

`bloodgate` is an LLM gateway (a proxy between your apps and model providers such as OpenAI and Anthropic). It ships as one small binary, reads the LiteLLM config format, and is compiled so that its code cannot open a file or start a program.

## 1. Verdict

Build it. The core claims hold up under measurement, with five corrections to the brief:

1. The security claim is the lead claim. LiteLLM now has a Rust gateway, and in our test its streaming latency is about level with a Blood proxy. Speed alone is also claimed by Bifrost, TensorZero, Helicone, and GoModel.
2. The binary target moves from `<1 MB` to `≤1.5 MB`. TLS plus YAML with no application logic is already 1.00 to 1.45 MB.
3. You can't use Blood's own `http` package. It requires `.Fs` and `.Process`, which would break the sandbox. bloodgate has its own strict HTTP/1.1 and SSE code.
4. Blood's TLS package works against all nine providers we tried, and its authors label it "EARLY PRE-ALPHA and UNAUDITED. Do not use in production". This is the largest risk in the project, and the README must say so.
5. "Zero `.Fs`, zero `.Process`" is enforceable. It doesn't stop everything: `.Net` also reaches Unix sockets such as `/var/run/docker.sock`, and a stolen release pipeline bypasses any compile-time check. Section 4 closes what can be closed and discloses the rest.

### Words used in this plan

| Word | Meaning here |
|---|---|
| Upstream | A model provider that bloodgate calls |
| Deployment | One upstream, model name, and API key combination from the config |
| Model group | All deployments that share one public `model_name` |
| SSE | Server-Sent Events, the text format that providers use to stream tokens |
| Reactor | One thread that waits on many sockets at once and handles whichever is ready |
| Slot | The state for one client connection inside a reactor |
| Breaker | Circuit breaker: stops sending traffic to a failing deployment for a while |
| p50, p99 | The median, and the value that 99% of samples stay under |

## 2. What Blood 0.0.22 can do (verified)

Every row was compiled or run on this machine (Apple M4, 10 cores, 16 GB, macOS) unless the row says otherwise.

| Area | Finding | How it was checked |
|---|---|---|
| Non-blocking TCP | `std.sys.Net` has `listen`, `accept_nonblocking`, `connect_start`, `connect_finish`, `send_from`, `send_vectored2`, `recv_upto`, `close_quiet`. TCP_NODELAY and SIGPIPE protection are already applied | Ran a 200-line proxy at 500 streams |
| Readiness loop | `std.sys.Poll` uses epoll on Linux, kqueue on macOS, and WSAPoll on Windows. It is level-triggered (it keeps reporting a socket until you drain it) | Ran on macOS. Linux and Windows are read from source only |
| Threads | `std.tasks.PoolTasks` with `for_n_unordered`, `scope`, and `fork`. Needs `.Scheduler` | Ran 1 and 4 reactors |
| Shared state | `std.sync.Atomic`, `Channel` (bounded), `Mutex`, `Shared`, `WaitFlag` | Atomics gave a correct total across 4 threads. `Channel` signatures were read, not run |
| DNS | `std.sys.Dns.resolve` blocks the calling thread | Read from source. Never call it on a reactor |
| HTTP/1.1, chunked, SSE | Only in the `http` package, which requires `[.Clock, .Fs, .Net, .Process, .Random, .Scheduler]` | Compiled. Unusable here because of `.Fs` and `.Process` |
| Outbound TLS | `tls` and `tls.io` packages: pure Blood, TLS 1.3 only, ALPN, X25519 and P-256. No session resumption, no revocation checks, no client certificates | Handshake and an HTTP reply from OpenAI, Anthropic, Gemini, Groq, and DeepSeek. Handshake only for Together, OpenRouter, Mistral, and Bedrock |
| TLS certificate checks | Unknown issuer, wrong host name, and expired certificates are all rejected | Ran each case |
| TLS cost | TCP 6 to 11 ms plus TLS 8 to 14 ms per new provider connection. About 1.5 ms locally | Ran. Connection pooling is required |
| JSON | `std.json.Cursor` reads fields without copying and can return raw byte ranges | Ran |
| YAML | `yaml` package needs no capabilities | Parsed a LiteLLM-style config from stdin |
| Crypto | `std.crypto.sha256`, `ct_eq` (constant-time compare) | Ran |
| Environment, stdin, arguments | `std.sys.Env.var`, `std.sys.Stdio.read_in`, `std.os.args()` (needs `.Env`) | First two ran. `args` was read from the signature file |
| Signals | `std.sys.Signals` needs `.Process` | Refused by the compiler. bloodgate can't handle SIGTERM |
| System root certificates | `std.sys.TlsRoots` needs `.Fs` | Refused by the compiler. bloodgate embeds root certificates as text |
| Embedding files at compile time | Not available | Use a string constant |
| Runtime traps | Integer overflow or an out-of-range index ends the whole process with status 101 and skips `defer` | Ran. Every parser needs checked arithmetic and fuzzing |

### 2.1 What the capability words guarantee

Blood has two separate checks, and the plan depends on the difference:

- `caps` in `package.blood` limits which system services a package may *hand out* (`provide`). The root package's `caps` is the ceiling for the whole program.
- `needs { ... }` on a function lists the services that function may *use*. It passes up to every caller.

| Attempt | Result |
|---|---|
| Read a file, spawn a process, call `std.os.Libc`, or declare C `system` under bloodgate's caps | Refused (`.Fs`, `.Process`, `.Ffi`, `.Ffi`) |
| Provide the whole-machine layer `std.sys.Host` and then read a file | Refused |
| Dependency declares `.Fs` while the root ceiling lacks it | Refused at the manifest |
| Dependency lies with `caps: []` and reads a file | Refused at the call site |
| `caps: []` package uses `.Net` without declaring it | Refused: "this call needs `std.sys.Net`" |
| `caps: []` package provides `.Net` to itself | Refused: "package does not declare capability `.Net`" |
| `caps: []` package has a function with `needs { std.sys.Net }`, called from code that holds `.Net` | **Accepted, and it ran** |
| Function that holds `.Net` provides `std.sys.Unix.Live` to itself | **Accepted** |
| Program with caps `[.Net]` connects to a Unix socket file | **Accepted, and it connected** |

Two rules follow:

1. `.Fs` and `.Process` are absolute. If the root manifest lacks them, no code in the program can get them.
2. For network access, `caps: []` alone is too weak. A package is network-free when its non-test source also contains no `needs` and no `provide`. We checked: `yaml` and `tls` contain neither, and `tls.io` contains only `needs { std.sys.Net }`. The verifier enforces this with a source scan.

### 2.2 The manifest

```blood
Package {
    name: "bloodgate"
    src: "."
    entry: "bloodgate.main"
    caps: [.Clock, .Env, .Net, .Random, .Scheduler, .Stdio]
    deps: [
        Dep { name: "gcore", caps: [] }
        Dep { name: "tls", caps: [] }
        Dep { name: "tls.io", caps: [.Net] }
    ]
}
```

There is no `ffi:` field, no `.Fs`, and no `.Process`. This manifest, the workspace layout in section 6, and a sample test compiled and passed.

Config arrives on stdin (`bloodgate < config.yaml`). Your shell opens the file, so bloodgate never needs file access. Secrets arrive through environment variables.

### 2.3 Symbol audit

`nm -u` on two probe binaries shows no `open`, `openat`, `stat`, `execve`, `posix_spawn`, `fork`, or `system`. The Blood runtime does import `dlsym` and `dlerror` (functions that look up other functions by name), plus `mmap`, `mprotect`, and `sigaction`. Disclose `dlsym` in `SECURITY.md`, because a reviewer who runs `nm` will find it.

## 3. Tools on this machine

| Tool | State | What the harness does |
|---|---|---|
| `python3` 3.15.0, `python3.13`, `uv` | Installed | Uses `uv` with Python 3.13 for LiteLLM |
| `go` 1.27.3 | Installed | Builds the mock server and load generator from standard library code |
| `clang`, `openssl`, `curl`, `jq`, `cargo` | Installed | Used directly |
| PostgreSQL 16 | Installed through Homebrew, not on `PATH` (`/opt/homebrew/opt/postgresql@16/bin`) | Starts a private instance on port 5544 for virtual-key tests |
| `modal` | Installed and signed in | Linux runs |
| `docker` | CLI installed, daemon stopped | You start Docker Desktop, or use Modal |
| `ollama` | Installed, server stopped, no models found | Smoke test starts the server and pulls one small model |
| `litellm` | Missing | Harness installs a pinned copy into `bench/.venv` |
| `wrk`, `hey`, `oha`, `k6`, `vegeta`, `hyperfine` | Missing | Not needed. None of them measure per-token delay |

No provider API keys are set in the environment. The cloud smoke test needs keys that you enter yourself.

LiteLLM setup that worked here, including virtual keys:

```bash
uv venv --python 3.13 bench/.venv
uv pip install --python bench/.venv/bin/python 'litellm[proxy,extra_proxy]==1.115.1'
SCHEMA=$(find bench/.venv -name schema.prisma -path '*proxy*' | head -1)
PATH="$PWD/bench/.venv/bin:$PATH" prisma generate --schema "$SCHEMA"
```

`litellm[proxy]` without `extra_proxy` fails as soon as a database URL is set, because the Prisma CLI is missing. The base install is 146 packages and 665 MB.

## 4. Why someone would switch

LiteLLM (65,908 GitHub stars) was compromised twice in 2026:

- March 24: PyPI versions 1.82.7 and 1.82.8 ([issue 24518](https://github.com/BerriAI/litellm/issues/24518)).
- October 21: version 1.107.0 on PyPI, plus official Docker images ([LiteLLM report](https://docs.litellm.ai/blog/security-incident-oct-21-2026), [Microsoft analysis](https://microsoft.com/en-us/security/blog/2026/10/23/inside-the-litellm-1-107-0-supply-chain-compromise-credential-theft-through-python-startup-hooks)).

The payloads read SSH keys, `.env` files, cloud credentials, and stored provider keys. A gateway holds every provider key a company owns, so it is a natural target.

The pitch in one sentence: *a LiteLLM-compatible gateway in one 1.5 MB file whose code the compiler has proven can't open a file or start a program.*

### 4.1 What the sandbox stops

| Threat | Stopped? | By what |
|---|---|---|
| A malicious dependency reads `~/.ssh`, `.env`, or cloud credentials | Yes | Compiler: no `.Fs` anywhere |
| A malicious dependency starts a shell or installs persistence | Yes | Compiler: no `.Process`, no `.Ffi` |
| A bug in the JSON, YAML, or translation code reaches the network | Yes | Compiler plus source scan: those packages have no `needs` |
| A request makes bloodgate call an attacker's host | Yes, by design | Upstream hosts come only from the config, never from a request |
| Malicious code inside `src/` or `tls.io` sends provider keys over the network | No | Those packages hold `.Net`. Reduced by a small reviewed surface |
| Malicious code inside `src/` or `tls.io` connects to a Unix socket such as Docker's | Not by the compiler | Source scan bans `std.sys.Unix`. Never mount `docker.sock` into the container |
| Someone replaces the released binary | No | Signed releases, checksums, reproducible builds, `nm -u` audit in CI |
| A bug in the Blood compiler, runtime, or TLS package | No | Young toolchain. Run in a read-only container with all Linux capabilities dropped |

Publish this table in `SECURITY.md`, including the "No" rows. The claim is strong enough to survive honesty, and it won't survive someone else finding the gaps first.

## 5. Targets

### 5.1 The brief's targets against the evidence

| Metric | Brief | Measured on a prototype | Release gate |
|---|---|---|---|
| Binary, macOS arm64 | `<1 MB` | TLS + YAML with no app logic: 1.45 MB default, 1.18 MB with `--opt s`, 1.08 MB with `--lto full --opt s`, 1.00 MB with `--lto full --opt z` | `≤1.5 MB`. Stretch: `<1.2 MB` |
| Start to serving | `<10 ms` | 3.0 ms median, 7.8 ms worst (no TLS, no config parsing) | p50 `<10 ms`, p99 `<25 ms` to `/health` 200 |
| Idle memory | `<15 MB` | 2.5 MB (plain proxy) | `<10 MB` |
| Memory at 500 streams | none given | 19.7 MB, about 34 KB per stream | `≤25 MB` plaintext. TLS: measure in M0, then set |
| Added delay per token chunk, 200 streams | Sub-millisecond p99 | About 70 µs p50 and 100 to 190 µs p99 | p50 `≤150 µs`, p99 `<1 ms` |
| Same, 500 streams | Sub-millisecond p99 | p50 11 µs. p99 3.4 ms in one noisy macOS run | p99 `<1 ms`, judged on Linux |
| Non-streaming requests per second, 64 clients | none given | 62,600 to 77,600 | `≥20,000` with auth, limits, and spend on |

"Added delay" is the proxy's result minus a direct run against the same mock in the same round. The prototype did no auth, spend tracking, or translation, so treat its throughput as a ceiling.

### 5.2 Expected multipliers against LiteLLM 1.115.1

Same Mac, same mock, 50 chunks per stream at 20 ms spacing.

| Metric | LiteLLM Python, 1 worker | LiteLLM Python, 8 workers | LiteLLM Rust gateway | bloodgate at its gate | Multiplier at the gate |
|---|---|---|---|---|---|
| Chunk delay p50 / p99, 200 streams | 37.8 ms / 454 ms | 22.6 ms / 552 ms | 0.147 ms / 0.787 ms | `≤0.15 ms` / `<1 ms` added | About 250x at p50 against Python. **About level with Rust** |
| Requests per second | 159 | 467 | 3,507 | 20,000 | 125x, 42x, 5.7x |
| Cold start | 5.6 to 7.0 s | 16.2 s | 4.3 s | 10 ms | 560x, 1,600x, 430x |
| Memory at start | 508 MB | 4.1 GB | 793 MB | 10 MB | 50x or more |
| Install size | 665 MB | same | same | 1.5 MB | 440x |

Read these limits before you quote any number:

- LiteLLM's delays are totals. The direct path alone was 0.06 to 0.08 ms at p50, so subtract that for a like-for-like figure. The Rust column was measured on `/v1/messages`, and the others on chat completions.
- The 8-worker and Rust memory figures add up several processes and count shared pages more than once. Section 9 requires a fair metric.
- LiteLLM publishes much lower Rust memory: 21.8 MB in July 2026 and 357 MiB in November 2026 ([source](https://docs.litellm.ai/blog/rust-ai-gateway-benchmarks)).
- LiteLLM's Rust gateway covers only `POST /v1/messages` for Claude models. Chat completions, embeddings, and other providers still run in Python ([source](https://docs.litellm.ai/rust-migration.md)). The comparison most users feel is therefore against Python.
- With virtual keys and PostgreSQL on, one Python worker did 141 requests per second. At 200 streams it completed 385 streams while refusing many connections. That was one run with a load generator that retried without waiting, so don't publish it.

## 6. Architecture

### 6.1 Shape

```
                 stdin: config.yaml        env: provider keys
                          │                        │
                          ▼                        ▼
                 ┌──────── startup (main) ─────────┐
                 │ parse → validate → build tables │
                 └───────────────┬─────────────────┘
                                 │ immutable tables + atomics
        ┌────────────────────────┼──────────────────────────┐
        ▼                        ▼                          ▼
  reactor 0..N-1           resolver task               logger task
  accept, HTTP, SSE,       blocking DNS every 30 s,    drains a bounded channel,
  TLS, route, relay        publishes IPv4 addresses    writes JSON lines to stdout
```

Reactors share nothing except atomics. Each one owns its poller, slots, and idle upstream connections. There are no locks on the request path.

The default is one reactor. In our test, one matched four, because the load generator and mock were the limit. Set `BLOODGATE_REACTORS` to change it, and revisit the default in M5 with TLS measurements.

### 6.2 File tree

```
bloodgate/
  PLAN.md  README.md  SECURITY.md  LICENSE  THIRD_PARTY.md
  workspace.blood                 members: src, core, pkg/tls, pkg/tls/io
  package.lock                    created by `blood pkg lock`
  src/                            package bloodgate: everything that touches the network
    package.blood
    main.blood                    startup, `keygen` and `check` commands
    reactor.blood                 event loop, slots, deadlines
    client.blood                  client side of a slot
    upstream.blood                connect, idle pool, upstream side of a slot
    link.blood                    one type over plain and TLS sockets
    resolver.blood                DNS task
    logger.blood                  spend log task
    admin.blood                   health, metrics, models, spend, drain
    roots.blood                   embedded root certificates (generated)
  core/                           package gcore: caps [], no `needs`, no `provide`
    package.blood
    reqhead.blood  resphead.blood HTTP/1.1 head parsers
    chunked.blood                 chunk decoder and encoder
    sse.blood                     SSE event scanner
    config.blood                  YAML to Config, with validation
    keys.blood                    virtual key hash lookup
    limit.blood  breaker.blood    atomic token bucket, atomic breaker
    route.blood                   weighted pick, retry and fallback order
    price.blood  usage.blood      decimal prices, token usage extraction
    body.blood                    request inspection and minimal rewriting
    delta.blood                   shared streaming event type
    openai.blood  anthropic.blood  gemini.blood
    errors.blood  metrics.blood
    *_tests.blood
  pkg/tls/  pkg/tls/io/           vendored, MIT, with the change recorded
  bench/
    mock/main.go  load/main.go    standard library Go only
    run.py                        orchestration, noise checks, report
    models.yaml                   one source for both proxies' configs
    linux/  windows/              Dockerfile, Modal script, PowerShell script
  tests/
    verify.sh                     frozen verifier, one stage per milestone
    refuse/                       programs that must fail to compile
    golden/                       translation fixtures
    itest.py  parity.py  smoke.sh
  docs/GATE0.md  docs/PARITY.md
```

`core/` holds most of the logic and has no access to anything, so it is also the easiest part to test and fuzz.

### 6.3 Vendoring TLS

Copy `tls` and `tls.io` at tag `v0.0.22` into `pkg/`. Make one change: delete `TrustStore.system()`, which is the only reason `tls` asks for `.Fs`. Then set `tls` to `caps: []` and `tls.io` to `caps: [.Net]`. Drop the `*_tests.blood` files and their `tests` batch lines, because a batch pattern that matches no file is an error. Record the upstream commit and the diff in `THIRD_PARTY.md`, and keep the MIT license.

This exact arrangement compiled and connected to real providers.

Embed five roots (7 KB of PEM text): GTS Root R1, GTS Root R4, Amazon Root CA 1, ISRG Root X1, and DigiCert Global Root G2. Three of these cover all nine hosts we tested. Accept extra roots through `BLOODGATE_EXTRA_CA_PEM` for private gateways.

### 6.4 The slot table

```blood
/// One upstream transport. Owns its socket.
pub linear enum Link {
    Empty,
    Plain { fd: std.os.Fd },
    Shake { hs: tls.io.Handshake },
    Tls { stream: tls.io.Stream },
}

/// Moves link `i` out of the table and leaves `Empty` in its place.
pub fn take(mut v: Vec<Link>, i: u64) -> Link {
    v.push(Link.Empty)
    let last = v.len() - 1
    v.swap(i, last)
    v.pop() ?? Link.Empty
}
```

TLS streams are linear (the compiler requires each to be closed exactly once), so you take one out of the table, use it, and put it back. This compiles in Blood 0.0.22. It hasn't been run under load.

Poll tokens pack three values into 64 bits: 2 bits of kind (listener, client, upstream, idle), 30 bits of generation, and 32 bits of slot index. Bump the generation when a slot closes, and drop any event whose generation is stale. Without this, an event queued for a closed socket can reach the next connection that reuses the slot.

### 6.5 Memory

- Each reactor has one 64 KB receive buffer that all plaintext sockets share.
- A slot allocates a send buffer only when a socket can't accept everything at once.
- The request body stays until the upstream reply is committed, because a fallback has to resend it.
- One body is limited to 32 MB by default. All bodies in flight are limited to 256 MB, after which new requests get 503 with `Retry-After`.

"Zero-copy" in public text means: no allocation per chunk and no JSON parse per chunk on the same-format path. The kernel still copies bytes in and out, and TLS still decrypts. Say it that way.

### 6.6 Client state machine

| State | Event | Action | Next |
|---|---|---|---|
| Idle | Bytes arrive | Start the head deadline (10 s) | Head |
| Head | Head complete | Parse strictly, authenticate, check key limits | Body, or Reply with 4xx |
| Head | Over 32 KB, over 100 headers, or malformed | Send 431 or 400 | Close |
| Body | `Expect: 100-continue` and auth passed | Send `100 Continue` | Body |
| Body | Body complete (length or chunked) | Inspect, pick a route | Waiting |
| Body | Over the limit | Send 413 | Close |
| Waiting | Upstream committed | Send the response head | Relay |
| Waiting | All attempts failed | Send the last error in the client's format | Reply |
| Relay | Upstream bytes | Transform or relay, then send | Relay |
| Relay | Socket can't accept more | Store the rest, stop reading upstream | Paused |
| Paused | Socket writable and buffer empty | Resume reading upstream | Relay |
| Relay | Upstream finished | Send the final chunk, record spend | Idle, or Close |
| Any | Client disconnects | Close the upstream socket at once, record estimated spend | Close |

Parser rules, all of which have tests:

- Reject a request with both `Transfer-Encoding` and `Content-Length`, repeated `Content-Length`, folded headers, a space before the colon, or any transfer coding other than `chunked`. These are the known request-smuggling tricks.
- Write every outgoing head and chunk frame from scratch. Never forward framing bytes from the other side.
- Forward headers from an allow list only: `anthropic-version`, `anthropic-beta`, and `openai-beta` to upstreams. `content-type`, `retry-after`, and request ID headers go back to clients.
- Send `Accept-Encoding: identity` upstream, because the SSE scanner can't read compressed data. Reject compressed request bodies with 415.
- Handle one request at a time per connection. Leftover bytes wait until the current reply ends.

### 6.7 Upstream state machine

| State | Event | Next |
|---|---|---|
| Pick | Idle connection available for this deployment's host | Sending |
| Pick | None idle, address known | Connecting (5 s limit) |
| Connecting | Connected, `https` | Handshake (5 s limit) |
| Connecting | Connected, `http` | Sending |
| Handshake | `Drive.Open` | Sending |
| Sending | Request fully written | Await head (`timeout` from config, default 300 s) |
| Await head | 2xx, streaming | Peek |
| Await head | 2xx, not streaming | Relay |
| Await head | 408, 429, or 5xx | Failed: next attempt |
| Await head | Other 4xx | Relay the error, no retry |
| Peek | First complete SSE event is data | Relay. This is the commit point |
| Peek | First event is an error | Failed: next attempt |
| Relay | End of body, clean | Return to the idle pool |
| Relay | Reset, early end, or 120 s of silence | Broken stream |

Peek holds the client's response head until the first upstream event arrives. That costs no time, since the client has nothing to read before then, and it lets bloodgate fall back when a provider replies `200` and then immediately streams an error. Anthropic does this for overload.

After the commit point there is no fallback. On a broken stream, send an error event in the client's format and close the socket without the final chunk, so clients can't mistake a cut answer for a complete one.

A pooled connection that dies before any reply byte gets one retry on a fresh connection and doesn't count against the breaker. The provider may have processed the first copy, so this can rarely bill twice. Retire idle connections after 50 s, and drop any idle connection that reports readable or hangup.

After you pause and resume a TLS upstream, call `read` until it returns `Blocked`. Decrypted bytes can sit inside the TLS object, where the poller can't see them.

### 6.8 DNS

The resolver task looks up every upstream host at startup and every 30 s, and publishes up to 8 IPv4 addresses as atomics. If a lookup fails, the last good addresses stay. A connect failure asks for an early refresh. Refuse addresses in `169.254.0.0/16`, which is where cloud machines expose their credentials.

`/health` returns 200 before the first lookup finishes. `/health/readiness` waits for it. IPv6-only upstreams are out of scope for v1.

### 6.9 Config

Accept the LiteLLM names below. They were checked against the LiteLLM 1.115.1 source.

```yaml
model_list:
  - model_name: gpt-4o
    litellm_params:
      model: openai/gpt-4o
      api_key: os.environ/OPENAI_API_KEY
      api_base: https://api.openai.com/v1
      weight: 3
      order: 1
      rpm: 600
      tpm: 200000
      timeout: 60
    model_info: { input_cost_per_token: 0.0000025, output_cost_per_token: 0.00001 }
router_settings:
  routing_strategy: simple-shuffle
  num_retries: 2
  allowed_fails: 3
  cooldown_time: 5
  fallbacks: [ { gpt-4o: [ claude ] } ]
litellm_settings: { drop_params: true }
general_settings: { master_key: os.environ/LITELLM_MASTER_KEY }
bloodgate:
  keys:
    - { name: team-a, hash: "sha256:...", models: [ gpt-4o ], rpm: 1000, tpm: 200000, max_budget: 50 }
```

- Prefixes: `openai/`, `groq/`, `together_ai/`, `ollama_chat/`, `hosted_vllm/`, `deepseek/`, `openrouter/`, `mistral/`, `anthropic/`, and `gemini/`. Each sets a default `api_base`.
- An unknown key prints a warning that names it. A key that changes safety (guardrails, callbacks, custom auth) stops startup unless `bloodgate.allow_unsupported: true` is set. Dropping a guardrail silently would be dangerous.
- `bloodgate check < config.yaml` validates the file and prints the routing table with secrets masked.
- `bloodgate keygen` prints a new key and its hash. The config stores only hashes.
- To reload, restart. Startup takes milliseconds. For zero downtime, start the new process with a shared port and then drain the old one (M5, Linux only).

### 6.10 Auth, limits, and routing

#### Keys

Accept `Authorization: Bearer`, `x-api-key`, and `x-goog-api-key`. Hash the presented key with SHA-256, find it by binary search over the hashes, and confirm with `ct_eq`.

#### Duplicate fields

Return 400 if the request body repeats `model`, `stream`, `stream_options`, `max_tokens`, or `max_completion_tokens` at the top level, or spells a top-level key with a backslash escape. Otherwise bloodgate could authorize one model while the provider runs another.

#### Rate limits

Each bucket is one atomic word (an algorithm called GCRA, which stores the time at which the bucket will be full again):

```blood
pub fn admit(b: Bucket, now: u64, step: u64, burst: u64) -> bool {
    let first = b.tat.load(.Relaxed)
    let ok = loop (seen: u64 = first) {
        let base = std.num.max(seen, now)
        if base - now > burst { break false }
        let (got, won) = b.tat.compare_exchange(seen, base + step, .AcqRel, .Relaxed)
        if won { break true }
        continue(got)
    }
    ok
}
```

This version compiled and passed its test. For requests per minute, one unit costs `60e9 / rpm` nanoseconds. For tokens per minute, admit while the bucket isn't in debt, then charge the real token count when the reply ends. Requests already in flight can overshoot the token limit, so document that. Use saturating arithmetic, because an overflow would end the process.

#### Routing

Within the lowest `order`, skip deployments whose breaker is open or whose limits are used up. Then pick at random by `weight`, falling back to `rpm` and then `tpm` as the weight, as LiteLLM does.

#### Breaker

Two atomics per deployment: a failure count for the current minute, and an open-until time. Open it after `allowed_fails` failures, on `Retry-After` (capped at 60 s), or on a 401 or 403, which means the deployment's own key is bad. When the time passes, one request goes through as a probe.

#### Order of attempts

Other deployments in the same group, up to `num_retries`, then each group in `fallbacks`. Return `x-litellm-attempted-fallbacks` and `x-litellm-model-id` so that existing dashboards keep working.

### 6.11 Spend

- Store prices as whole pico-dollars per token, parsed from the decimal text without floating point. `3E-7` is 300,000 pico-dollars.
- Add up a request in pico-dollars, round once, and add it to the key's atomic counter in nano-dollars. The error is at most half a nano-dollar per request.
- Price sources, in order: `model_info` in the config, then a built-in table of about 40 common models. LiteLLM's full price file has 7,502 entries and is 5.6 MB, so don't embed it. Count requests with no known price in a metric, and never report them as free.
- For OpenAI-format streams, add `stream_options.include_usage: true` to the upstream request. If the client didn't ask for it, remove the extra usage event from the reply.
- When a stream is cut, usage is unknown. Record an estimate (bytes divided by 4) marked `"estimated": true`.
- Over budget returns 429 with type `budget_exceeded`, which matches LiteLLM's default.

bloodgate keeps no state on disk, so counters restart at zero with the process. Each finished request writes one JSON line to stdout, which any log collector can store. A key can carry `spend_offset` in the config to restore an opening balance. A database over the network is later work.

Writing to stdout can block, so reactors never do it. They hand records to a bounded channel, and if it is full they drop the record and count the drop.

### 6.12 Endpoints

| Endpoint | Auth | Notes |
|---|---|---|
| `POST /v1/chat/completions` | Key | All providers |
| `POST /v1/messages` | Key | Anthropic directly, and OpenAI-format upstreams by translation |
| `POST /v1/embeddings` | Key | OpenAI-format upstreams |
| `POST /v1/responses` | Key | Relayed only to upstreams that support it. Otherwise 400 with a clear reason |
| `GET /v1/models` | Key | Only the models that this key may use |
| `GET /health`, `/health/liveliness` | None | Process is up. Makes no upstream calls (LiteLLM's `/health` does) |
| `GET /health/readiness` | None | DNS done and not draining |
| `GET /metrics` | Master key | Prometheus text. Labels come only from the config, so the count is bounded |
| `GET /admin/spend` | Master key | Totals per key and per model |
| `GET` or `POST /admin/drain` | Master key | Stop accepting, finish streams, exit |

The same paths work without `/v1`. The default address is `127.0.0.1:4000`. To expose it, set `BLOODGATE_LISTEN` explicitly.

### 6.13 Stopping

bloodgate can't catch SIGTERM, because that needs `.Process`. Outside a container, SIGTERM ends it at once and cuts open streams. Inside a container it runs as process 1, where Linux ignores SIGTERM by default, so `docker stop` waits 10 s and then kills it.

Document both fixes: run with `docker run --init`, and call `/admin/drain` first. Kubernetes `preStop` hooks can only send GET requests, which is why drain accepts GET.

## 7. Translation

### 7.1 Which path a request takes

| Client format | OpenAI-format upstream | Anthropic upstream | Gemini upstream |
|---|---|---|---|
| Chat completions | Relay | Translate (M3) | Translate (M4) |
| Anthropic messages | Translate (M4) | Relay | 400 in v1 |
| Embeddings | Relay | 400 | 400 in v1 |
| Responses | Relay | 400 | 400 |

Relay changes only the `model` value and `stream_options`, by copying byte ranges around them. The rest of the body is forwarded untouched, so new provider fields work without a release.

For streams, decode each provider into one small event type, then encode that into the client's format. Three decoders and two encoders cover every pair:

```
Delta = Start{id, model} | Text{raw} | Reasoning{raw} | ToolStart{index, id, name}
      | ToolArgs{index, raw} | Usage{input, output, cache_read, cache_write}
      | Stop{reason} | Fail{status, message}
```

`raw` is a byte range that is still JSON-escaped. OpenAI and Anthropic both carry text and tool arguments as JSON strings, so you can paste the escaped bytes from one into the other without decoding. Gemini sends tool arguments as an object, so escape those bytes once.

To find usage in a relayed stream, search each event for the bytes `"usage":`. Inside a JSON string the closing quote would be written `\"`, so this exact sequence can only be a real key. Confirm the depth with the JSON cursor.

### 7.2 Chat completions to Anthropic messages

| OpenAI field | Anthropic field |
|---|---|
| `system` and `developer` messages | Top-level `system` text blocks, in order |
| User text, `image_url` (data URI or https), PDF `file` | `text`, `image` (`base64` or `url` source), `document` |
| Assistant `tool_calls` | `tool_use` blocks, with `arguments` parsed into the `input` object. Empty becomes `{}` |
| `tool` messages | `tool_result` blocks. Merge consecutive ones into one user message |
| Consecutive messages with one role | Merge into one message |
| `max_completion_tokens`, then `max_tokens` | `max_tokens`. Required by Anthropic, so default to 4096 and make it configurable |
| `stop` | `stop_sequences` |
| `tools[].function` | `name`, `description`, `input_schema` (default is an empty object schema) |
| `tool_choice`: `auto`, `required`, `none`, named | `auto`, `any`, `none`, `tool` |
| `parallel_tool_calls: false` | `disable_parallel_tool_use: true` |
| `reasoning_effort` | `output_config.effort` (`low`, `medium`, `high`, `xhigh`, `max`) |
| `response_format` with `json_schema` | `output_config.format` with `type: json_schema` |
| `user` | `metadata.user_id` |
| `temperature`, `top_p` | See the next paragraph |
| `n` above 1, `logprobs`, `seed`, penalties, `logit_bias`, audio | 400, or dropped when `drop_params` is true |

Sampling needs care. Claude 4.7 and later accept only the default values, a request with both `temperature` and `top_p` fails on newer models, and API version `2026-10-21` removes these fields completely ([source](https://platform.claude.com/docs/en/build-with-claude/thinking/reference/configuration)). Send `anthropic-version: 2023-06-01` on translated requests. With `drop_params: true`, leave sampling fields out unless the deployment sets `supports_sampling: true`. With it off, forward them and relay the provider's error. On relayed `/v1/messages` requests, forward the client's own version header.

| Anthropic stream event | OpenAI chunk |
|---|---|
| `message_start` | First chunk with `role: assistant`. Save the input usage |
| `content_block_start` with `tool_use` | `tool_calls[i]` with `id`, `name`, and empty `arguments` |
| `text_delta` | `delta.content` |
| `input_json_delta` | `tool_calls[i].function.arguments` |
| `thinking_delta` | `delta.reasoning_content` |
| `signature_delta`, `ping`, `content_block_stop`, unknown events | Nothing. Keep the signature for `thinking_blocks` in non-streaming replies |
| `message_delta` | Chunk with `finish_reason`. Usage values are running totals, so overwrite them |
| `message_stop` | Usage chunk with `choices: []` if the client asked, then `[DONE]` |
| `error` | Error event, then close |

Number OpenAI tool calls from 0 in order of appearance. Anthropic's `index` counts every block, including text.

Stop reasons: `end_turn` and `stop_sequence` become `stop`, `max_tokens` and `model_context_window_exceeded` become `length`, `tool_use` becomes `tool_calls`, `refusal` becomes `content_filter`, and `pause_turn` becomes `length` (as LiteLLM does).

Usage: `prompt_tokens` = `input_tokens` + `cache_read_input_tokens` + `cache_creation_input_tokens`. Anthropic's `input_tokens` leaves cached tokens out, while OpenAI's `prompt_tokens` includes them. Price each part at its own rate.

### 7.3 Anthropic messages to an OpenAI-format upstream

This lets tools that speak only the Anthropic format, such as Claude Code, use any OpenAI-compatible model. Apply the table in reverse. The encoder has to create `content_block_start` and `content_block_stop` events, because OpenAI streams have no block boundaries: open a block when the kind of content changes, and close it before opening the next. Hold `message_delta` until the usage chunk arrives.

### 7.4 Chat completions to Gemini

Send `POST /v1beta/models/{model}:generateContent`, or `:streamGenerateContent?alt=sse` for streams, with the key in `x-goog-api-key`. Never put the key in the URL, where it would end up in logs.

| OpenAI | Gemini |
|---|---|
| `system` messages | `systemInstruction` |
| Roles `user`, `assistant` | `user`, `model` |
| `tool_calls` | `functionCall { name, args }` parts |
| `tool` messages | `functionResponse`. Needs the function name, so look it up from the earlier `tool_call_id` |
| `tools`, `tool_choice` | `functionDeclarations`, `functionCallingConfig` (`AUTO`, `ANY`, `NONE`) |
| `max_tokens`, `stop`, `temperature`, `top_p` | `generationConfig` equivalents |
| `response_format` | `responseMimeType` and the JSON schema field |

- Gemini has no `[DONE]`. When the body ends after a `finishReason`, send the final chunk and `[DONE]`. When it ends without one, treat the stream as broken.
- Tool calls arrive whole. Send one start chunk and one arguments chunk, and create a call ID.
- `thoughtSignature` must go back to Gemini unchanged on the next turn. Carry it as `extra_content.google.thought_signature` on the tool call.
- `usageMetadata` values are running totals. Completion tokens = `candidatesTokenCount` + `thoughtsTokenCount`.
- `STOP` becomes `stop`, or `tool_calls` if a function was called. `MAX_TOKENS` becomes `length`. Safety reasons and a blocked prompt become `content_filter`.

If M4 runs late, point `gemini/` at Google's own OpenAI-compatible endpoint (`/v1beta/openai/`) and ship Gemini as a relay. We haven't tested that endpoint.

## 8. Errors

Use the client's own error format: OpenAI's `{"error": {message, type, param, code}}`, or Anthropic's `{"type": "error", "error": {type, message}}` on `/v1/messages`.

| Case | Status |
|---|---|
| Missing or unknown key | 401 |
| Key may not use this model | 403 |
| Unknown model | 404 |
| Rate limit or budget | 429 with `Retry-After` (rate limit only) |
| Every deployment failed | The last upstream status, or 502 for connect errors and 504 for timeouts |
| Every breaker open | 503 with `Retry-After` |

Never include provider keys, upstream response headers, or internal addresses in an error. Pass upstream error text through only on 4xx.

## 9. Gate 0: prove it before building the rest

Gate 0 is the smallest bloodgate that can lose the argument: config on stdin, one master key, one virtual key, streaming and non-streaming chat completions, a plaintext and a TLS upstream, usage counting, `/health`, and one reactor. No translation, fallback, or metrics.

### 9.1 The harness

`bench/mock/main.go` is a fake provider for OpenAI and Anthropic formats. It sends 50 chunks at 20 ms spacing, and each chunk carries its send time in nanoseconds. It has modes for TLS, errors, and slow replies.

`bench/load/main.go` holds N streams open and compares each chunk's send time with its arrival time. That gives the delay of every token, plus time to first token, requests per second, and errors. Working versions of about 35 lines each exist in the scratch folder (appendix C). Rewrite them readably.

`python3 bench/run.py --quick` finishes in about a minute. The full run takes a few minutes and writes raw JSON to `bench/results/`.

Rules that keep the comparison fair, each learned from a problem we hit:

1. Generate both proxies' configs from one `models.yaml`, and save both next to the results.
2. Read the `x-litellm-gateway` header and fail if it isn't the engine being tested. LiteLLM silently served from Python while `LITELLM_RUST_FIRST=true` was set, because the config had `litellm_settings` and a mixed model list.
3. Alternate targets inside each round (direct, bloodgate, LiteLLM), for at least 5 rounds. Report the median round and the range.
4. Throw out a round if the direct p99 is over 1 ms, rerun it, and print how many rounds were thrown out. On this Mac, direct p99 jumped from 0.14 ms to 17.7 ms between runs.
5. Wait 50 ms after an error before retrying, and start streams gradually. macOS limits the accept queue to 128 (`kern.ipc.somaxconn`).
6. Set `ulimit -n 65536`. Each stream uses two sockets, and Linux often defaults to 1,024.
7. Measure memory without double counting: `footprint` on macOS, `Pss` from `/proc/PID/smaps_rollup` on Linux.
8. Record CPU seconds per 1,000 requests. It is less noisy than latency and shows real cost.
9. Give LiteLLM its best settings: workers equal to cores, error-only logs, telemetry off.
10. A run with any failed request can't be quoted.

### 9.2 The comparisons

| Lane | Setup | Purpose |
|---|---|---|
| A | Master key only, no database | The most favorable setup for LiteLLM |
| B | One virtual key with limits. LiteLLM uses PostgreSQL | The normal production setup |
| C | `/v1/messages`, LiteLLM Rust gateway, minimal config | The hardest opponent |
| D | bloodgate to a TLS mock | What pure-Blood TLS costs |
| E | Bifrost, if it installs in 15 minutes | An independent fast gateway |

### 9.3 Pass or fail

| Check | Pass |
|---|---|
| G0.1 | `blood check` passes, and every program in `tests/refuse/` is refused with the expected message |
| G0.2 | `nm -u` lists none of: `open`, `openat`, `creat`, `stat`, `unlink`, `exec*`, `posix_spawn*`, `fork`, `system`, `popen` |
| G0.3 | Release binary with TLS and YAML is `≤1.5 MB` |
| G0.4 | 50 launches: start to `/health` 200 is `<10 ms` p50 and `<25 ms` p99 |
| G0.5 | Idle memory is `<10 MB` |
| G0.6 | 200 streams: zero errors, added p50 `≤150 µs`, added p99 `<1 ms` |
| G0.7 | 500 streams: zero errors. Added p99 `<1 ms` on Linux |
| G0.8 | At least 20,000 non-streaming requests per second at 64 clients |
| G0.9 | Lane A: at least 50x LiteLLM Python (1 worker) on requests per second and on added p50 |
| G0.10 | Lane D: 200 TLS streams with zero errors. Record added delay, CPU, and memory per stream |
| G0.11 | Live test: a real streamed answer from local Ollama, and a verified TLS 401 from OpenAI, Anthropic, and Gemini (needs no keys) |

What to do on failure:

- G0.1 or G0.2 fails: stop the project. The main claim is gone.
- G0.10 fails: ship with plaintext upstreams behind a separate TLS proxy, and say so.
- G0.6 or G0.7 fails on Linux: drop the latency claim and keep going on security, size, and startup.
- G0.9 fails: profile before adding any feature.

Write the results to `docs/GATE0.md`, including failures.

### 9.4 Live test

```bash
ollama serve &                       # the server isn't running by default
ollama pull qwen3:0.6b               # or any small model you already have
bash tests/smoke.sh ollama
bash tests/smoke.sh reach            # expects 401 from providers, no keys needed
bash tests/smoke.sh cloud            # needs your own keys in the environment
```

The cloud test sends one 16-token request per provider that has a key set. It never prints keys and skips providers without one.

### 9.5 Linux

Blood needs x86-64-v3 (a CPU with AVX2, roughly 2013 or later), glibc 2.27 or later, and Clang 16 or later. Release archives exist for Linux x86-64 and arm64. Cross-compiling from the Mac generates code, then fails at linking, so build inside Linux.

- Docker: `bench/linux/Dockerfile` with Debian, Clang, the pinned Blood release, Go, and uv. On a Mac, Docker runs in a virtual machine, so use it for correctness.
- Modal: request 8 CPUs, and run the mock, load generator, and proxies in one container over loopback. Modal runs containers under gVisor (a user-space kernel), which slows network calls. Ratios are useful there, and absolute microseconds aren't.
- For latency numbers you plan to publish, use a normal Linux virtual machine or a bare server.

Also try a fully static build with musl (a small C library) and package it in an empty container image.

### 9.6 Windows (ASUS TUF)

Blood calls Windows support experimental. You need Windows 10 or 11 on x86-64-v3, PowerShell 7, Clang 16 or later, MSVC C++ Build Tools, and the Windows SDK.

```powershell
winget install LLVM.LLVM GoLang.Go astral-sh.uv
# Install "Desktop development with C++" from the Visual Studio Build Tools installer.
# Unpack the Blood v0.0.22 windows-x86_64 zip and add its bin folder to PATH.
blood check
blood build bloodgate.main --release -o bloodgate.exe
Get-Content -Raw config.yaml | .\bloodgate.exe
python bench\run.py --quick
```

PowerShell doesn't support `<`, so pipe the config in. WSAPoll checks every socket on each wait, so expect higher CPU at 500 streams. Compare against LiteLLM Python there. Then run the Linux steps in WSL2 on the same laptop for a second Linux result.

Nothing in this plan has been run on Linux or Windows yet.

## 10. Tests

| Suite | What it proves | Command |
|---|---|---|
| Refusals | Ten programs that must not compile: file read, process spawn, `std.os.Libc`, C `system`, `std.sys.Host`, system roots, signals, dependency asking for `.Fs`, core using `.Net` without declaring it, core providing `.Net` | `bash tests/verify.sh refuse` |
| Purity scan | `core`, `pkg/tls`, and the cached `yaml` source have no `needs` and no `provide`. No product source mentions `std.sys.Unix` | same |
| Symbol audit | Section 9.3, G0.2 | same |
| Core unit tests | Parsers, limits, breaker, prices, routing | `blood test core` |
| Split fuzzing | Every parser gives the same result however the input is cut. Feed each fixture split at every byte | `blood test core --seeds 200` |
| Garbage fuzzing | Random and mutated bytes never trap | `blood test core --fuzz 30s` |
| Golden translation | Request and stream fixtures for each table in section 7 | `blood test core -k golden` |
| Integration | Real sockets against the mock | `python3 tests/itest.py` |
| Parity | Same request and mock through LiteLLM and bloodgate, then compare normalized replies | `python3 tests/parity.py` |
| Client libraries | Official OpenAI and Anthropic Python SDKs: chat, stream, tools, errors | `python3 tests/itest.py --sdk` |
| Soak | 10 minutes at 200 streams with random disconnects. Memory and socket count return to the baseline | `python3 bench/run.py --soak` |

The refusal programs must copy their `caps` line from `src/package.blood` at run time. If someone widens the product's capabilities, the refusals start to compile, and the test fails.

Integration cases that must exist:

- Smuggling attempts from section 6.6, a one-byte-at-a-time client, and a client that stops reading.
- 429 with `Retry-After`, 500, connect refused, slow first byte, and 200 followed by an error event: each falls back, and the client sees one clean answer.
- A stream cut in the middle: the client gets an error, no `[DONE]`, and an estimated spend record.
- Client disconnect: the upstream socket closes promptly and isn't reused.
- Two keys with different models and limits, including a repeated `model` field.
- The usage event is present when asked for, absent when not, and has `choices: []`. LiteLLM has a bug here ([28735](https://github.com/BerriAI/litellm/issues/28735)), so list it as an intended difference in `docs/PARITY.md`.
- A user message that contains the text `"usage":{"prompt_tokens":999}`: spend doesn't change.

## 11. Milestones

The hours below split the 8 to 10 hour budget in the brief into time boxes. They're limits for deciding when to cut scope, and no one has measured them. Commit each milestone on the `build` branch, and never push to or merge into the default branch. Merging is the founder's step.

| Milestone | Box | Contents | Done when |
|---|---|---|---|
| M0: Gate 0 | 2.5 h | Workspace, vendored TLS, refusal tests, harness, minimal proxy, `docs/GATE0.md` | `verify.sh m0` passes, or a failure is recorded and decided |
| M1: HTTP core | 1.25 h | Strict parsers, chunked bodies, full state machines, backpressure, deadlines, idle pool, resolver | Smuggling, slow client, and split fuzzing tests pass |
| M2: Product basics | 1.25 h | Full config, keys, limits, budgets, prices, spend log, `/v1/models`, embeddings, responses relay | Limit and spend tests are exact. `check` and `keygen` work |
| M3: Anthropic | 1.25 h | Shared event type, chat to Anthropic (both modes), `/v1/messages` relay | Golden, parity, and OpenAI SDK tests pass |
| M4: Gemini and Claude Code | 1.5 h | Chat to Gemini, messages to OpenAI format | Golden and Anthropic SDK tests pass |
| M5: Reliability | 1.25 h | Weighted routing, retries, fallbacks, breaker, peek, drain, metrics, reactor default | Every failure case in section 10 passes. Soak passes |
| M6: Release | 1 h | README, `SECURITY.md`, release script, Linux run, final benchmark | Fresh clone builds, `verify.sh m6` passes, and the results are reproducible |

Order of work inside M0, so the riskiest facts come first: refusals and symbol audit, then TLS inside the slot table, then the plain relay, then the harness, then LiteLLM lanes A and C, then B and D.

If time runs out, cut in this order: lane E, messages to OpenAI format, native Gemini (use the relay in section 7.4), Windows. Never cut the refusal tests, parser fuzzing, or the TLS warning.

Working rules for the executor:

- `tests/verify.sh` and `tests/refuse/` are frozen after M0. Record their checksums in `docs/FROZEN.sha256`, matching the convention in `llama.blood`.
- After each commit, check that `git status` is clean, then run the verifier from a fresh worktree of that commit.
- Paste real command output into `docs/GATE0.md`. If a check was skipped, say so.
- Never write a provider key to a file, log, or test fixture.

### 11.1 Release

Release builds use `--release --lto full --opt s`, unless M0 shows that `s` costs more than 10% throughput. `strip` doesn't reduce the size.

Publish checksums, a signature tied to the CI identity (keyless signing), the exact build command, and the `nm -u` output. Have CI fail when `caps` changes in any manifest without a matching change in `SECURITY.md`. Test whether two clean builds give identical bytes before claiming reproducible builds, because we haven't checked.

## 12. Risks

| Risk | Chance | Impact | Response |
|---|---|---|---|
| The TLS package is unaudited, on a product sold on security | Certain | High | Warn at startup and in the README. Support `http://` to a local audited TLS proxy. Track upstream fixes |
| A trap in a parser ends the whole process | Medium | High | Fuzz, use checked arithmetic, run under a supervisor. Restart takes milliseconds |
| Blood changes quickly (version 0.0.22) | High | Medium | Pin the toolchain. Vendor TLS. Keep the code small |
| Linux behaves differently from macOS | Medium | High | Run M0 on Linux before M1 starts |
| TLS costs more CPU or memory than expected with many streams | Medium | Medium | Lane D measures it first |
| "Faster than LiteLLM" is answered with their Rust numbers | High | Medium | Publish lane C ourselves. Lead with security |
| A provider drops TLS 1.3 or changes its root certificate | Low | High | Extra roots through the environment. `smoke.sh reach` runs in CI |
| Spend is lost on restart | Certain | Medium | JSON lines plus `spend_offset`. State it in the README |
| Translation gaps break real apps | High | Medium | Parity tests, SDK tests, and a public list of differences |

### 12.1 Decisions for the reviewer

1. TLS default. Recommendation: allow `https://` upstreams with a startup warning. The stricter option is to require `bloodgate.experimental_tls: true`, which is safer and adds one step to the first run.
2. Budgets reset on restart. Recommendation: accept this for v1, because fixing it needs a database client.
3. Unsupported safety settings stop startup. Recommendation: keep this, even though some LiteLLM configs will need an edit.

### 12.2 Not tested yet

- Anything on Linux or Windows, including whether bloodgate builds there.
- TLS with many streams, and TLS objects in the slot table at run time.
- Runs longer than a few seconds.
- An authenticated request to any cloud provider.
- LiteLLM lane B beyond one run.
- The `Channel` type, `std.os.args`, and shared-port restarts.

## Appendix A: Blood traps the prototypes hit

- A `loop` with no `break` or `return` is an error. Use `while true { ... }`.
- `std.Vec.replace` fails with `NotFound`. Assign with `v[i] = move x`.
- You can't call an atomic through a `Vec` index (`not_copyable`). Pass the struct to a helper function that borrows it.
- Tests are written `test "name" { ... }`. Both `@test` and `test fn` are errors. Tests live in `*_tests.blood` files with a `tests` batch.
- Run `blood pkg lock` before the first `check`, or you get "external dependency needs blood pkg lock".
- `Task` isn't imported by default. Write `std.tasks.Task`.
- `Map` and `Set` can be slowed down by chosen keys. Use `std.SecureMap`, or hash untrusted keys first.
- Register for writable events only while there is something to send. Otherwise the level-triggered poller wakes in a tight loop.
- When `accept` fails because no sockets are left, stop listening for 100 ms. Otherwise the listener wakes in a tight loop.
- The Mac's default shell is zsh, which doesn't split unquoted variables. Start scripts with `#!/usr/bin/env bash`.

The best starting point for the event loop is the example that ships with the toolchain, `~/.blood/default/share/skill/examples/kqueue_server.blood`.

## Appendix B: core and workspace manifests (compiled)

```blood
Workspace {
    members: ["src", "core", "pkg/tls", "pkg/tls/io"]
    toolchain: "0.0.22"
}
```

```blood
Package {
    name: "gcore"
    src: "."
    caps: []
    deps: [Dep { name: "yaml", source: .Blood }]
    batches: [
        Batch { name: "gcore", include: ["core/*.blood"], exclude: ["core/*_tests.blood"] }
        Batch { name: "tests", marks: [.Test, .Leaf], include: ["core/*_tests.blood"] }
    ]
}
```

## Appendix C: prototype code

The prototypes used to collect the design-phase measurements were kept in a temporary local probe directory during initial investigation:

| Path inside it | Contents |
|---|---|
| `mini/main.blood` | 200-line multi-reactor proxy that produced the numbers in section 5 |
| `skel/` | The workspace from this plan, with `link.blood` and the rate limiter |
| `tlsws/` | Vendored TLS with the `.Fs` change, embedded roots, and certificate tests |
| `atom/main.blood` | Atomics, key hashing, JSON cursor, and YAML from stdin |
| `bench/mock`, `bench/load` | Go mock provider and load generator |
| `ll/tierb.sh` | LiteLLM with PostgreSQL and a virtual key |
| `cap*`, `p*`, `u*`, `evil`, `ux1` | Capability experiments behind section 2.1 |
