# Security

bloodgate holds every provider key you give it, so it is built so that most of its code cannot do
anything except compute. This page says exactly what the compiler proves, what it does not, and
where the known gaps are.

## What the compiler proves

bloodgate is written in Blood 0.0.22. A Blood package lists the capabilities (permissions to use
an outside service such as the network or the file system) it may ever use, and the compiler
refuses any program that reaches past that list, directly or through a dependency.

The whole product declares this list in `src/package.blood`:

```
caps: [.Clock, .Env, .Net, .Random, .Scheduler, .Stdio]
```

| Capability | Used for |
|---|---|
| `.Clock` | Timeouts, rate-limit windows, spend timestamps |
| `.Env` | Reading keys named by `os.environ/NAME`, and the `BLOODGATE_*` settings |
| `.Net` | The listening socket, upstream connections, DNS lookups |
| `.Random` | Weighted routing, TLS key exchange, `keygen` |
| `.Scheduler` | Threads for the reactors (event loops), the resolver, and the logger |
| `.Stdio` | Config on stdin, spend lines on stdout, warnings on stderr |

There is no `.Fs` (files), no `.Process` (starting programs, signals), and no `.Ffi` (calling C
code directly). The packages below the product hold less:

| Package | Capabilities | Meaning |
|---|---|---|
| `core` (parsers, limits, routing, translation, prices) | none | Pure computation. It cannot touch the network |
| `pkg/tls` (TLS 1.3 and X.509) | none | Pure computation |
| `pkg/tls/io` (TLS over sockets) | `.Net` | Socket reads and writes only |
| `yaml` (config parser, pinned by hash) | none | Pure computation |

`tests/verify.sh refuse` checks this on every run. It compiles ten programs that each try one
forbidden thing (read a file, start a process, call C's `system`, load the system's root
certificates, catch a signal, a dependency that asks for `.Fs`, and so on) using the product's
real `caps` line, and fails unless the compiler refuses every one. A control program with the same
line must compile, so the test cannot pass by accident. It also scans `core`, `pkg/tls`, and the
cached `yaml` source for any service use, and bans `std.sys.Unix` (Unix sockets) from product
code. If anyone widens the `caps` line, the refusal programs start compiling and the check fails;
the verifier also requires this page to quote the current line.

## What that stops, and what it does not

| Threat | Stopped? | By what |
|---|---|---|
| A malicious dependency reads `~/.ssh`, `.env`, or cloud credentials | Yes | Compiler: no `.Fs` anywhere |
| A malicious dependency starts a shell or installs persistence | Yes | Compiler: no `.Process`, no `.Ffi` |
| A bug in the JSON, YAML, or translation code reaches the network | Yes | Compiler plus source scan: those packages have no service use |
| A request makes bloodgate call an attacker's host | Yes, by design | Upstream hosts come only from the config, never from a request. Addresses in 169.254.0.0/16 (cloud credential endpoints) are refused |
| Malicious code inside `src/` or `pkg/tls/io` sends provider keys over the network | No | Those packages hold `.Net`. The surface is small and reviewable |
| Malicious code inside `src/` or `pkg/tls/io` connects to a Unix socket such as Docker's | Not by the compiler | The source scan bans `std.sys.Unix`. Never mount `docker.sock` into the container |
| Someone replaces the released binary | No | Checksums, the exact build command, and the `nm -u` output are published with each release (`tools/release.sh`). Signed releases are planned. Builds are not reproducible yet: two clean builds of 0.1.0 on macOS gave different bytes |
| A bug in the Blood compiler, runtime, or TLS package | No | Young toolchain. Run in a read-only container with all Linux capabilities dropped |

## TLS is EARLY PRE-ALPHA

`https://` upstreams use the TLS 1.3 package that ships with Blood 0.0.22. Its authors label it
EARLY PRE-ALPHA and UNAUDITED and say not to use it in production. bloodgate copies it into
`pkg/tls` with one function removed (see `THIRD_PARTY.md`). It completed handshakes and verified
certificates against OpenAI, Anthropic, and Google in our tests, and the test suite checks that an
expired or untrusted certificate is refused. That is far short of an audit.

bloodgate prints this warning on stderr at startup whenever any upstream uses `https://`:

```
bloodgate: WARNING: https upstreams use the TLS 1.3 package that ships with Blood 0.0.22, which its authors label EARLY PRE-ALPHA and UNAUDITED. For production, point api_base at http:// on a local, audited TLS proxy. See SECURITY.md.
```

For production, keep TLS in software that has been audited. Run a TLS proxy on the same machine
or in the same pod, and point `api_base` at it over plain HTTP on loopback. An nginx example:

```nginx
server {
    listen 127.0.0.1:8443;
    location / {
        proxy_pass https://api.openai.com;
        proxy_ssl_server_name on;
        proxy_ssl_verify on;
        proxy_ssl_trusted_certificate /etc/ssl/certs/ca-certificates.crt;
        proxy_set_header Host api.openai.com;
        proxy_http_version 1.1;
        proxy_buffering off;
    }
}
```

```yaml
model_list:
  - model_name: gpt-4o-mini
    litellm_params: { model: openai/gpt-4o-mini, api_base: "http://127.0.0.1:8443/v1", api_key: os.environ/OPENAI_API_KEY }
```

`proxy_buffering off` matters: without it nginx holds streamed tokens back.

bloodgate trusts five embedded root certificates (`src/roots.blood`), because it cannot read the
system's certificate store. Add more with `BLOODGATE_EXTRA_CA_PEM` (PEM text in the variable).

## What the binary links

`nm -u` on the release binary lists every C library function it can call. The forbidden list
(`open`, `openat`, `creat`, `stat`, `unlink`, `exec*`, `posix_spawn*`, `fork`, `vfork`, `system`,
`popen`, `dlopen`) is checked on every verify run, and none of them is linked. The output for
0.1.0 on macOS arm64 is in `docs/GATE0.md`. Three entries need explaining:

- `dlsym` and `dlerror` look up a function by name. The Blood runtime uses them to find optional
  macOS functions at startup. They can only find functions already loaded into the process,
  because `dlopen`, which loads new code, is not linked.
- `getaddrinfo` is the system DNS lookup. Inside libc it reads `/etc/hosts` and the resolver
  configuration. That file access happens below Blood's capability system, so the compiler's
  "no files" guarantee does not cover it. It only reads those system files, and bloodgate only
  passes it host names from the config.
- `getenv` reads environment variables. It is how `.Env` works.

## Keys

- The master key and provider keys come from the environment through `os.environ/NAME`. A key
  written directly in the config works, and `bloodgate check` masks it.
- Virtual keys are stored in the config only as SHA-256 hashes. `bloodgate keygen` prints a new key
  once and its hash. Lookups compare in constant time.
- Keys are never written to stdout, stderr, or the spend log. The spend log names a key by its
  configured `name`.
- Clients may send their key as `Authorization: Bearer`, `x-api-key`, or `x-goog-api-key`.

## Request handling

- The HTTP parser rejects the request-smuggling shapes: both `Content-Length` and
  `Transfer-Encoding`, repeated or malformed `Content-Length`, obsolete line folding, bare
  carriage returns or line feeds, and a `Transfer-Encoding` other than a single `chunked`.
- A body that repeats `model`, `stream`, `stream_options`, `max_tokens`, or
  `max_completion_tokens`, or spells a top-level key with a backslash escape, gets 400. Otherwise
  bloodgate could authorize one model while the provider runs another.
- Text inside a message that looks like a usage report cannot change the spend count. Usage is read
  only from the provider's real usage field.
- Bodies are capped (`BLOODGATE_MAX_BODY_MB`, default 32), and so is the memory held for all
  requests in flight (`BLOODGATE_MAX_INFLIGHT_MB`, default 256).

## Settings that bloodgate does not support

LiteLLM settings that change who may call what, or what gets checked (`guardrails`, `callbacks`,
`custom_auth`, JWT auth, `allowed_ips`, `allowed_routes`, `enforced_params`, and similar), stop
startup with an error, because silently ignoring them would quietly remove a protection you
configured. Set `bloodgate.allow_unsupported: true` to run anyway; each ignored setting is then
printed as a warning.

## Running it safely

- Listen on loopback (the default, `127.0.0.1:4000`) unless something in front of bloodgate needs
  to reach it. Set `BLOODGATE_LISTEN` to expose it.
- In a container, use a read-only root file system, drop all Linux capabilities, run as a non-root
  user, and use `docker run --init`. bloodgate cannot catch SIGTERM (that needs `.Process`), so as
  process 1 it would ignore `docker stop` for 10 seconds. Call `GET /admin/drain` first to finish
  open streams.
- Never mount `docker.sock` or a cloud credentials file into the container.

## Reporting a vulnerability

Please report security problems privately to the maintainers, and do not open a public issue.
Include the version (`bloodgate version`), the config with keys removed, and the requests that
show the problem.
