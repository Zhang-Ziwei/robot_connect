"""双机台流程：左右分工、仪器子流程，以及 PLC 节点能选中另一台设备。"""
import json
import time
import unittest
from pathlib import Path

from core.flow_engine import FlowEngine, FlowNode, SignalBus
from core.flow_engine import FlowContext
from core.plc_nodes import build_plc_handlers
from plc_controller.common_plc import MemoryPlcClient
from programs.ZHANTING.node_handlers import build_handler_registry

ROOT = Path(__file__).resolve().parents[1]
FLOWS = ROOT / "programs" / "ZHANTING" / "flows"


def load(fid):
    return json.loads((FLOWS / f"{fid}.json").read_text(encoding="utf-8"))


class TestZhantingDualFlow(unittest.TestCase):
    def test_graphs_validate_and_dryrun_orders_both_stations(self):
        handlers = build_handler_registry({}, None)
        ops = []

        def send_op(node, ctx):
            task = str(node.params.get("task") or "")
            if not task.strip():
                return False
            ops.append((node.params.get("robot_id"), task))
            return True

        handlers["send_operation"] = send_op
        for fid in (
            "zhanting_dual", "zhanting_open_and_pour", "zhanting_left", "zhanting_right",
            "zhanting_iso_start", "zhanting_iso_reset",
            "zhanting_titration_start", "zhanting_titration_reset",
            "zhanting_unload_ready",
        ):
            errors = FlowEngine(load(fid), handlers=handlers, flow_loader=load).validate()
            self.assertEqual(errors, [], fid)

        bus = SignalBus()
        bus.fire("PROCESS_BEGINS", {})
        bus.fire("ZHANTING_LOADED", {})
        result = FlowEngine(
            load("zhanting_dual"), handlers=handlers, signal_bus=bus, flow_loader=load,
        ).run(extra={"dryrun": True})
        self.assertTrue(result.success, result.message)
        ids = [record.node_id for record in result.trace]
        by_id = {}
        for record in result.trace:
            by_id.setdefault(record.node_id, record)
        self.assertLess(ids.index("arm_pour"), ids.index("open_finish"))
        self.assertLess(ids.index("open_finish"), ids.index("mark_open_done"))
        self.assertLess(ids.index("mark_open_done"), ids.index("qr"))
        self.assertLess(ids.index("send_operation_2"), ids.index("titrate"))
        self.assertLess(by_id["open_finish"].ended_at, by_id["qr"].started_at)
        self.assertLess(by_id["open_finish"].ended_at, by_id["titrate"].started_at)
        self.assertLess(by_id["send_operation_2"].ended_at, by_id["titrate"].started_at)
        self.assertLess(ids.index("qr"), ids.index("pure_1"))
        self.assertLess(ids.index("titrate"), ids.index("pick_titrator"))
        self.assertLess(ids.index("pick_titrator"), ids.index("iso_run"))
        self.assertLess(ids.index("iso_run"), ids.index("pick_beaker"))
        self.assertLess(ids.index("pick_beaker"), ids.index("tit_run"))
        self.assertLess(ids.index("pure_2"), ids.index("dispense_join"))
        self.assertLess(ids.index("detect_dispense"), ids.index("dispense_join"))
        self.assertLess(ids.index("dispense_join"), ids.index("arm_close"))
        self.assertLess(ids.index("dispense_join"), ids.index("detect_start"))
        self.assertLess(ids.index("close_finish"), ids.index("finish_join"))
        self.assertLess(ids.index("detect_finish"), ids.index("finish_join"))
        self.assertLess(ids.index("finish_join"), ids.index("end"))
        self.assertLess(ids.index("pick_titrator"), ids.index("end"))
        self.assertNotIn("wait_timeout", ids)
        self.assertEqual([item[0] for item in ops if item[1] == "pure_water"], ["robot_b", "robot_b"])
        self.assertEqual([item[0] for item in ops if item[1] == "titration"], ["robot_a"])
        self.assertTrue(load("zhanting_dual")["enabled"])
        self.assertFalse(load("zhanting_main")["enabled"])
        # 开盖倒液整段收在子流程里；主图上只留一个块，失败处理不再横穿主图
        main = {n["id"]: n for n in load("zhanting_dual")["nodes"]}
        self.assertEqual(main["open_pour"]["params"]["flow"], "zhanting_open_and_pour")
        for moved in ("arm_open", "open_start", "arm_pour", "open_finish", "mark_open_failed"):
            self.assertNotIn(moved, main)
        self.assertEqual(load("zhanting_open_and_pour").get("role"), "subflow")

    def test_left_station_waits_for_both_prepare_and_pour(self):
        handlers = build_handler_registry({}, None)

        def send_op(node, ctx):
            return str(node.params.get("task") or "") != "left_robot_prepare"

        handlers["send_operation"] = send_op
        bus = SignalBus()
        bus.fire("PROCESS_BEGINS", {})
        bus.fire("ZHANTING_LOADED", {})
        result = FlowEngine(
            load("zhanting_dual"), handlers=handlers, signal_bus=bus, flow_loader=load,
        ).run(extra={"dryrun": True})
        ids = [record.node_id for record in result.trace]
        self.assertFalse(result.success)
        self.assertIn("open_finish", ids)
        self.assertIn("qr", ids)
        self.assertNotIn("titrate", ids)

        handlers = build_handler_registry({}, None)
        http = handlers["send_http"]

        def send_http(node, ctx):
            if node.id == "arm_pour":
                return False
            return http(node, ctx)

        handlers["send_http"] = send_http
        handlers["send_operation"] = lambda node, ctx: bool(str(node.params.get("task") or "").strip())
        bus = SignalBus()
        bus.fire("PROCESS_BEGINS", {})
        bus.fire("ZHANTING_LOADED", {})
        result = FlowEngine(
            load("zhanting_dual"), handlers=handlers, signal_bus=bus, flow_loader=load,
        ).run(extra={"dryrun": True})
        ids = [record.node_id for record in result.trace]
        self.assertFalse(result.success)
        self.assertIn("arm_pour", ids)
        self.assertIn("mark_open_failed", ids)
        self.assertNotIn("open_finish", ids)
        self.assertNotIn("titrate", ids)
        self.assertNotIn("qr", ids)

    def test_right_station_does_not_wait_for_prepare(self):
        handlers = build_handler_registry({}, None)

        def send_op(node, ctx):
            if str(node.params.get("task") or "") == "left_robot_prepare":
                time.sleep(0.6)
            return bool(str(node.params.get("task") or "").strip())

        handlers["send_operation"] = send_op
        bus = SignalBus()
        bus.fire("PROCESS_BEGINS", {})
        bus.fire("ZHANTING_LOADED", {})
        result = FlowEngine(
            load("zhanting_dual"), handlers=handlers, signal_bus=bus, flow_loader=load,
        ).run(extra={"dryrun": True})
        self.assertTrue(result.success, result.message)
        by_id = {}
        for record in result.trace:
            by_id.setdefault(record.node_id, record)
        self.assertLess(by_id["qr"].started_at, by_id["send_operation_2"].ended_at)
        self.assertLess(by_id["send_operation_2"].ended_at, by_id["titrate"].started_at)
        self.assertLess(by_id["open_finish"].ended_at, by_id["titrate"].started_at)

    def test_named_plc_device_does_not_write_the_default_client(self):
        default = MemoryPlcClient({
            "enabled": True, "protocol": "memory",
            "points": {"command": {"type": "INT", "access": "write", "initial": 0}},
        })
        iso = MemoryPlcClient({
            "enabled": True, "protocol": "memory",
            "points": {"command": {"type": "INT", "access": "write", "initial": 0}},
        })
        handler = build_plc_handlers(client=default)["plc_write"]
        ctx = FlowContext(extra={
            "plc_client": default,
            "plc_device_configs": {"iso": iso.config},
            "_plc_device_clients": {"iso": iso},
        })
        node = FlowNode(
            id="w", type="plc_write", label="",
            params={"device": "iso", "point": "command", "value": 1},
        )
        self.assertTrue(handler(node, ctx))
        self.assertEqual(iso.values["command"], 1)
        self.assertEqual(default.values["command"], 0)


if __name__ == "__main__":
    unittest.main()
