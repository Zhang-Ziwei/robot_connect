"""功能块测试项目：每块单独跑，不跑各项目的业务流程图。"""

import json
from pathlib import Path

from core.flow_engine import FlowEngine, SignalBus
from network.flow_api_server import _resolve_dryrun_signals, _run_dryrun
from programs.BLOCK_TEST import dryrun_adapter
from programs.BLOCK_TEST.catalog import all_graphs, write_flows
from programs.BLOCK_TEST.node_handlers import build_handler_registry
from programs.BLOCK_TEST.standin import HttpProbe

ROOT = Path(__file__).resolve().parents[1]
FLOWS = {graph["id"]: graph for graph in all_graphs()}


def setup_module():
    write_flows()


def _handlers():
    raw = build_handler_registry()
    plc = raw.pop("_plc")
    log = raw.pop("_log")
    return raw, plc, log


def _load(fid):
    return json.loads((ROOT / "programs/BLOCK_TEST/flows" / f"{fid}.json").read_text())


def _run(fid, extra=None):
    HttpProbe.clear()
    handlers, plc, log = _handlers()
    graph = _load(fid)
    bus = SignalBus()
    for sig in _resolve_dryrun_signals(graph, None, dryrun_adapter):
        bus.fire(sig["event"], data=sig["data"])
    engine = FlowEngine(
        graph, handlers=handlers, signal_bus=bus,
        flow_loader=lambda flow_id: _load(flow_id),
    )
    result = engine.run(extra=extra or {})
    return result, plc, log


def _posted(body):
    if any(item.get("body") == body for item in HttpProbe.received):
        return
    import urllib.request
    events = json.loads(urllib.request.urlopen("http://127.0.0.1:18200/events", timeout=2).read())
    assert any(item.get("body") == body for item in events), body


def test_condition_true_branch():
    result, _, _ = _run("bt_condition")
    assert result.success, result.message
    assert result.context["went"] == "yes"
    _posted({"flag": "1", "went": "yes"})


def test_set_variable_clamps_at_max():
    result, _, _ = _run("bt_set_variable")
    assert result.success, result.message
    assert result.context["n"] == 3
    _posted({"n": 3})


def test_delay_waits():
    result, _, _ = _run("bt_delay")
    assert result.success, result.message
    assert any("等待" in (rec.message or "") for rec in result.trace)
    _posted({"seconds": 0.2})


def test_parallel_joins_both_branches():
    result, _, _ = _run("bt_parallel")
    assert result.success, result.message
    assert result.context["a"] == "1"
    assert result.context["b"] == "1"
    _posted({"a": "1", "b": "1"})


def test_wait_command_receives_injected_signal():
    result, _, _ = _run("bt_wait_command")
    assert result.success, result.message
    _posted({"event": "MANUAL_RESET_COMPLETED"})


def test_sub_flow_returns_child_variable():
    result, _, _ = _run("bt_sub_flow")
    assert result.success, result.message
    assert result.context["child_ok"] == "1"
    _posted({"child_ok": "1"})


def test_fail_flow_ends_failed():
    result, _, _ = _run("bt_fail_flow")
    assert result.status == "failed"
    assert "自测失败" in result.message


def test_get_field_uses_default():
    result, _, _ = _run("bt_get_field")
    assert result.success, result.message
    assert result.context["out"] == "fallback"
    _posted({"out": "fallback"})


def test_list_get_uses_every_parameter():
    result, _, _ = _run("bt_list_get")
    assert result.success, result.message
    assert result.context["picked_id"] == "P3_3"
    assert result.context["has_item"] is True
    assert result.context["total"] == 1
    assert result.context["cursor"] == 1
    assert result.context["kind"] == "b"
    assert result.context["miss_found"] is False
    assert result.context["miss_slot"] is None
    _posted({
        "picked_id": "P3_3",
        "has_item": True,
        "total": 1,
        "cursor": 1,
        "kind": "b",
        "miss_found": False,
    })


def test_list_update_covers_every_action():
    result, _, _ = _run("bt_list_update")
    assert result.success, result.message
    assert result.context["bag"] == [
        {"id": "s1", "n": "9"},
        {"id": "s3", "n": 3},
    ]
    assert result.context["scratch"] == []
    _posted({
        "bag": [{"id": "s1", "n": "9"}, {"id": "s3", "n": 3}],
        "scratch": [],
    })


def test_update_step_completes():
    result, _, _ = _run("bt_update_step")
    assert result.success, result.message
    _posted({"step": "自测步骤", "message": "自测"})


def test_send_http_posts_to_local_probe():
    result, _, _ = _run("bt_send_http")
    assert result.success, result.message
    assert "127.0.0.1:18200/hook" in result.trace[-1].message
    if HttpProbe.received:
        assert HttpProbe.received[-1]["path"] == "/hook"
        assert HttpProbe.received[-1]["body"] == {"ping": 1}
        return
    import urllib.request
    events = json.loads(urllib.request.urlopen("http://127.0.0.1:18200/events", timeout=2).read())
    assert any(
        str(item.get("path") or "").endswith("/hook") and item.get("body") == {"ping": 1}
        for item in events
    )


def test_plc_read_returns_memory_value():
    result, _, _ = _run("bt_plc_read")
    assert result.success, result.message
    assert result.context["plc_v"] == 7
    _posted({"last_plc_point": "flag"})


def test_plc_write_lands_on_memory():
    result, plc, _ = _run("bt_plc_write")
    assert result.success, result.message
    assert ("cmd", True) in plc.writes
    _posted({"last_plc_point": "cmd"})


def test_plc_wait_sees_current_value_without_a_device_script():
    result, _, _ = _run("bt_plc_wait")
    assert result.success, result.message
    _posted({"last_plc_point": "state"})


def test_plc_handshake_pulses_the_command_bit():
    result, plc, _ = _run("bt_plc_handshake")
    assert result.success, result.message
    assert ("cmd", True) in plc.writes
    _posted({"last_plc_point": "cmd"})


def test_robot_blocks_send_to_mock():
    adapter = {"dryrun_adapter": dryrun_adapter}
    for fid in ("bt_navigate", "bt_send_operation"):
        outcome = _run_dryrun(adapter, _load(fid), timeout=25)
        assert outcome.get("status") == "completed", (fid, outcome.get("message"), outcome.get("trace"))
