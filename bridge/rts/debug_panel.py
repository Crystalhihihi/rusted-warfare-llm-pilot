from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable


class DebugPanel:
    def __init__(self, summary: Callable[[], dict[str, Any]], host: str = "127.0.0.1", port: int = 8322) -> None:
        self.summary = summary
        self.host = host
        self.port = port
        self.server: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        if self.server is not None:
            return
        summary = self.summary

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/api/summary":
                    self._send(200, json.dumps(summary(), ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
                    return
                if self.path == "/":
                    body = b"<!doctype html><meta charset='utf-8'><title>RTS debug</title><main><h1>Rebuilt RTS debug</h1><p>Internal verification only.</p><pre id='state'>loading</pre><script>async function refresh(){const r=await fetch('/api/summary');document.getElementById('state').textContent=JSON.stringify(await r.json(),null,2)}refresh();setInterval(refresh,2000)</script></main>"
                    self._send(200, body, "text/html; charset=utf-8")
                    return
                self._send(404, b"not found", "text/plain; charset=utf-8")

            def _send(self, status: int, body: bytes, content_type: str) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:
                return

        self.server = ThreadingHTTPServer((self.host, self.port), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True, name="rts-debug-panel")
        self.thread.start()

    def stop(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
        if self.thread is not None:
            self.thread.join(timeout=2)
            self.thread = None
