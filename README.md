# opencode-go-proxy

**English** · [简体中文](README.zh-CN.md)

Expose any OpenCode Go model as a standard OpenAI-compatible endpoint, plus a
local dashboard that shows tokens, cost, latency, and — most usefully — **prompt
cache hit rate per conversation**.

Zero dependencies. One file. Python 3.8+.

```
Your client ──▶ http://127.0.0.1:8787/v1/chat/completions ──▶ opencode.ai
                        │
                        ├─ dashboard  http://127.0.0.1:8787/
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

**Or don't** — see [API keys are optional](#api-keys-are-optional) below. The
proxy can run without any server-side key and take the key from each client.

### 2. Configure

```bash
git clone https://github.com/Jayvinz/opencode-go-proxy.git
cd opencode-go-proxy

cp .env.example .env      # Windows: copy .env.example .env
# then edit .env and set OPENCODE_API_KEY (optional, see below)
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
python3 proxy.py --port 8787 --log-file cache.log
```

You should see:

```
[proxy] listening  http://127.0.0.1:8787   (v4 / sqlite)
[proxy] dashboard  http://127.0.0.1:8787/
[proxy] database   ./metrics.db
[proxy] cache diag on -> cache.log
```

### 4. Point your client at it

Send OpenAI-format requests to `http://127.0.0.1:8787/v1/chat/completions`.

```bash
curl http://127.0.0.1:8787/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer oc_sk_your_key" \
  -d '{"model":"deepseek-v4.1-flash",
       "messages":[{"role":"user","content":"hello"}],
       "stream":true}'
```

The `Authorization` header is only needed if the server has no default key.
See below.

---

## API keys are optional

This is the most flexible part of the design, and it covers four modes with one
rule: **the client's key wins.**

| Mode | Server key | Client key | Behaviour |
|---|---|---|---|
| Solo use | set | anything | server key is used — clients need no configuration |
| Shared gateway | **not set** | each user's own | every caller pays with their own key |
| Behind another proxy | set or not | the proxy's key | that service defines the key; this one just passes it |
| Mixed | set | some clients send one | whoever sends a key uses theirs; the rest fall back |

Resolution order for every request:

1. `Authorization: Bearer <key>` from the client, if non-empty and not a
   well-known placeholder (`unused`, `none`, `dummy`, `sk-xxx`, …)
2. Otherwise the server's `OPENCODE_API_KEY`
3. Otherwise `401` with a clear message

**The key format is never validated.** The upstream may be any OpenAI-compatible
service — a self-hosted gateway, a third-party relay, a corporate proxy — and
the key format is defined by *that* service. Validating here would only create
false negatives. If the key is wrong, the upstream returns `401` and the proxy
passes that through verbatim, so you see the upstream's own error message.

### Per-caller accounting

Keys are hashed (never stored in plaintext) into a short caller id, so when
several people share one proxy you can see who used what:

```bash
curl http://127.0.0.1:8787/api/callers?hours=24
```

```json
[{"caller": "caller_ffaceef9", "total": 42, "prompt_tokens": 318204,
  "cached_tokens": 297152, "cache_rate": 0.9337, "allowance_usd": 0.0041,
  "sessions": 7, "models": 2, "last_ts": 1765365000.2}]
```

`caller` is `sha256(key)[:8]`. The plaintext key never touches the database.

### Force client-supplied keys only

If you run this for other people and don't want your own key silently funding
them:

```bash
python3 proxy.py --require-key
```

Now a request without a usable client key gets `401`, regardless of what the
server has configured. Useful when the machine is shared or the port is
reachable by others.

---

## Client configuration

<details>
<summary><b>WorkBuddy / CodeBuddy</b></summary>

Settings → Models → add a custom model:

| Field | Value |
|---|---|
| Provider | Custom |
| URL | `http://127.0.0.1:8787/v1/chat/completions` |
| API Key | your `oc_sk_...` key |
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

client = OpenAI(base_url="http://127.0.0.1:8787/v1", api_key="unused")

r = client.chat.completions.create(
    model="deepseek-v4.1-flash",
    messages=[{"role": "user", "content": "hello"}],
)
print(r.choices[0].message.content)
```
</details>

<details>
<summary><b>Any OpenAI-compatible tool</b></summary>

Set the base URL to `http://127.0.0.1:8787/v1` and use any placeholder API key.
Works with Cline, Continue, LiteLLM, OpenAI SDKs, and most editors.
</details>

---

## The dashboard

Open <http://127.0.0.1:8787/> while the proxy runs.

- Token and cost totals per model, over a selectable window
- Per-request table: TTFT, duration, throughput, cache hit rate, status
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
| `GET /api/requests?limit=200` | per-request rows |
| `GET /api/models` | model catalog |
| `GET /api/breakdown?hours=24` | per-model aggregation |
| `GET /api/periods?model=` | time buckets |
| `GET /api/cache-report` | cache diagnosis summary |
| `GET /api/callers?hours=24` | per-caller usage |
| `GET /api/export.csv?hours=24` | CSV export |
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

  --port N              listen port                    (default 8787)
  --host ADDR           bind address                   (default 127.0.0.1)
  --db PATH             SQLite path                    (default ./metrics.db)
  --log-file PATH       cache diagnosis log            (default: console only)
  --session-mode MODE   prefix | first-user | off      (default prefix)
  --max-sessions N      fingerprint ring size          (default 1024)
  --no-strip            don't normalize volatile text in fingerprints
  --no-sync             skip model catalog sync at startup
  --require-key         require client-supplied keys, ignore the server's
  --debug               verbose error output
```

Environment: `OPENCODE_API_KEY` (**optional**), `PORT`, `METRICS_DB`, `PROXY_LOG`,
`OPENCODE_UPSTREAM`, `OPENCODE_UPSTREAM_MODELS`.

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

CI runs the same three scripts on Linux, macOS and Windows against Python 3.8
and 3.12. You can run all of them yourself — none of them need a key or network
access:

```bash
python scripts/ci_stdlib_only.py          # no third-party imports anywhere
python scripts/ci_e2e_cache.py            # spins up both mocks, asserts reuse
PYTHONIOENCODING=gbk python scripts/ci_gbk_stdout.py   # Windows-only regression
```

`ci_e2e_cache.py` starts the mock and the proxy itself, waits for the health
endpoint instead of sleeping a fixed amount, and tears both down on the way out.
It exits non-zero if the second call doesn't report cached tokens.

> Python 3.8 support is load-bearing, not aspirational. Annotations like
> `dict[str, int]` raise `TypeError` at function-definition time on 3.8, so
> every file that uses them carries `from __future__ import annotations`. CI
> fails on a missing one rather than leaving it for a 3.8 user to discover.

---

## Security

- **API keys stay local.** They are read from the request header or the
  environment. The proxy never sends them anywhere except the upstream.
- **Keys are never stored.** Only `sha256(key)[:8]` reaches the database, for
  per-caller grouping. Even a leaked `metrics.db` exposes no credentials.
- **`.env` is git-ignored.** So are `*.db` and `*.log`. Do not commit them.
- **Binds to `127.0.0.1` by default.** Nothing on your network can reach it.
  If you change `--host` to `0.0.0.0`, you are exposing an endpoint that spends
  money — and since the proxy has no authentication of its own, **everyone who
  can reach the port can use your server key**. Add a reverse proxy with auth,
  or run with `--require-key`.
- There is **no authentication** on the proxy itself. That is intentional for a
  localhost tool; it is not a public gateway.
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

## License

MIT — see [LICENSE](LICENSE).
