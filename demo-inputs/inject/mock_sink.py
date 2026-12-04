#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""零依赖接收端: 承接 inject.py / web_injector.html 的 POST /api/ingest,
打印 payload 并追加写入 received_log.jsonl, 便于后端未就绪时演示/联调注入链路。
默认监听 127.0.0.1:8000。

用法:
    python mock_sink.py            # 默认端口 8000
    python mock_sink.py --port 9000
"""
import argparse, json, pathlib, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOG = pathlib.Path(__file__).resolve().parents[1] / "received_log.jsonl"


class Handler(BaseHTTPRequestHandler):
    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        self.send_response(200)
        self._cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.end_headers()
        self.wfile.write(b'{"status":"ok","service":"mock_sink"}')

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(n).decode("utf-8", "ignore")
        try:
            payload = json.loads(body)
        except Exception:
            payload = {"raw": body}
        rec = {"path": self.path, "received_ms": int(time.time() * 1000), "payload": payload}
        with LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        print("---- 收到一条 ----")
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        self.send_response(200)
        self._cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.end_headers()
        self.wfile.write(b'{"accepted": true}')

    def log_message(self, fmt, *args):
        pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8000)
    args = ap.parse_args()
    print("mock_sink listening on http://127.0.0.1:%d  (log -> %s)" % (args.port, LOG))
    ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
