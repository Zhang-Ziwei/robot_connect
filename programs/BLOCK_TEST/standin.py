"""本地替身：PLC 的发送落在内存里，HTTP 落在本机端口。不连现场设备。"""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional

from plc_controller.common_plc import MemoryPlcClient

HTTP_PORT = 18200


class RecordingMemoryPlc(MemoryPlcClient):
    def __init__(self, config):
        super().__init__(config)
        self.writes: List[tuple] = []

    def write(self, point, value):
        self.writes.append((point, value))
        return super().write(point, value)


def memory_plc() -> RecordingMemoryPlc:
    return RecordingMemoryPlc({
        "enabled": True,
        "protocol": "memory",
        "points": {
            "flag": {"type": "INT", "access": "read", "initial": 7},
            "cmd": {"type": "BOOL", "access": "readwrite", "initial": False},
            "state": {"type": "INT", "access": "read", "initial": 3},
        },
    })


class SendLog:
    def __init__(self):
        self.events: List[Any] = []

    def add(self, name: str, *args):
        self.events.append((name, args))


class HttpProbe:
    received: List[Dict[str, Any]] = []
    _server: Optional[ThreadingHTTPServer] = None

    @classmethod
    def start(cls):
        if cls._server is not None:
            return
        handler = _Handler
        try:
            cls._server = ThreadingHTTPServer(("127.0.0.1", HTTP_PORT), handler)
        except OSError:
            return
        import threading
        threading.Thread(target=cls._server.serve_forever, daemon=True, name="block-test-http").start()

    @classmethod
    def clear(cls):
        cls.received = []


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw.decode() or "null")
        except json.JSONDecodeError:
            body = raw.decode(errors="replace")
        HttpProbe.received.append({"path": self.path, "body": body})
        payload = b'{"ok": true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, fmt, *args):
        return
