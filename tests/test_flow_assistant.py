"""只读助手：配置不泄漏密钥，演练工具认权限，自写循环能读流式结果。"""

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from flow_assistant.compact import compact_graph
from flow_assistant.config import (
    CONFIG_PATH, api_key_from, apply_editor_settings, load_assistant_config, public_status,
    settings_for_editor,
)
from flow_assistant.eval_set import CASES, score_answer
from flow_assistant.loop import Cancelled, MinimalLoop, routing_brief
from flow_assistant.sdk_agents import AgentsSdkRuntime
from flow_assistant.sdk_pydantic import PydanticAiRuntime
from flow_assistant.tools import ToolBox


class _Client:
    def __init__(self, permissions):
        self.permissions = permissions

    def allowed(self, perm):
        return perm in self.permissions


def test_public_status_omits_the_api_key(tmp_path):
    path = tmp_path / "assistant_config.json"
    path.write_text(json.dumps({
        "enabled": True,
        "api_key": "secret-key",
        "model": "demo",
        "base_url": "http://127.0.0.1:9/v1",
    }), encoding="utf-8")
    cfg = load_assistant_config(path)
    status = public_status(cfg, False)
    blob = json.dumps(status)
    assert "secret-key" not in blob
    assert status["model"] == "demo"
    assert CONFIG_PATH.parent.name == "infrastructure"


def test_acceptance_answers_score_full_marks():
    gold = {
        "unload_explain": "定容和滴定谁先到状态 3 就先取谁。大约 2 小时还没齐，wait_timeout 判失败。",
        "fail_flow_edge": "删掉从这块拉出去的线。它是终点。",
        "delay_timeout": "把秒数改短，或勾选演练时跳过。真机仍按秒数等待。",
    }
    accept = [case for case in CASES if case["accept"]]
    assert len(accept) == 3
    for case in accept:
        result = score_answer(case, gold[case["id"]])
        assert result["score"] == 2, result


def test_dryrun_tool_rejects_an_operator_without_that_permission():
    box = ToolBox(_Client(["view"]))
    text = box.call("dryrun", {"project": "ZHANTING", "flow_id": "zhanting_main", "graph": {}})
    assert "没有演练权限" in text
    assert "没有开放改图" in box.call("propose_changes", {})
    assert "不能用" in box.call("save_flow", {})


def test_compact_graph_keeps_node_ids():
    text = compact_graph({
        "start": "init_iso",
        "nodes": [{"id": "init_iso", "type": "set_variable", "label": "定容瓶尚未取走", "params": {"var": "iso_taken"}}],
        "edges": [],
    })
    assert "init_iso" in text
    assert "定容瓶尚未取走" in text


def test_optional_frameworks_report_when_they_cannot_run():
    agents = AgentsSdkRuntime("", "", "")
    pydantic = PydanticAiRuntime("", "", "")
    assert agents.available() is False
    assert pydantic.available() is False
    assert "未安装" in agents.describe() or "配置不完整" in agents.describe()
    assert "未安装" in pydantic.describe() or "配置不完整" in pydantic.describe()


def test_minimal_loop_reads_a_stream_and_can_be_cancelled():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            body = (
                'data: {"choices":[{"delta":{"content":"删掉出线。它是终点"}}]}\n\n'
                "data: [DONE]\n\n"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        loop = MinimalLoop(f"http://127.0.0.1:{port}/v1", "test-key", "fake", timeout=5)
        pieces = []
        answer = loop.reply(
            [{"role": "user", "content": "怎么改"}],
            _Client(["view"]),
            threading.Event(),
            pieces.append,
        )
        assert answer == "删掉出线。它是终点"
        assert pieces == ["删掉出线。它是终点"]
        cancel = threading.Event()
        cancel.set()
        try:
            loop.reply([{"role": "user", "content": "停"}], _Client(["view"]), cancel, lambda text: None)
        except Cancelled:
            pass
        else:
            raise AssertionError("取消后仍继续请求模型")
    finally:
        server.shutdown()


def test_claude_messages_stream_is_read_as_text():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            assert self.path == "/v1/messages"
            assert self.headers.get("x-api-key") == "claude-key"
            body = (
                'data: {"type":"content_block_delta","index":0,'
                '"delta":{"type":"text_delta","text":"删掉出线。它是终点"}}\n\n'
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        loop = MinimalLoop(
            f"http://127.0.0.1:{port}/v1", "claude-key", "claude-test",
            timeout=5, provider="anthropic",
        )
        pieces = []
        answer = loop.reply(
            [{"role": "system", "content": "只解释"}, {"role": "user", "content": "怎么改"}],
            _Client(["view"]),
            threading.Event(),
            pieces.append,
        )
        assert answer == "删掉出线。它是终点"
        assert "Claude" in loop.describe()
    finally:
        server.shutdown()


def test_claude_routing_sends_the_graph_only_to_the_worker():
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            seen.append(payload["model"])
            if payload.get("stream"):
                body = (
                    'data: {"type":"content_block_delta","index":0,'
                    '"delta":{"type":"text_delta","text":"延时 1 秒"}}\n\n'
                ).encode("utf-8")
                content_type = "text/event-stream"
            else:
                brief = payload["messages"][0]["content"]
                assert "n_delay" not in brief
                assert "图的行数: 1" in brief
                body = json.dumps({
                    "content": [
                        {"type": "thinking", "text": "看一下"},
                        {"type": "text", "text": "simple"},
                    ],
                }).encode("utf-8")
                content_type = "application/json"
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        loop = MinimalLoop(
            f"http://127.0.0.1:{port}/v1", "claude-key", "claude-sonnet-5-5",
            timeout=5, provider="anthropic",
            routing={
                "enabled": True,
                "router_model": "claude-haiku-5-5",
                "simple_model": "claude-haiku-5-5",
                "normal_model": "claude-sonnet-5-5",
                "hard_model": "claude-opus-5-5",
            },
        )
        answer = loop.reply(
            [{"role": "user", "content": "问题: 这个块是干什么的\n当前图:\nn_delay"}],
            _Client(["view"]),
            threading.Event(),
            lambda text: None,
        )
        assert answer == "延时 1 秒"
        assert seen == ["claude-haiku-5-5", "claude-haiku-5-5"]
        assert loop.last_tier == "simple"
        assert "n_delay" not in routing_brief("当前图:\nn_delay\n问题: 看这块")
    finally:
        server.shutdown()


def test_claude_routing_falls_back_when_the_label_is_missing(tmp_path):
    path = tmp_path / "assistant_config.json"
    path.write_text(json.dumps({
        "provider": "anthropic",
        "model": "claude-sonnet-5-5",
    }), encoding="utf-8")
    cfg = load_assistant_config(path)
    assert cfg["routing"]["enabled"] is True
    assert cfg["routing"]["hard"]["model"] == "claude-opus-5-5"
    assert cfg["routing"]["normal"]["model"] == "claude-sonnet-5-5"

    off = tmp_path / "off.json"
    off.write_text(json.dumps({
        "provider": "anthropic",
        "model": "claude-sonnet-5-5",
        "routing": {"enabled": False},
    }), encoding="utf-8")
    assert load_assistant_config(off)["routing"]["enabled"] is False
    kept = tmp_path / "openai.json"
    kept.write_text(json.dumps({
        "provider": "openai",
        "model": "gpt",
        "routing": {"enabled": True},
    }), encoding="utf-8")
    opened = load_assistant_config(kept)
    assert opened["routing"]["enabled"] is True
    assert opened["routing"]["router"]["model"] == "gpt"


def test_ark_routes_a_hard_question_from_doubao_to_kimi():
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            assert self.path == "/api/v3/responses"
            seen.append((payload["model"], self.headers.get("Authorization")))
            if payload.get("tools"):
                body = (
                    'data: {"type":"response.reasoning_summary_text.delta","delta":"不要显示这段"}\n\n'
                    'data: {"type":"response.output_text.delta","delta":"顺着演练往上查"}\n\n'
                ).encode("utf-8")
            else:
                assert payload["thinking"]["type"] == "enabled"
                assert "n_delay" not in payload["input"][-1]["content"]
                body = (
                    'data: {"type":"response.output_text.delta","delta":"hard"}\n\n'
                ).encode("utf-8")
            content_type = "text/event-stream"
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        loop = MinimalLoop(
            f"http://127.0.0.1:{port}/api/v3", "doubao-key", "ep-doubao",
            timeout=5, provider="ark",
            routing={
                "enabled": True,
                "router": {"model": "ep-doubao"},
                "simple": {"model": "ep-doubao"},
                "normal": {"model": "ep-doubao"},
                "hard": {"model": "ep-kimi", "api_key": "kimi-key"},
            },
        )
        statuses = []
        answer = loop.reply(
            [{"role": "user", "content": "问题: 演练为什么失败\n当前图:\nn_delay"}],
            _Client(["view"]),
            threading.Event(),
            lambda text: None,
            on_status=statuses.append,
        )
        assert answer == "顺着演练往上查"
        assert "不要显示这段" not in answer
        assert "深度思考中" in statuses
        assert seen == [
            ("ep-doubao", "Bearer doubao-key"),
            ("ep-kimi", "Bearer kimi-key"),
        ]
        assert loop.last_tier == "hard"
        assert "判断难度" in loop.describe()
    finally:
        server.shutdown()


def test_ark_config_assigns_each_tier(tmp_path):
    path = tmp_path / "assistant_config.json"
    path.write_text(json.dumps({
        "provider": "doubao",
        "api_key_env": "ARK_API_KEY",
        "model": "ep-doubao",
        "routing": {
            "enabled": True,
            "router": {"model": "ep-doubao"},
            "simple": {"model": "ep-doubao"},
            "hard": {"model": "ep-kimi"},
        },
    }), encoding="utf-8")
    cfg = load_assistant_config(path)
    routing = cfg["routing"]
    assert cfg["provider"] == "ark"
    assert routing["router"]["base_url"] == "https://ark.cn-beijing.volces.com/api/v3"
    assert routing["router"]["model"] == "ep-doubao"
    assert routing["normal"]["model"] == "ep-doubao"
    assert routing["hard"]["model"] == "ep-kimi"
    assert routing["hard"]["api_key_env"] == "ARK_API_KEY"


def _editor_body(**overrides):
    body = {
        "enabled": True,
        "provider": "ark",
        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "model": "ep-main",
        "api_key_env": "FLOW_ASSISTANT_TEST_KEY",
        "runtime": "minimal",
        "routing_enabled": True,
        "routing_models": {
            "router": "ep-router", "simple": "ep-simple", "normal": "ep-normal", "hard": "ep-hard",
        },
        "request_timeout_seconds": 120,
        "edit_tier": "hard",
        "edit_turn_timeout_seconds": 800,
        "ask_timeout_seconds": 90,
    }
    body.update(overrides)
    return body


def test_editor_settings_roundtrip_never_returns_the_key_and_keeps_other_fields(tmp_path, monkeypatch):
    monkeypatch.delenv("FLOW_ASSISTANT_TEST_KEY", raising=False)
    path = tmp_path / "assistant_config.json"
    path.write_text(json.dumps({
        "daily_token_budget": 1234,
        "listen_port": 8100,
        "routing": {"enabled": True, "hard": {"model": "ep-old", "base_url": "https://other.example/v1"}},
        "api_key": "old-secret",
    }), encoding="utf-8")
    os.chmod(path, 0o640)
    shown = apply_editor_settings(_editor_body(api_key="new-secret"), path)
    blob = json.dumps(shown)
    assert "new-secret" not in blob and "old-secret" not in blob
    assert "api_key" not in shown
    assert shown["api_key_saved"] is True and shown["key_source"] == "file"
    assert shown["edit_tier"] == "hard"
    assert shown["edit_turn_timeout_seconds"] == 800
    assert shown["ask_timeout_seconds"] == 90
    assert shown["routing_models"]["hard"] == "ep-hard"
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["api_key"] == "new-secret"
    assert stored["daily_token_budget"] == 1234
    assert stored["listen_port"] == 8100
    assert stored["routing"]["hard"]["base_url"] == "https://other.example/v1"
    assert (path.stat().st_mode & 0o777) == 0o640
    # 留空不改密钥；环境变量一旦有值，窗口报告来源是环境变量，文件里的不再生效
    again = apply_editor_settings(_editor_body(api_key="  "), path)
    assert json.loads(path.read_text(encoding="utf-8"))["api_key"] == "new-secret"
    assert again["api_key_saved"] is True
    monkeypatch.setenv("FLOW_ASSISTANT_TEST_KEY", "from-env")
    try:
        # 窗口不根据编辑器进程的环境变量判断「当前用的是哪一把」
        shown_with_env = settings_for_editor(path)
        assert shown_with_env["key_source"] == "file"
        assert "from-env" not in json.dumps(shown_with_env)
        assert api_key_from(load_assistant_config(path)) == "from-env"
    finally:
        monkeypatch.delenv("FLOW_ASSISTANT_TEST_KEY", raising=False)
    cleared = apply_editor_settings(_editor_body(clear_api_key=True), path)
    assert cleared["api_key_saved"] is False
    assert "api_key" not in json.loads(path.read_text(encoding="utf-8"))


def test_editor_settings_rejects_a_bad_address_and_a_bad_timeout(tmp_path):
    path = tmp_path / "assistant_config.json"
    import pytest
    with pytest.raises(ValueError):
        apply_editor_settings(_editor_body(base_url="ftp://example"), path)
    with pytest.raises(ValueError):
        apply_editor_settings(_editor_body(ask_timeout_seconds=1), path)
    assert not path.exists()


def test_settings_endpoint_hides_the_endpoint_from_non_maintainers():
    from network.flow_api_server import _assistant_settings_get, _assistant_settings_save

    class Who:
        def __init__(self, role):
            self.role = role

    hidden = _assistant_settings_get(Who("operator"))
    assert hidden["can_edit"] is False
    assert "base_url" not in hidden and "model" not in hidden
    payload, status = _assistant_settings_save(_editor_body(), Who("developer"))
    assert status == 403 and payload["success"] is False
