# Gate 0 results

Gate 0 is the check from `PLAN.md` section 9: the smallest bloodgate that could lose the argument.
Every number below comes from a real run on one machine. Where a check failed first, or was not
run, this page says so.

- Machine: Apple Silicon Mac, 10 cores, macOS 27.2.1, arm64. Blood 0.0.22. Python 3.15.0. Go 1.24.
- Date: 2026-12-26.
- Load average while benchmarking: 3.64, 4.15, 3.86 at the start of the full run. The five rounds
  saw 4.15, 4.96, 7.22, 5.21, and 5.59. Other work was running on the machine, so treat absolute
  microseconds as noisy. The ratios and the zero-failure counts are the stronger evidence.
- Benchmark raw data: `bench/results/20261226-032758/results.json` (kept locally; the folder is
  ignored by git). Re-create it with `python3 bench/run.py`.

## Summary

| Check | Result | Measured |
|---|---|---|
| G0.1 refusals and `blood check` | PASS | Control case compiles; all 10 refusal programs refused with the expected message; purity scan clean |
| G0.2 symbol audit | PASS | 81 undefined symbols, none forbidden |
| G0.3 size at most 1.5 MB | PASS | 1,493,206 bytes (failed at 1,509,718 during M3, fixed; see below) |
| G0.4 startup | PASS | 50 launches, start to `/health` 200: p50 2.81 ms, p99 3.96 ms |
| G0.5 idle memory | PASS | 1.58 MB |
| G0.6 200 streams | PASS | 0 errors, added p50 62 µs, added p99 296 µs |
| G0.7 500 streams | PASS on macOS | 0 errors, added p50 13 µs, added p99 63 µs. Not run on Linux |
| G0.8 non-streaming at 64 clients | PASS | 59,869 requests per second |
| G0.9 Lane A against LiteLLM Python | PASS | 321x the requests per second, 553x lower added p50 |
| G0.10 Lane D, 200 TLS streams | PASS | 0 errors, added p50 69 µs, added p99 323 µs, 1.2 CPU seconds per 1,000 requests, 22 MB peak |
| G0.11 live test | PASS, cloud part skipped | Ollama streamed a real answer; OpenAI, Anthropic, and Gemini each returned an auth error over pure-Blood TLS. No provider keys were set, so `smoke.sh cloud` was not run |

Medians of 5 rounds are shown. No round was thrown out for a direct p99 over 1 ms.

## G0.1 and G0.2: `bash tests/verify.sh refuse`

The refusal programs copy their `caps` line from `src/package.blood` at run time, so widening the
product's capabilities makes them compile and fails this check.

```
== blood check (whole workspace)
ok: check

== refusal programs (caps copied live from src/package.blood and core/package.blood)
00-control COMPILED ok: check
01-file-read refused [check] rejected service_wiring: cannot provide `std.sys.Fs`: package does not declare capability `.Fs` (refuse.main) at src/main.blood:3:5
02-process-spawn refused [check] rejected service_wiring: cannot provide `std.sys.Process`: package does not declare capability `.Process` (refuse.main) at src/main.blood:2:62
03-libc refused [check] rejected service_wiring: cannot provide `std.os.Libc`: package does not declare capability `.Ffi` (refuse.main) at src/main.blood:2:43
04-c-system refused [check] rejected service_wiring: cannot provide `refuse.Evil`: package does not declare capability `.Ffi` (refuse.main) at src/main.blood:4:5
05-host-layer refused [access] rejected service_wiring: cannot provide `std.sys.SystemFs`: package does not declare capability `.Fs` (refuse:refuse.main) at src/main.blood:6:13
06-system-roots refused [check] rejected service_wiring: cannot provide `std.sys.TlsRoots`: package does not declare capability `.Fs` (refuse.main) at src/main.blood:3:5
07-signals refused [check] rejected service_wiring: cannot provide `std.sys.Signals`: package does not declare capability `.Process` (refuse.main) at src/main.blood:3:5
08-dep-asks-fs refused error: app/package.blood: cannot grant 'leftpad' capability .Fs: exceeds own caps ceiling
09-core-net-undeclared refused [check] rejected service_wiring: this call needs `std.sys.Net`, which the enclosing definition does not hold (leftpad.leak) at lib/lib.blood:3:13
10-core-provides-net refused [access] rejected service_wiring: cannot provide `std.sys.Net.Live`: package does not declare capability `.Net` (leftpad:leftpad.leak) at lib/lib.blood:7:24

== purity scan: no needs/provide in core, pkg/tls, or the cached yaml source
clean

== symbol audit (G0.2): nm -u
_NSGetEnviron __error __ulock_wait __ulock_wake _exit _tlv_bootstrap accept atexit bind bzero
calloc clock_gettime clock_gettime_nsec_np close connect dlerror dlsym dprintf fcntl fflush free
freeaddrinfo getaddrinfo getentropy getenv getpagesize getpid getppid getrlimit getsockopt
issetugid kevent64 kqueue listen mach_port_deallocate mach_thread_self madvise malloc memchr
memcmp memcpy memmove memset mmap mprotect munmap nanosleep poll posix_memalign pthread_atfork
pthread_attr_destroy pthread_attr_init pthread_attr_set_qos_class_np pthread_attr_setguardsize
pthread_attr_setstacksize pthread_create pthread_detach pthread_is_threaded_np pthread_join
pthread_key_create pthread_self pthread_setspecific raise read realloc recv sched_yield send
setsockopt sigaction sigaltstack sigprocmask socket strlen sysconf sysctl sysctlbyname
task_self_trap thread_info usleep write
none of the forbidden symbols are linked
```

Two symbols need a note, and `SECURITY.md` carries both. `dlsym` and `dlerror` come from the Blood
runtime, which looks up optional macOS functions by name. `getaddrinfo` reads `/etc/hosts` and the
resolver configuration inside libc. That file access happens below the capability system, so the
compiler's guarantee does not cover it.

## G0.3: size history

Release builds use `--release --lto full --opt s`. `strip` does not reduce the size.

| Build | Bytes | Note |
|---|---|---|
| Gate 0 proxy, before translation | 1,410,598 | Pass |
| After M3 translation | 1,526,246 | Over the limit |
| Error text from `std.text.show` dropped from the TLS handshake path | 1,509,718 | Still 9,718 bytes over |
| `std.text.join` and the generic sort replaced with short loops (startup code only) | 1,493,206 | Pass |
| Same code with `--opt z` | 1,397,537 | Not used: 15 to 25% fewer non-streaming requests per second (measured at load average 8.5), over the 10% limit in `PLAN.md` section 11.1 |

Where the bytes go, measured on the 1,509,718-byte build: Blood's standard library about 473 KB
(Ed25519 alone about 100 KB), TLS 278 KB, bloodgate's own code 333 KB, YAML 83 KB. The
`__blood_blame` section (46 KB) cannot be removed.

## G0.4 and G0.5: startup and idle memory

Measured by `bench/run.py`: 50 launches, each timed from process start to the first `/health` 200.

| | p50 | p99 | max |
|---|---|---|---|
| Start to `/health` 200 | 2.81 ms | 3.96 ms | 3.96 ms |

| Server | Start time | Idle memory (`footprint`) |
|---|---|---|
| bloodgate | 0.017 s | 1.58 MB |
| bloodgate with a TLS upstream | 0.024 s | 1.80 MB |
| LiteLLM 1.115.1 Python, 1 worker | 5.4 s | 777 MB |
| LiteLLM 1.115.1 Rust gateway | 7.4 s | 1,008 MB |
| LiteLLM 1.115.1 Python with PostgreSQL | 12.0 s | 814 MB |

## G0.6 to G0.10: the benchmark

`python3 bench/run.py`: 5 rounds, targets alternated inside each round, one `bench/models.yaml`
for every proxy. The mock sends 50 chunks 20 ms apart. "Added" is the proxy's latency minus the
direct latency measured in the same round. Each cell is the median round, with the range of all
five rounds in brackets. CPU is CPU seconds per 1,000 requests. Every LiteLLM round confirmed the
engine through the `x-litellm-gateway` header.

### Streaming, 200 clients (`stream200`): lanes A and B

| Target | Added p50 µs | Added p99 µs | CPU | Peak memory | Failed requests |
|---|---|---|---|---|---|
| direct | (p50 76) | (p99 626) | | | 0 |
| bloodgate, master key (lane A) | 62 [14, 85] | 296 [47, 613] | 1.15 | 12 MB | 0 |
| bloodgate, virtual key with limits (lane B) | 53 [38, 61] | 379 [-87, 720] | 1.12 | 6 MB | 0 |
| LiteLLM Python, 1 worker (lane A) | 47,562 | 470,049 | 15.3 | 909 MB | 74 in one round |
| LiteLLM Python, 1 worker, PostgreSQL (lane B) | 68,281 | 568,856 | 18.0 | 997 MB | 18 in one round |

LiteLLM's streaming rows had failed requests, so by rule 10 in `PLAN.md` section 9.1 they cannot be
quoted as results. They are shown so that the failure is on record.

### Non-streaming, 64 clients (`json64`): G0.8 and G0.9

| Target | Requests per second | Added p50 µs | CPU | Failed |
|---|---|---|---|---|
| direct | 152,378 | (p50 350) | | 0 |
| bloodgate, master key | 59,869 [54,508, 65,977] | 601 | 0.022 | 0 |
| bloodgate, virtual key | 52,689 [49,968, 62,465] | 651 | 0.024 | 0 |
| LiteLLM Python, 1 worker | 186.6 [178.9, 194.1] | 332,588 | 5.39 | 0 |
| LiteLLM Python, 1 worker, PostgreSQL | 139.3 [125.8, 147.1] | 440,924 | 7.26 | 0 |

G0.9: 59,869 / 186.6 = 321x the requests per second, and 332,588 / 601 = 553x lower added p50.

### `/v1/messages`, lane C against the LiteLLM Rust gateway

| Test | Target | Added p50 µs | Added p99 µs | Requests per second | CPU | Peak memory | Failed |
|---|---|---|---|---|---|---|---|
| 200 streams | bloodgate | 98 [31, 102] | 248 [93, 317] | | 1.09 | 12 MB | 0 |
| 200 streams | LiteLLM Rust | 16 [-4, 24] | 529 [254, 1,170] | | 2.43 | 1,058 MB | 0 |
| 64 clients, non-streaming | bloodgate | 638 | 484 | 58,096 | 0.023 | | 0 |
| 64 clients, non-streaming | LiteLLM Rust | 18,271 | 33,564 | 3,315 | 0.75 | | 0 |

The Rust gateway adds less at p50 on streams. bloodgate adds less at p99, uses about half the CPU
per request, about 1/88 of the memory, and serves 17.5x the non-streaming requests per second.

### 500 streams (`stream500`): G0.7

| Target | Added p50 µs | Added p99 µs | CPU | Peak memory | Failed |
|---|---|---|---|---|---|
| bloodgate | 13 [3, 20] | 63 [7, 416] | 0.46 | 12 MB | 0 |

### TLS upstream, lane D: G0.10

| Test | Added p50 µs | Added p99 µs | Requests per second | CPU | Peak memory | Failed |
|---|---|---|---|---|---|---|
| 200 streams | 69 [49, 107] | 323 [-265, 355] | | 1.20 | 22 MB | 0 |
| 500 streams | | | | 0.53 | 22 MB | 0 |
| 64 clients, non-streaming | | | 56,830 | 0.024 | | 0 |

TLS costs about 0.05 CPU seconds per 1,000 streamed requests, and about 50 KB of memory per open
TLS stream (22 MB against 12 MB at 200 streams).

## G0.11: live test

`bash tests/smoke.sh reach` (no keys needed):

```
openai: HTTP 401 {     "error": {         "message": "You didn't provide an API key. ...
anthropic: HTTP 401 {"type":"error","error":{"type":"authentication_error","message":"x-api-key header is required"},...}
gemini: HTTP 400 [{   "error": {     "code": 400,     "message": "Missing or invalid Authorization header.",     "status": "INVALID_ARGUMENT"   } } ]
PASS reach: TLS to all three providers, each answered with an auth error
```

Gemini answers a missing key with 400, so the test counts 400, 401, and 403 as an auth refusal.
The test also checks that the TLS warning was printed.

The first run of this test on the final build failed: all three providers got a 502 "upstream
address is not resolved yet". The test waited for `/health`, which answers before the first DNS
lookups finish, and sent its requests too early. The test now waits for `/health/readiness`, which
turns 200 once those lookups are done. The README tells operators to do the same.

`bash tests/smoke.sh ollama` with `qwen3:0.6b`:

```
data: {"id":"chatcmpl-160","object":"chat.completion.chunk",...,"choices":[{"index":0,"delta":{},"finish_reason":"length"}]}
data: [DONE]
spend line: {"ts_ms":1798237479078,"key":"master","model":"local","deployment":0,"upstream_model":"qwen3:0.6b","status":200,"stream":true,"input_tokens":16,"output_tokens":16,"cache_read_tokens":0,"cache_write_tokens":0,"cost_usd":"0.000000000","priced":false,"estimated":false,"ms":898}
PASS ollama: a real stream of 14 chunks
```

`bash tests/smoke.sh cloud` was not run, because no provider keys were set in the environment.

## What was not done

- Lane E (Bifrost) was not attempted. It is first in the plan's cut order.
- Nothing ran on Linux or Windows. G0.7's Linux p99 target is unmeasured. M6 adds the Docker,
  Modal, and Windows scripts.
- `blood test core --fuzz 30s` is not part of the verifier. Blood 0.0.22 refused every test form
  we tried with `--fuzz` (both `(seed: u64)` and `(t: std.Tape)` tests are "seed only"), and its
  documentation does not name the accepted form. Garbage fuzzing runs instead as the seeded test
  "garbage: random bytes never trap a parser", 200 seeds, in `verify.sh m1`.

## Decisions taken at Gate 0

- No check failed in a way that stops the project. G0.1 and G0.2 pass, so the main claim stands.
- TLS upstreams are on by default, with a one-line warning on stderr that the TLS package is
  pre-alpha and unaudited (`SECURITY.md`).
- Release builds stay on `--opt s`.
