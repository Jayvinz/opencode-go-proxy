# opencode-go-proxy

**English** · [简体中文](README.zh-CN.md)

Expose any OpenCode Go model as a standard OpenAI-compatible endpoint, plus a
local dashboard that shows tokens, cost, latency, and — most usefully — **prompt
cache hit rate per conversation**.

Zero dependencies. One file. Python 3.8+.

```
Your client ──▶ http://127.0.0.1:45104/v1/chat/completions ──▶ opencode.ai
                        │
                        ├─ dashboard  http://127.0.0.1:45104/
                        └─ metrics    metrics.db (SQLite, survives restarts)
```

---

## Why

OpenCode Go is cheap, but most clients only speak the OpenAI API. This bridge
sits in between and adds something the official endpoints don't give you: a
**complete record of every request**, including how much of your prompt was
served from the upstream prefix cache.

That last part matters more than it sounds. If your prompt cache hit rate is
0%, you are paying roughly 5–25× more than necessary. This project tells you
exactly when that happens, and *which message broke the prefix*.

---

## Quick start

### 1. Get a key

Create an API key at OpenCode. It looks like `oc_sk_...`.

Upstream keys are **server-side only** — clients never bring their own. One
key is enough to start; [Multiple upstream keys](#multiple-upstream-keys)
covers running several.

### 2. Configure

```bash
git clone https://github.com/Jayvinz/opencode-go-proxy.git
cd opencode-go-proxy

cp .env.example .env      # Windows: copy .env.example .env
# then edit .env and set OPENCODE_API_KEY (or OPENCODE_API_KEYS)
```

### 3. Run

**macOS / Linux**

```bash
chmod +x scripts/start.sh
./scripts/start.sh
```

**Windows**

```bat
scripts\start.bat
```

Or run the script directly, on any OS:

```bash
python3 proxy.py --port 45104 --log-file cache.log
```

You should see:

```
[proxy] listening  http://127.0.0.1:45104   (v4 / sqlite)
[proxy] dashboard  http://127.0.0.1:45104/
[proxy] database   ./metrics.db
[proxy] cache diag on -> cache.log
```

### 4. Point your client at it

Send OpenAI-format requests to `http://127.0.0.1:45104/v1/chat/completions`.

```bash
curl http://127.0.0.1:45104/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer unused" \
  -d '{"model":"deepseek-v4.1-flash",
       "messages":[{"role":"user","content":"hello"}],
       "stream":true}'
```

`Authorization` carries the **access password**, and only when you turned the
gate on — replace `unused` with that password in that case. The upstream key is
never sent by the client; see
[Where the upstream key lives](#where-the-upstream-key-lives).

### 5. Optional: start it at login

If you want the proxy available whenever you are logged in, register it as a
user-level background service. One command, no admin rights, nothing to
compile:

```bash
python scripts/autostart.py install     # register
python scripts/autostart.py status      # is it registered / running
python scripts/autostart.py uninstall   # remove
```

| Platform | Mechanism | Scope |
|---|---|---|
| Linux | systemd user unit (`systemctl --user`) | starts at login; add `loginctl enable-linger` to start before login |
| macOS | launchd LaunchAgent (`launchctl bootstrap`) | starts at login, restarted on failure |
| Windows | `.vbs` launcher in the Startup folder | runs hidden at logon as you; **no Administrator needed** |

Port and bind address are configurable and get frozen into the service:

```bash
python scripts/autostart.py install --port 45104 --host 127.0.0.1
```

Without flags it reads `PORT` / `HOST` from `.env`, then falls back to the
defaults — so a manual run and the service cannot end up on different ports.

Details worth knowing:

- It records the **current interpreter path** — so run it with the same Python
  you want the service to use. A virtualenv is fine. On Windows it prefers
  `pythonw.exe` when present, which allocates no console at all.
- Secrets are **not** copied into the service definition. The unit runs
  `proxy.py` with your flags, and `proxy.py` reads `.env` at run time. systemd
  units and launchd plists are readable by other processes as your user, so
  putting an API key in them would be a leak.
- On Windows, `schtasks /Create /SC ONLOGON` requires Administrator, so this
  uses the Startup folder instead. What it drops there is a **`.vbs` launcher**,
  not a `.cmd`: on a real machine with security software the `.cmd` was deleted
  from the Startup folder twice, while `.vbs` survived. A logon-time script is a
  fair thing for AV to be suspicious of, so the fix is to use a format it
  accepts rather than to argue. Hiding the window comes for free.
  Install also removes any leftover `.cmd`/`.bat`, because two launchers would
  fight over the same port at the next logon and one would die with
  "address already in use".
- It refuses to install a service bound to a non-loopback address unless
  `PROXY_ACCESS_KEYS` is set in `.env` — that configuration hands your credit
  to everyone on the network.

To change the port or flags later, run `install` again; it overwrites.

---

## Where the upstream key lives

Upstream keys are **server-side only**. The proxy never accepts one from a
client: `X-Upstream-Key` and similar headers are ignored outright, and
`Authorization` is not an upstream key in any mode.

Why so strict — once a client can bring its own key, `Authorization` means two
different things depending on configuration. The failure modes are ugly: the
access password gets forwarded upstream (leaking it), or the key pool silently
goes unused. One meaning is worth more than the flexibility.

Rules, in order:

1. Every request is served by a key from the server pool (`OPENCODE_API_KEYS`,
   or the single `OPENCODE_API_KEY` — see
   [Multiple upstream keys](#multiple-upstream-keys)).
2. If the pool is empty the request gets `503` with a clear message. That is a
   server misconfiguration, not a client problem, and the status code says so.
3. If access gating is on, a valid password is required first; wrong or
   missing gets `401`.

**The key format is never validated.** The upstream may be any
OpenAI-compatible service, and the key format is defined by *that* service.
A bad key reveals itself as the upstream's own `401`, passed through verbatim.

> **Upgrading:** if clients were configured with their own `oc_sk_...` key (or
> an `X-Upstream-Key` header), those values are now ignored rather than used.
> Move the key into `.env`. An empty pool answers `503` instead of quietly
> looking healthy.

### Per-caller accounting

When gating is on, the proxy hashes the access password into a short caller id,
so several people sharing one proxy can still be told apart. No plaintext ever
reaches the database; with gating off every request is `default`.

```bash
curl http://127.0.0.1:45104/api/callers?hours=24
```

```json
[{"caller": "caller_ffaceef9", "total": 42, "prompt_tokens": 318204,
  "cached_tokens": 297152, "cache_rate": 0.9337, "allowance_usd": 0.0041,
  "sessions": 7, "models": 2, "last_ts": 1765365000.2}]
```

`caller` is `sha256(token)[:8]`.

### Gate access to the proxy itself

Because every request now spends *your* credit, anyone who can reach the port
is spending it. If the proxy listens on anything other than localhost
(`--host 0.0.0.0`), turn on the access gate:

```bash
python3 proxy.py --access-key my-secret-token
# or, equivalently:
PROXY_ACCESS_KEYS=my-secret-token python3 proxy.py
```

Now every client must send `Authorization: Bearer my-secret-token`. Multiple
tokens are allowed — comma or newline separated, `--access-key` may be
repeated. A wrong or missing token gets `401`, and the message says which.
Each token hashes to its own caller id, which is what makes per-caller
accounting meaningful.

The password is compared locally with `hmac.compare_digest` and is **never
forwarded upstream**. That is precisely why it must not double as an upstream
key: a header with two meanings eventually gets sent to the wrong place.

Which surfaces are protected:

| Path | Gated |
|---|---|
| `/v1/chat/completions` | yes |
| `/v1/models` | yes — otherwise the cached model list leaks |
| `/api/*` (dashboard data) | yes |
| `/` (dashboard page) | no — static HTML, and the browser needs to load it before it can prompt for a password |
| `/health` | no — liveness probe for reverse proxies and monitors |

Open the dashboard once as `http://127.0.0.1:45104/?key=my-secret-token`; it
stores the token in `localStorage` and strips it from the address bar.

`--public` forces the gate off, overriding `PROXY_ACCESS_KEYS`. It exists so a
shared `.env` can carry a token for the deployment that needs it while you keep
running locally without one.

Default is off — right for a localhost tool, and it means upgrading changes
nothing. Bind to a non-loopback address without it and the startup banner says
so in four lines.

### Port and bind address

Both are configurable. Precedence is command line > environment > default:

```bash
python3 proxy.py --port 45104 --host 127.0.0.1     # flags
PORT=45104 HOST=127.0.0.1 python3 proxy.py         # environment (or .env)
```

| `--host` | Who can reach it | When to use |
|---|---|---|
| `127.0.0.1` (default) | this machine only | safest; single-machine use |
| `0.0.0.0` | every interface, LAN included | sharing with a phone or another box |
| `192.168.5.13` | that one NIC | pinning a specific adapter |

The default port is **45104**, chosen to be obscure on purpose. `8000`, `8080`,
`8787` and `3000` are permanent default-port tenants on most developer
machines, and colliding with one produces nothing but "address already in
use" — with no hint that some unrelated tool is holding it. 45104 also avoids
the 49152+ ephemeral range, which the OS hands out at random and is therefore
more likely to be taken. If it is occupied, pass a different `--port`; no code
change needed.

#### What happens when the port is taken

Startup probes the port with an exclusive socket first. If it is occupied the
process **exits immediately (code 1)** and writes the holder's identity to both
the console and the log file — not a bare `address already in use` for you to
decode:

```
[proxy] 启动失败: 端口 127.0.0.1:45104 无法绑定 (...)
[proxy] 端口 45104 上已经有一个本程序的实例在运行
[proxy]   数据库 /home/me/opencode-go-proxy/metrics.db
[proxy]   会话数 1
[proxy]   PID      28820
[proxy]   进程     python.exe
[proxy]   路径     C:\Users\me\miniforge3\python.exe
[proxy]   启动于   2026-12-10 21:25:11
[proxy]   命令行   "python.exe" proxy.py --port 45104 --log-file cache.log
[proxy]   结束它   taskkill /PID 28820 /F
[proxy] 处理: 先结束上面那个实例再启动; 或换端口 --port 45105
```

(The messages are Chinese because the tool is primarily used in a Chinese
environment; the structure is the point.)

Deliberate choices here:

* **It tells its own apart from strangers.** If `/health` answers and looks
  like this proxy, the report says so and shows the database and session count
  that instance is using. The right move then is to stop the old instance —
  switching ports would leave two instances writing two different databases,
  and the dashboard would look like it lost half its history.
* **It prints a command, not a bare PID.** Knowing `28820` still leaves you to
  run `tasklist | findstr` to learn what it is. So process name, executable
  path, start time and command line all come out at once, followed by a command
  you can paste.
* **Failures are logged too.** A service started at logon has no console; the
  log file is the only place to confirm what happened. The failure block lands
  on disk headed by `===== 启动失败 port=45104 =====`.
* **Two instances may not share a port.** The proxy explicitly disables
  `allow_reuse_address`. On Windows `SO_REUSEADDR` means the opposite of what
  it means on Linux: it lets **two processes bind the same port**, with
  connections handed out at random. That produced a dashboard that loaded
  intermittently and was very hard to attribute. Now the conflict surfaces at
  startup.

When bound to a non-loopback address the banner prints the actual LAN address,
so you can copy it straight into a client:

```
[proxy] 监听     http://192.168.5.13:45104   (v5 / sqlite)
[proxy] 绑定     0.0.0.0:45104 (对外可访问)
```

Binding to `0.0.0.0` without access gating produces an explicit warning,
because anyone who can reach the port spends your credit:

```
[proxy] !! 警告: 监听地址是 0.0.0.0, 且未启用下游访问鉴权
[proxy] !! 任何能访问此端口的人都会用你的默认 key 花你的额度
[proxy] !! 建议加 --access-key <口令> 或设置 PROXY_ACCESS_KEYS
[proxy] !! 只想本机用 -> 改回 --host 127.0.0.1
```

`scripts/autostart.py install --host 0.0.0.0` goes further and **refuses to
install** unless `PROXY_ACCESS_KEYS` is in `.env` — it will not leave behind a
service that only becomes exposed at the next logon.

> The firewall is a separate layer. On Windows the first listen on a new port
> raises an "allow network access" prompt; declining it leaves the port
> loopback-only. That is the OS, not this proxy.

---

## Multiple upstream keys

One key is fine until it runs out mid-day. The proxy can hold several and
rotate them, with either of two policies (`--key-mode` / `OPENCODE_KEY_MODE`):

| Mode | Behaviour | Use when |
|---|---|---|
| `serial` (default) | always use the first available key in config order; move to the next only when one is exhausted | each key has a monthly allowance you want to burn down one at a time |
| `balance` | hash the **session id** onto a key (rendezvous hashing) | you want throughput from several accounts without hurting the cache |

`balance` is deliberately not round-robin. Upstream caching is a **prefix
cache**, so a conversation that switches keys mid-way loses the entire prefix
and pays 5–25× more for that turn. Rendezvous hashing pins a session to one
key, and when a key drops out only the sessions that were on it move; every
other conversation stays where it was.

Configure in `.env` (comma or newline separated, `label=key` optional):

```bash
OPENCODE_API_KEYS=main=oc_sk_aaaa, backup=oc_sk_bbbb
OPENCODE_KEY_MODE=serial
```

The label is what the dashboard shows. Keys can themselves contain `=`
(base64 padding), so the `label=key` split is conservative — it only triggers
when the prefix looks like a label, what follows is long enough to be a key,
and does not itself start with `=`. Otherwise the whole string is the key.

Or on the command line, repeatable:

```bash
python3 proxy.py --api-keys main=oc_sk_aaaa --api-keys backup=oc_sk_bbbb
```

`OPENCODE_API_KEY` still works and is treated as a one-key pool, so existing
setups are unaffected.

### Eviction is decided by the upstream, not guessed

| Upstream says | State | What happens |
|---|---|---|
| `402`, or `429` whose body mentions quota / balance / credit | `exhausted` | long cooldown: 15 min, doubling to 6 h |
| `429` without those words | `cooling` | short cooldown: 20 s, doubling to 10 min |
| `401`, or `403` without quota wording | `invalid` | 6 h cooldown |
| anything else (`5xx`, timeouts, disconnects) | unchanged | the upstream is having a bad day, not the key |

An expired cooldown is not instantly "healthy": the key becomes *待验证*
(pending), gets one trial request, and returns to `active` only if that
request succeeds. A second failure earns a longer cooldown. State is persisted
in `metrics.db`, so restarting the proxy does not resurrect a key the upstream
already rejected.

When a request lands on a dead key it is retried on the next one **within the
same request**. That is safe here because `401/402/403/429` all happen before
the upstream generates anything — no tokens are billed twice. Attempts are
capped (3), so a fully dead pool fails fast instead of hammering the upstream.

If every key is unavailable the proxy answers `503` with a per-key reason
rather than passing through a misleading upstream error. The same `503` is
returned when no key is configured at all — the proxy always starts, the
dashboard stays reachable, but `/v1` is honest about having nothing to spend.

### In the dashboard

A **Upstream Key** table shows each key's masked form, state, cooldown
countdown, request / token / allowance totals, last used time and last error,
with enable/disable buttons. The request table gains a `Key` column, and the
toolbar filter narrows records — and the CSV export — to a single key.

---

## Client configuration

<details>
<summary><b>WorkBuddy / CodeBuddy</b></summary>

Settings → Models → add a custom model:

| Field | Value |
|---|---|
| Provider | Custom |
| URL | `http://127.0.0.1:45104/v1/chat/completions` |
| API Key | the access password if gating is on; otherwise any placeholder (`unused`) |
| Model | any id supported by the proxy, e.g. `deepseek-v4.1-flash` |
| **Custom protocol** | **must be ON** |
| Tool calls | on |
| Reasoning | on, efforts `low/high/max` |
| Max input tokens | `1000000` |
| Max output tokens | `384000` |

The **custom protocol** switch is required: it tells the client to use your URL
verbatim instead of rewriting it to the standard `/chat/completions` path.
</details>

<details>
<summary><b>OpenAI Python SDK</b></summary>

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:45104/v1", api_key="unused")

r = client.chat.completions.create(
    model="deepseek-v4.1-flash",
    messages=[{"role": "user", "content": "hello"}],
)
print(r.choices[0].message.content)
```
</details>

<details>
<summary><b>Any OpenAI-compatible tool</b></summary>

Set the base URL to `http://127.0.0.1:45104/v1`. Use the access password as the
API key if gating is on, otherwise any placeholder. Works with Cline, Continue,
LiteLLM, OpenAI SDKs, and most editors.
</details>

---

## The dashboard

Open <http://127.0.0.1:45104/> while the proxy runs.

- Token and cost totals per model, over a selectable window
- Upstream key table: state, cooldown countdown, per-key usage, enable/disable
- Request table filterable by model, status **and upstream key**
- Today / this-month cards with period-over-period deltas and a month progress bar
- Self-scaling token units: plain counts below 1000, then K / M / B / T; hover for the exact number
- Per-request table: TTFT, duration, throughput, cache hit rate, status
- **Two throughput figures, never mixed**: the headline number is
  *decode-only* (output tokens ÷ generation time, first-token wait excluded),
  because comparing upstreams and relays needs the model's emission rate
  without the first-token wait folded in. *End-to-end* (output ÷ total
  duration, first-token wait included) sits in the sub-line and in the hover
  value of both tables. On measured traffic the first token ate 48% of the
  wall clock and the two figures differed by 1.9x, which is why the columns are
  labelled "解码 t/s" rather than a bare "speed"
- Concurrency gauge for in-flight streams
- CSV export (`/api/export.csv`) — opens correctly in Excel, including Chinese text
- Model catalog synced from upstream at startup

All data lives in `metrics.db` and survives restarts. Nothing is uploaded
anywhere.

### API endpoints

| Endpoint | Purpose |
|---|---|
| `GET /` | dashboard |
| `GET /health` | liveness probe, does not touch upstream |
| `GET /api/summary?hours=24` | totals |
| `GET /api/requests?limit=200&model=&status=&key=` | per-request rows, optionally narrowed to one key |
| `GET /api/keys?hours=24` | upstream key states + per-key usage |
| `POST /api/keys` | `{"kid": "...", "action": "enable"\|"disable"}` |
| `GET /api/models` | model catalog |
| `GET /api/breakdown?hours=24` | per-model aggregation |
| `GET /api/periods?model=` | time buckets |
| `GET /api/cache-report` | cache diagnosis summary |
| `GET /api/callers?hours=24` | per-caller usage |
| `GET /api/export.csv?hours=24&key=` | CSV export |
| `POST /v1/chat/completions` | the actual proxy |
| `GET /v1/models` | proxied model list |

---

## Prompt caching: the part worth reading

Upstream caching is a **prefix cache**. It matches your request against
previously seen text from the very beginning, block by block. One consequence
drives everything:

> **Volatile text at the START of your prompt destroys the entire cache.
> The same text at the END costs almost nothing.**

Measured on this proxy with a real upstream:

| Layout | Cache hit | Cost per turn |
|---|---|---|
| `[19:16]` timestamp at the **start** of the system prompt | **0%** | `$2.1771e-04` |
| identical timestamp at the **end** of the last user message | **96%** | `$1.459e-05` |

That is a **15× difference** from moving one string.

Other measured facts:

- Cache granularity is roughly **1k tokens**. Shorter prompts never cache.
- `cached_tokens` clusters around multiples of 1152, but the block size is not
  perfectly stable (384 / 896 / 1280 also occur), so don't hardcode it.
- A healthy long conversation sits at **94–99%** hit rate. Each turn only pays
  for the newly appended tokens (typically 500–3000).
- The first turn of any conversation is always a full-price miss. That's
  unavoidable.

### What this proxy does about it

It **does not rewrite your prompts.** Content normalization would corrupt
meaning — replacing a date with a placeholder produces `"Today is \x00, please
help"`, and forwarding that is worse than a cache miss.

What it does instead:

1. **Stable session ids.** A prefix-chain fingerprint keeps the session id
   constant across turns and across model switches, so the upstream sees one
   continuous conversation.
2. **Diagnosis.** Every request is compared against the most similar previous
   request, and the first diverging message is reported.

### Reading the log

```
[CACHE] ok    sid=ses_872fed9467bc hit= 98.7% prompt=41373 cached=40832 msgs=4(2)  | cached grew -> prefix reused
[CACHE] MISS! sid=ses_91c60860bc02 hit=  0.0% prompt=1476  cached=0     msgs=2(2)
               diverged@0 role=system 'Current time 20:15:33 ...' [sid changed] | cache went from N to 0 -> prefix broken
[CACHE] !!!! first message diverged: the entire prefix is void, this is the worst case
```

Severity levels:

| Tag | Meaning |
|---|---|
| `init` | first turn or prompt ≤ 1k tokens — a miss is expected physics, not a bug |
| `ok` | cache reused |
| `MISS!` | cache dropped or was broken — this is a real problem, with the culprit message |

### Log modes: prod and debug

The default is **prod** — only the distilled conclusions: one `[CACHE]` line per
turn, plus warnings and errors. A week of uptime is still one file of a few
thousand lines, and `grep MISS!` tells you which turns went wrong.

Switch to **debug** when you need to know *which stage* is slow:

```bash
python3 proxy.py --log-mode debug --log-file app.log
```

```
[REQ ] e1b3247918 gpt-x stream=1 msgs=2 chars=9734 mod=text sid=ses_650b327985cc63 match=0 caller=default prep=0.7ms
[UP  ] e1b3247918 status=200 hdr=1.7ms acq=0.0ms conn=reuse
[TIME] e1b3247918 prep=0.7 acq=0.0 hdr=1.7 ttft=1.8 gen=812.4 total=815.0ms | in=6410 cached=5760 out=142 decode=174.8tok/s
```

`[TIME]` splits a request into five stages, because "it took 8 seconds" cannot
be acted on:

| Stage | Meaning | What a large value implies |
|---|---|---|
| `prep` | read body, parse JSON, identify session, compare cache, serialize | serializing images/long text, or fingerprint comparison degrading |
| `acq` | take a connection from the pool | `conn=new` plus a large number = a TLS handshake on every request |
| `hdr` | handed to upstream → response headers arrive | upstream queuing or prefill — not your problem |
| `ttft` | → first token with content | a wide gap after `hdr` means upstream is dribbling |
| `gen` | `ttft` → end of stream | pure decode time, used to compute `decode` throughput |

A leading `~` on `decode` marks a **non-streaming** request: there is no real
first-token instant to measure, so the total duration is used as an
approximation and the number reads low (it includes upstream queuing). It does
not mean decoding stalled.

### Log rotation

```bash
python3 proxy.py --log-file app.log --log-max-mb 8 --log-backups 3
```

At `8MB`, `app.log` becomes `app.log.1`, the old `.1` becomes `.2`, and the
oldest beyond that is deleted — total footprint around `8MB × 4`. This is a
long-lived process; without a ceiling the file grows until the disk is full,
and a full disk also blocks SQLite, which takes the whole proxy down.

- `--log-max-mb 0` disables the ceiling (not recommended for long runs)
- `--log-backups 0` keeps no archive and truncates the current file instead

Rotation and writes happen under the same lock, so concurrent streaming
requests never produce half-lines. The file is opened in append mode on
startup — a restart does **not** truncate it, because the pre-restart context
is the most valuable part.

### Offline report

```bash
python3 analyze_cache.py --hours 24
```

```
window: last 24h    samples: 60 requests
prompt total 1,012,297   cached 920,320   hit rate 90.9%

Go spend $0.012852
without cache would be $0.066786  saved $0.053934 (81%)

[REAL ISSUE] cache broken (previous turn had hits, this turn zero):
  times  turns  hit   prompt  sid
  1      3      26%   4,428   ses_91c60860bc02481e547a
  look for: time/random id/username in the system prompt, or middleware
            rewriting history between turns.
```

`--csv out.csv` exports the details.

---

## CLI reference

```
python proxy.py [options]

  --port N              listen port                    (default 45104, env PORT)
  --host ADDR           bind address                   (default 127.0.0.1,
                                                         env HOST; 0.0.0.0 = LAN)
  --db PATH             SQLite path                    (default ./metrics.db)
  --log-file PATH       cache diagnosis log            (default: console only)
  --session-mode MODE   prefix | first-user | off      (default prefix)
  --max-sessions N      fingerprint ring size          (default 1024)
  --no-strip            don't normalize volatile text in fingerprints
  --no-sync             skip model catalog sync at startup
  --api-keys KEY        server upstream key, repeatable; "[LABEL=]KEY"
                        (overrides OPENCODE_API_KEYS)
  --key-mode MODE       serial | balance              (default serial,
                                                         env OPENCODE_KEY_MODE)
  --access-key KEY      gate the proxy behind an access password (repeatable)
  --public              force the access gate off, overriding PROXY_ACCESS_KEYS
  --log-mode MODE       prod | debug                   (default prod)
  --log-max-mb N        max size per log file, in MB   (default 8, 0 = no limit)
  --log-backups N       rotated copies to keep         (default 3, 0 = truncate)
  --debug               same as --log-mode debug
```

Environment: `OPENCODE_API_KEY` (single key), `OPENCODE_API_KEYS` (multi-key
list), `OPENCODE_KEY_MODE` (`serial` / `balance`), `PROXY_ACCESS_KEYS`
(optional), `PORT`, `METRICS_DB`, `PROXY_LOG`, `OPENCODE_UPSTREAM`,
`OPENCODE_UPSTREAM_MODELS`. At least one upstream key is required for `/v1` to
work — clients cannot supply one.

---

## Performance notes

This is a single-threaded-ish `ThreadingHTTPServer` in pure Python, and that is
deliberate — it is not the bottleneck. Measured on a real workload (48 requests,
1.14M prompt tokens):

| Metric | Value |
|---|---|
| Proxy CPU time over 10.6 min | 1.91 s (~0.3%) |
| Proxy overhead per request | **0.03 ms** |
| Upstream TTFT (p50) | 1812 ms |
| Memory | 48 MB |

The proxy spends 99.97% of its life waiting on the network. Rewriting it in Go
or Rust would change 1812 ms into 1811.97 ms.

What *was* worth optimizing, and was:

| Problem | Before | After |
|---|---|---|
| commit-per-request (fsync) | 5,318 op/s | 32,948 op/s |
| dashboard polling impact on writes | **−81%** | **−0.1%** |
| signature rebuild (100 msgs / 458 KB) | 19 ms | 0.23 ms |
| TLS handshake | 370 ms/req | 0 (connection pool) |

Run `python3 bench.py` for component benchmarks, `bench_live.py` for
end-to-end. Both are self-contained.

---

## Testing without spending quota

Two mock upstreams are included:

```bash
# plain mock, echoes a fixed reply
python3 mock_upstream.py --port 8899

# cache-aware mock: simulates prefix-block cache semantics
python3 mock_cache_upstream.py --port 8899

# point the proxy at it
OPENCODE_API_KEY=dummy \
OPENCODE_UPSTREAM=http://127.0.0.1:8899/v1/chat/completions \
OPENCODE_UPSTREAM_MODELS=http://127.0.0.1:8899/v1/models \
python3 proxy.py --port 8792 --db ./test.db --no-sync --log-file test.log
```

Use this to verify the diagnosis logic, or to develop without touching your
real account.

### The CI checks, runnable locally

CI runs the same scripts across Linux and Windows. You can run all of them
yourself — none of them need a key or network access:

```bash
python scripts/ci_stdlib_only.py          # no third-party imports anywhere
python scripts/ci_e2e_cache.py            # spins up both mocks, asserts reuse
python scripts/ci_access_key.py           # access-gating matrix
python scripts/ci_key_pool.py             # multi-key selection / eviction / persistence
python scripts/ci_autostart.py            # unit-file generation
PYTHONIOENCODING=gbk python scripts/ci_gbk_stdout.py   # Windows-only regression
```

`ci_e2e_cache.py` starts the mock and the proxy itself, waits for the health
endpoint instead of sleeping a fixed amount, and tears both down on the way out.
It exits non-zero if the second call doesn't report cached tokens.

`ci_access_key.py` walks the gating matrix: off (`Authorization` ignored), on
with and without a pool key, multiple tokens via `PROXY_ACCESS_KEYS`, `--public`
overriding it, and which endpoints are protected. Its mock upstream records the
`Authorization` header it receives, so it can assert outright that what goes out
is the pool key — never the access password, never anything the client sent.

> Python 3.8 support is load-bearing, not aspirational. Annotations like
> `dict[str, int]` raise `TypeError` at function-definition time on 3.8, so
> every file that uses them carries `from __future__ import annotations`. CI
> fails on a missing one rather than leaving it for a 3.8 user to discover.
> The 3.8 leg is pinned to `ubuntu-22.04`, since newer Ubuntu runners no longer
> ship that interpreter.

---

## Security

- **Upstream keys never leave the server side.** They are read from the
  environment (`.env`) and sent only to the upstream. Clients cannot supply
  one, and nothing the client sends is ever forwarded as an upstream key.
- **Keys are never stored.** Only `sha256(key)[:8]` reaches the database, for
  per-caller grouping and for the key state table. Even a leaked `metrics.db`
  exposes no credentials — the dashboard only ever sees a masked form
  (`oc_sk_…a1b2`).
- **`.env` is git-ignored.** So are `*.db` and `*.log`. Do not commit them.
- **Binds to `127.0.0.1` by default.** Nothing on your network can reach it.
  If you change `--host` to `0.0.0.0`, you are exposing an endpoint that spends
  money. Set `--access-key` (or `PROXY_ACCESS_KEYS`) first — the proxy warns at
  startup if a key pool is configured, the bind address is not loopback, and
  the gate is off.
- **Access gating is off by default.** That is intentional for a localhost
  tool, and it means upgrading does not change behaviour. When the gate is on,
  the password is compared locally with `hmac.compare_digest` and is never
  forwarded upstream.
- **The gate is not a full auth system.** It is a shared-secret whitelist, not
  per-user accounts: no expiry, no rate limiting, no lockout, and plaintext
  comparison against a list you maintain by hand. For a public deployment, put
  a real authenticating reverse proxy in front and keep this on loopback.
- If a key ever leaks, revoke it at OpenCode. Treat any key in git history as
  compromised even after deletion.

---

## Limitations

- **OpenCode Go only.** The upstream URL is OpenCode-specific. The proxy speaks
  OpenAI format on both sides, so pointing `OPENCODE_UPSTREAM` at another
  OpenAI-compatible service mostly works, but the model catalog and cost
  accounting are tuned for OpenCode.
- **Streaming is assumed.** Non-streaming works, but `usage` may be absent from
  some upstream responses; the proxy injects `stream_options.include_usage`
  for streaming requests so token counts are always available.
- **No tool-call rewriting.** Messages are forwarded byte-for-byte. If a model
  doesn't support a feature, the proxy won't fake it.
- **Single process.** No clustering. It handles dozens of concurrent streams
  comfortably; it is not built for hundreds of clients.
- **Cost figures are estimates.** They come from upstream `usage` fields. Use
  your OpenCode billing page as the source of truth.

---

## Contributing

Issues and PRs welcome. If you're changing the cache logic, please include a
benchmark or a log excerpt showing before/after — this codebase has a habit of
"obvious optimizations" that turn out to be wrong.

### What CI does, and what it publishes

Two workflows:

**`ci.yml` — tests only, publishes nothing.** Runs on every push and PR across
Linux (Ubuntu 22.04 + latest) and Windows, on Python 3.8 and 3.12:

| Step | Checks |
|---|---|
| Syntax | everything compiles |
| PEP 585 annotations | deferred via `from __future__ import annotations`, or 3.8 breaks at import |
| Stdlib only | no third-party import anywhere |
| Cache reuse | two identical calls; second must report cached tokens |
| Access gating | on/off matrix, and that a password is never sent upstream |
| Key pool | serial order, session-sticky balancing, eviction, persistence, filtering |
| GBK console | unencodable output does not kill the process |

There is deliberately **no macOS runner**. Hosted macOS minutes are billed at
10× and the queue frequently fails to allocate one, so the job sits pending and
then gets cancelled — a red X that says nothing about the code. Nothing here is
macOS-specific enough to justify that: the Python is portable, and the shell
scripts are syntax-checked.

**`release.yml` — publishes, on tags only.** Push `v1.2.3` and it re-runs the
test suite, then attaches three archives to a GitHub Release:

```
opencode-go-proxy-v1.2.3-linux.tar.gz
opencode-go-proxy-v1.2.3-macos.tar.gz
opencode-go-proxy-v1.2.3-windows.zip
SHA256SUMS.txt
```

**These are source packages, not compiled binaries.** That is a deliberate
choice. The project has zero dependencies, so a PyInstaller/Nuitka build would
add a per-platform build matrix, a Windows code-signing requirement to avoid
SmartScreen warnings, and a slower download — to produce something that behaves
identically to `git clone`. The OS-specific archives exist only so you get the
right line endings (`start.sh` needs LF) and start script.

If you would rather have a single-file executable, `pyinstaller --onefile
proxy.py` works; it is just not what this repo ships.

## License

MIT — see [LICENSE](LICENSE).
