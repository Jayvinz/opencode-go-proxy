#!/usr/bin/env python3
"""End-to-end check: does the proxy actually preserve a cacheable prefix?

Starts a fake upstream that mimics prefix-block caching, points the proxy at
it, sends the same conversation twice, and asserts the second call reports
cached tokens. Runs entirely offline — no API key, no spend.

Run locally:
    python scripts/ci_e2e_cache.py
"""
import json
import os
import pathlib
import subprocess
import sys
import time
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
MOCK_PORT = 8899
PROXY_PORT = 8792


def _safe_stdout():
    """Never let the CI script die on its own diagnostics.

    The log it echoes back contains Chinese verdict lines. On a Windows
    runner stdout is cp1252, so `print(text)` raises UnicodeEncodeError —
    which is exactly the bug this project's GBK guard exists to prevent,
    just relocated into the harness. Replace unencodable characters
    instead of crashing.
    """
    for name in ("stdout", "stderr"):
        s = getattr(sys, name, None)
        if s is None:
            continue
        try:
            s.reconfigure(errors="replace")
        except Exception:
            pass


_safe_stdout()


def wait_http(url, timeout=40.0):
    """Poll until the port answers, instead of a fixed sleep."""
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as r:
                if r.status == 200:
                    return True
        except Exception as e:          # noqa: BLE001 - any error means "not up"
            last = e
        time.sleep(0.5)
    print("timed out waiting for %s (last error: %s)" % (url, last))
    return False


def call(url, msgs):
    data = json.dumps({"model": "mock-m", "messages": msgs,
                       "stream": False}).encode()
    req = urllib.request.Request(url, data=data,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())["usage"]


def main():
    env = dict(os.environ)
    env["OPENCODE_API_KEY"] = "dummy"
    env["OPENCODE_UPSTREAM"] = "http://127.0.0.1:%d/v1/chat/completions" % MOCK_PORT
    env["OPENCODE_UPSTREAM_MODELS"] = "http://127.0.0.1:%d/v1/models" % MOCK_PORT
    env["PYTHONUNBUFFERED"] = "1"
    # 不读部署目录的 .env。这台机器一旦正式部署过, 同目录的 .env 里就有
    # 生产口令, 每个用例都会 401 —— 被打回的是测试环境, 不是被测代码。
    env["PROXY_NO_DOTENV"] = "1"

    log_path = ROOT / "ci.log"
    db_path = ROOT / "ci.db"
    for p in (log_path, db_path):
        try:
            p.unlink()
        except OSError:
            pass
    for suffix in ("-wal", "-shm"):
        try:
            pathlib.Path(str(db_path) + suffix).unlink()
        except OSError:
            pass

    procs = []
    try:
        procs.append(subprocess.Popen(
            [sys.executable, str(ROOT / "mock_cache_upstream.py"),
             "--port", str(MOCK_PORT)],
            cwd=str(ROOT), env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT))

        procs.append(subprocess.Popen(
            [sys.executable, str(ROOT / "proxy.py"),
             "--port", str(PROXY_PORT), "--db", str(db_path),
             "--no-sync", "--log-file", str(log_path)],
            cwd=str(ROOT), env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT))

        if not wait_http("http://127.0.0.1:%d/health" % PROXY_PORT):
            return 1

        url = "http://127.0.0.1:%d/v1/chat/completions" % PROXY_PORT
        # Must comfortably exceed the upstream's 1024-token cache floor.
        body = "prefix cache verification text. " * 300
        msgs = [{"role": "system", "content": "You are helpful."},
                {"role": "user", "content": body}]

        first = call(url, msgs)
        time.sleep(1)
        second = call(url, msgs)

        print("first :", first)
        print("second:", second)

        cached = (second.get("prompt_tokens_details") or {}).get("cached_tokens", 0)
        if cached <= 0:
            print("FAIL: expected cache reuse on second call, got %r" % (cached,))
            return 1
        print("OK: second call reused %d cached tokens" % cached)

        # Give the log writer a moment: the diagnosis line is emitted before
        # the response body is fully flushed on some paths.
        time.sleep(1)
        print("--- ci.log ---")
        text = log_path.read_text(encoding="utf-8", errors="replace") \
            if log_path.exists() else ""
        # The verdict lines are Chinese. On a cp1252 Windows runner the
        # console simply cannot show them, and printing would either crash
        # or emit a wall of question marks. Detect that and point at the
        # file instead — assertions below use `text`, so nothing is lost.
        enc = sys.stdout.encoding or "utf-8"
        try:
            print(text)
        except UnicodeEncodeError:
            pass
        else:
            if any(ord(c) > 127 for c in text):
                try:
                    text.encode(enc)
                except (UnicodeEncodeError, LookupError):
                    print("(console is %s and cannot render the Chinese "
                          "verdict lines; the file is UTF-8 — open %s)"
                          % (enc, log_path.name))

        if "[CACHE]" not in text:
            print("FAIL: no [CACHE] lines emitted")
            return 1
        # Accept either the Chinese verdict or the ASCII marker, so the
        # check doesn't depend on the runner's locale.
        if "前缀正常复用" not in text and "reused" not in text:
            print("FAIL: no reuse verdict line")
            return 1
        print("OK: log format present")
        return 0
    finally:
        for p in procs:
            try:
                p.terminate()
                p.wait(timeout=5)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass


if __name__ == "__main__":
    sys.exit(main())
