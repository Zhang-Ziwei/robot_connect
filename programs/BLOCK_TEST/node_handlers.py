"""功能块测试项目只挂通用块。

项目专有块留在各自项目里，不在这里建图，也不出现在这个项目的节点面板上。
"""

from __future__ import annotations

from typing import Dict

from core.common_nodes import COMMON_NODE_TYPE_SCHEMAS
from core.http_nodes import build_http_handlers
from core.plc_nodes import build_plc_handlers
from core.robot_nodes import build_robot_handlers
from core.task_state_machine import ParallelTaskStateMachine
from programs.BLOCK_TEST.constants import NavigationPose
from programs.BLOCK_TEST.standin import HttpProbe, SendLog, memory_plc

COMMON_NODES = list(COMMON_NODE_TYPE_SCHEMAS)
SERVICE_OPTIONS = ["robot_task"]
STEP_OPTIONS = ["自测步骤"]
HIDDEN_NODE_TYPES: list = []
NODE_TYPE_SCHEMAS: Dict[str, Dict] = {}


def build_handler_registry(robots=None, task_state_machine=None, get_robot=None,
                           stop_event=None, plc=None, log: SendLog = None,
                           http_started=True, network=False):
    """network=True 时 PLC 按 robot_config 去连。演练保持 network=False，不向 18200 发报文。"""
    robots = robots if robots is not None else {}
    if task_state_machine is None:
        task_state_machine = ParallelTaskStateMachine(list(robots) or ["robot_a"])
    log = log or SendLog()
    if network:
        from plc_controller.common_plc import client_from_config
        plc = plc or client_from_config()
        http_started = False
    else:
        plc = plc or memory_plc()
    if http_started:
        HttpProbe.start()

    handlers = {
        **build_robot_handlers(
            robots, task_state_machine, NavigationPose,
            get_robot=get_robot, stop_event=stop_event,
        ),
        **build_http_handlers(stop_event=stop_event),
        **build_plc_handlers(client=plc, stop_event=stop_event),
    }
    handlers["_plc"] = plc
    handlers["_log"] = log
    return handlers
