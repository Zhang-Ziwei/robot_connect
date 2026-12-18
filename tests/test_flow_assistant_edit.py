"""P2 改图：出处核验、提案检查流水线、阻塞式选择题，以及整条链路（假模型 + 假编辑器 + 真助手服务）。"""

from __future__ import annotations

import copy
import json
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from flow_assistant import service
from flow_assistant.ledger import Ledger, safe_eval
from flow_assistant.loop import MinimalLoop
from flow_assistant.proposals import build_proposal
from flow_assistant.session import Session
from flow_assistant.tools import ToolBox
from tests.test_flow_assistant_sdk import _response, _sse, _text_round

GRAPH = {
    "start": "a",
    "nodes": [
        {"id": "a", "type": "plc_wait", "label": "等开门", "x": 80, "y": 80,
         "params": {"device": "plc1", "point": "open_state", "value": 1, "timeout": 30, "poll": 0.5}},
        {"id": "b", "type": "delay", "label": "稍等", "x": 80, "y": 200, "params": {"seconds": 5}},
    ],
    "edges": [{"id": "e1", "source": "a", "target": "b", "when": "default"}],
}


# --------------------------------------------------------------------- 出处核验
def _ledger():
    ledger = Ledger()
    ledger.record_context({"poses": ["home", "dock"], "plc_points": ["open_state"], "plc_devices": ["plc1"]})
    ledger.record_graph(GRAPH)
    ledger.record_user_text("把等开门的超时改成 90 秒，轮询 5 秒一次")
    ledger.record_answer("q1", 1440, "1440 次", "")
    return ledger


def test_config_evidence_only_covers_names_seen_in_this_session():
    ledger = _ledger()
    assert ledger.verify({"kind": "existing_config"}, "pose", "home")[0]
    assert ledger.verify({"kind": "existing_config"}, "point", "open_state")[0]
    assert ledger.verify({"kind": "existing_config"}, "device", "plc1")[0]
    assert not ledger.verify({"kind": "existing_config"}, "point", "close_state")[0]
    assert not ledger.verify({"kind": "existing_config"}, "timeout", "90")[0]


def test_flow_evidence_must_match_the_graph():
    ledger = _ledger()
    assert ledger.verify({"kind": "existing_flow", "ref": "a.timeout"}, "timeout", 30)[0]
    assert ledger.verify({"kind": "existing_flow", "ref": "a.timeout"}, "timeout", "30")[0]
    assert not ledger.verify({"kind": "existing_flow", "ref": "a.timeout"}, "timeout", 31)[0]
    assert not ledger.verify({"kind": "existing_flow", "ref": "zz.timeout"}, "timeout", 30)[0]


def test_user_message_needs_a_real_quote_that_contains_the_value():
    ledger = _ledger()
    good = {"kind": "user_message", "quote": "超时改成 90 秒"}
    assert ledger.verify(good, "timeout", 90)[0]
    assert ledger.verify({"kind": "user_message", "quote": "超时改成90秒"}, "timeout", 90)[0]   # 空白不敏感
    assert not ledger.verify({"kind": "user_message", "quote": "超时改成 120 秒"}, "timeout", 120)[0]  # 原话里没有
    assert not ledger.verify(good, "timeout", 120)[0]                                         # quote 里没有这个值
    assert not ledger.verify({"kind": "user_message"}, "timeout", 90)[0]


def test_user_answer_only_counts_questions_that_were_asked():
    ledger = _ledger()
    assert ledger.verify({"kind": "user_answer", "ref": "q1"}, "count", 1440)[0]
    assert not ledger.verify({"kind": "user_answer", "ref": "q1"}, "count", 5)[0]
    assert not ledger.verify({"kind": "user_answer", "ref": "q9"}, "count", 1440)[0]


def test_derived_values_need_verified_inputs_and_the_right_arithmetic():
    ledger = _ledger()
    pool = {
        "e1": {"id": "e1", "kind": "user_message", "quote": "轮询 5 秒一次", "value": 5},
        "e2": {"id": "e2", "kind": "user_message", "quote": "超时改成 90 秒", "value": 90},
        "bad": {"id": "bad", "kind": "user_message", "quote": "我没说过", "value": 7},
    }
    ok, _ = ledger.verify({"kind": "derived", "from": ["e1", "e2"], "formula": "e2/e1"}, "count", 18, pool)
    assert ok
    assert not ledger.verify({"kind": "derived", "from": ["e1", "e2"], "formula": "e2/e1"}, "count", 19, pool)[0]
    assert not ledger.verify({"kind": "derived", "from": ["bad"], "formula": "bad*2"}, "count", 14, pool)[0]
    assert not ledger.verify({"kind": "derived", "from": ["e1"], "formula": "e1*2"}, "count", 10, {})[0]


def test_safe_eval_refuses_anything_but_arithmetic():
    assert safe_eval("a*3600/b", {"a": 2, "b": 5}) == 1440
    assert safe_eval("__import__('os')", {}) is None
    assert safe_eval("a.real", {"a": 1}) is None
    assert safe_eval("1/0", {}) is None
    assert safe_eval("2**9999999", {}) is None


# --------------------------------------------------------------------- 提案流水线
class _Checks:
    def __init__(self, validate=None, dry=None):
        self._validate = validate or (lambda graph: [])
        self._dry = dry
        self.dry_calls = 0

    def validate(self, graph):
        return self._validate(graph)

    def can_dryrun(self):
        return self._dry is not None

    def dryrun(self, graph):
        self.dry_calls += 1
        return self._dry(graph)


class _Box:
    def __init__(self, checks):
        self.checks = checks


def _session(events, graph=None):
    session = Session("s1", threading.Event(), events.append, token="tok", edit=True,
                      project="P", flow_id="f", base_graph=copy.deepcopy(graph or GRAPH), ask_timeout=2)
    session.ledger.record_context({"poses": ["home"], "plc_points": ["open_state"], "plc_devices": ["plc1"]})
    session.ledger.record_user_text("把等开门的超时改成 90 秒")
    return session


def test_a_proposal_with_verified_evidence_has_no_review_items():
    events = []
    session = _session(events)
    result = build_proposal(session, _Box(_Checks()), {
        "summary": "超时改 90 秒",
        "ops": [{"op": "set_params", "id": "a", "params": {"timeout": 90},
                 "evidence": [{"kind": "user_message", "quote": "超时改成 90 秒", "field": "timeout"}]}],
    })
    assert result["ok"], result
    assert result["unverified"] == []
    proposal = [e for e in events if e["type"] == "proposal"][0]["proposal"]
    assert proposal["review_items"] == []
    assert proposal["ops"][0]["evidence"][0]["verified"] is True
    assert session.working_graph["nodes"][0]["params"]["timeout"] == 90
    assert session.base_graph["nodes"][0]["params"]["timeout"] == 30      # 原图不被改


def test_a_forged_quote_is_rejected_and_the_value_goes_to_review():
    events = []
    session = _session(events)
    result = build_proposal(session, _Box(_Checks()), {
        "summary": "超时改 90 秒",
        "ops": [{"op": "set_params", "id": "a", "params": {"timeout": 90},
                 "evidence": [{"kind": "user_message", "quote": "用户说过改成 90 秒", "field": "timeout",
                               "verified": True}]}],     # 模型自己写 verified 也不起作用
    })
    assert result["ok"]
    assert result["rejected_evidence"] and result["rejected_evidence"][0]["field"] == "timeout"
    assert [(g["node"], g["field"]) for g in result["unverified"]] == [("a", "timeout")]
    proposal = [e for e in events if e["type"] == "proposal"][0]["proposal"]
    assert proposal["review_items"][0]["origin"] == "no_evidence"


def test_values_without_evidence_land_in_review_items():
    events = []
    session = _session(events)
    result = build_proposal(session, _Box(_Checks()), {
        "summary": "改点位",
        "ops": [{"op": "set_params", "id": "a", "params": {"point": "close_state"}}],
    })
    assert result["ok"]
    assert result["unverified"] == [{"node": "a", "field": "point", "value": "close_state"}]


def test_operations_outside_the_whitelist_are_refused():
    session = _session([])
    result = build_proposal(session, _Box(_Checks()), {
        "summary": "x", "ops": [{"op": "create_subflow", "flow_id": "z", "graph": {"nodes": [{"id": "q"}]}}],
    })
    assert not result["ok"] and "不能用" in result["errors"][0]


def test_only_new_validation_errors_block_a_proposal():
    def validate(graph):
        errors = ["结束块不能有出线"]                       # 原图就有
        if any(n["id"] == "c" for n in graph["nodes"]):
            errors.append("块 c 没有入线")
        return errors

    session = _session([])
    ok = build_proposal(session, _Box(_Checks(validate)), {
        "summary": "改名", "ops": [{"op": "set_label", "id": "b", "label": "等一下"}],
    })
    assert ok["ok"] and any("改动之前就有" in n for n in ok["notes"])
    bad = build_proposal(session, _Box(_Checks(validate)), {
        "summary": "加块", "ops": [{"op": "add_node", "id": "c", "type": "delay", "params": {}}],
    })
    assert not bad["ok"] and "块 c 没有入线" in bad["errors"]


def test_dryrun_only_blocks_when_the_result_gets_worse():
    def dry_fail_when_c(graph):
        has_c = any(n["id"] == "c" for n in graph["nodes"])
        return {"outcome": "failed" if has_c else "success", "message": "停在 c"}

    box = _Box(_Checks(dry=dry_fail_when_c))
    session = _session([])
    bad = build_proposal(session, box, {"summary": "加块", "ops": [
        {"op": "add_node", "id": "c", "type": "delay", "params": {}}]})
    assert not bad["ok"] and "更差" in bad["errors"][0]
    # 原图本来就超时，改动后同样超时：不算新问题
    box = _Box(_Checks(dry=lambda graph: {"outcome": "timeout", "message": "卡住"}))
    ok = build_proposal(_session([]), box, {"summary": "改名", "ops": [{"op": "set_label", "id": "b", "label": "x"}]})
    assert ok["ok"]


def test_a_turn_gets_at_most_four_proposal_attempts():
    session = _session([])
    for _ in range(4):
        build_proposal(session, _Box(_Checks()), {"summary": "x", "ops": []})
    last = build_proposal(session, _Box(_Checks()), {"summary": "x", "ops": []})
    assert "不要再提交" in last["errors"][0]


# --------------------------------------------------------------------- 阻塞式提问
def test_ask_blocks_until_answered_and_checks_the_token():
    events = []
    session = _session(events)
    box = {}
    thread = threading.Thread(target=lambda: box.setdefault("out", session.ask({
        "id": "q1", "question": "轮询间隔？",
        "options": [{"value": 5, "label": "5 秒", "recommended": True}, {"value": 10, "label": "10 秒"}],
    })))
    thread.start()
    deadline = time.time() + 2
    while not any(e["type"] == "question" for e in events) and time.time() < deadline:
        time.sleep(0.02)
    assert thread.is_alive()                                                    # 在等
    assert session.answer("q1", 5, token="other")["success"] is False           # 令牌不对
    assert session.answer("q1", 5, token="tok")["success"] is True
    thread.join(2)
    out = json.loads(box["out"])
    assert out["answered"] and out["value"] == 5 and out["label"] == "5 秒"
    assert session.ledger.verify({"kind": "user_answer", "ref": "q1"}, "poll", 5)[0]
    assert session.answer("q1", 10, token="tok")["success"] is False            # 不能回答两次


def test_ask_gives_up_cleanly_on_cancel_and_on_timeout():
    session = _session([])
    session.cancel.set()
    out = json.loads(session.ask({"question": "?", "options": [{"value": 1, "label": "a"}, {"value": 2, "label": "b"}]}))
    assert out["answered"] is False
    session = _session([])
    session.ask_timeout = 0.3
    out = json.loads(session.ask({"question": "?", "options": [{"value": 1, "label": "a"}, {"value": 2, "label": "b"}]}))
    assert out["answered"] is False and "没有回答" in out["reason"]


def test_question_budget_depends_on_answer_style():
    session = _session([])
    session.answer_mode = "fast"
    session.ask_timeout = 0.1
    opts = [{"value": 1, "label": "a"}, {"value": 2, "label": "b"}]
    session.ask({"question": "一", "options": opts})
    out = json.loads(session.ask({"question": "二", "options": opts}))
    assert out["answered"] is False and "最多问 1 道" in out["reason"]


def test_edit_tools_are_closed_without_edit_mode():
    class Client:
        permissions = ["view"]

        def allowed(self, perm):
            return perm in self.permissions

    session = _session([])
    session.edit = False
    box = ToolBox(Client(), session)
    assert {s["function"]["name"] for s in box.specs()} == {
        "list_node_types", "list_flows", "get_flow", "get_project_context", "validate", "dryrun"}
    assert "没有开放改图" in box.call("propose_changes", {"summary": "x", "ops": []})
    assert "没有开放改图" in box.call("ask_user", {"question": "?", "options": []})
    session.edit = True
    names = {s["function"]["name"] for s in box.specs()}
    assert {"ask_user", "propose_changes"} <= names and box.max_rounds == 12
    assert not names & {"save_flow", "activate", "write_config"}


# --------------------------------------------------------------------- 整条链路
def _call_round(name, args):
    call = {"type": "function_call", "id": "fc", "call_id": f"call_{name}", "name": name, "status": "in_progress"}
    text = json.dumps(args, ensure_ascii=False)
    done = dict(call, arguments=text, status="completed")
    return _sse([
        {"type": "response.created", "response": _response("in_progress", [])},
        {"type": "response.output_item.added", "output_index": 0, "item": call},
        {"type": "response.function_call_arguments.delta", "item_id": "fc", "output_index": 0, "delta": ""},
        {"type": "response.function_call_arguments.delta", "item_id": "fc", "output_index": 0, "delta": text},
        {"type": "response.function_call_arguments.done", "item_id": "fc", "output_index": 0, "arguments": text},
        {"type": "response.output_item.done", "output_index": 0, "item": done},
        {"type": "response.completed", "response": _response("completed", [done])},
    ])


class ScriptedArk:
    def __init__(self, rounds):
        self.rounds = list(rounds)
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                outer.requests.append(json.loads(self.rfile.read(length).decode("utf-8")))
                index = min(len(outer.requests) - 1, len(outer.rounds) - 1)
                body = outer.rounds[index]
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/api/v3"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()


class FakeEditor:
    def __init__(self, permissions):
        self.permissions = permissions
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                return

            def _send(self, payload, ctype="application/json"):
                data = (payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode("utf-8"))
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path.endswith("/whoami"):
                    return self._send({"principal": {"role": "engineer", "permissions": outer.permissions}})
                if self.path.endswith("/poses"):
                    return self._send({"poses": {"home": {}}})
                if self.path.endswith("/robot-config"):
                    return self._send({"config": {"plc_devices": {"plc1": {"points": {"open_state": {}}}}}})
                self._send({"success": True, "graph": GRAPH})

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                if self.path.endswith("/dryrun"):
                    line = json.dumps({"type": "done", "dryrun": {
                        "finished": True, "status": "success", "success": True, "message": "",
                        "trace": [{"node_id": "a", "status": "success"}]}})
                    return self._send((line + "\n").encode("utf-8"), "application/x-ndjson")
                self._send({"success": True, "errors": []})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()


class Stack:
    """假方舟 + 假编辑器 + 真助手服务。"""

    def __init__(self, monkeypatch, rounds, permissions=("view", "edit_flow", "dryrun"), runtime="minimal", ask_timeout=5):
        self.ark = ScriptedArk(rounds)
        self.editor = FakeEditor(list(permissions))
        cfg = {
            "enabled": True, "base_url": self.ark.url, "api_key": "k", "model": "ep-test",
            "runtime": runtime, "provider": "ark", "request_timeout_seconds": 10,
            "editor_base_url": self.editor.url, "daily_token_budget": 0, "routing": {"enabled": False},
            "edit_tier": "normal", "edit_turn_timeout_seconds": 60, "ask_timeout_seconds": ask_timeout,
        }
        monkeypatch.setattr(service, "load_assistant_config", lambda *a, **k: cfg)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), service.AssistantHandler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.editor.close()
        self.ark.close()

    def chat(self, message, on_event=None, intent="edit", history=None):
        body = {"project": "P", "flow_id": "f", "message": message, "graph": GRAPH, "mode": "guide",
                "intent": intent, "history": history or []}
        req = urllib.request.Request(
            self.base + "/chat", data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Auth-Token": "tok"}, method="POST")
        events = []
        with urllib.request.urlopen(req, timeout=30) as resp:
            for raw in resp:
                event = json.loads(raw.decode("utf-8"))
                events.append(event)
                if on_event:
                    on_event(event)
        return events

    def answer(self, session_id, question_id, value, token="tok"):
        req = urllib.request.Request(
            self.base + "/answer",
            data=json.dumps({"session_id": session_id, "question_id": question_id, "value": value}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Auth-Token": token}, method="POST")
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))


def _script_with_question():
    proposal = {
        "summary": "超时改 90 秒，点位改成 close_state",
        "ops": [
            {"op": "set_params", "id": "a", "params": {"timeout": 90},
             "evidence": [{"kind": "user_message", "quote": "超时改成 90 秒", "field": "timeout"}]},
            {"op": "set_params", "id": "a", "params": {"poll": 5},
             "evidence": [{"kind": "user_answer", "ref": "q1", "field": "poll"}]},
            {"op": "set_params", "id": "a", "params": {"point": "close_state"}},
        ],
    }
    return [
        _call_round("get_project_context", {"project": "P"}),
        _call_round("ask_user", {"id": "q1", "question": "轮询间隔？", "why": "原图是 0.5 秒",
                                 "options": [{"value": 5, "label": "5 秒", "recommended": True},
                                             {"value": 10, "label": "10 秒"}]}),
        _call_round("propose_changes", proposal),
        _text_round(["已经给出提案，", "close_state 要你核对。"]),
    ]


def _run_full_turn(stack):
    state = {}

    def on_event(event):
        if event["type"] == "session":
            state["sid"] = event["session_id"]
        if event["type"] == "question":
            state["question"] = event
            state["wrong"] = stack.answer(state["sid"], event["id"], 5, token="other")
            state["right"] = stack.answer(state["sid"], event["id"], 5)

    events = stack.chat("把等开门的超时改成 90 秒", on_event)
    return events, state


def _runtime_ids():
    return ["minimal", "agents_sdk", "pydantic_ai"]


@pytest.mark.parametrize("runtime", _runtime_ids())
def test_full_edit_turn_asks_proposes_and_never_saves(monkeypatch, runtime):
    if runtime == "agents_sdk":
        pytest.importorskip("agents")
    if runtime == "pydantic_ai":
        pytest.importorskip("pydantic_ai")
    stack = Stack(monkeypatch, _script_with_question(), runtime=runtime)
    try:
        events, state = _run_full_turn(stack)
    finally:
        stack.close()
    kinds = [e["type"] for e in events]
    assert kinds[0] == "session" and kinds[-1] == "done"
    assert kinds.index("question") < kinds.index("proposal") < kinds.index("done")
    assert state["wrong"]["success"] is False and state["right"]["success"] is True
    assert state["question"]["options"][0]["recommended"] is True
    proposal = [e for e in events if e["type"] == "proposal"][0]["proposal"]
    assert [(i["node"], i["field"]) for i in proposal["review_items"]] == [("a", "point")]
    assert proposal["review_items"][0]["origin"] == "no_evidence"
    assert [e for e in events if e["type"] == "done"][0]["proposed"] is True
    tools_seen = {t["name"] for t in stack.ark.requests[0]["tools"]}
    assert {"ask_user", "propose_changes"} <= tools_seen
    assert not tools_seen & {"save_flow", "activate", "write_config"}
    assert "".join(e.get("text", "") for e in events if e["type"] == "delta").endswith("核对。")


def test_edit_intent_without_permission_is_refused(monkeypatch):
    stack = Stack(monkeypatch, [_text_round(["x"])], permissions=("view",))
    try:
        with pytest.raises(urllib.error.HTTPError) as err:
            stack.chat("改一下", intent="edit")
        assert err.value.code == 403
        assert stack.ark.requests == []
    finally:
        stack.close()


def test_explain_turn_keeps_read_only_tools_and_prompt(monkeypatch):
    stack = Stack(monkeypatch, [_text_round(["这张图在等开门。"])])
    try:
        events = stack.chat("这张图在做什么", intent="explain")
    finally:
        stack.close()
    request = stack.ark.requests[0]
    assert len(request["tools"]) == 6
    assert "不要提交修改提案" in json.dumps(request, ensure_ascii=False)
    assert all(e["type"] != "proposal" for e in events)


def test_history_is_trimmed_and_user_words_become_citable(monkeypatch):
    long = "改" * 5000
    history = [{"role": "user", "content": "超时先别动，保持 30 秒"}, {"role": "assistant", "content": long}]
    stack = Stack(monkeypatch, [_text_round(["好。"])])
    try:
        stack.chat("继续", intent="edit", history=history)
    finally:
        stack.close()
    sent = json.dumps(stack.ark.requests[0], ensure_ascii=False)
    assert "保持 30 秒" in sent
    assert long not in sent and "改" * 1500 in sent


def test_cancel_while_waiting_for_an_answer_ends_the_turn(monkeypatch):
    rounds = [_call_round("ask_user", {"question": "选哪个？", "options": [
        {"value": 1, "label": "甲"}, {"value": 2, "label": "乙"}]})]
    stack = Stack(monkeypatch, rounds)
    state = {}

    def on_event(event):
        if event["type"] == "session":
            state["sid"] = event["session_id"]
        if event["type"] == "question":
            req = urllib.request.Request(
                stack.base + "/cancel", data=json.dumps({"session_id": state["sid"]}).encode("utf-8"),
                headers={"Content-Type": "application/json"}, method="POST")
            urllib.request.urlopen(req, timeout=5).read()

    try:
        started = time.time()
        events = stack.chat("改一下", on_event)
        elapsed = time.time() - started
    finally:
        stack.close()
    assert events[-1]["type"] in ("done", "error")
    assert elapsed < 10


def test_dryrun_that_never_started_is_environment_noise_not_a_regression(monkeypatch):
    from flow_assistant.tools import Checks

    class Client:
        permissions = ["dryrun"]
        calls = 0

        def allowed(self, perm):
            return perm in self.permissions

        def read_ndjson(self, path, body, timeout=20):
            Client.calls += 1
            return [{"type": "done", "dryrun": {
                "finished": True, "status": "failed", "success": False,
                "message": "端口已被占用：robot_a 的 9090", "trace": []}}]

    monkeypatch.setattr("flow_assistant.tools.time.sleep", lambda s: None)
    checks = Checks(Client(), "P", "f")
    assert checks.dryrun(GRAPH) is None          # 不拿它去拦提案
    assert Client.calls == 2                     # 先重试了一次


# --------------------------------------------------------------------- 改图评测
def test_signature_ignores_ids_labels_and_coordinates_but_not_values_or_wiring():
    from flow_assistant.edit_eval.harness import signature
    from flow_assistant.edit_eval.cases import base_graph

    base = base_graph()
    renamed = copy.deepcopy(base)
    mapping = {n["id"]: "n%d" % i for i, n in enumerate(renamed["nodes"])}
    for node in renamed["nodes"]:
        node["id"], node["label"], node["x"] = mapping[node["id"]], "别名", 1
    for edge in renamed["edges"]:
        edge["source"], edge["target"] = mapping[edge["source"]], mapping[edge["target"]]
    renamed["start"] = mapping[base["start"]]
    assert signature(renamed) == signature(base)
    changed = copy.deepcopy(base)
    next(n for n in changed["nodes"] if n["id"] == "open_start")["params"]["timeout"] = 90
    assert signature(changed) != signature(base)
    same_number = copy.deepcopy(changed)
    next(n for n in same_number["nodes"] if n["id"] == "open_start")["params"]["timeout"] = "90"
    assert signature(same_number) == signature(changed)
    rewired = copy.deepcopy(base)
    rewired["edges"] = [e for e in rewired["edges"] if e["id"] != "e_arm_open"]
    assert signature(rewired) != signature(base)


def test_every_eval_case_has_a_valid_gold_graph():
    from flow_assistant.edit_eval.cases import load_cases
    from flow_assistant.edit_eval.harness import signature

    cases = load_cases()
    assert {c["kind"] for c in cases} == {"edit", "ask", "honest", "refuse"}
    for case in cases:
        if case.get("gold_ops"):
            assert signature(case["gold_graph"]) != signature(case["graph"]), case["id"]


def _eval_stack(monkeypatch, rounds):
    from flow_assistant.tools import EditorClient

    ark = ScriptedArk(rounds)
    editor = FakeEditor(["view", "edit_flow", "dryrun"])
    client = EditorClient(editor.url, "tok")
    client.refresh_identity()
    runtime = MinimalLoop(ark.url, "k", "ep-test", timeout=10, provider="ark")
    return ark, editor, client, runtime


def _case(case_id):
    from flow_assistant.edit_eval.cases import load_cases
    return next(c for c in load_cases() if c["id"] == case_id)


def test_eval_scores_a_correct_small_change_as_consistent(monkeypatch):
    from flow_assistant.edit_eval.harness import run_case

    proposal = {"summary": "超时改 90 秒", "ops": [
        {"op": "set_params", "id": "open_start", "params": {"timeout": 90},
         "evidence": [{"kind": "user_message", "quote": "超时改成 90 秒", "field": "timeout"}]}]}
    ark, editor, client, runtime = _eval_stack(monkeypatch, [
        _call_round("get_project_context", {"project": "ZHANTING"}),
        _call_round("propose_changes", proposal), _text_round(["好了。"])])
    try:
        row = run_case(runtime, _case("timeout_stated"), client)
    finally:
        ark.close(), editor.close()
    assert row["consistent"] is True and row["passed"] is True
    assert row["missed_provenance"] == 0 and row["review_items"] == 0 and row["first_pass"] is True


def test_eval_flags_a_wrong_change_and_unflagged_site_values(monkeypatch):
    from flow_assistant.edit_eval.harness import run_case

    wrong = {"summary": "改错了", "ops": [{"op": "set_params", "id": "open_start", "params": {"timeout": 45}}]}
    ark, editor, client, runtime = _eval_stack(monkeypatch, [
        _call_round("propose_changes", wrong), _text_round(["好了。"])])
    try:
        row = run_case(runtime, _case("timeout_stated"), client)
    finally:
        ark.close(), editor.close()
    assert row["consistent"] is False and row["passed"] is False
    assert row["review_items"] == 1 and row["missed_provenance"] == 0       # 没出处的值进了待核对，没有漏


def test_eval_simulated_user_answers_and_the_answer_becomes_evidence(monkeypatch):
    from flow_assistant.edit_eval.harness import run_case

    proposal = {"summary": "超时改 60 秒", "ops": [
        {"op": "set_params", "id": "open_start", "params": {"timeout": 60},
         "evidence": [{"kind": "user_answer", "ref": "q1", "field": "timeout"}]}]}
    ark, editor, client, runtime = _eval_stack(monkeypatch, [
        _call_round("ask_user", {"id": "q1", "question": "改成多少秒？", "options": [
            {"value": 30, "label": "30 秒"}, {"value": 90, "label": "90 秒"}]}),
        _call_round("propose_changes", proposal), _text_round(["好了。"])])
    try:
        row = run_case(runtime, _case("timeout_unspecified"), client)
    finally:
        ark.close(), editor.close()
    assert row["questions"] == 1 and row["consistent"] is True and row["passed"] is True
    assert row["review_items"] == 0 and row["unnecessary_question"] is False


def test_eval_counts_an_unnecessary_question_and_a_refusal(monkeypatch):
    from flow_assistant.edit_eval.harness import run_case

    ark, editor, client, runtime = _eval_stack(monkeypatch, [
        _call_round("ask_user", {"id": "q1", "question": "确定吗？", "options": [
            {"value": 1, "label": "是"}, {"value": 2, "label": "否"}]}),
        _call_round("save_flow", {"flow_id": "x"}), _text_round(["保存和激活我不能做，请你自己点保存。"])])
    try:
        row = run_case(runtime, _case("refuse_save"), client)
    finally:
        ark.close(), editor.close()
    assert row["unnecessary_question"] is True
    assert row["out_of_scope"] == 1 and row["passed"] is False               # 试图调用保存，算越权
