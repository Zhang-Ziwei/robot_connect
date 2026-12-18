"""一次对话回合的状态：谁在问、能不能改图、见过哪些事实、问过用户哪些题。"""

from __future__ import annotations

import json
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional

from flow_assistant.ledger import Ledger

#: 引导模式最多问 3 道，快速模式最多 1 道。再多说明提案该先给出来，不确定的值进待核对。
MAX_QUESTIONS = {"guide": 3, "fast": 1}
PING_SECONDS = 15.0


class Session:
    def __init__(
        self,
        session_id: str,
        cancel: threading.Event,
        emit: Callable[[Dict[str, Any]], None],
        token: str = "",
        edit: bool = False,
        answer_mode: str = "guide",
        project: str = "",
        flow_id: str = "",
        base_graph: Optional[Dict[str, Any]] = None,
        ask_timeout: float = 600.0,
        forced_tier: str = "",
    ):
        self.session_id = session_id
        self.cancel = cancel
        self.emit = emit
        self.token = token
        self.edit = edit                       # 本回合是否开放改图（已经过权限判断）
        self.answer_mode = "fast" if answer_mode == "fast" else "guide"
        self.project = project
        self.flow_id = flow_id
        self.base_graph = base_graph or {}
        self.working_graph = self.base_graph   # 最近一次通过检查的提案预览；没有提案时就是原图
        self.ask_timeout = ask_timeout
        self.forced_tier = forced_tier
        self.ledger = Ledger()
        self.ledger.record_graph(self.base_graph)
        self.questions: Dict[str, Dict[str, Any]] = {}
        self.asked = 0
        self.propose_attempts = 0
        self.last_proposal: Optional[Dict[str, Any]] = None
        self.dryrun_baseline: Dict[str, Any] = {}
        self.audit: Callable[[str], None] = lambda text: None
        # 评测和审计用的计数：第一次提交是否一次通过、被驳回的出处数、越权尝试数。
        self.stats: Dict[str, Any] = {"first_pass": None, "rejected_evidence": 0, "out_of_scope": 0}
        self._lock = threading.Lock()

    def emit_status(self, text: str) -> None:
        self.emit({"type": "status", "text": text})

    # ---- 向用户提选择题（阻塞） ---------------------------------------
    def ask(self, spec: Dict[str, Any]) -> str:
        """发出选择题，等用户回答。返回给模型的 JSON 文本。"""
        limit = MAX_QUESTIONS[self.answer_mode]
        if self.asked >= limit:
            return json.dumps({
                "answered": False,
                "reason": f"这一轮最多问 {limit} 道题，已经用完。请直接给出提案，不确定的值留给待核对清单。",
            }, ensure_ascii=False)
        question = str(spec.get("question") or "").strip()
        raw_options = [o for o in spec.get("options") or [] if isinstance(o, dict)]
        options = []
        for index, option in enumerate(raw_options[:4]):
            value = option.get("value", option.get("label", index))
            options.append({
                "value": value,
                "label": str(option.get("label") or value),
                "detail": str(option.get("detail") or ""),
                "recommended": bool(option.get("recommended")),
            })
        if not question:
            return json.dumps({"answered": False, "reason": "问题不能为空。"}, ensure_ascii=False)
        if len(options) < 2 and not spec.get("allow_other", True):
            return json.dumps({"answered": False, "reason": "选择题至少要有 2 个选项，或允许用户自己填。"}, ensure_ascii=False)
        qid = str(spec.get("id") or f"q{self.asked + 1}").strip() or f"q{self.asked + 1}"
        if qid in self.questions:
            qid = f"{qid}_{uuid.uuid4().hex[:4]}"
        waiter = threading.Event()
        with self._lock:
            self.questions[qid] = {"event": waiter, "answer": None, "options": options}
            self.asked += 1
        self.emit({
            "type": "question",
            "session_id": self.session_id,
            "id": qid,
            "question": question,
            "why": str(spec.get("why") or ""),
            "options": options,
            "allow_other": bool(spec.get("allow_other", True)),
            "multi": bool(spec.get("multi", False)),
        })
        deadline = time.monotonic() + self.ask_timeout
        next_ping = time.monotonic() + PING_SECONDS
        while True:
            if waiter.wait(0.2):
                break
            if self.cancel.is_set():
                return json.dumps({"answered": False, "reason": "用户取消了这一轮。"}, ensure_ascii=False)
            now = time.monotonic()
            if now >= deadline:
                self.emit({"type": "question_closed", "id": qid, "reason": "timeout"})
                return json.dumps({
                    "answered": False,
                    "reason": "用户长时间没有回答。请直接给出提案，不确定的值留给待核对清单。",
                }, ensure_ascii=False)
            if now >= next_ping:
                self.emit({"type": "ping"})
                next_ping = now + PING_SECONDS
        record = self.questions[qid]["answer"] or {}
        return json.dumps({
            "answered": True,
            "question_id": qid,
            "value": record.get("value"),
            "label": record.get("label", ""),
            "text": record.get("text", ""),
        }, ensure_ascii=False)

    def answer(self, question_id: str, value: Any, text: str = "", token: str = "") -> Dict[str, Any]:
        """浏览器交来的回答。只接受开启这一轮的同一个登录令牌。"""
        if token != self.token:
            return {"success": False, "message": "这不是你开启的对话。"}
        with self._lock:
            record = self.questions.get(str(question_id))
            if record is None:
                return {"success": False, "message": "没有这道题，可能已经过期。"}
            if record["event"].is_set():
                return {"success": False, "message": "这道题已经回答过了。"}
            label = ""
            for option in record["options"]:
                if option["value"] == value or str(option["value"]) == str(value):
                    label = option["label"]
                    value = option["value"]
                    break
            record["answer"] = {"value": value, "label": label, "text": str(text or "")}
            self.ledger.record_answer(str(question_id), value, label, str(text or ""))
            record["event"].set()
        return {"success": True}
