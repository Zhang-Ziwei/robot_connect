"""中粮演练：机器人连接本地 mock，上位机 HTTP 由通用节点模拟。"""

from __future__ import annotations

import threading

from core.flow_store import load_flow as _store_load_flow
from core.task_state_machine import ParallelTaskStateMachine
from programs.XINXIANG.dryrun_adapter import MOCK_ROBOTS, connect_dryrun_robots
from programs.ZHONGLIANG.constants import CAN_PLACE_EVENT, MATERIAL_EVENT, SCAN_EVENT
from programs.ZHONGLIANG.node_handlers import build_handler_registry
from programs.ZHONGLIANG.ZHONGLIANG import _EXTERNAL_FLOWS_DIR, _LOCAL_FLOWS_DIR


DEFAULT_DRYRUN_SIGNALS = {
    MATERIAL_EVENT: {
        "a_has_material": False,
        "d_points": [],
        "c_points": [],
        "keep_running": False,
    },
    SCAN_EVENT: {"scan_ok": True},
    CAN_PLACE_EVENT: {},
}
DRYRUN_CONTEXT = {"robot_id": "robot_a", "upper_url": "http://127.0.0.1/zhongliang"}


def build_dryrun_engine_inputs(signal_bus, stop_event: threading.Event, signals=None):
    robots = connect_dryrun_robots()
    task_state_machine = ParallelTaskStateMachine(list(robots) or ["robot_a"])
    handlers = build_handler_registry(
        robots, task_state_machine, get_robot=robots.get, stop_event=stop_event,
    )
    auto_fire_thread = threading.Thread(
        target=stop_event.wait, daemon=True, name="ZHONGLIANG-dryrun",
    )
    return handlers, robots, task_state_machine, auto_fire_thread


def load_flow(flow_id):
    return _store_load_flow(flow_id, _LOCAL_FLOWS_DIR, _EXTERNAL_FLOWS_DIR)
