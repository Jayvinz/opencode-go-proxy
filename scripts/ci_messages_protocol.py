#!/usr/bin/env python3
"""End-to-end: POST /v1/messages must reach the Anthropic upstream path, and
the accounting must use Anthropic's usage semantics.

Two things are easy to get wrong here and both are silent:

1. **The path.** chat lives at .../openai/v1/chat/completions and messages at
   .../anthropic/v1/messages -- provider segment *and* leaf change. Swapping
   only the leaf gives .../openai/v1/messages, which 404s. So the mock here
   answers only /v1/messages.

2. **The token math.** Anthropic's `input_tokens` is only the *uncached*
   remainder: with a warm prompt cache you get input=13, cache_read=5411.
   Storing input_tokens as "prompt tokens" makes the dashboard report a
   41623% cache hit rate. Total input is input + cache_read + cache_creation.

Run locally:
    python scripts/ci_messages_protocol.py
"""
import importlib.util
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = pathlib.Path(__file__).resolve().parent.parent
MOCK_PORT = 8897
PROXY_PORT = 8794

RECEIVED = []


def _safe_stdout():
    for name in ("stdout", "stderr"):
        s = getattr(sys, name, None)
        if s is None:
            continue
        try:
            s.reconfigure(errors="replace")
        except Exception:
            pass


_safe_stdout()

# input 13 + cache_read 5411 -> prompt 5424; cache_read is the hit.
USAGE = {
    "input_tokens": 13,
    "output_tokens": 5,
    "cache_creation_input_tokens": 0,
    "cache_read_input_tokens": 5411,
    "output_tokens_details": {"thinking_tokens": 2},
    "cost": 0.001,
    "opencode": {"list_cost": 0.002, "allowance": 0.001,
                 "billing_source": "go"},
}


class Mock(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def handle(self):
        try:
            BaseHTTPRequestHandler.handle(self)
        except (ConnectionResetError, BrokenPipeError):
            pass

    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b"{}"
        try:
            body = json.loads(raw)
        except Exception:
            body = {}
        RECEIVED.append((self.path, dict(self.headers), body))

        if self.path.endswith("/messages/count_tokens"):
            self._json(200, {"input_tokens": 19})
            return

        if not self.path.endswith("/v1/messages") \
                and not self.path.endswith("/messages"):
            self._json(404, {"error": {"message":
                                       "wrong upstream path: " + self.path}})
            return

        if not body.get("stream"):
            self._json(200, {
                "id": "msg_mock", "type": "message", "role": "assistant",
                "model": body.get("model", ""),
                "content": [{"type": "text", "text": "ok"}],
                "stop_reason": "end_turn", "stop_sequence": None,
                "usage": USAGE,
            })
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        def emit(obj, event=""):
            frame = ("event: %s\n" % event if event else "") + \
                    "data: %s\n\n" % json.dumps(obj)
            data = frame.encode()
            self.wfile.write(b"%X\r\n%s\r\n" % (len(data), data))
            self.wfile.flush()

        emit({"type": "message_start",
              "message": {"id": "msg_mock", "usage": dict(USAGE, cost=0,
                                                          opencode=None)}},
             "message_start")
        # thinking 块先到: 它不是首字
        emit({"type": "content_block_start", "index": 0,
              "content_block": {"type": "thinking", "thinking": ""}},
             "content_block_start")
        time.sleep(0.25)
        emit({"type": "content_block_start", "index": 1,
              "content_block": {"type": "text", "text": ""}},
             "content_block_start")
        emit({"type": "content_block_delta", "index": 1,
              "delta": {"type": "text_delta", "text": "ok"}},
             "content_block_delta")
        emit({"type": "content_block_stop", "index": 1}, "content_block_stop")
        emit({"type": "message_delta", "delta": {"stop_reason": "end_turn"},
              "usage": USAGE}, "message_delta")
        emit({"type": "message_stop"}, "message_stop")
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()


def wait_http(url, timeout=40.0):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as r:
                if r.status == 200:
                    return True
        except Exception as e:      # noqa: BLE001
            last = e
        time.sleep(0.5)
    print("timed out waiting for %s (last error: %s)" % (url, last))
    return False


TOOL = {"name": "get_weather", "description": "weather",
        "input_schema": {"type": "object",
                         "properties": {"city": {"type": "string"}}}}
BODY = {
    "model": "mock-messages", "max_tokens": 64,
    "system": [{"type": "text", "text": "You are terse."}],
    "tools": [TOOL],
    "thinking": {"type": "enabled", "budget_tokens": 1024},
    "messages": [
        {"role": "user", "content": "weather in Paris?"},
        {"role": "assistant", "content": [
            {"type": "text", "text": "checking"},
            {"type": "tool_use", "id": "toolu_1", "name": "get_weather",
             "input": {"city": "Paris"}}]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "toolu_1",
             "content": [{"type": "text", "text": "sunny, 21C"}]}]},
    ],
}


def post(url, body):
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"},
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def main():
    db_path = ROOT / "ci_messages.db"
    log_path = ROOT / "ci_messages.log"
    for p in (db_path, log_path):
        for suf in ("", "-wal", "-shm"):
            try:
                pathlib.Path(str(p) + suf).unlink()
            except OSError:
                pass

    mock = ThreadingHTTPServer(("127.0.0.1", MOCK_PORT), Mock)
    threading.Thread(target=mock.serve_forever, daemon=True).start()

    env = dict(os.environ)
    env["OPENCODE_API_KEY"] = "dummy"
    env["OPENCODE_UPSTREAM"] = ("http://127.0.0.1:%d/openai/v1/chat/completions"
                               % MOCK_PORT)
    env["OPENCODE_UPSTREAM_MODELS"] = "http://127.0.0.1:%d/v1/models" % MOCK_PORT
    env["PYTHONUNBUFFERED"] = "1"
    env["PROXY_NO_DOTENV"] = "1"

    proc = None
    try:
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "proxy.py"),
             "--port", str(PROXY_PORT), "--db", str(db_path),
             "--no-sync", "--log-file", str(log_path)],
            cwd=str(ROOT), env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
        if not wait_http("http://127.0.0.1:%d/health" % PROXY_PORT):
            return 1

        base = "http://127.0.0.1:%d" % PROXY_PORT

        # ---- 1. 工具回环 + 整包透传 + 路径 ----
        st, raw = post(base + "/v1/messages", BODY)
        if st != 200:
            print("FAIL: /v1/messages -> %d %s" % (st, raw[:300]))
            return 1
        path, headers, got = RECEIVED[-1]
        if not path.endswith("/v1/messages"):
            print("FAIL: forwarded to %r, expected .../v1/messages" % path)
            return 1
        if got != BODY:
            print("FAIL: the messages body was rewritten on the way up")
            print("  sent:", json.dumps(BODY, ensure_ascii=False)[:400])
            print("  got :", json.dumps(got, ensure_ascii=False)[:400])
            return 1
        if not headers.get("x-opencode-session"):
            print("FAIL: x-opencode-session missing on the way up")
            return 1
        if "stream_options" in got:
            print("FAIL: chat-only stream_options leaked into a messages body")
            return 1
        print("OK: tool round-trip forwarded to /v1/messages, body untouched")

        # ---- 2. 记账: Anthropic 的 input_tokens 不含缓存命中 ----
        time.sleep(1.2)
        con = sqlite3.connect(str(db_path))
        con.row_factory = sqlite3.Row
        row = con.execute("SELECT * FROM requests ORDER BY id DESC LIMIT 1"
                          ).fetchone()
        if row["protocol"] != "messages":
            print("FAIL: protocol = %r, expected 'messages'" % row["protocol"])
            return 1
        # 13 + 5411 + 0 = 5424
        if (row["prompt_tokens"], row["cached_tokens"], row["output_tokens"],
                row["reasoning_tokens"]) != (5424, 5411, 5, 2):
            print("FAIL: usage parsed as prompt=%r cached=%r out=%r reas=%r "
                  "(want 5424/5411/5/2)"
                  % (row["prompt_tokens"], row["cached_tokens"],
                     row["output_tokens"], row["reasoning_tokens"]))
            return 1
        if not (row["cost_usd"] and row["list_cost_usd"]):
            print("FAIL: cost fields lost (cost=%r list=%r)"
                  % (row["cost_usd"], row["list_cost_usd"]))
            return 1
        print("OK: prompt = input + cache_read + cache_creation (%d), "
              "hit %.1f%%" % (row["prompt_tokens"],
                              100.0 * row["cached_tokens"] / row["prompt_tokens"]))

        # ---- 3. 流式: 事件原样下发 + 首字不吃 thinking 块 ----
        st, raw = post(base + "/v1/messages", dict(BODY, stream=True))
        if st != 200:
            print("FAIL: streaming -> %d %s" % (st, raw[:300]))
            return 1
        text = raw.decode("utf-8", "replace")
        for marker in ("event: message_start", "event: content_block_delta",
                       "event: message_delta", "event: message_stop"):
            if marker not in text:
                print("FAIL: %r missing from the downstream stream" % marker)
                return 1
        time.sleep(1.2)
        con2 = sqlite3.connect(str(db_path))
        con2.row_factory = sqlite3.Row
        row = con2.execute("SELECT * FROM requests ORDER BY id DESC LIMIT 1"
                           ).fetchone()
        if row["output_tokens"] != 5 or row["cached_tokens"] != 5411:
            print("FAIL: streaming usage not read from message_delta: %r"
                  % (dict(row),))
            return 1
        if row["ttft_ms"] is None or row["ttft_ms"] < 200:
            print("FAIL: ttft=%r — the thinking content_block_start must not "
                  "count as the first token" % (row["ttft_ms"],))
            return 1
        print("OK: streamed messages passthrough, ttft=%.0fms (thinking block "
              "ignored)" % row["ttft_ms"])

        # ---- 4. 会话: 同一份历史落在同一会话; 只换图片必须换会话 ----
        prev_sid = row["sid"]
        post(base + "/v1/messages", BODY)
        time.sleep(1.2)
        con3 = sqlite3.connect(str(db_path))
        con3.row_factory = sqlite3.Row
        row = con3.execute("SELECT * FROM requests ORDER BY id DESC LIMIT 1"
                           ).fetchone()
        if row["sid"] != prev_sid or not row["match_len"]:
            print("FAIL: identical body produced a new session "
                  "(sid=%r vs %r, match_len=%r)"
                  % (row["sid"], prev_sid, row["match_len"]))
            return 1
        print("OK: identical history stays in one session (match_len=%d)"
              % row["match_len"])

        img_a = {"role": "user", "content": [
            {"type": "text", "text": "what is this?"},
            {"type": "image", "source": {"type": "base64",
                                         "media_type": "image/png",
                                         "data": "AAAA"}}]}
        img_b = {"role": "user", "content": [
            {"type": "text", "text": "what is this?"},
            {"type": "image", "source": {"type": "base64",
                                         "media_type": "image/png",
                                         "data": "BBBB"}}]}
        sid_first = row["sid"]
        post(base + "/v1/messages", {"model": "mock-messages", "max_tokens": 8,
                                     "messages": [img_a]})
        time.sleep(0.4)
        post(base + "/v1/messages", {"model": "mock-messages", "max_tokens": 8,
                                     "messages": [img_b]})
        time.sleep(1.2)
        con4 = sqlite3.connect(str(db_path))
        con4.row_factory = sqlite3.Row
        last2 = [dict(r) for r in con4.execute(
            "SELECT sid, match_len FROM requests ORDER BY id DESC LIMIT 2")]
        if last2[0]["sid"] == last2[1]["sid"]:
            print("FAIL: two different images share one session — the image "
                  "payload is not part of the fingerprint")
            return 1
        print("OK: a different image is a different session")

        # ---- 5. count_tokens: 透明转发, 但不进指标库 ----
        before = con4.execute("SELECT COUNT(*) c FROM requests").fetchone()["c"]
        st, raw = post(base + "/v1/messages/count_tokens",
                       {"model": "mock-messages",
                        "messages": [{"role": "user", "content": "hi"}]})
        if st != 200 or json.loads(raw).get("input_tokens") != 19:
            print("FAIL: count_tokens -> %d %s" % (st, raw[:200]))
            return 1
        cpath = RECEIVED[-1][0]
        if not cpath.endswith("/v1/messages/count_tokens"):
            print("FAIL: count_tokens forwarded to %r" % cpath)
            return 1
        time.sleep(0.5)
        con5 = sqlite3.connect(str(db_path))
        con5.row_factory = sqlite3.Row
        after = con5.execute("SELECT COUNT(*) c FROM requests").fetchone()["c"]
        if after != before:
            print("FAIL: count_tokens wrote a metrics row (%d -> %d); it "
                  "produces no tokens and would pollute the rates"
                  % (before, after))
            return 1
        print("OK: count_tokens forwarded and kept out of the metrics table")

        # ---- 6. 指纹缓存的键不能随图片大小线性增长 ----
        # 20000 条键 × 一张 500KB 截图 = GB 级常驻内存。键只需要"稳定区分
        # 不同消息", 所以超大内容应只留摘要。
        spec = importlib.util.spec_from_file_location("px_mem", ROOT / "proxy.py")
        px = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(px)
        reg = px.SessionRegistry()
        big = "A" * (400 * 1024)          # 400KB 的 base64 样子
        msg = {"role": "user", "content": [
            {"type": "text", "text": "look"},
            {"type": "image_url", "image_url":
             {"url": "data:image/png;base64," + big}}]}
        reg.build_sig([msg])
        kept = sum(len(k) for k in reg._sig_cache)
        if kept > (8 << 10):
            print("FAIL: one 400KB message produced %d bytes of cache keys"
                  % kept)
            return 1
        print("OK: oversized content is kept as a digest (%d bytes of keys)"
              % kept)

        # ---- 7. 未知路径 ----
        st, _ = post(base + "/v1/messagesx", BODY)
        if st != 404:
            print("FAIL: /v1/messagesx -> %d (expected 404)" % st)
            return 1
        print("OK: unknown paths still 404")
        return 0
    finally:
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        mock.shutdown()


if __name__ == "__main__":
    sys.exit(main())
