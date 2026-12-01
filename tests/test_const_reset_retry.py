"""导航或机器人操作回传失败时，必须先等人工复位，再重试这一步。

拆表失败不能把子流程走完，否则外层会减表数并导航到下一个工位。
"""
import json
import os
import sys
import threading

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from core.flow_engine import FlowEngine, SignalBus
from hardware.navigation_utils import _angle_diff, _yaw_rad
from programs.CONST_FLOW.robot_ops import normalize_task_extra

FLOWS = os.path.join(os.path.dirname(__file__), "..", "programs", "CONST_FLOW", "flows")
ROBOT_TYPES = {"navigate", "send_operation"}


def _load(name):
    with open(os.path.join(FLOWS, name), encoding="utf-8") as f:
        return json.load(f)


def _reachable(graph):
    adj = {}
    for e in graph["edges"]:
        adj.setdefault(e["source"], []).append(e["target"])
    seen = set()
    stack = [graph["start"]]
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        seen.add(cur)
        stack.extend(adj.get(cur, []))
    return seen


def _assert_retry_on_failure(graph):
    nodes = {n["id"]: n for n in graph["nodes"]}
    outs = {}
    for e in graph["edges"]:
        outs.setdefault(e["source"], []).append(e)
    for nid in _reachable(graph):
        node = nodes[nid]
        if node["type"] not in ROBOT_TYPES:
            continue
        fail = [e for e in outs.get(nid, []) if e.get("when") == "failure"]
        assert len(fail) == 1, f"{graph['id']} {nid} 失败后没有唯一出口"
        wait_id = fail[0]["target"]
        wait = nodes[wait_id]
        assert wait["type"] == "wait_for_command", f"{nid} 失败后去了 {wait_id}"
        assert wait["params"]["event_name"] == "MANUAL_RESET_COMPLETED"
        back = [e for e in outs.get(wait_id, []) if e.get("when") == "success"]
        assert len(back) == 1 and back[0]["target"] == nid, f"{wait_id} 复位后没有回到 {nid}"


def test_reachable_robot_steps_wait_then_retry():
    for name in (
        "const_main.json",
        "const_install_station.json",
        "const_install_once.json",
        "const_uninstall_once.json",
        "const_reinstall_all.json",
        "const_uninstall_all.json",
    ):
        _assert_retry_on_failure(_load(name))


def _handlers(log, fail_once):
    def send(node, ctx):
        log.append(node.id)
        if node.id in fail_once:
            fail_once.remove(node.id)
            return False
        ctx.set("gauge_dropped", False)
        return True

    def ok(node, ctx):  # noqa: ARG001
        log.append(node.id)
        return True

    def identify_fail(node, ctx):  # noqa: ARG001
        log.append(node.id)
        return False

    types = [
        "navigate", "send_operation", "const_set_live", "const_calsys_uninstall",
        "const_calsys_install", "const_take_dutinfo", "const_mark_installed",
        "const_consume_gauge", "const_call_human",
    ]
    handlers = {t: ok for t in types}
    handlers["send_operation"] = send
    handlers["navigate"] = send
    handlers["const_wait_identify"] = identify_fail
    return handlers


def _run_until_waiting(graph, handlers, bus):
    box = {}

    def runner():
        engine = FlowEngine(graph, handlers=handlers, signal_bus=bus, flow_loader=_loader)
        box["engine"] = engine
        box["result"] = engine.run()

    t = threading.Thread(target=runner, daemon=True)
    t.start()
    for _ in range(50):
        t.join(0.05)
        engine = box.get("engine")
        if engine is not None and engine.is_waiting_for("MANUAL_RESET_COMPLETED"):
            return t, box
    raise AssertionError(f"没有停在人工复位，trace={box.get('result')}")


def _loader(flow_id):
    graph = _load(flow_id + ".json")
    for node in graph["nodes"]:
        if node["type"] == "delay":
            node.setdefault("params", {})["seconds"] = 0
    return graph


def test_uninstall_failure_waits_and_retries_same_step():
    graph = _load("const_uninstall_once.json")
    bus = SignalBus()
    log = []
    handlers = _handlers(log, {"do_uninstall"})
    thread, box = _run_until_waiting(graph, handlers, bus)
    assert log.count("do_uninstall") == 1
    bus.fire("MANUAL_RESET_COMPLETED")
    thread.join(3)
    assert not thread.is_alive()
    result = box["result"]
    assert result.success
    ids = [r.node_id for r in result.trace]
    assert result.context["uninstall_result"] == "ok"
    assert ids.count("do_uninstall") == 2
    assert "r_fail" not in ids
    assert ids.index("wait_reset_do_uninstall") < ids.index("do_uninstall", ids.index("do_uninstall") + 1)


def test_failed_uninstall_does_not_finish_station():
    graph = _load("const_install_station.json")
    bus = SignalBus()
    log = []
    handlers = _handlers(log, {"do_uninstall"})
    thread, box = _run_until_waiting(graph, handlers, bus)
    assert "consume" not in log
    bus.fire("MANUAL_RESET_COMPLETED")
    thread.join(3)
    assert not thread.is_alive()
    result = box["result"]
    assert result.success
    ids = [r.node_id for r in result.trace]
    assert "consume" in ids
    assert ids.index("consume") > ids.index("wait_reset_do_uninstall")
    assert "r_fail" not in ids


def test_opposite_quaternion_is_same_heading():
    qz, qw = -0.04392333061110206, -0.9990349048096505
    same = _angle_diff(_yaw_rad(0, 0, qz, qw), _yaw_rad(0, 0, -qz, -qw))
    assert same < 1e-9


def test_main_reinstall_and_uninstall_are_subflows():
    # 主图按阶段拆成子流程后，重装和拆表在「检定并按结果拆表」这一层里
    main = {n["id"]: n for n in _load("const_main.json")["nodes"]}
    assert main["sf_run"]["params"]["flow"] == "const_run_and_uninstall"
    nodes = {n["id"]: n for n in _load("const_run_and_uninstall.json")["nodes"]}
    assert nodes["n_reinstall"]["type"] == "sub_flow"
    assert nodes["n_reinstall"]["params"]["flow"] == "const_reinstall_all"
    assert nodes["n_uninst"]["type"] == "sub_flow"
    assert nodes["n_uninst"]["params"]["flow"] == "const_uninstall_all"


def test_main_stages_are_subflows_and_all_const_flows_are_top_down():
    flows = os.path.join(os.path.dirname(__file__), "..", "programs", "CONST_FLOW", "flows")
    main = _load("const_main.json")
    called = [n["params"]["flow"] for n in main["nodes"] if n["type"] == "sub_flow"]
    assert called == ["const_connect", "const_fetch_box", "const_fill_stations",
                      "const_run_and_uninstall", "const_unload_box"]
    for name in os.listdir(flows):
        if not name.endswith(".json"):
            continue
        graph = _load(name)
        assert graph.get("layout", {}).get("direction") == "TB", name
        if name != "const_main.json":
            assert graph.get("role") == "subflow" and graph.get("enabled") is False, name


def _run_graph(name, context, mutate=None, overrides=None):
    from programs.CONST_FLOW.node_handlers import build_handler_registry

    reg = build_handler_registry({}, None)
    keep = {"const_next_installed", "const_abort", "const_wait_identify"}

    def ok(node, ctx):  # noqa: ARG001
        return True

    for name_t in list(reg):
        if name_t not in keep:
            reg[name_t] = ok
    if mutate is not None:
        reg["send_operation"] = mutate
    if overrides:
        reg.update(overrides)
    engine = FlowEngine(_load(name), handlers=reg, flow_loader=_loader)
    return engine.run(initial_context=context)


def test_uninstall_all_uses_passed_flag_then_clears():
    seen = []

    def record(node, ctx):
        if node.params.get("task") == "uninstall_gauge":
            seen.append(dict(ctx.get("uninstall_extra") or {}))
        ctx.set("gauge_dropped", False)
        return True

    result = _run_graph("const_uninstall_all.json", {
        "installed_stations": [1, 2],
        "placed_this_round": 2,
        "end_station_details": [
            {"stationSeq": "1", "isPassed": True},
            {"stationSeq": "2", "isPassed": False},
        ],
        "robot_id": "robot_a",
    }, record)
    assert result.success, result.message
    assert seen == [{"is_passed": True}, {"is_passed": False}]
    assert result.context["installed_stations"] == []
    assert result.context["placed_this_round"] == 0


def test_reinstall_all_sends_reinstall_extra_then_installs():
    seen = []

    def record(node, ctx):
        seen.append(node.params.get("task"))
        ctx.set("gauge_dropped", False)
        return True

    def identify_ok(node, ctx):  # noqa: ARG001
        return True

    result = _run_graph("const_reinstall_all.json", {
        "installed_stations": [1],
        "robot_id": "robot_a",
    }, record, {"const_wait_identify": identify_ok})
    assert result.success, result.message
    assert seen == ["uninstall_gauge", "install_gauge"]
    assert result.context["installed_stations"] == [1]
    assert result.context["uninstall_extra"] == {"reinstall": True, "is_passed": False}


def test_reinstall_all_stops_when_install_is_not_ok():
    result = _run_graph("const_reinstall_all.json", {
        "installed_stations": [1],
        "end_station_details": [{"stationSeq": "1", "isPassed": False}],
        "robot_id": "robot_a",
    })
    assert not result.success
    assert result.context["installed_stations"] == [1]
    ids = [r.node_id for r in result.trace]
    assert "abort" in ids
    assert "do_install" in ids


def test_reinstall_uninstall_sends_boolean_is_passed():
    extra = normalize_task_extra("uninstall_gauge", {"reinstall": True})
    assert extra["reinstall"] is True
    assert extra["is_passed"] is False
    kept = normalize_task_extra("uninstall_gauge", {"is_passed": False})
    assert kept == {"is_passed": False}
