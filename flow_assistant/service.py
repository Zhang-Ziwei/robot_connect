"""独立的助手进程。编辑器把请求转过来，浏览器不直接连这里。"""

from __future__ import annotations

import json
import sys
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict
from urllib.parse import urlparse

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from infrastructure.error_logger import get_error_logger

from flow_assistant.compact import compact_graph
from flow_assistant.config import api_key_from, load_assistant_config, public_status
from flow_assistant.loop import Cancelled, MinimalLoop
from flow_assistant.runtime import (
    EDIT_PROMPT_VERSION, EDIT_SYSTEM_PROMPT, FAST_PROMPT, GUIDE_PROMPT, SYSTEM_PROMPT,
)
from flow_assistant.sdk_agents import AgentsSdkRuntime
from flow_assistant.sdk_pydantic import PydanticAiRuntime
from flow_assistant.session import Session
from flow_assistant.tools import EditorClient, ToolBox

logger = get_error_logger()
_LOG = "ASSISTANT"

_sessions: Dict[str, Session] = {}
_sessions_lock = threading.Lock()
_budget_lock = threading.Lock()
_budget_day = ""
_budget_used = 0


def make_runtime(cfg: Dict[str, Any]):
    key = api_key_from(cfg)
    provider = str(cfg.get("provider") or "openai")
    args = (
        str(cfg.get("base_url") or ""),
        key,
        str(cfg.get("model") or ""),
        float(cfg.get("request_timeout_seconds") or 120),
    )
    name = str(cfg.get("runtime") or "minimal")
    if name == "agents_sdk":
        return AgentsSdkRuntime(*args)
    if name == "pydantic_ai":
        return PydanticAiRuntime(*args)
    return MinimalLoop(*args, provider=provider, routing=cfg.get("routing") or {})


def _charge(cfg: Dict[str, Any], amount: int) -> bool:
    global _budget_day, _budget_used
    from datetime import date
    today = date.today().isoformat()
    limit = int(cfg.get("daily_token_budget") or 0)
    with _budget_lock:
        if today != _budget_day:
            _budget_day = today
            _budget_used = 0
        if limit and _budget_used + amount > limit:
            return False
        _budget_used += max(0, amount)
    return True


HISTORY_TURNS = 12   # 条消息，即最近 6 轮问答
HISTORY_CLIP = 1500


def _history(body: Dict[str, Any]) -> list:
    """前几轮对话。每条截短，只留用户和助手的文字，不带工具结果和旧的图。"""
    out = []
    for item in (body.get("history") or [])[-HISTORY_TURNS:]:
        if not isinstance(item, dict) or item.get("role") not in ("user", "assistant"):
            continue
        text = str(item.get("content") or "").strip()
        if text:
            out.append({"role": item["role"], "content": text[:HISTORY_CLIP]})
    return out


def _build_messages(body: Dict[str, Any], edit: bool = False) -> list:
    mode = "fast" if body.get("mode") == "fast" else "guide"
    graph_text = compact_graph(body.get("graph") or {})
    error = str(body.get("recent_error") or "").strip()
    question = str(body.get("message") or "").strip()
    selected = str(body.get("selected_node_id") or "").strip()
    user = [
        f"项目: {body.get('project') or ''}",
        f"流程: {body.get('flow_id') or ''}",
        f"模式: {GUIDE_PROMPT if mode == 'guide' else FAST_PROMPT}",
    ]
    if edit:
        user.append(
            "这一轮可以改图。"
            + ("选择题最多问 3 道。" if mode == "guide" else "选择题最多问 1 道，能不问就不问。")
        )
    if selected:
        user.append(f"当前选中的功能块: {selected}")
    if error:
        user.append("最近一次校验或演练的原文:\n" + error)
    user.append("当前图:\n" + graph_text)
    user.append("问题: " + question)
    return [
        {"role": "system", "content": EDIT_SYSTEM_PROMPT if edit else SYSTEM_PROMPT},
        *_history(body),
        {"role": "user", "content": "\n\n".join(user)},
    ]


class AssistantHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _json(self, payload: Dict[str, Any], status: int = 200) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _read_body(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError:
            return {}
        return data if isinstance(data, dict) else {}

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/health":
            cfg = load_assistant_config()
            self._json(public_status(cfg, True))
            return
        self._json({"success": False, "message": "没有这个地址"}, 404)

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        body = self._read_body()
        if path == "/cancel":
            session_id = str(body.get("session_id") or "")
            with _sessions_lock:
                found = _sessions.get(session_id)
            if found is not None:
                found.cancel.set()
            self._json({"success": True, "cancelled": found is not None})
            return
        if path == "/answer":
            with _sessions_lock:
                found = _sessions.get(str(body.get("session_id") or ""))
            if found is None:
                self._json({"success": False, "message": "这一轮已经结束，回答没有用上。"})
                return
            self._json(found.answer(
                str(body.get("question_id") or ""),
                body.get("value"),
                str(body.get("text") or ""),
                self.headers.get("X-Auth-Token") or "",
            ))
            return
        if path != "/chat":
            self._json({"success": False, "message": "没有这个地址"}, 404)
            return
        self._chat(body)

    def _chat(self, body: Dict[str, Any]) -> None:
        cfg = load_assistant_config()
        if not cfg.get("enabled"):
            self._json({"success": False, "message": "助手没启用。维护者要在 infrastructure/assistant_config.json 里打开。"}, 404)
            return
        runtime = make_runtime(cfg)
        if not runtime.available():
            self._json({"success": False, "message": runtime.describe()}, 503)
            return
        estimate = len(json.dumps(body, ensure_ascii=False)) // 2
        if not _charge(cfg, estimate):
            self._json({"success": False, "message": "今天的助手额度已经用完。"}, 429)
            return

        token = self.headers.get("X-Auth-Token") or ""
        client = EditorClient(str(cfg.get("editor_base_url") or "http://127.0.0.1:8099"), token)
        try:
            client.refresh_identity()
        except Exception as exc:  # noqa: BLE001
            logger.warning(_LOG, f"读取登录身份失败: {exc}")
        edit = body.get("intent") == "edit"
        if edit and not client.allowed("edit_flow"):
            self._json({"success": False, "message": "当前身份没有改图权限，请用解释模式，或换有编辑权限的账号。"}, 403)
            return

        session_id = uuid.uuid4().hex
        cancel = threading.Event()
        write_lock = threading.Lock()
        session = Session(
            session_id=session_id,
            cancel=cancel,
            emit=lambda payload: None,
            token=token,
            edit=edit,
            answer_mode="fast" if body.get("mode") == "fast" else "guide",
            project=str(body.get("project") or ""),
            flow_id=str(body.get("flow_id") or ""),
            base_graph=body.get("graph") if isinstance(body.get("graph"), dict) else {},
            ask_timeout=float(cfg.get("ask_timeout_seconds") or 600),
            forced_tier=str(cfg.get("edit_tier") or "") if edit else "",
        )
        who = client.role or "anonymous"
        user_text = str(body.get("message") or "")
        session.ledger.record_user_text(user_text)
        for item in _history(body):
            if item["role"] == "user":
                session.ledger.record_user_text(item["content"])
        session.audit = lambda text: logger.info(_LOG, f"会话 {session_id} {text}")
        with _sessions_lock:
            _sessions[session_id] = session
        toolbox = ToolBox(client, session)
        logger.info(
            _LOG,
            f"会话 {session_id} 身份={who} 模型={cfg.get('model')} 运行时={runtime.name} "
            f"模式={'改图 提示词=' + EDIT_PROMPT_VERSION if edit else '解释'} 问题={user_text[:200]}",
        )

        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        def emit(payload: Dict[str, Any]) -> None:
            line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
            with write_lock:
                try:
                    self.wfile.write(line)
                    self.wfile.flush()
                except OSError:
                    cancel.set()   # 浏览器断开了：别让阻塞中的提问和模型调用白等

        session.emit = emit
        timed_out = threading.Event()
        limit = float(cfg.get("edit_turn_timeout_seconds") or 0) if edit else 0
        timer = None
        if limit > 0:
            def _expire() -> None:
                timed_out.set()
                cancel.set()
            timer = threading.Timer(limit, _expire)
            timer.daemon = True
            timer.start()

        emit({"type": "session", "session_id": session_id})
        try:
            answer = runtime.reply(
                _build_messages(body, edit),
                toolbox,
                cancel,
                lambda text: emit({"type": "delta", "text": text}),
                on_status=lambda text: emit({"type": "status", "text": text}),
            )
            logger.info(
                _LOG,
                f"会话 {session_id} 实际模型={getattr(runtime, 'last_model', '')} "
                f"档={getattr(runtime, 'last_tier', '') or '固定'}",
            )
            _charge(cfg, len(answer) // 2)
            emit({"type": "status", "text": ""})
            emit({"type": "done", "text": answer, "proposed": session.last_proposal is not None})
        except Cancelled:
            emit({"type": "status", "text": ""})
            if timed_out.is_set():
                emit({"type": "error", "message": f"这一轮超过 {int(limit // 60)} 分钟，已经停止。可以把要求拆小一点再试。"})
            else:
                emit({"type": "done", "text": "", "cancelled": True})
        except Exception as exc:  # noqa: BLE001
            logger.error(_LOG, f"会话 {session_id} 失败: {exc}")
            emit({"type": "status", "text": ""})
            emit({"type": "error", "message": str(exc)})
        finally:
            if timer is not None:
                timer.cancel()
            cancel.set()   # 让还在等回答的线程退出
            with _sessions_lock:
                _sessions.pop(session_id, None)


def serve(host: str, port: int) -> None:
    server = ThreadingHTTPServer((host, port), AssistantHandler)
    print(f"流程图助手运行在: http://{host}:{port}/  （由编辑器转发，浏览器不直接连接）")
    server.serve_forever()


def main() -> None:
    cfg = load_assistant_config()
    host = str(cfg.get("listen_host") or "127.0.0.1")
    port = int(cfg.get("listen_port") or 8100)
    serve(host, port)
