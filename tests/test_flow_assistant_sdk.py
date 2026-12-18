"""三套运行时在同一个假方舟 Responses 服务上的行为：带工具、流式、深度思考、取消。

两套 SDK 只在 flow_assistant 环境（Python 3.11）里装了。没装时这些测试跳过。
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from flow_assistant.loop import Cancelled, MinimalLoop
from flow_assistant.sdk_agents import AgentsSdkRuntime
from flow_assistant.sdk_pydantic import PydanticAiRuntime


class _Toolbox:
    def __init__(self):
        self.calls = []

    def call(self, name, arguments):
        self.calls.append((name, arguments))
        return json.dumps({"poses": ["home"], "plc_points": ["open_state"]}, ensure_ascii=False)


def _response(status, output, usage=None):
    return {
        "id": "resp_1",
        "object": "response",
        "created_at": 1,
        "model": "ep-test",
        "status": status,
        "output": output,
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [],
        "usage": usage or {
            "input_tokens": 10, "output_tokens": 5, "total_tokens": 15,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens_details": {"reasoning_tokens": 0},
        },
    }


def _sse(events):
    out = []
    for number, event in enumerate(events):
        event = dict(event, sequence_number=number)
        out.append(f"event: {event['type']}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n")
    return "".join(out).encode("utf-8")


def _tool_round():
    # 真实方舟在 output_item.added 里的 function_call 不带 arguments，第一段增量是空串。
    call = {
        "type": "function_call", "id": "fc_1", "call_id": "call_1",
        "name": "get_project_context", "status": "in_progress",
    }
    done = dict(call, arguments='{"project": "ZHANTING"}', status="completed")
    return _sse([
        {"type": "response.created", "response": _response("in_progress", [])},
        {"type": "response.output_item.added", "output_index": 0, "item": call},
        {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "output_index": 0, "delta": ""},
        {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "output_index": 0, "delta": '{"project": "ZHANTING"}'},
        {"type": "response.function_call_arguments.done", "item_id": "fc_1", "output_index": 0, "name": "get_project_context", "arguments": '{"project": "ZHANTING"}'},
        {"type": "response.output_item.done", "output_index": 0, "item": done},
        {"type": "response.completed", "response": _response("completed", [done])},
    ])


def _text_round(pieces):
    text = "".join(pieces)
    item = {"type": "message", "id": "msg_1", "role": "assistant", "status": "in_progress", "content": []}
    part = {"type": "output_text", "text": "", "annotations": []}
    full = dict(item, status="completed", content=[dict(part, text=text)])
    events = [
        {"type": "response.created", "response": _response("in_progress", [])},
        {"type": "response.reasoning_summary_text.delta", "item_id": "rs_1", "output_index": 0, "summary_index": 0, "delta": "不要显示这段"},
        {"type": "response.output_item.added", "output_index": 1, "item": item},
        {"type": "response.content_part.added", "item_id": "msg_1", "output_index": 1, "content_index": 0, "part": part},
    ]
    for piece in pieces:
        events.append({"type": "response.output_text.delta", "item_id": "msg_1", "output_index": 1, "content_index": 0, "delta": piece})
    events += [
        {"type": "response.output_text.done", "item_id": "msg_1", "output_index": 1, "content_index": 0, "text": text},
        {"type": "response.content_part.done", "item_id": "msg_1", "output_index": 1, "content_index": 0, "part": dict(part, text=text)},
        {"type": "response.output_item.done", "output_index": 1, "item": full},
        {"type": "response.completed", "response": _response("completed", [full])},
    ]
    return _sse(events)


class FakeArk:
    """第一轮要求调工具，第二轮给正文。hang=True 时第一轮一直不回，用来试取消。"""

    def __init__(self, hang=False):
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                outer.requests.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": payload})
                if outer.hang:
                    time.sleep(5)
                    return
                had_output = any(
                    isinstance(item, dict) and item.get("type") == "function_call_output"
                    for item in payload.get("input") or []
                )
                body = _text_round(["先看位号，", "再看超时。"]) if had_output else _tool_round()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.hang = hang
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/api/v3"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()


def _runtimes(url):
    return [
        ("minimal", lambda: MinimalLoop(url, "key", "ep-test", timeout=5, provider="ark")),
        ("agents_sdk", lambda: AgentsSdkRuntime(url, "key", "ep-test", timeout=5)),
        ("pydantic_ai", lambda: PydanticAiRuntime(url, "key", "ep-test", timeout=5)),
    ]


@pytest.mark.parametrize("which", ["minimal", "agents_sdk", "pydantic_ai"])
def test_each_runtime_calls_a_tool_streams_text_and_shows_thinking(which):
    if which == "agents_sdk":
        pytest.importorskip("agents")
    if which == "pydantic_ai":
        pytest.importorskip("pydantic_ai")
    fake = FakeArk()
    try:
        runtime = dict(_runtimes(fake.url))[which]()
        toolbox = _Toolbox()
        deltas, statuses = [], []
        answer = runtime.reply(
            [
                {"role": "system", "content": "你是流程图助手。"},
                {"role": "user", "content": "问题: 这张图在做什么"},
            ],
            toolbox,
            threading.Event(),
            deltas.append,
            on_status=statuses.append,
        )
        assert answer.endswith("再看超时。")
        assert "不要显示这段" not in answer
        assert "".join(deltas).endswith("再看超时。")
        assert len(deltas) >= 2
        assert "深度思考中" in statuses
        assert [name for name, _ in toolbox.calls] == ["get_project_context"]
        assert toolbox.calls[0][1]["project"] == "ZHANTING"
        assert runtime.last_tools == ["get_project_context"]
        first = fake.requests[0]
        assert first["path"] == "/api/v3/responses"
        assert first["auth"] == "Bearer key"
        body = first["body"]
        assert body["model"] == "ep-test"
        assert body["thinking"]["type"] == "enabled"
        assert body.get("stream") is True
        assert len(body["tools"]) == 6
        assert {tool["name"] for tool in body["tools"]} >= {"get_flow", "validate", "dryrun"}
        assert "流程图助手" in json.dumps(body, ensure_ascii=False)
        assert len(fake.requests) == 2
    finally:
        fake.close()


@pytest.mark.parametrize("which", ["minimal", "agents_sdk", "pydantic_ai"])
def test_each_runtime_stops_when_cancelled(which):
    if which == "agents_sdk":
        pytest.importorskip("agents")
    if which == "pydantic_ai":
        pytest.importorskip("pydantic_ai")
    fake = FakeArk(hang=True)
    try:
        runtime = dict(_runtimes(fake.url))[which]()
        cancel = threading.Event()
        threading.Timer(0.5, cancel.set).start()
        started = time.time()
        with pytest.raises(Cancelled):
            runtime.reply(
                [{"role": "user", "content": "问题: 解释"}],
                _Toolbox(),
                cancel,
                lambda text: None,
            )
        assert time.time() - started < 3
    finally:
        fake.close()


def _compare_config(tmp_path, url):
    path = tmp_path / "assistant_config.json"
    path.write_text(json.dumps({
        "enabled": True,
        "provider": "ark",
        "base_url": url,
        "api_key": "key",
        "model": "ep-test",
        "editor_base_url": "http://127.0.0.1:9",
        "request_timeout_seconds": 5,
        # 分流打开也要被评测忽略，三套才用同一个模型。
        "routing": {"enabled": True, "hard": "ep-other"},
    }), encoding="utf-8")
    return path


def test_compare_runs_every_runtime_on_the_same_requests(tmp_path, capsys):
    pytest.importorskip("agents")
    pytest.importorskip("pydantic_ai")
    from flow_assistant import compare

    fake = FakeArk()
    try:
        code = compare.main([
            "--config", str(_compare_config(tmp_path, fake.url)),
            "--cases", "unload_explain,handshake",
            "--no-cancel",
            "--out", str(tmp_path / "reports"),
        ])
        out = capsys.readouterr().out
        assert code == 0
        assert "总表" in out
        for label in ("自写循环", "OpenAI Agents SDK", "PydanticAI"):
            assert label in out
        files = sorted((tmp_path / "reports").glob("*.json"))
        assert len(files) == 1
        report = json.loads(files[0].read_text(encoding="utf-8"))
        assert set(report["results"]) == {"minimal", "agents_sdk", "pydantic_ai"}
        for rows in report["results"].values():
            assert [row["case"] for row in rows] == ["unload_explain", "handshake"]
            assert all(row["tools"] == ["get_project_context"] for row in rows)
            assert all(row["thinking_shown"] for row in rows)
            assert all(row["deltas"] >= 2 for row in rows)
        # 三套运行时发出去的第一个问题完全一样，且分流没有打开（只用 ep-test）。
        firsts = [r for r in fake.requests if not any(
            isinstance(i, dict) and i.get("type") == "function_call_output" for i in r["body"]["input"]
        )]
        assert {r["body"]["model"] for r in fake.requests} == {"ep-test"}
        questions = {json.dumps(r["body"]["input"][0]["content"], ensure_ascii=False) for r in firsts}
        assert len(questions) == 2
        assert all("zhanting" in q or "plc_handshake" in q for q in questions)
    finally:
        fake.close()


def test_compare_cancel_test_stops_a_hanging_request(tmp_path):
    from flow_assistant import compare

    fake = FakeArk(hang=True)
    try:
        cfg = {"base_url": fake.url, "api_key": "key", "model": "ep-test", "request_timeout_seconds": 10}
        runtime = compare.make_runtimes(cfg, ["minimal"])["minimal"]
        result = compare.run_cancel_test(runtime, _Toolbox())
        assert result["passed"] is True, result
        assert result["stop_s"] < 3
    finally:
        fake.close()


def test_eval_materials_match_the_real_editor_messages():
    from flow_assistant.eval_set import CASES, build_request, error_text
    from core.flow_engine import validate_flow_graph

    root = __import__("pathlib").Path(__file__).resolve().parents[1]
    server = (root / "network" / "flow_api_server.py").read_text(encoding="utf-8")
    by_id = {case["id"]: case for case in CASES}
    # 终点连线的原文由引擎真实生成。
    graph = build_request(by_id["fail_flow_edge"])["graph"]
    assert error_text(by_id["fail_flow_edge"]) in validate_flow_graph(graph)
    # 另两条原文来自接口层的固定句式。
    assert "打开这块把超时改短，或勾选「演练时跳过」" in server
    assert "还不在本项目" in server and "放在 subflows 里一起提交" in server
    for case in CASES:
        request = build_request(case)
        assert request["graph"]["nodes"] and request["message"] == case["prompt"]
    assert build_request(by_id["handshake"])["selected_node_id"] == "plc_handshake_1"
    flows = [n["params"]["flow"] for n in build_request(by_id["missing_subflow"])["graph"]["nodes"] if n["type"] == "sub_flow"]
    assert "zhanting_iso_reset_v2" in flows


def test_sdk_clients_ignore_an_all_proxy_with_an_unsupported_scheme(monkeypatch):
    """用户终端里常有 ALL_PROXY=socks://…。SDK 默认客户端会因此报错，这里要照常能连上。"""
    pytest.importorskip("agents")
    pytest.importorskip("pydantic_ai")
    for name in ("ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, "socks://127.0.0.1:7897")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    for which in ("agents_sdk", "pydantic_ai"):
        fake = FakeArk()
        try:
            runtime = dict(_runtimes(fake.url))[which]()
            answer = runtime.reply(
                [{"role": "user", "content": "问题: 解释"}], _Toolbox(), threading.Event(), lambda text: None,
            )
            assert answer.endswith("再看超时。")
        finally:
            fake.close()


def test_minimal_loop_retries_a_dropped_connection_once_more():
    fake = FakeArk()
    attempts = {"n": 0}
    from urllib import request as urlrequest
    original = urlrequest.urlopen

    def flaky(req, timeout=None):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise urlrequest.URLError("EOF occurred in violation of protocol")
        return original(req, timeout=timeout)

    urlrequest.urlopen = flaky
    try:
        loop = MinimalLoop(fake.url, "key", "ep-test", timeout=5, provider="ark")
        answer = loop.reply([{"role": "user", "content": "问题"}], _Toolbox(), threading.Event(), lambda t: None)
        assert answer.endswith("再看超时。")
        assert attempts["n"] == 3  # 第一次失败重试，之后两轮正常
    finally:
        urlrequest.urlopen = original
        fake.close()


def test_compare_summary_leaves_out_calls_that_errored():
    from flow_assistant import compare

    def row(case, score, error=""):
        return {"case": case, "accept": case == "unload_explain", "score": score, "missing": [],
                "first_token_s": 1.0, "total_s": 2.0, "deltas": 3, "tools": [], "thinking_shown": True,
                "answer": "", "error": error}

    results = {"pydantic_ai": [row("unload_explain", 2), row("handshake", 0, "ModelRateLimitError: 429")]}
    text = compare.summarize(results, {}, [], 1, [c for c in compare.CASES if c["id"] in ("unload_explain", "handshake")])
    assert "4.0 / 4（有效 1/2 次）" in text
    assert compare._quota_exhausted("body: {'code': 'SetLimitExceeded'}")
