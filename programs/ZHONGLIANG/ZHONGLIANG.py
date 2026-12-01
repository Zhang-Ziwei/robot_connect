"""中粮流程生命周期。

PROCESS_BEGINS 拉起当前激活的图。图本身停在「告知有物料」上，
上位机随后用 ZL_MATERIAL / ZL_SCAN_RESULT / ZL_CAN_PLACE 往下推。
后部暂存瓶记在处理器里，流程结束后仍在；RESET_SYSTEM 才清空。
"""

from __future__ import annotations

import os
import threading
from typing import Dict, Optional

from core.flow_engine import FlowEngine, FlowResult, NodeRecord, SignalBus
from core.flow_store import load_flow as _store_load_flow, require_one_enabled
from core.task_state_machine import ParallelTaskStateMachine
from infrastructure.config_loader import get_require_process_begins, load_config
from infrastructure.constants import ErrorCode, make_error_response, make_success_response
from infrastructure.error_logger import get_error_logger
from programs.ZHONGLIANG.constants import CAN_PLACE_EVENT, MATERIAL_EVENT, SCAN_EVENT
from programs.ZHONGLIANG.node_handlers import build_handler_registry, normalize_material_params


logger = get_error_logger()
_LOG = "ZHONGLIANG"
_EXTERNAL_FLOWS_DIR = "/config/flows"
_LOCAL_FLOWS_DIR = os.path.join(os.path.dirname(__file__), "flows")
_FLOW_ROBOT_ID = "robot_a"


def load_flow(flow_id: str):
    return _store_load_flow(flow_id, _LOCAL_FLOWS_DIR, _EXTERNAL_FLOWS_DIR)


class ZhongliangHandler:
    def __init__(self, robots: dict):
        self.robots = robots or {}
        self.task_state_machine = ParallelTaskStateMachine([_FLOW_ROBOT_ID])
        self._lifecycle_lock = threading.RLock()
        self._pause_event = threading.Event()
        self._pause_event.set()
        self._stop_event = threading.Event()
        self._signal_bus = SignalBus()
        self._engine: Optional[FlowEngine] = None
        self._engine_thread: Optional[threading.Thread] = None
        self._process_active = False
        self._state = {"rear_bottles": []}
        self._handlers = build_handler_registry(
            self.robots, self.task_state_machine,
            get_robot=self._get_robot, stop_event=self._stop_event,
        )
        if self._get_robot(_FLOW_ROBOT_ID) is not None and not get_require_process_begins():
            error = self._launch({})
            if error:
                logger.error(_LOG, error)

    def _get_robot(self, robot_id: str):
        return self.robots.get(robot_id)

    def _running(self) -> bool:
        return self._process_active or bool(self._engine_thread and self._engine_thread.is_alive())

    def _on_node_event(self, node_id: str, status: str, record: NodeRecord):
        if record.type in ("navigate", "send_operation", "condition", "bind_item", "list_get", "noop"):
            return
        label = (record.label or "").strip() or node_id
        if status == "running":
            print(f"▶ {label}", flush=True)
        elif status == "failure":
            print(f"✗ {label}：{record.message or '失败'}", flush=True)
        elif status == "success" and record.type in (
            "send_http", "wait_for_command", "update_step", "rear_buffer",
            "idle_wait", "delay", "sub_flow",
        ):
            detail = f"：{record.message}" if record.message else ""
            print(f"✓ {label}{detail}", flush=True)

    def _initial_context(self) -> Dict:
        settings = (load_config() or {}).get("zhongliang") or {}
        if not isinstance(settings, dict):
            settings = {}
        upper_url = settings.get("upper_url") if isinstance(settings.get("upper_url"), str) else ""
        bottles = [dict(item) for item in self._state.get("rear_bottles") or [] if isinstance(item, dict)]
        return {
            "robot_id": _FLOW_ROBOT_ID,
            "a_pose": "A",
            "keep_running": True,
            "upper_url": upper_url,
            "rear_bottles": bottles,
        }

    def _run_engine(self, engine: FlowEngine):
        try:
            result: FlowResult = engine.run(
                initial_context=self._initial_context(),
                extra={
                    "stop_event": self._stop_event,
                    "pause_event": self._pause_event,
                    "robots": self.robots,
                    "zhongliang_state": self._state,
                },
            )
            logger.info(_LOG, f"流程执行结束: status={result.status} message={result.message}")
            if engine.stop_event.is_set() or result.status == "stopped":
                self.task_state_machine.cancel_task()
            elif not result.success:
                self.task_state_machine.set_error(result.message or "流程执行失败")
        except Exception as exc:  # noqa: BLE001
            logger.exception_occurred(_LOG, "流程执行异常", exc)
            self.task_state_machine.set_error(f"流程执行异常: {exc}")
        finally:
            with self._lifecycle_lock:
                self.task_state_machine.mark_robot_done(_FLOW_ROBOT_ID)
                self._process_active = False

    def _launch(self, params=None):
        params = params or {}
        with self._lifecycle_lock:
            if self._running():
                return "上一轮流程尚未退出，请等待停止完成后重新开始"
            flow_id, graph, error = require_one_enabled(_LOCAL_FLOWS_DIR)
            if error:
                return error
            stop_event = threading.Event()
            pause_event = threading.Event()
            pause_event.set()
            signal_bus = SignalBus()
            engine = FlowEngine(
                graph,
                handlers=self._handlers,
                pause_event=pause_event,
                stop_event=stop_event,
                on_event=self._on_node_event,
                signal_bus=signal_bus,
                flow_loader=load_flow,
            )
            errors = engine.validate()
            if errors:
                return "流程图校验失败: " + "; ".join(errors)
            self._stop_event = stop_event
            self._pause_event = pause_event
            self._signal_bus = signal_bus
            self._engine = engine
            self._process_active = True
            self.task_state_machine.start_task(params.get("cmd_id") or "ZHONGLIANG")
            thread = threading.Thread(
                target=self._run_engine, args=(engine,), daemon=True, name="ZHONGLIANG-engine",
            )
            self._engine_thread = thread
            thread.start()
            logger.info(_LOG, f"已启动中粮流程 '{flow_id}'")
            return None

    def shutdown(self) -> bool:
        with self._lifecycle_lock:
            self._stop_event.set()
            self._pause_event.set()
            self.task_state_machine.cancel_task()
            thread = self._engine_thread
        if thread and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        self._state["rear_bottles"] = []
        return not bool(thread and thread.is_alive())

    def handle_process_begins(self, cmd_data: Dict) -> Dict:
        cmd_id = cmd_data.get("cmd_id")
        params = cmd_data.get("params") if isinstance(cmd_data.get("params"), dict) else {}
        with self._lifecycle_lock:
            if self._running():
                return make_error_response(
                    ErrorCode.ROBOT_BUSY,
                    "中粮流程仍在运行。请先 PROCESS_ENDED，再重新开始。",
                    cmd_id=cmd_id,
                )
            if self._get_robot(_FLOW_ROBOT_ID) is None:
                return make_error_response(
                    ErrorCode.ROBOT_NOT_FOUND,
                    "请先发送 START_WORKING 连接 robot_a",
                    cmd_id=cmd_id,
                )
            error = self._launch(dict(params, cmd_id=cmd_id))
            if error:
                self._process_active = False
                return make_error_response(ErrorCode.CMD_EXECUTION_ERROR, error, cmd_id=cmd_id)
        return make_success_response("中粮流程已启动，等待上位机 ZL_MATERIAL", cmd_id=cmd_id)

    def handle_process_paused(self, cmd_data: Dict) -> Dict:
        cmd_id = cmd_data.get("cmd_id")
        with self._lifecycle_lock:
            if not self._running() or self._stop_event.is_set():
                return make_error_response(ErrorCode.TASK_NOT_FOUND, "当前没有正在运行的流程", cmd_id=cmd_id)
            self._pause_event.clear()
        return make_success_response("流程将在当前节点完成后暂停", cmd_id=cmd_id)

    def handle_process_resumed(self, cmd_data: Dict) -> Dict:
        cmd_id = cmd_data.get("cmd_id")
        with self._lifecycle_lock:
            if not self._running() or self._stop_event.is_set():
                return make_error_response(ErrorCode.TASK_NOT_FOUND, "当前没有可恢复的流程", cmd_id=cmd_id)
            self._pause_event.set()
        return make_success_response("流程已恢复", cmd_id=cmd_id)

    def handle_process_ended(self, cmd_data: Dict) -> Dict:
        with self._lifecycle_lock:
            self._stop_event.set()
            self._pause_event.set()
            self.task_state_machine.cancel_task()
        return make_success_response("流程结束请求已接收，等待在途节点退出后可重新开始", cmd_id=cmd_data.get("cmd_id"))

    def _handle_signal(self, event: str, cmd_data: Dict, idle_message: str) -> Dict:
        cmd_id = cmd_data.get("cmd_id")
        params = cmd_data.get("params") if isinstance(cmd_data.get("params"), dict) else {}
        if event == MATERIAL_EVENT:
            params = normalize_material_params(params)
        with self._lifecycle_lock:
            waiting = (
                self._running() and not self._stop_event.is_set() and self._engine is not None
                and self._engine.is_waiting_for(event)
            )
            if not waiting or self._signal_bus.wait(event, timeout=0):
                return make_error_response(ErrorCode.TASK_NOT_FOUND, idle_message, cmd_id=cmd_id)
            self._signal_bus.fire(event, data=params)
        return make_success_response(f"已接收 {event}", cmd_id=cmd_id)

    def handle_material(self, cmd_data: Dict) -> Dict:
        return self._handle_signal(MATERIAL_EVENT, cmd_data, "当前流程没有在等「告知有物料」")

    def handle_scan(self, cmd_data: Dict) -> Dict:
        return self._handle_signal(SCAN_EVENT, cmd_data, "当前流程没有在等扫码结果")

    def handle_can_place(self, cmd_data: Dict) -> Dict:
        return self._handle_signal(CAN_PLACE_EVENT, cmd_data, "当前流程没有在等可以放置")

    def build_command_map(self) -> Dict:
        return {
            "PROCESS_BEGINS": self.handle_process_begins,
            "PROCESS_PAUSED": self.handle_process_paused,
            "PROCESS_RESUMED": self.handle_process_resumed,
            "PROCESS_ENDED": self.handle_process_ended,
            MATERIAL_EVENT: self.handle_material,
            SCAN_EVENT: self.handle_scan,
            CAN_PLACE_EVENT: self.handle_can_place,
        }
