#!/usr/bin/env python3
"""Verify downstream access-key gating.

Covers the combinations that actually differ in behaviour:

  no access keys              -> open, Authorization is the upstream key
  access keys + server key    -> missing/wrong key rejected, correct key
                                 falls back to the server's OPENCODE_API_KEY
  access keys + no server key -> correct key still needs X-Upstream-Key
  --public                    -> overrides PROXY_ACCESS_KEYS

The subtle case is the third: with gating enabled, Authorization holds the
access password, so forwarding it upstream would both leak the password and
fail the real call. Upstream keys must come from X-Upstream-Key instead.

Run locally:
    python scripts/ci_access_key.py
"""
import json
import os
import pathlib
import subprocess
import sys
import time
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
MOCK_PORT = 8899
PROXY_PORT = 8793
ACCESS = "ci-access-token"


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


FAILURES = []


def check(label, expect, actual):
    ok = actual == expect
    print("  %-46s %s -> %s%s"
          % (label, expect, actual, "" if ok else "   <-- FAIL"))
    if not ok:
        FAILURES.append("%s: expected %s, got %s" % (label, expect, actual))


def scenario(name, env_extra, args, fn):
    print("\n### %s" % name)
    env = dict(os.environ)
    env.update({
        "OPENCODE_API_KEY": "dummy",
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

    mock = subprocess.Popen(
        [sys.executable, str(ROOT / "mock_cache_upstream.py"),
         "--port", str(MOCK_PORT)],
        cwd=str(ROOT), stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    time.sleep(1.5)
    try:
        # 1. gating off: unchanged legacy behaviour
        scenario("gating off (default)", {}, [], lambda: [
            check("no Authorization", 200, post(url, {})),
            check("arbitrary Authorization", 200,
                  post(url, {"Authorization": "Bearer anything"})),
        ])

        # 2. gating on, server has a default key
        def s2():
            check("no Authorization", 401, post(url, {}))
            check("wrong access key", 401,
                  post(url, {"Authorization": "Bearer nope"}))
            check("correct access key", 200,
                  post(url, {"Authorization": "Bearer " + ACCESS}))
            check("correct key + own upstream key", 200,
                  post(url, {"Authorization": "Bearer " + ACCESS,
                             "X-Upstream-Key": "client-own-key-123"}))

        scenario("gating on + server default key", {},
                 ["--access-key", ACCESS], s2)

        # 3. gating on, no server key: upstream key must be supplied
        def s3():
            check("correct key, no upstream key", 401,
                  post(url, {"Authorization": "Bearer " + ACCESS}))
            check("correct key + X-Upstream-Key", 200,
                  post(url, {"Authorization": "Bearer " + ACCESS,
                             "X-Upstream-Key": "client-own-key-123"}))

        scenario("gating on + no server key", {"OPENCODE_API_KEY": ""},
                 ["--access-key", ACCESS], s3)

        # 4. env-var configuration, multiple keys, whitespace tolerant
        def s4():
            check("key k1", 200, post(url, {"Authorization": "Bearer k1"}))
            check("key k2", 200, post(url, {"Authorization": "Bearer k2"}))
            check("key k3", 200, post(url, {"Authorization": "Bearer k3"}))
            check("empty", 401, post(url, {}))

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

        scenario("endpoint surface", {}, ["--access-key", ACCESS], s6)
    finally:
        try:
            mock.terminate()
            mock.wait(timeout=5)
        except Exception:
            mock.kill()

    print()
    if FAILURES:
        print("FAILED (%d):" % len(FAILURES))
        for f in FAILURES:
            print("  " + f)
        return 1
    print("OK: access-key gating behaves as documented")
    return 0


if __name__ == "__main__":
    sys.exit(main())
