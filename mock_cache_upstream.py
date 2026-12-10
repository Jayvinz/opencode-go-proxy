"""模拟缓存行为的上游, 用于验证诊断日志。

按 messages 前缀算一个"伪缓存", 规则贴近实测行为:
  - 前缀块匹配才给 cached, 否则 0
  - prompt 总量 < 1024 不给缓存
这样能在不烧真额度的情况下确认代理的诊断判断是否准确。
"""
# PEP 585 注解 (dict[...]) 在 3.8 上会直接报错, 靠这行推迟求值。
from __future__ import annotations

import argparse
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BLOCK = 1152
seen: dict[str, int] = {}        # session -> 已缓存的前缀条数


class Mock(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    @staticmethod
    def _fp(m):
        c = m.get("content")
        return f"{m.get('role')}|{c if isinstance(c, str) else json.dumps(c, sort_keys=True)}"

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        msgs = body.get("messages") or []
        fps = [self._fp(m) for m in msgs]
        # 按首条消息分桶, 而不是 header —— 代理会把 session_id 剥掉,
        # 上游真实行为也是靠 messages 内容本身识别前缀。
        sid = fps[0] if fps else ""

        # 模拟: 与本桶上次的记录算公共前缀长度
        prev = seen.get(sid)
        if prev is None:
            common = 0
        else:
            k = 0
            while k < min(len(prev), len(fps)) and prev[k] == fps[k]:
                k += 1
            common = k
        seen[sid] = fps

        # prompt token 估算: 中文约 1.5 字/token (按 //3 会把长对话低估到
        # 缓存门槛以下, 测不出缓存行为)
        chars = sum(len(x.get("content") or "") if isinstance(x.get("content"), str)
                    else 200 for x in msgs)
        prompt = max(1, int(chars / 1.5))
        # 缓存只在前缀够长时生效, 且按块对齐
        cached = 0
        if prompt >= 1024 and common > 0:
            cached = min((common * prompt // max(1, len(msgs))), prompt)
            cached = (cached // BLOCK) * BLOCK
            cached = min(cached, prompt - 1)

        usage = {"prompt_tokens": prompt, "completion_tokens": 5,
                 "total_tokens": prompt + 5,
                 "prompt_tokens_details": {"cached_tokens": cached},
                 "completion_tokens_details": {"reasoning_tokens": 0},
                 "cost": 0,
                 "opencode": {"allowance": round(prompt * 4.1e-8, 10),
                              "list_cost": round(prompt * 6.8e-8, 10),
                              "billing_source": "go"}}

        if not body.get("stream"):
            out = json.dumps({"id": "m", "model": body.get("model", ""),
                              "choices": [{"index": 0, "message": {"role": "assistant",
                                                                   "content": "ok"},
                                           "finish_reason": "stop"}],
                              "usage": usage}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        for t in ("ok", " done"):
            d = json.dumps({"id": "m", "choices": [{"index": 0,
                                                    "delta": {"content": t}}]}).encode()
            pl = b"data: " + d + b"\n\n"
            self.wfile.write(b"%X\r\n%s\r\n" % (len(pl), pl))
            self.wfile.flush()
            time.sleep(0.01)
        fin = json.dumps({"id": "m", "choices": [], "usage": usage}).encode()
        pl = b"data: " + fin + b"\n\n"
        self.wfile.write(b"%X\r\n%s\r\n" % (len(pl), pl))
        end = b"data: [DONE]\n\n"
        self.wfile.write(b"%X\r\n%s\r\n" % (len(end), end))
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8899)
    a = ap.parse_args()
    ThreadingHTTPServer.daemon_threads = True
    ThreadingHTTPServer.allow_reuse_address = True
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), Mock)
    print(f"mock cache-aware upstream on 127.0.0.1:{a.port}")
    srv.serve_forever()
