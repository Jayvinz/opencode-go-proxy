#!/usr/bin/env python3
"""End-to-end: does POST /v1/responses reach the *responses* upstream path?

Why this exists
---------------
Some models upstream are implemented on the OpenAI Responses protocol. For
those, chat/completions is produced by a gateway-side translation, and that
translation mangles tool results -- every request that carries a tool history
comes back 400 with:

    Validation failed: input/N/output: must be string; must be array; ...

The fix is to let such clients speak responses natively and forward the body
untouched. That only works if the proxy really hits the sibling path: sending
responses bodies to /chat/completions would be accepted by a mock that is
lenient, and by the real upstream it would fail in a way that looks like a key
or model problem. So the mock here answers **only** /v1/responses and 404s
everything else -- path is asserted, not assumed.

Also covered: usage accounting for a usage object with different field names
(input_tokens / output_tokens), SSE passthrough with first-token timing, and
the stability of the input -> messages projection that session ids depend on.

Run locally:
    python scripts/ci_responses_protocol.py
"""
import json
import os
import pathlib
import subprocess
import sys
import threading
import time
import sqlite3
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = pathlib.Path(__file__).resolve().parent.parent
MOCK_PORT = 8898
PROXY_PORT = 8793

RECEIVED = []          # (path, headers, body) of every mock hit


def _safe_stdout():
    """Never die on our own diagnostics (see ci_e2e_cache.py)."""
    for name in ("stdout", "stderr"):
        s = getattr(sys, name, None)
        if s is None:
            continue
        try:
            s.reconfigure(errors="replace")
        except Exception:
            pass


_safe_stdout()


USAGE = {
    "input_tokens": 108,
    "output_tokens": 16,
    "total_tokens": 124,
    "input_tokens_details": {"cached_tokens": 5},
    "output_tokens_details": {"reasoning_tokens": 4},
    "cost": 0.00021,
    "opencode": {"list_cost": 0.00043, "allowance": 0.00021,
                 "billing_source": "go"},
}


class Mock(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def handle(self):
        # 代理会主动断开空闲的 keep-alive 连接, 那是正常行为, 不该把
        # 一屏 traceback 打到 CI 输出里。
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

        if not self.path.endswith("/responses"):
            # 关键断言: responses 请求绝不能落到 chat/completions 上。
            self._json(404, {"error": {"message":
                                       "wrong upstream path: " + self.path}})
            return

        if not body.get("stream"):
            self._json(200, {
                "id": "resp_mock", "object": "response", "status": "completed",
                "model": body.get("model", ""),
                "output": [{"type": "message", "role": "assistant",
                            "content": [{"type": "output_text", "text": "hey"}]}],
                "usage": USAGE,
            })
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        def emit(obj, event=""):
            frame = ""
            if event:
                frame += "event: %s\n" % event
            frame += "data: %s\n\n" % json.dumps(obj)
            data = frame.encode()
            self.wfile.write(b"%X\r\n%s\r\n" % (len(data), data))
            self.wfile.flush()

        emit({"type": "response.created", "response": {"id": "resp_mock"}},
             "response.created")
        # reasoning item 先到: 它不算首字, TTFT 必须等真正的输出
        emit({"type": "response.output_item.added",
              "item": {"type": "reasoning"}}, "response.output_item.added")
        time.sleep(0.25)
        emit({"type": "response.output_text.delta", "delta": "hey"},
             "response.output_text.delta")
        emit({"type": "response.completed",
              "response": {"id": "resp_mock", "status": "completed",
                           "usage": USAGE}}, "response.completed")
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
        except Exception as e:      # noqa: BLE001 - any error means "not up"
            last = e
        time.sleep(0.5)
    print("timed out waiting for %s (last error: %s)" % (url, last))
    return False


TOOL_INPUT = [
    {"type": "message", "role": "user",
     "content": [{"type": "input_text", "text": "weather in Paris?"}]},
    {"type": "function_call", "call_id": "call_1", "name": "get_weather",
     "arguments": "{\"city\":\"Paris\"}"},
    {"type": "function_call_output", "call_id": "call_1",
     "output": "sunny, 21C"},
    {"type": "message", "role": "user",
     "content": [{"type": "input_text", "text": "thanks"}]},
]

TOOLS = [{"type": "function", "name": "get_weather", "description": "weather",
          "parameters": {"type": "object", "properties": {}}}]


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
    db_path = ROOT / "ci_responses.db"
    log_path = ROOT / "ci_responses.log"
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
    # chat 与 responses 是兄弟路径 —— 派生逻辑必须能从这一行推出 /responses
    env["OPENCODE_UPSTREAM"] = ("http://127.0.0.1:%d/v1/chat/completions"
                               % MOCK_PORT)
    env["OPENCODE_UPSTREAM_MODELS"] = ("http://127.0.0.1:%d/v1/models"
                                       % MOCK_PORT)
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
        body = {"model": "mock-responses", "input": TOOL_INPUT,
                "tools": TOOLS, "max_output_tokens": 32}

        # ---- 1. 工具回环: 原样透传 ----
        st, raw = post(base + "/v1/responses", body)
        if st != 200:
            print("FAIL: /v1/responses -> %d %s" % (st, raw[:300]))
            return 1
        if not RECEIVED:
            print("FAIL: upstream never saw the request")
            return 1
        path, headers, got = RECEIVED[-1]
        if not path.endswith("/v1/responses"):
            print("FAIL: forwarded to %r, expected .../v1/responses" % path)
            return 1
        if got != body:
            print("FAIL: the responses body was rewritten on the way up")
            print("  sent:", json.dumps(body, ensure_ascii=False)[:400])
            print("  got :", json.dumps(got, ensure_ascii=False)[:400])
            return 1
        if not headers.get("x-opencode-session"):
            print("FAIL: x-opencode-session header missing on the way up")
            return 1
        if "stream_options" in got:
            print("FAIL: chat-only stream_options leaked into a responses body")
            return 1
        print("OK: tool round-trip forwarded to /v1/responses, body untouched")

        # ---- 1b. 不改写语义: 上游会拒绝的字段也要原样透传 ----
        # store / previous_response_id 在上游是明确不支持的 (不存响应)。代理
        # 若"贴心地"把它们改写成 false 或删掉, 客户端会以为自己拿到了有状态
        # 会话, 之后才在别处炸 —— 那不是兼容, 是掩盖。必须是原样送到上游,
        # 由上游用它的原话拒绝。
        probe = {"model": "mock-responses",
                 "input": [{"type": "message", "role": "user",
                            "content": [{"type": "input_text", "text": "x"}]}],
                 "store": True, "previous_response_id": "resp_prev"}
        RECEIVED.clear()
        st, _ = post(base + "/v1/responses", probe)
        if st != 200:
            print("FAIL: probe request -> %d" % st)
            return 1
        path, _h, got = RECEIVED[-1]
        if got.get("store") is not True or \
                got.get("previous_response_id") != "resp_prev":
            print("FAIL: proxy rewrote store/previous_response_id: %r"
                  % {k: got.get(k) for k in ("store", "previous_response_id")})
            return 1
        print("OK: store / previous_response_id passed through untouched")

        # ---- 2. 记账: usage 字段名换了一套 ----
        time.sleep(1.2)
        con = sqlite3.connect(str(db_path))
        con.row_factory = sqlite3.Row
        row = con.execute("SELECT * FROM requests ORDER BY id DESC LIMIT 1"
                          ).fetchone()
        if row is None:
            print("FAIL: no request row recorded")
            return 1
        if row["protocol"] != "responses":
            print("FAIL: protocol column = %r, expected 'responses'"
                  % row["protocol"])
            return 1
        if (row["prompt_tokens"], row["cached_tokens"], row["output_tokens"],
                row["reasoning_tokens"]) != (108, 5, 16, 4):
            print("FAIL: usage parsed as %r"
                  % (dict(row),))
            return 1
        if row["status"] != 200 or (row["error"] or ""):
            print("FAIL: status/error = %r / %r" % (row["status"], row["error"]))
            return 1
        print("OK: usage and cost recorded from the responses usage block")

        # ---- 3. 流式: SSE 原样下发 + 首字计时 + 终止帧取用量 ----
        st, raw = post(base + "/v1/responses", dict(body, stream=True))
        if st != 200:
            print("FAIL: streaming /v1/responses -> %d %s" % (st, raw[:300]))
            return 1
        text = raw.decode("utf-8", "replace")
        for marker in ("response.created", "response.output_text.delta",
                       "response.completed"):
            if marker not in text:
                print("FAIL: SSE frame %r missing from the downstream stream"
                      % marker)
                return 1
        time.sleep(1.2)
        con2 = sqlite3.connect(str(db_path))
        con2.row_factory = sqlite3.Row
        row = con2.execute("SELECT * FROM requests ORDER BY id DESC LIMIT 1"
                           ).fetchone()
        if row["output_tokens"] != 16 or row["cached_tokens"] != 5:
            print("FAIL: streaming usage not read from the terminal event: %r"
                  % (dict(row),))
            return 1
        if row["ttft_ms"] is None:
            print("FAIL: streaming request recorded no first-token time")
            return 1
        # 0.25s 的 mock 首字延迟必须被量到, 但 reasoning item 的
        # output_item.added 不能提前把它吃掉。
        if row["ttft_ms"] < 200:
            print("FAIL: ttft=%.0fms — did the reasoning item count as first "
                  "token?" % row["ttft_ms"])
            return 1
        print("OK: streamed responses passthrough, ttft=%.0fms"
              % row["ttft_ms"])

        # ---- 4. 会话投影稳定: 同一段历史必须落在同一个会话 ----
        first = con2.execute("SELECT sid FROM requests ORDER BY id DESC LIMIT 1"
                             ).fetchone()["sid"]
        st, _ = post(base + "/v1/responses", body)
        time.sleep(1.2)
        con3 = sqlite3.connect(str(db_path))
        con3.row_factory = sqlite3.Row
        row = con3.execute("SELECT * FROM requests ORDER BY id DESC LIMIT 1"
                           ).fetchone()
        if row["sid"] != first or not row["match_len"]:
            print("FAIL: identical input produced a new session (%r vs %r, "
                  "match_len=%r) — the input projection is not deterministic"
                  % (row["sid"], first, row["match_len"]))
            return 1
        print("OK: input projection stable (sid reused, match_len=%d)"
              % row["match_len"])

        # ---- 5. 未知路径仍然 404, 别把什么都当 responses ----
        st, _ = post(base + "/v1/responsess", body)
        if st != 404:
            print("FAIL: /v1/responsess -> %d (expected 404)" % st)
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
