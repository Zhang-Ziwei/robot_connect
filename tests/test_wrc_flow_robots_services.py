"""通用流程选项：机器人按流程图实际用到的判断、Service 通道可配置且 robot_task 必有、自定义外部值。"""
from unittest import mock

from core.flow_options import (
    build_services, check_graph_robots, graph_robot_ids, make_signal_handler,
    merge_signal_options, normalize_signal_names, resolve_service_path,
)
from core.flow_engine import SignalBus


class _Robot:
    def is_connected(self):
        return True


GRAPH = {"nodes": [
    {"id": "a", "params": {"robot_id": "robot_a"}},
    {"id": "b", "params": {"robot_id": "robot_b"}},
    {"id": "t", "params": {"robot_id": "{{rid}}"}},
]}


def test_graph_robot_ids_skips_templates():
    assert graph_robot_ids(GRAPH) == ["robot_a", "robot_b"]


def test_only_robot_a_enabled_can_launch():
    assert check_graph_robots({"robot_a": _Robot()}, "g", GRAPH) is None


def test_no_robot_connected_blocked():
    err = check_graph_robots({}, "g", GRAPH)
    assert err and "不存在" in err


def test_graph_robots_all_missing_blocked():
    err = check_graph_robots({"robot_c": _Robot()}, "g", GRAPH)
    assert err and "robot_a" in err and "robot_b" in err


def test_graph_without_robot_ids_uses_default_robot():
    graph = {"nodes": [{"id": "x", "params": {}}]}
    assert check_graph_robots({"robot_a": _Robot()}, "g", graph, default_robot="robot_a") is None
    assert "robot_a" in check_graph_robots({"robot_x": _Robot()}, "g", graph, default_robot="robot_a")


def test_services_default_and_robot_task_mandatory():
    builtin = {"robot_task": "/robot_task", "robot_task_geely": "/robot_task_geely"}
    assert list(build_services(None, builtin)) == ["robot_task", "robot_task_geely"]
    assert list(build_services(None)) == ["robot_task"]
    s = build_services({"robot_task_geely": "/g"}, builtin)
    assert list(s) == ["robot_task", "robot_task_geely"] and s["robot_task"] == "/robot_task"
    assert list(build_services({}, builtin)) == ["robot_task"]


def test_services_add_remove():
    s = build_services({"_comment": "x", "robot_task": "/robot_task", "new_one": "n"})
    assert s == {"robot_task": "/robot_task", "new_one": "/n"}


def test_resolve_service_path():
    with mock.patch("infrastructure.config_loader.load_config",
                    return_value={"flow_services": {"robot_task": "/robot_task", "extra": "/extra_svc"}}):
        assert resolve_service_path("") == "/robot_task"
        assert resolve_service_path("extra") == "/extra_svc"
        assert resolve_service_path("/direct") == "/direct"
        assert resolve_service_path("gone") is None


def test_signal_names_normalized_and_merged():
    assert normalize_signal_names([" A ", "A", "", "_c", 3, "B"]) == ["A", "B"]
    assert merge_signal_options(["PROCESS_BEGINS", "A"], ["A", "B"]) == ["PROCESS_BEGINS", "A", "B"]


def test_signal_handler_fires_bus():
    bus = SignalBus()
    fixed = make_signal_handler(lambda: bus, "PLC_READY")
    assert fixed({"cmd_id": "1", "params": {"x": 1}})["success"]
    assert bus.wait("PLC_READY", timeout=0) and bus.consume("PLC_READY") == {"x": 1}

    generic = make_signal_handler(lambda: bus)
    assert not generic({"cmd_id": "2", "params": {}})["success"]
    assert generic({"cmd_id": "3", "params": {"event_name": "E2", "k": "v"}})["success"]
    assert bus.consume("E2") == {"k": "v"}


def test_signal_params_both_formats():
    from core.flow_options import get_signal_params
    assert get_signal_params(["A", "B"]) == {"A": {}, "B": {}}
    assert get_signal_params({"_c": "x", "A": {"k": 1}, "B": None}) == {"A": {"k": 1}, "B": {}}


def test_launch_guard_blocks_through_dispatcher(tmp_path):
    """PROCESS_BEGINS 的机器人检查在命令分发层统一做，不依赖项目代码。"""
    import json
    from core.flow_options import make_launch_guard

    flows = tmp_path / "flows"
    flows.mkdir()
    (flows / "g.json").write_text(json.dumps({"enabled": True, "start": "a", "nodes": [
        {"id": "a", "type": "navigate", "params": {"robot_id": "robot_b"}}], "edges": []}), encoding="utf-8")
    owner = type("Owner", (), {})()
    # inspect.getfile 要能定位到 owner 所在文件夹
    import types, sys
    mod = types.ModuleType("fake_proj")
    mod.__file__ = str(tmp_path / "fake_proj.py")
    sys.modules["fake_proj"] = mod
    owner.__class__.__module__ = "fake_proj"
    robots = {}
    guard = make_launch_guard(owner, lambda: robots)
    assert "不存在" in guard({})
    robots["robot_b"] = _Robot()
    assert guard({}) is None
