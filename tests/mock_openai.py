"""Локальный мок OpenAI API для тестов: настоящий клиент openai ходит на 127.0.0.1."""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, List, Optional


class MockOpenAI:
    """
    handler(path, body) -> (status, payload_dict) или None (стандартный успешный ответ).
    Все запросы сохраняются в .requests как (path, body).
    """

    def __init__(self, handler: Optional[Callable] = None, reply: str = "Ответ [1].",
                 finish_reason: str = "stop", dim: int = 8):
        self.handler = handler
        self.reply = reply
        self.finish_reason = finish_reason
        self.dim = dim
        self.requests: List[tuple] = []
        mock = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):  # тишина в выводе pytest
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                mock.requests.append((self.path, body))
                res = mock.handler(self.path, body) if mock.handler else None
                if res is None:
                    res = (200, mock._default(self.path, body))
                status, payload = res
                data = json.dumps(payload).encode()
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def _default(self, path: str, body: dict) -> dict:
        if path.endswith("/embeddings"):
            inp = body["input"] if isinstance(body["input"], list) else [body["input"]]
            return {"object": "list", "model": body["model"], "usage": {"prompt_tokens": 1, "total_tokens": 1},
                    "data": [{"object": "embedding", "index": i,
                              "embedding": [float((hash(t) >> k) % 7 + 1) for k in range(self.dim)]}
                             for i, t in enumerate(inp)]}
        return {"id": "c1", "object": "chat.completion", "created": int(time.time()), "model": body.get("model"),
                "choices": [{"index": 0, "finish_reason": self.finish_reason,
                             "message": {"role": "assistant", "content": self.reply}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}

    def chat_requests(self) -> List[dict]:
        return [b for p, b in self.requests if p.endswith("/chat/completions")]

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


def error(status: int, message: str, code: Optional[str] = None, param: Optional[str] = None,
          type_: str = "invalid_request_error"):
    return status, {"error": {"message": message, "type": type_, "code": code, "param": param}}
