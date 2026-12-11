#!/usr/bin/env python3
"""Verify downstream access gating — and that upstream keys never come from the client.

The model is deliberately narrow:

  * Upstream keys live **only** on the server (`OPENCODE_API_KEYS` /
    `OPENCODE_API_KEY`). A client cannot bring its own; `X-Upstream-Key` is
    ignored outright.
  * `Authorization` has exactly one meaning: the proxy access password
    (`PROXY_ACCESS_KEYS` / `--access-key`). With gating off it is ignored
    entirely — and must not be forwarded upstream either.

The mock here records the `Authorization` header every upstream call receives,
because status codes alone cannot tell "the proxy used the pool key" from
"the proxy forwarded the client's password". That distinction is the whole
point of this file.

Run locally:
    python scripts/ci_access_key.py
"""
import json
import os
import pathlib
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = pathlib.Path(__file__).resolve().parent.parent
MOCK_PORT = 8899
PROXY_PORT = 8793
ACCESS = "ci-access-token"
POOL_KEY = "dummy"          # OPENCODE_API_KEY used by every scenario


class Recorder(BaseHTTPRequestHandler):
    """假上游: 记录收到的 Authorization, 返回一个够用的 chat 响应。"""

    protocol_version = "HTTP/1.1"
    seen = []
    lock = threading.Lock()

    def log_message(self, *a):
        pass

    def do_GET(self):
        if not self.path.endswith("/models"):
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = json.dumps({"data": [{
            "id": "mock-m", "name": "Mock", "family": "mock",
            "limit": {"context": 1000, "output": 100},
            "modalities": {"input": ["text"]},
            "capabilities": {"tools": {"supported": True}}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        with self.lock:
            self.seen.append(self.headers.get("Authorization", ""))
        usage = {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12,
                 "prompt_tokens_details": {"cached_tokens": 0},
                 "opencode": {"allowance": 0.0001, "list_cost": 0.0002}}
        out = json.dumps({
            "id": "chatcmpl-mock", "model": body.get("model", ""),
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": "ok"}}],
            "usage": usage}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


def _safe_stdout():
    for name in ("stdout", "stderr"):
        s = getattr(sys, name, None)
        if s is not None:
            try:
                s.reconfigure(errors="replace")
            except Exception:
                pass


_safe_stdout()


def wait_http(url, timeout=40.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as r:
                if r.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(0.5)
    return False


def post(url, headers, payload=None):
    body = json.dumps(payload if payload is not None else {
        "model": "mock-m", "stream": False,
        "messages": [{"role": "user", "content": "hi"}]}).encode()
    req = urllib.request.Request(
        url, data=body,
        headers=dict({"Content-Type": "application/json"}, **headers))
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def get(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def get_json(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


def upstream_auths():
    with Recorder.lock:
        return list(Recorder.seen)


def reset_upstream():
    with Recorder.lock:
        Recorder.seen = []


FAILURES = []


def check(label, expect, actual):
    ok = actual == expect
    print("  %-46s %s -> %s%s"
          % (label, expect, actual, "" if ok else "   <-- FAIL"))
    if not ok:
        FAILURES.append("%s: expected %s, got %s" % (label, expect, actual))


def check_upstream(label, expect):
    """断言上游收到的 Authorization —— 这是本文件存在的理由。"""
    auths = upstream_auths()
    actual = auths[-1] if auths else "<no upstream call>"
    check(label, expect, actual)


def scenario(name, env_extra, args, fn):
    print("\n### %s" % name)
    env = dict(os.environ)
    env.update({
        "OPENCODE_API_KEY": POOL_KEY,
        "OPENCODE_UPSTREAM": "http://127.0.0.1:%d/v1/chat/completions" % MOCK_PORT,
        "OPENCODE_UPSTREAM_MODELS": "http://127.0.0.1:%d/v1/models" % MOCK_PORT,
        "PYTHONUNBUFFERED": "1",
    })
    env.pop("PROXY_ACCESS_KEYS", None)
    # 不读部署目录的 .env。测试要验证的正是"没有 key 时应放行/拦下",
    # 而部署机 .env 里的 PROXY_ACCESS_KEYS 会先设上鉴权, 让用例全线 401。
    env["PROXY_NO_DOTENV"] = "1"
    env.update(env_extra)
    db = ROOT / ("ci_access_%s.db" % time.time_ns())
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "proxy.py"), "--port", str(PROXY_PORT),
         "--db", str(db), "--no-sync"] + args,
        cwd=str(ROOT), env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    try:
        if not wait_http("http://127.0.0.1:%d/health" % PROXY_PORT):
            print("  FAIL: proxy did not come up")
            FAILURES.append(name + ": did not start")
            return
        reset_upstream()
        fn()
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        for suffix in ("", "-wal", "-shm"):
            try:
                pathlib.Path(str(db) + suffix).unlink()
            except OSError:
                pass


def main():
    url = "http://127.0.0.1:%d/v1/chat/completions" % PROXY_PORT
    base = "http://127.0.0.1:%d" % PROXY_PORT

    mserver = ThreadingHTTPServer(("127.0.0.1", MOCK_PORT), Recorder)
    mserver.daemon_threads = True
    threading.Thread(target=mserver.serve_forever, daemon=True).start()
    time.sleep(0.2)
    try:
        # 1. 未启用鉴权: Authorization 不参与任何判断, 也不会被转发
        def s1():
            check("no Authorization", 200, post(url, {}))
            check_upstream("上游只拿到池里的 key", "Bearer " + POOL_KEY)
            check("arbitrary Authorization", 200,
                  post(url, {"Authorization": "Bearer anything"}))
            check_upstream("客户端头被忽略", "Bearer " + POOL_KEY)

        scenario("gating off (default)", {}, [], s1)

        # 2. 启用鉴权: 口令只用于本地比对, X-Upstream-Key 不认
        def s2():
            check("no Authorization", 401, post(url, {}))
            check("wrong access key", 401,
                  post(url, {"Authorization": "Bearer nope"}))
            check("correct access key", 200,
                  post(url, {"Authorization": "Bearer " + ACCESS}))
            check_upstream("上游拿到的是池 key, 不是口令", "Bearer " + POOL_KEY)
            check("X-Upstream-Key 被忽略 (仍 200)", 200,
                  post(url, {"Authorization": "Bearer " + ACCESS,
                             "X-Upstream-Key": "client-own-key-123"}))
            check_upstream("自带 key 没有被采用", "Bearer " + POOL_KEY)

        scenario("gating on + server key", {},
                 ["--access-key", ACCESS], s2)

        # 3. 启用鉴权 + 服务端没配 key: 是服务端的问题 -> 503, 且不打上游
        def s3():
            check("correct key, no pool key", 503,
                  post(url, {"Authorization": "Bearer " + ACCESS}))
            check("上游一次都没被调用", 0, len(upstream_auths()))

        scenario("gating on + no pool key", {"OPENCODE_API_KEY": ""},
                 ["--access-key", ACCESS], s3)

        # 4. 环境变量配置, 多口令, 逗号 + 换行; 顺带验证按口令分账
        def s4():
            check("key k1", 200, post(url, {"Authorization": "Bearer k1"}))
            check("key k2", 200, post(url, {"Authorization": "Bearer k2"}))
            check("key k3", 200, post(url, {"Authorization": "Bearer k3"}))
            check("empty", 401, post(url, {}))
            check_upstream("上游始终只拿池 key", "Bearer " + POOL_KEY)
            hdr = {"Authorization": "Bearer k1"}
            # 指标是批量落盘的 (最多滞后 0.5s), 面板本身每秒轮询所以无感;
            # 这里等过那个窗口再读, 否则读到的是"还没 commit"的空结果。
            time.sleep(1.2)
            rows = get_json(base + "/api/requests?limit=10", hdr)
            callers = {r["caller"] for r in rows}
            kids = {r["key_id"] for r in rows}
            check("不同口令 -> 不同 caller", 3, len(callers))
            check("key_id 只有池 key", 1, len(kids))

        scenario("PROXY_ACCESS_KEYS (comma + newline)", {
            "PROXY_ACCESS_KEYS": "k1, k2\nk3"}, [], s4)

        # 5. --public beats the env var
        scenario("--public overrides env", {"PROXY_ACCESS_KEYS": ACCESS},
                 ["--public"],
                 lambda: check("/api/summary without key", 200,
                               get(base + "/api/summary")))

        # 6. surface protection: page and health open, data and models closed
        def s6():
            check("dashboard /", 200, get(base + "/"))
            check("/health", 200, get(base + "/health"))
            check("/api/summary without key", 401, get(base + "/api/summary"))
            check("/api/summary with key", 200,
                  get(base + "/api/summary",
                      {"Authorization": "Bearer " + ACCESS}))
            check("/v1/models without key", 401, get(base + "/v1/models"))
            check("/v1/models with key", 200,
                  get(base + "/v1/models",
                      {"Authorization": "Bearer " + ACCESS}))
            # POST /api/* must be gated too — otherwise anyone can trigger an
            # upstream catalog sync, which leaks account info and spends quota.
            check("POST /api/sync-models without key", 401,
                  post(base + "/api/sync-models", {}, {}))
            check("POST /api/sync-models with key", 200,
                  post(base + "/api/sync-models",
                       {"Authorization": "Bearer " + ACCESS}, {}))
            # /api/keys 是改状态的入口, 只收 application/json —— 这样第三方
            # 页面用 text/plain 的"简单请求"关不掉 key。
            check("POST /api/keys text/plain", 415,
                  post(base + "/api/keys",
                       {"Authorization": "Bearer " + ACCESS,
                        "Content-Type": "text/plain"},
                       {"kid": "nope", "action": "enable"}))
            check("POST /api/keys json, unknown kid", 404,
                  post(base + "/api/keys",
                       {"Authorization": "Bearer " + ACCESS},
                       {"kid": "nope", "action": "enable"}))
            # 启停是面板上唯一改状态的按钮, 走一遍完整链路
            auth = {"Authorization": "Bearer " + ACCESS}
            kid = get_json(base + "/api/keys", auth)["keys"][0]["kid"]
            check("disable key", 200,
                  post(base + "/api/keys", auth, {"kid": kid, "action": "disable"}))
            check("state became disabled", "disabled",
                  get_json(base + "/api/keys", auth)["keys"][0]["state"])
            check("enable key", 200,
                  post(base + "/api/keys", auth, {"kid": kid, "action": "enable"}))
            check("state back to active", "active",
                  get_json(base + "/api/keys", auth)["keys"][0]["state"])

        scenario("endpoint surface", {}, ["--access-key", ACCESS], s6)
    finally:
        mserver.shutdown()
        mserver.server_close()

    print()
    if FAILURES:
        print("FAILED (%d):" % len(FAILURES))
        for f in FAILURES:
            print("  " + f)
        return 1
    print("OK: access gating behaves as documented, upstream keys stay server-side")
    return 0


if __name__ == "__main__":
    sys.exit(main())
