"""「流程失败」内置功能块。

起因：控制流里没有判定失败的节点，展厅取瓶子流程只能用一个 task 留空的
「发送操作动作」顶替——失败原因变成「task 必须是已配置的动作名称」，
有人顺手填上 task 还会真的给机器人下动作。
"""
import copy
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from core.flow_engine import BUILTIN_NODE_TYPE_SCHEMAS, FlowEngine

FLOWS = os.path.join(os.path.dirname(__file__), "..", "programs", "ZHANTING", "flows")


def _engine(graph, log=None, **kwargs):
    log = [] if log is None else log

    def record(node, ctx):  # noqa: ARG001
        log.append(node.id)
        return True

    return FlowEngine(graph, handlers={"op": record}, **kwargs)


def _fail_at_end(message="等待超时 {{n}} 次"):
    return {
        "start": "a",
        "nodes": [
            {"id": "a", "type": "op"},
            {"id": "f", "type": "fail_flow", "label": "仪器等待超时", "params": {"message": message}},
        ],
        "edges": [{"source": "a", "target": "f", "when": "success"}],
    }


def test_fail_node_ends_flow_as_failed_with_its_reason():
    engine = _engine(_fail_at_end())
    assert engine.validate() == []
    result = engine.run(initial_context={"n": 3})
    assert result.status == "failed"
    assert result.message == "仪器等待超时：等待超时 3 次"
    assert [(r.node_id, r.status) for r in result.trace][-1] == ("f", "failure")


def test_reason_falls_back_to_label():
    graph = _fail_at_end(message="")
    assert _engine(graph).run().message == "仪器等待超时"


def test_fail_node_cannot_have_outgoing_edges():
    graph = _fail_at_end()
    graph["nodes"].append({"id": "after", "type": "op"})
    graph["edges"].append({"source": "f", "target": "after", "when": "failure"})
    errors = _engine(graph).validate()
    assert any("终点" in e for e in errors), errors


def test_schema_is_terminal_control_flow_block():
    schema = BUILTIN_NODE_TYPE_SCHEMAS["fail_flow"]
    assert schema["category"] == "控制流"
    assert schema["outputs"] == []
    assert [f["name"] for f in schema["fields"]] == ["message", "scope"]


def _parent(with_failure_edge):
    nodes = [{"id": "call", "type": "sub_flow", "params": {"flow": "sub"}},
             {"id": "ok_path", "type": "op"}]
    edges = [{"source": "call", "target": "ok_path", "when": "success"}]
    if with_failure_edge:
        nodes.append({"id": "rescue", "type": "op"})
        edges.append({"source": "call", "target": "rescue", "when": "failure"})
    return {"start": "call", "nodes": nodes, "edges": edges}


def test_in_sub_flow_parent_failure_edge_can_catch_it():
    log = []
    result = _engine(_parent(True), log, flow_loader=lambda _: _fail_at_end("x")).run()
    assert result.success, result.message
    assert log == ["a", "rescue"]


def test_in_sub_flow_without_failure_edge_fails_parent_with_reason():
    log = []
    result = _engine(_parent(False), log, flow_loader=lambda _: _fail_at_end("等不到")).run()
    assert result.status == "failed"
    assert "仪器等待超时：等不到" in result.message
    assert "ok_path" not in log


def test_in_parallel_branch_fails_join_all():
    """支路里「判真去汇合、判否就失败」，判否时汇合点之后不能执行。"""
    graph = {
        "start": "p",
        "nodes": [
            {"id": "p", "type": "parallel", "params": {"branches": ["a", "check"]}},
            {"id": "a", "type": "op"},
            {"id": "check", "type": "condition", "params": {"var": "ok", "op": "==", "value": 1}},
            {"id": "f", "type": "fail_flow", "params": {"message": "支路判失败"}},
            {"id": "join", "type": "noop", "params": {"join": "all"}},
            {"id": "tail", "type": "op"},
        ],
        "edges": [
            {"source": "a", "target": "join", "when": "success"},
            {"source": "check", "target": "join", "when": "true"},
            {"source": "check", "target": "f", "when": "false"},
            {"source": "join", "target": "tail", "when": "default"},
        ],
    }
    log = []
    result = _engine(graph, log).run(initial_context={"ok": 0})
    assert not result.success
    assert "tail" not in log

    log = []
    assert _engine(graph, log).run(initial_context={"ok": 1}).success
    assert log.count("tail") == 1


def test_zhanting_unload_timeout_uses_fail_block_not_empty_operation():
    """展厅取瓶子流程：两台仪器一直不完成时，以「等待超时」失败，不再发空操作。"""
    with open(os.path.join(FLOWS, "zhanting_unload_ready.json"), encoding="utf-8") as fh:
        graph = json.load(fh)
    node = next(n for n in graph["nodes"] if n["id"] == "wait_timeout")
    assert node["type"] == "fail_flow"

    graph = copy.deepcopy(graph)
    for n in graph["nodes"]:
        if n["type"] == "delay":
            n["params"]["seconds"] = 0
    calls = []

    def plc_read(node, ctx):
        ctx.set(node.params["variable"], 0)   # 两台仪器都一直没完成
        return True

    def forbidden(node, ctx):  # noqa: ARG001
        calls.append(node.id)
        return True

    engine = FlowEngine(graph, handlers={
        "plc_read": plc_read, "send_operation": forbidden, "plc_write": forbidden,
    }, flow_loader=lambda _: {"start": "x", "nodes": [{"id": "x", "type": "noop"}], "edges": []})
    assert engine.validate() == []
    result = engine.run()
    assert result.status == "failed"
    assert "定容或滴定等待超过约 2 小时" in result.message
    assert calls == [], "等待超时不该再给机器人发任何动作"
