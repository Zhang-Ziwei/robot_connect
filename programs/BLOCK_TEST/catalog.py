"""每个功能块一张图。这些图不是项目业务流程。"""

from __future__ import annotations

import json
import os

from programs.BLOCK_TEST.standin import HTTP_PORT

_DIR = os.path.join(os.path.dirname(__file__), "flows")


def _node(nid, ntype, **params):
    return {"id": nid, "type": ntype, "label": nid, "params": params, "x": 80, "y": 80}


def _edge(source, target, when="default"):
    return {"source": source, "target": target, "when": when}


def _graph(fid, name, nodes, edges=None, context=None, start=None, role=None, scopes=None):
    graph = {
        "id": fid,
        "name": name,
        "description": "功能块单测，不是项目业务流程。",
        "version": 1,
        "enabled": False,
        "start": start or nodes[0]["id"],
        "context_vars": context or {},
        "layout": {"direction": "TB"},
        "nodes": nodes,
        "edges": edges or [],
    }
    if role:
        graph["role"] = role
    if scopes:
        graph["var_scope"] = scopes
    _spread(graph)
    return graph


def _show(body):
    """结果不写进日志。成功之后用发送 HTTP 把这次的值发到接收端，打开页面就能看见。"""
    node = _node(
        "show", "send_http",
        method="POST",
        headers={},
        body=body,
        timeout=30,
        response_mode="completed",
        url=f"http://127.0.0.1:{HTTP_PORT}/hook",
        success_field="ok",
        success_value=True,
    )
    node["label"] = "发送 HTTP 指令"
    return node


def _spread(graph):
    """按连线把块从上到下排开。坐标都写 80 时，打开图会叠成一块。"""
    nodes = {node["id"]: node for node in graph["nodes"]}
    children = {nid: [] for nid in nodes}
    pending = {nid: 0 for nid in nodes}
    for edge in graph["edges"]:
        children.setdefault(edge["source"], []).append(edge["target"])
        pending[edge["target"]] = pending.get(edge["target"], 0) + 1
    layer = {}
    ready = [nid for nid, count in pending.items() if count == 0]
    if graph["start"] in ready:
        ready.remove(graph["start"])
        ready.insert(0, graph["start"])
    cursor = 0
    while ready:
        nxt = []
        for nid in ready:
            layer[nid] = cursor
            for child in children.get(nid, []):
                pending[child] -= 1
                if pending[child] == 0:
                    nxt.append(child)
        ready = nxt
        cursor += 1
    for nid in nodes:
        layer.setdefault(nid, 0)
    rows = {}
    for nid, row in layer.items():
        rows.setdefault(row, []).append(nid)
    for row, ids in rows.items():
        for col, nid in enumerate(ids):
            nodes[nid]["x"] = 40 + col * 230
            nodes[nid]["y"] = 40 + row * 130


def all_graphs():
    url = f"http://127.0.0.1:{HTTP_PORT}/hook"
    graphs = [
        _graph("bt_condition", "条件分支", [
            _node("set", "set_variable", var="flag", op="set", value="1"),
            _node("cond", "condition", var="flag", op="==", value="1"),
            _node("yes", "set_variable", var="went", op="set", value="yes"),
            _show({"flag": "{{flag}}", "went": "{{went}}"}),
        ], [
            _edge("set", "cond"), _edge("cond", "yes", "true"), _edge("yes", "show"),
        ], scopes={"flag": "protected", "went": "protected"}),
        _graph("bt_set_variable", "设置变量", [
            *[_node(f"a{i}", "set_variable", var="n", op="add", value="1", min=0, max=3)
              for i in range(4)],
            _show({"n": "{{n}}"}),
        ], [_edge(f"a{i}", f"a{i+1}") for i in range(3)] + [_edge("a3", "show")]),
        _graph("bt_delay", "延时等待", [
            _node("d", "delay", seconds=0.2, skip_in_dryrun=False),
            _show({"seconds": 0.2}),
        ], [_edge("d", "show")]),
        _graph("bt_parallel", "并行执行", [
            _node("p", "parallel"),
            _node("a", "set_variable", var="a", op="set", value="1"),
            _node("b", "set_variable", var="b", op="set", value="1"),
            _node("join", "noop", join="all"),
            _show({"a": "{{a}}", "b": "{{b}}"}),
        ], [
            _edge("p", "a", "branch"), _edge("p", "b", "branch"),
            _edge("a", "join"), _edge("b", "join"),
            _edge("join", "show"),
        ]),
        _graph("bt_wait_command", "等待外部命令", [
            _node("w", "wait_for_command", event_name="MANUAL_RESET_COMPLETED",
                  var_prefix="cmd", dryrun_params={}),
            _show({"event": "MANUAL_RESET_COMPLETED"}),
        ], [_edge("w", "show")]),
        _graph("bt_sub_child", "子流程内容", [
            _node("s", "set_variable", var="child_ok", op="set", value="1"),
        ], role="subflow"),
        _graph("bt_sub_flow", "调用子流程", [
            _node("call", "sub_flow", flow="bt_sub_child"),
            _show({"child_ok": "{{child_ok}}"}),
        ], [_edge("call", "show")]),
        _graph("bt_fail_flow", "流程失败", [
            _node("bad", "fail_flow", message="自测失败", scope="graph"),
        ]),
        _graph("bt_get_field", "取字段", [
            _node("g", "get_field", source="", paths="missing_name", default="fallback",
                  var="out", cast="str"),
            _show({"out": "{{out}}"}),
        ], [_edge("g", "show")]),
        _graph("bt_list_get", "取列表项", [
            _node("hit", "list_get", **{
                "list": "items",
                "filter_field": "kind", "filter_value": "b",
                "exclude_field": "placed", "exclude_value": True,
                "match_var": "gate", "match_value": "ok",
                "index": "cursor", "increment": True,
                "into": "slot", "expand": True,
                "found_var": "has_item", "total_var": "total",
                "assign": [{"from": "id", "to": "picked_id"}],
                "missing": "failure",
            }),
            _node("miss", "list_get", **{
                "list": "items",
                "filter_field": "kind", "filter_value": "nope",
                "exclude_field": "placed", "exclude_value": False,
                "match_var": "gate", "match_value": "no",
                "index": "0", "increment": False,
                "into": "miss_slot", "expand": False,
                "found_var": "miss_found", "total_var": "miss_total",
                "assign": [{"from": "id", "to": "miss_id"}],
                "missing": "success",
            }),
            _show({
                "picked_id": "{{picked_id}}",
                "has_item": "{{has_item}}",
                "total": "{{total}}",
                "cursor": "{{cursor}}",
                "kind": "{{kind}}",
                "miss_found": "{{miss_found}}",
            }),
        ], [_edge("hit", "miss"), _edge("miss", "show")], context={
            "items": [
                {"id": "P3_1", "kind": "a", "placed": False},
                {"id": "P3_2", "kind": "b", "placed": True},
                {"id": "P3_3", "kind": "b", "placed": False},
            ],
            "gate": "ok",
            "cursor": 0,
        }),
        _graph("bt_list_update", "修改列表", [
            _node("add", "list_update", **{"list": "bag", "action": "append", "value": "{{extra}}"}),
            _node("uniq", "list_update", **{"list": "bag", "action": "append_unique", "value": "{{extra}}"}),
            _node("edit", "list_update", **{
                "list": "bag", "action": "update",
                "match_field": "id", "match_value": "s1",
                "set_field": "n", "set_value": "9",
                "missing": "failure",
            }),
            _node("drop", "list_update", **{
                "list": "bag", "action": "delete",
                "match_field": "id", "match_value": "s2",
                "missing": "failure",
            }),
            _node("keep", "list_update", **{
                "list": "bag", "action": "delete",
                "match_field": "id", "match_value": "s9",
                "missing": "success",
            }),
            _node("wipe", "list_update", **{"list": "scratch", "action": "clear"}),
            _show({"bag": "{{bag}}", "scratch": "{{scratch}}"}),
        ], [
            _edge("add", "uniq"), _edge("uniq", "edit"), _edge("edit", "drop"),
            _edge("drop", "keep"), _edge("keep", "wipe"), _edge("wipe", "show"),
        ], context={
            "bag": [{"id": "s1", "n": 1}, {"id": "s2", "n": 2}],
            "extra": {"id": "s3", "n": 3},
            "scratch": ["tmp"],
        }),
        _graph("bt_navigate", "导航到点位", [
            _node("n", "navigate", pose="HOME", robot_id="robot_a", timeout=20),
            _show({"pose": "{{last_nav_pose}}"}),
        ], [_edge("n", "show")]),
        _graph("bt_send_operation", "发送操作动作", [
            _node("op", "send_operation", call_type="action", task="pick", robot_id="robot_a", timeout=20),
            _show({"task": "{{last_op_task}}"}),
        ], [_edge("op", "show")]),
        _graph("bt_update_step", "记录状态步骤", [
            _node("s", "update_step", step="自测步骤", message="自测"),
            _show({"step": "自测步骤", "message": "自测"}),
        ], [_edge("s", "show")]),
        _graph("bt_send_http", "发送 HTTP 指令", [
            _node("h", "send_http", url=url, method="POST", body={"ping": 1},
                  success_field="ok", success_value=True, timeout=5),
        ]),
        _graph("bt_plc_read", "PLC 读取", [
            _node("r", "plc_read", point="flag", variable="plc_v"),
            _show({"last_plc_point": "{{last_plc_point}}"}),
        ], [_edge("r", "show")]),
        _graph("bt_plc_write", "PLC 写入", [
            _node("w", "plc_write", point="cmd", value=True),
            _show({"last_plc_point": "{{last_plc_point}}"}),
        ], [_edge("w", "show")]),
        _graph("bt_plc_wait", "PLC 等待状态", [
            _node("w", "plc_wait", point="state", value=3, timeout=2),
            _show({"last_plc_point": "{{last_plc_point}}"}),
        ], [_edge("w", "show")]),
        _graph("bt_plc_handshake", "PLC 指令握手", [
            _node("h", "plc_handshake", command="cmd", pulse_seconds=0.05, timeout=2),
            _show({"last_plc_point": "{{last_plc_point}}"}),
        ], [_edge("h", "show")]),
    ]
    return graphs


def write_flows():
    os.makedirs(_DIR, exist_ok=True)
    for graph in all_graphs():
        path = os.path.join(_DIR, graph["id"] + ".json")
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    old = json.load(fh)
            except (OSError, json.JSONDecodeError):
                old = {}
            if isinstance(old, dict) and "enabled" in old:
                graph["enabled"] = bool(old["enabled"])
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(graph, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
