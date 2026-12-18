"""中粮流程图：取瓶、放置分支、瓶子循环和上位机命令。"""
import json
import threading
import time
import unittest
from pathlib import Path

from core.flow_engine import FlowContext, FlowEngine, FlowNode, SignalBus
from core.flow_store import find_enabled_flows

ROOT = Path(__file__).resolve().parents[1]
FLOWS = ROOT / "programs" / "ZHONGLIANG" / "flows"


def load_graph(flow_id):
    return json.loads((FLOWS / f"{flow_id}.json").read_text(encoding="utf-8"))


class _Steps:
    def __init__(self):
        self.steps = []

    def update_step(self, robot_id, step, message=""):
        self.steps.append(step)


def _handlers():
    from programs.ZHONGLIANG.node_handlers import build_handler_registry
    steps = _Steps()
    handlers = build_handler_registry({}, steps)
    poses, ops, https = [], [], []

    def navigate(node, ctx):
        poses.append(ctx.render(node.params.get("pose")))
        return True

    def operate(node, ctx):
        ops.append(ctx.render(node.params).get("task"))
        return True

    def http(node, ctx):
        body = ctx.render(node.params.get("body")) or {}
        https.append(body.get("event"))
        return True

    handlers["navigate"] = navigate
    handlers["send_operation"] = operate
    handlers["send_http"] = http
    return handlers, steps, poses, ops, https


def _pump(engine, bus, stop):
    while not stop.is_set():
        if engine.is_waiting_for("ZL_SCAN_RESULT"):
            bus.fire("ZL_SCAN_RESULT", {"scan_ok": True, "slot": "slot_scanned"})
            while engine.is_waiting_for("ZL_SCAN_RESULT") and not stop.is_set():
                time.sleep(0.01)
        elif engine.is_waiting_for("ZL_CAN_PLACE"):
            bus.fire("ZL_CAN_PLACE", {"slot": "slot_200"})
            while engine.is_waiting_for("ZL_CAN_PLACE") and not stop.is_set():
                time.sleep(0.01)
        else:
            time.sleep(0.01)


def _run(graph, material, initial=None, extra=None, timeout=8):
    from programs.ZHONGLIANG.ZHONGLIANG import load_flow
    handlers, steps, poses, ops, https = _handlers()
    bus = SignalBus()
    bus.fire("ZL_MATERIAL", data=material)
    stop_event = threading.Event()
    engine = FlowEngine(
        graph, handlers=handlers, signal_bus=bus, stop_event=stop_event, flow_loader=load_flow,
    )
    merged = {"dryrun": True, "stop_event": stop_event}
    if extra:
        merged.update(extra)
    box = {}

    def runner():
        box["result"] = engine.run(initial_context=initial or {}, extra=merged)

    pump_stop = threading.Event()
    pump = threading.Thread(target=_pump, args=(engine, bus, pump_stop), daemon=True)
    worker = threading.Thread(target=runner, daemon=True)
    pump.start()
    worker.start()
    worker.join(timeout)
    pump_stop.set()
    if worker.is_alive():
        stop_event.set()
        worker.join(2)
    pump.join(1)
    return box.get("result"), steps, poses, ops, https, engine


class TestZhongliangFlow(unittest.TestCase):
    def test_graphs_and_single_entry(self):
        from programs.ZHONGLIANG.node_handlers import build_handler_registry
        handlers = build_handler_registry({}, None)
        for path in sorted(FLOWS.glob("*.json")):
            graph = json.loads(path.read_text(encoding="utf-8"))
            errors = FlowEngine(graph, handlers=handlers).validate()
            self.assertEqual(errors, [], path.name)
        enabled = [fid for fid, _ in find_enabled_flows(str(FLOWS))]
        self.assertEqual(enabled, ["zhongliang_main"])

    def test_editor_lists_project_and_commands(self):
        from network.flow_api_server import PROJECT_ADAPTERS, _node_types_with_dynamic_options, _validate_graph
        adapter = PROJECT_ADAPTERS["ZHONGLIANG"]()
        self.assertEqual(adapter["display_name"], "中粮")
        self.assertEqual(adapter["robot_options"], ["robot_a"])
        self.assertIn("ZL_MATERIAL", adapter["run_control"]["allowed_commands"])
        self.assertEqual(_validate_graph(load_graph("zhongliang_main"), adapter), [])
        schemas = _node_types_with_dynamic_options("ZHONGLIANG", adapter)
        self.assertEqual(schemas["navigate"]["scope"], "common")
        self.assertEqual(schemas["send_http"]["scope"], "common")
        self.assertEqual(schemas["rear_buffer"]["scope"], "project")
        self.assertIn("D", schemas["navigate"]["fields"][0]["options"])

    def test_material_params_accept_flags_and_text_booleans(self):
        from programs.ZHONGLIANG.node_handlers import normalize_material_params
        out = normalize_material_params({
            "a_has_material": "true",
            "has_color_block": "false",
            "keep_running": "false",
            "has_d": 1,
            "volume_ml": "100",
        })
        self.assertIs(out["a_has_material"], True)
        self.assertIs(out["has_color_block"], False)
        self.assertIs(out["keep_running"], False)
        self.assertEqual(out["volume_ml"], 100)
        self.assertEqual(out["d_points"], [{"pose": "D"}])
        self.assertEqual(out["c_points"], [])

    def test_plain_bottle_is_stored_and_color_bottle_is_not(self):
        graph = load_graph("zhongliang_main")
        state = {"rear_bottles": []}
        result, steps, poses, ops, https, _engine = _run(
            graph,
            {
                "a_has_material": True,
                "bottle_id": "B001",
                "volume_ml": 100,
                "has_color_block": False,
                "mesh": "mesh_1",
                "slot": "slot_1",
                "keep_running": False,
            },
            extra={"zhongliang_state": state},
        )
        self.assertTrue(result.success, result.message)
        self.assertEqual(poses, ["A"])
        self.assertEqual(ops, ["grab_to_rear"])
        self.assertEqual(https, [])
        self.assertEqual(steps.steps, ["放置在后部暂存区"])
        self.assertEqual(result.context["rear_bottles"][0]["bottle_id"], "B001")
        self.assertEqual(state["rear_bottles"][0]["volume_ml"], 100)

        result, steps, _poses, ops, _https, _engine = _run(graph, {
            "a_has_material": True,
            "bottle_id": "B002",
            "volume_ml": 200,
            "has_color_block": True,
            "keep_running": False,
        })
        self.assertTrue(result.success, result.message)
        self.assertEqual(ops, ["grab_to_rear"])
        self.assertEqual(result.context["rear_bottles"], [])
        self.assertEqual(steps.steps, ["抓取结束"])

    def test_place_round_visits_d_then_c_and_skips_bottles_already_placed(self):
        bottles = [
            {"bottle_id": "m100", "volume_ml": 100, "mesh": "mesh_1", "slot": "s1", "placed": False},
            {"bottle_id": "m200", "volume_ml": 200, "mesh": "mesh_2", "slot": "s2", "placed": False},
        ]
        result, steps, poses, ops, https, _engine = _run(
            load_graph("zhongliang_main"),
            {"a_has_material": False, "d_points": [{"pose": "D"}], "c_points": [{"pose": "C"}],
             "keep_running": False},
            initial={"rear_bottles": bottles, "upper_url": "http://upper/zhongliang"},
        )
        self.assertTrue(result.success, result.message)
        self.assertEqual(poses, ["D", "C"])
        self.assertEqual(ops, ["pick_rear", "place_mesh", "pick_mesh_place", "place_slot"])
        self.assertEqual(https, ["end_command", "c_bin_full"])
        self.assertEqual(steps.steps, ["等待扫码", "等待放置"])
        self.assertEqual(result.context["rear_bottles"], [])

    def test_without_d_or_c_goes_home_then_charge(self):
        result, steps, poses, ops, https, _engine = _run(
            load_graph("zhongliang_main"),
            {"a_has_material": False, "d_points": [], "c_points": [], "keep_running": False},
        )
        self.assertTrue(result.success, result.message)
        self.assertEqual(poses, ["home", "charge"])
        self.assertEqual(ops, [])
        self.assertEqual(https, ["end_command"])
        self.assertEqual(steps.steps, ["空闲", "充电"])

    def test_no_d_leaves_100ml_for_c(self):
        bottles = [
            {"bottle_id": "only100", "volume_ml": 100, "mesh": "mesh_1", "slot": "s1", "placed": False},
        ]
        result, _steps, poses, ops, https, _engine = _run(
            load_graph("zhongliang_main"),
            {"a_has_material": False, "d_points": [], "c_points": [{"pose": "C"}], "keep_running": False},
            initial={"rear_bottles": bottles},
        )
        self.assertTrue(result.success, result.message)
        self.assertEqual(poses, ["C"])
        self.assertEqual(ops, ["pick_rear", "place_mesh", "pick_scan_place"])
        self.assertEqual(https, ["end_command", "c_bin_full"])
        self.assertEqual(result.context["rear_bottles"], [])

    def test_bind_skips_other_volumes_and_placed_rows(self):
        from programs.ZHONGLIANG.node_handlers import build_handler_registry
        handlers = build_handler_registry({}, None)
        ctx = FlowContext(variables={"rear_bottles": [
            {"bottle_id": "a", "volume_ml": 100, "placed": True},
            {"bottle_id": "b", "volume_ml": 200, "placed": False},
            {"bottle_id": "c", "volume_ml": 100, "placed": False},
        ]})
        node = FlowNode("bind", "bind_item", params={
            "list": "rear_bottles", "filter_field": "volume_ml", "filter_value": "100",
            "skip_placed": True,
        })
        self.assertTrue(handlers["bind_item"](node, ctx))
        self.assertTrue(ctx.get("has_item"))
        self.assertEqual(ctx.get("bound_bottle_id"), "c")

    def test_idle_wait_skips_the_five_minutes_in_dryrun(self):
        from programs.ZHONGLIANG.node_handlers import build_handler_registry
        handlers = build_handler_registry({}, None)
        node = FlowNode("wait", "idle_wait", params={"seconds": 300})
        started = time.time()
        self.assertTrue(handlers["idle_wait"](node, FlowContext(extra={"dryrun": True})))
        self.assertLess(time.time() - started, 0.5)
        zero = FlowNode("wait0", "idle_wait", params={"seconds": 0})
        self.assertTrue(handlers["idle_wait"](zero, FlowContext()))

    def test_process_begins_needs_a_connected_robot(self):
        from programs.ZHONGLIANG.ZHONGLIANG import ZhongliangHandler
        from core.flow_options import make_launch_guard
        handler = ZhongliangHandler({})
        # 机器人是否在线由命令分发层统一检查（BaseCmdDispatcher 的 PROCESS_BEGINS 前置检查），
        # 项目处理器里不再重复。
        error = make_launch_guard(handler, lambda: handler.robots)({"cmd_id": "begin-1"})
        self.assertIn("START_WORKING", error or "")
        self.assertIn("ZL_MATERIAL", handler.build_command_map())
        self.assertIn("ZL_SCAN_RESULT", handler.build_command_map())
        self.assertIn("ZL_CAN_PLACE", handler.build_command_map())


if __name__ == "__main__":
    unittest.main()
