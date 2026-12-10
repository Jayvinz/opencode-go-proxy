"""Mock 上游: 模拟 OpenAI 兼容的 SSE / JSON 响应, 用于压测代理而不消耗额度。

启动: python mock_upstream.py --port 8899
"""
import argparse
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Mock(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"      # 关键: 支持 keep-alive, 否则测不出连接复用

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.endswith("/models"):
            body = json.dumps({"data": [
                {"id": "mock-model", "name": "Mock", "family": "mock",
                 "limit": {"context": 100000, "output": 8000},
                 "modalities": {"input": ["text", "image"]},
                 "capabilities": {"tools": {"supported": True},
                                  "reasoning": {"effort": ["high"]}}},
            ]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        stream = bool(body.get("stream"))
        # 模拟首字延迟 + 逐字输出
        ttft = float(self.headers.get("X-Mock-TTFT", "0.30"))
        ntok = 40
        time.sleep(ttft)

        usage = {"prompt_tokens": 1200, "completion_tokens": ntok,
                 "total_tokens": 1220,
                 "prompt_tokens_details": {"cached_tokens": 900},
                 "completion_tokens_details": {"reasoning_tokens": 10},
                 "cost": 0,
                 "opencode": {"allowance": 0.0011, "list_cost": 0.0018,
                              "billing_source": "go"}}

        if not stream:
            body_out = json.dumps({
                "id": "chatcmpl-mock", "model": body.get("model", ""),
                "choices": [{"index": 0, "message": {"role": "assistant",
                                                     "content": "mock reply"},
                             "finish_reason": "stop"}],
                "usage": usage,
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body_out)))
            self.end_headers()
            self.wfile.write(body_out)
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        for i in range(ntok):
            d = json.dumps({"id": "chatcmpl-mock", "model": body.get("model", ""),
                            "choices": [{"index": 0,
                                         "delta": {"content": f"t{i} "}}]}).encode()
            pl = b"data: " + d + b"\n\n"
            self.wfile.write(b"%X\r\n%s\r\n" % (len(pl), pl))
            self.wfile.flush()
            time.sleep(0.005)
        fin = json.dumps({"id": "chatcmpl-mock", "choices": [],
                          "usage": usage}).encode()
        pl = b"data: " + fin + b"\n\n"
        self.wfile.write(b"%X\r\n%s\r\n" % (len(pl), pl))
        self.wfile.write(b"data: [DONE]\n\n" if False else b"")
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
    print(f"mock upstream on 127.0.0.1:{a.port}")
    srv.serve_forever()
