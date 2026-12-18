"""演练：机器人走本机 mock，PLC 走内存替身，不连现场。"""

from __future__ import annotations

import threading

from core.flow_store import load_flow as _store_load_flow
from core.task_state_machine import ParallelTaskStateMachine
from programs.BLOCK_TEST.node_handlers import build_handler_registry
from programs.BLOCK_TEST.standin import SendLog, memory_plc
from programs.XINXIANG.dryrun_adapter import connect_dryrun_robots, disconnect_dryrun_robots

_DIR_FLOWS = __import__("os").path.join(__import__("os").path.dirname(__file__), "flows")

MOCK_HINT = "cd mock_rosbridge && python mock_rosbridge_server.py"
DEFAULT_DRYRUN_SIGNALS = {"MANUAL_RESET_COMPLETED": {}}
DRYRUN_CONTEXT = {"robot_id": "robot_a"}


def build_dryrun_engine_inputs(signal_bus, stop_event: threading.Event, signals=None):
    robots = connect_dryrun_robots()
    task_state_machine = ParallelTaskStateMachine(list(robots) or ["robot_a"])
    handlers = build_handler_registry(
        robots, task_state_machine, get_robot=robots.get, stop_event=stop_event,
        plc=memory_plc(), log=SendLog(), http_started=False,
    )
    # 引擎只认节点类型。探测对象留在闭包里，不注册成节点。
    handlers.pop("_plc", None)
    handlers.pop("_log", None)
    auto_fire_thread = threading.Thread(target=stop_event.wait, daemon=True, name="BLOCK_TEST-dryrun")
    return handlers, robots, task_state_machine, auto_fire_thread


def load_flow(flow_id):
    return _store_load_flow(flow_id, _DIR_FLOWS, None)
