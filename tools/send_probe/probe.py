#!/usr/bin/env python3
"""本机接收端。只接收发到 18200 的报文，并把收到的内容打出来。

各功能块用自己的协议来连，不在这里代为抄送：

    HTTP        POST http://127.0.0.1:18200/hook
    WebSocket   ws://127.0.0.1:18200/     机器人 rosbridge
    MQTT        127.0.0.1:18200           检定系统
    S7          127.0.0.1:18200           PLC

启动：

    python3 tools/send_probe/probe.py

浏览器打开 http://127.0.0.1:18200/ ，终端里也会打印同一条。
演练不向这里发送。
"""

from __future__ import annotations

import base64
import errno
import hashlib
import json
import socket
import struct
from datetime import datetime
from threading import Lock, Thread
from typing import List

HOST = "0.0.0.0"
PORT = 18200
_LOCK = Lock()
_EVENTS: List[dict] = []
_SKIP = {"/", "/events", "/clear", "/favicon.ico"}


def _add(method: str, path: str, body):
    item = {
        "time": datetime.now().strftime("%H:%M:%S"),
        "method": method,
        "path": path,
        "body": body,
    }
    with _LOCK:
        _EVENTS.insert(0, item)
        del _EVENTS[100:]
    print(
        f"{item['time']} {method} {path} {json.dumps(body, ensure_ascii=False)}",
        flush=True,
    )


def _list():
    with _LOCK:
        return list(_EVENTS)


def _clear():
    with _LOCK:
        _EVENTS.clear()


_PAGE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>发送接收端</title>
<style>
  body { font-family: "Noto Sans CJK SC", sans-serif; margin: 24px; color: #1c2430; }
  h1 { font-size: 22px; margin-bottom: 4px; }
  p { color: #5c6b7a; }
  button { padding: 6px 12px; }
  .card { border: 1px solid #d5dde6; border-radius: 8px; padding: 12px 14px; margin: 10px 0; }
  .meta { color: #1f4e79; font-weight: 700; }
  pre { white-space: pre-wrap; word-break: break-all; margin: 8px 0 0; }
  .empty { color: #5c6b7a; }
</style>
</head>
<body>
<h1>发送接收端</h1>
<p>这里只显示真正发到本端口的报文。HTTP、WebSocket、MQTT、S7 各自用自己的协议连 <b>127.0.0.1:18200</b>。演练不会发到这里。</p>
<button id="clear" type="button">清空</button>
<div id="list"></div>
<script>
function draw(items) {
  var box = document.getElementById("list");
  if (!items.length) {
    box.innerHTML = '<p class="empty">还没有收到。流程开始后，各协议发到 127.0.0.1:18200 的内容会出现在这里。演练不会发到这里。</p>';
    return;
  }
  box.innerHTML = items.map(function (item) {
    var body = item.body;
    var text = (body === null || body === undefined) ? "" : (typeof body === "string" ? body : JSON.stringify(body, null, 2));
    return '<div class="card"><div class="meta">' + item.time + '  ' + item.method + '  ' + item.path +
      '</div><pre>' + text.replace(/[&<>]/g, function (ch) {
        return {"&": "&amp;", "<": "&lt;", ">": "&gt;"}[ch];
      }) + '</pre></div>';
  }).join("");
}
function load() {
  fetch("/events").then(function (r) { return r.json(); }).then(function (items) {
    var next = JSON.stringify(items);
    if (next === load.last) return;
    load.last = next;
    draw(items);
  });
}
load.last = "";
document.getElementById("clear").onclick = function () {
  fetch("/clear", {method: "POST"}).then(load);
};
load();
setInterval(load, 1000);
</script>
</body>
</html>
"""


_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_HTTP_VERBS = (b"GET ", b"POST ", b"PUT ", b"HEAD ", b"OPTIONS ", b"DELETE ", b"PATCH ")


def _read_exact(conn: socket.socket, size: int) -> bytes:
    buf = b""
    while len(buf) < size:
        chunk = conn.recv(size - len(buf))
        if not chunk:
            raise ConnectionError("连接已关闭")
        buf += chunk
    return buf


def _http_response(status: str, body: bytes, content_type: str, extra: str = "") -> bytes:
    return (
        f"HTTP/1.1 {status}\r\n"
        f"Content-Type: {content_type}\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n"
        f"{extra}\r\n"
    ).encode() + body


def _show(kind: str, summary: str, body):
    _add(kind, summary, body)


def _serve_http(conn: socket.socket, initial: bytes) -> None:
    data = initial
    while b"\r\n\r\n" not in data:
        chunk = conn.recv(4096)
        if not chunk:
            return
        data += chunk
    head, rest = data.split(b"\r\n\r\n", 1)
    lines = head.decode("iso-8859-1").split("\r\n")
    request = lines[0]
    method, path, _proto = (request.split(" ", 2) + ["", ""])[:3]
    headers = {}
    for line in lines[1:]:
        if ":" in line:
            key, value = line.split(":", 1)
            headers[key.strip().lower()] = value.strip()
    length = int(headers.get("content-length") or 0)
    while len(rest) < length:
        chunk = conn.recv(length - len(rest))
        if not chunk:
            break
        rest += chunk
    raw = rest[:length]
    try:
        body = json.loads(raw.decode()) if raw else None
    except (UnicodeDecodeError, json.JSONDecodeError):
        body = raw.decode(errors="replace") if raw else None

    upgrade = headers.get("upgrade", "").lower()
    if method == "GET" and upgrade == "websocket":
        _accept_websocket(conn, path, headers)
        return
    route = path.split("?", 1)[0]
    if method == "GET" and route == "/events":
        payload = json.dumps(_list(), ensure_ascii=False).encode()
        conn.sendall(_http_response("200 OK", payload, "application/json; charset=utf-8"))
        return
    if method == "GET" and route == "/":
        conn.sendall(_http_response("200 OK", _PAGE.encode(), "text/html; charset=utf-8"))
        return
    if method == "POST" and route == "/clear":
        _clear()
        conn.sendall(_http_response("200 OK", b'{"ok": true}', "application/json"))
        return
    if route not in _SKIP:
        _show("HTTP", f"{method} {route}", body)
    conn.sendall(_http_response("200 OK", b'{"ok": true}', "application/json"))


def _accept_websocket(conn: socket.socket, path: str, headers: dict) -> None:
    key = headers.get("sec-websocket-key", "")
    accept = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode()).digest()).decode()
    offered = [item.strip() for item in headers.get("sec-websocket-protocol", "").split(",") if item.strip()]
    chosen = "rosbridge_v2" if "rosbridge_v2" in offered else (offered[0] if offered else "")
    lines = [
        "HTTP/1.1 101 Switching Protocols",
        "Upgrade: websocket",
        "Connection: Upgrade",
        f"Sec-WebSocket-Accept: {accept}",
    ]
    if chosen:
        lines.append(f"Sec-WebSocket-Protocol: {chosen}")
    conn.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
    _show("WebSocket", f"已连接 {path} {chosen}".strip(), None)
    while True:
        opcode, payload = _read_ws_frame(conn)
        if opcode == 8:
            return
        if opcode == 9:
            conn.sendall(_ws_frame(10, payload))
            continue
        if opcode == 1:
            text = payload.decode(errors="replace")
            try:
                message = json.loads(text)
            except json.JSONDecodeError:
                message = text
            _show("WebSocket", "收到", message)
            _ack_rosbridge(conn, message)
        elif opcode == 2:
            _show("WebSocket", "收到二进制", payload.hex())


def _read_ws_frame(conn: socket.socket):
    first, second = _read_exact(conn, 2)
    opcode = first & 0x0F
    masked = bool(second & 0x80)
    length = second & 0x7F
    if length == 126:
        length = int.from_bytes(_read_exact(conn, 2), "big")
    elif length == 127:
        length = int.from_bytes(_read_exact(conn, 8), "big")
    mask = _read_exact(conn, 4) if masked else b""
    data = _read_exact(conn, length) if length else b""
    if mask:
        data = bytes(byte ^ mask[index % 4] for index, byte in enumerate(data))
    return opcode, data


def _ws_frame(opcode: int, payload: bytes) -> bytes:
    header = bytearray([0x80 | opcode])
    size = len(payload)
    if size < 126:
        header.append(size)
    elif size < 65536:
        header.append(126)
        header.extend(size.to_bytes(2, "big"))
    else:
        header.append(127)
        header.extend(size.to_bytes(8, "big"))
    return bytes(header) + payload


def _ack_rosbridge(conn: socket.socket, message) -> None:
    """只回握手所需的成功应答，好让对端把这一帧真正发完。页面上打的是收到的原文。"""
    if not isinstance(message, dict):
        return
    op = message.get("op")
    if op == "call_service":
        reply = {
            "op": "service_response",
            "id": message.get("id", ""),
            "service": message.get("service", ""),
            "result": True,
            "values": {},
        }
        conn.sendall(_ws_frame(1, json.dumps(reply).encode()))
    elif op == "subscribe":
        return


def _mqtt_utf8(body: bytes, index: int):
    """读 MQTT 的「2 字节长度 + UTF-8」。解不出时返回 None。"""
    if index + 2 > len(body):
        return None, index
    size = int.from_bytes(body[index:index + 2], "big")
    index += 2
    if size < 0 or index + size > len(body):
        return None, index
    return body[index:index + size].decode("utf-8", errors="replace"), index + size


def _mqtt_topics(body: bytes):
    """SUBSCRIBE 正文：报文号、若干「主题 + QoS」。"""
    topics = []
    index = 2 if len(body) >= 2 else 0
    while index < len(body):
        topic, index = _mqtt_utf8(body, index)
        if topic is None or index >= len(body):
            break
        qos = body[index]
        index += 1
        topics.append(f"{topic} (qos {qos})")
    return topics


def _mqtt_connect(body: bytes):
    """CONNECT 正文解成协议、保活、客户端号、用户名。密码只标明已携带，不显示内容。"""
    name, index = _mqtt_utf8(body, 0)
    if name is None or index + 4 > len(body):
        return _mqtt_readable(body)
    level = body[index]
    flags = body[index + 1]
    keepalive = int.from_bytes(body[index + 2:index + 4], "big")
    index += 4
    client_id, index = _mqtt_utf8(body, index)
    shown = {
        "protocol": name,
        "version": level,
        "keepalive": keepalive,
        "clean_session": bool(flags & 0x02),
        "client_id": client_id or "",
    }
    if flags & 0x04:
        will_topic, index = _mqtt_utf8(body, index)
        will_msg, index = _mqtt_utf8(body, index)
        shown["will_topic"] = will_topic or ""
        shown["will"] = will_msg or ""
    if flags & 0x80:
        username, index = _mqtt_utf8(body, index)
        shown["username"] = username or ""
    if flags & 0x40:
        _password, index = _mqtt_utf8(body, index)
        shown["password"] = "已携带"
    return shown


def _mqtt_readable(body: bytes):
    """从报文里抽出能读的 UTF-8 字符串。没有字符串时才保留十六进制。"""
    texts = []
    index = 0
    while index + 2 <= len(body):
        text, next_index = _mqtt_utf8(body, index)
        if text is None or next_index <= index:
            index += 1
            continue
        if text:
            texts.append(text)
        index = next_index
    if len(texts) == 1:
        return texts[0]
    if texts:
        return texts
    return body.hex()


def _serve_mqtt(conn: socket.socket) -> None:
    conn.settimeout(None)
    while True:
        try:
            header = conn.recv(1)
        except socket.timeout:
            return
        if not header:
            return
        kind = header[0]
        length, = _read_varint(conn)
        body = _read_exact(conn, length) if length else b""
        if kind == 0x10:
            _show("MQTT", "CONNECT", _mqtt_connect(body))
            conn.sendall(b"\x20\x02\x00\x00")
        elif kind & 0xF0 == 0x30:
            topic_len = int.from_bytes(body[:2], "big") if len(body) >= 2 else 0
            topic = body[2:2 + topic_len].decode(errors="replace")
            payload = body[2 + topic_len:]
            if kind & 0x06:
                payload = payload[2:]
            text = payload.decode(errors="replace")
            try:
                shown = json.loads(text) if text else text
            except json.JSONDecodeError:
                shown = text
            _show("MQTT", f"PUBLISH {topic}", shown)
            if kind & 0x06 == 0x02 and len(body) >= 2 + topic_len + 2:
                packet_id = body[2 + topic_len:4 + topic_len]
                conn.sendall(b"\x40\x02" + packet_id)
        elif kind == 0x82:
            topics = _mqtt_topics(body)
            # 每个主题一个成功码。只回一个码时，客户端会以为没订上并反复重发。
            codes = bytes([0] * max(1, len(topics)))
            packet_id = body[:2] if len(body) >= 2 else b"\x00\x01"
            conn.sendall(bytes([0x90, 2 + len(codes)]) + packet_id + codes)
            _show("MQTT", "SUBSCRIBE", topics[0] if len(topics) == 1 else (topics or _mqtt_readable(body)))
        elif kind == 0xC0:
            conn.sendall(b"\xD0\x00")
        elif kind == 0xE0:
            return
        else:
            _show("MQTT", f"0x{kind:02x}", _mqtt_readable(body))


def _read_varint(conn: socket.socket):
    value = 0
    shift = 0
    for _ in range(4):
        byte = _read_exact(conn, 1)[0]
        value += (byte & 0x7F) << shift
        if not byte & 0x80:
            return (value,)
        shift += 7
    raise ValueError("MQTT 剩余长度不完整")


def _serve_binary(conn: socket.socket, initial: bytes) -> None:
    """S7 等二进制协议：打印收到的每一段，并完成连接握手，后续读写请求也能发出来。"""
    data = initial
    while True:
        if len(data) < 4:
            chunk = conn.recv(4096)
            if not chunk:
                return
            data += chunk
            continue
        if data[0] != 3:
            _show("二进制", f"{len(data)} 字节", data.hex())
            chunk = conn.recv(4096)
            if not chunk:
                return
            data = chunk
            continue
        total = int.from_bytes(data[2:4], "big")
        while len(data) < total:
            chunk = conn.recv(total - len(data))
            if not chunk:
                return
            data += chunk
        packet, data = data[:total], data[total:]
        _show("S7", f"{total} 字节", packet.hex())
        reply = _s7_reply(packet)
        if reply:
            conn.sendall(reply)


def _s7_reply(packet: bytes):
    if len(packet) < 6 or packet[0] != 3:
        return None
    if packet[5] == 0xE0:
        reply = bytearray(packet)
        reply[5] = 0xD0
        src = bytes(reply[8:10])
        reply[6:8] = src or b"\x00\x01"
        reply[8:10] = b"\x00\x01"
        return bytes(reply)
    if b"\x32\x01" not in packet:
        return None
    index = packet.find(b"\x32\x01")
    ref = packet[index + 4:index + 6]
    if b"\xf0\x00" in packet:
        ack = b"\x32\x03" + b"\x00\x00" + ref + b"\x00\x08\x00\x00\x00\x00\xf0\x00\x00\x01\x00\x01\x00\xf0"
        cotp = b"\x02\xf0\x80" + ack
        return b"\x03\x00" + struct.pack(">H", 4 + len(cotp)) + cotp
    ack = b"\x32\x03" + b"\x00\x00" + ref + b"\x00\x02\x00\x01\x00\x00\x04\x01\x00"
    cotp = b"\x02\xf0\x80" + ack
    return b"\x03\x00" + struct.pack(">H", 4 + len(cotp)) + cotp


def _serve(conn: socket.socket) -> None:
    try:
        conn.settimeout(60)
        peek = conn.recv(8, socket.MSG_PEEK)
        if not peek:
            return
        if peek.startswith(_HTTP_VERBS):
            _serve_http(conn, b"")
            return
        if peek[0] == 0x10:
            _serve_mqtt(conn)
            return
        first = conn.recv(4096)
        _serve_binary(conn, first)
    except (ConnectionError, socket.timeout, ValueError, OSError):
        return
    finally:
        try:
            conn.close()
        except OSError:
            pass


def _serve_http_from_peek(conn: socket.socket) -> None:
    # HTTP 头还在套接字里，_serve_http 自己再读。
    _serve_http(conn, b"")


def main():
    try:
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind((HOST, PORT))
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE:
            print(
                "18200 端口已被占用。接收端如果已经打开，浏览器直接访问 "
                "http://127.0.0.1:18200/ ，不要再启动一次。",
                flush=True,
            )
            return
        raise
    server.listen(32)
    print("发送接收端已打开: http://127.0.0.1:18200/", flush=True)
    print("接收 HTTP、WebSocket、MQTT、S7。收到的内容会打印在这里，并显示在网页上。", flush=True)
    print("演练不会发到这里。", flush=True)
    while True:
        conn, _addr = server.accept()
        Thread(target=_serve, args=(conn,), daemon=True).start()


if __name__ == "__main__":
    main()
