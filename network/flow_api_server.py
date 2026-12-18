"""
network/flow_api_server.py

图形化流程编辑器的后端 API 服务（独立端口，与命令端口 network/http_server.py 完全分开，
互不影响；实现风格与其保持一致，同样基于标准库 http.server，不引入额外依赖）。

职责：
    1. 托管 flow_editor/ 下的静态页面（拖拽画布 GUI，零构建依赖，见该目录 README）
    2. 提供流程 JSON 的加载 / 保存 / 校验 / 版本回滚 / 导出导入（软件更新迁移）接口
    3. 提供"演练"（dry-run）接口：用连接 mock_rosbridge_server 的临时机器人跑一遍流程，
       返回逐节点执行轨迹，供前端在画布上高亮回放
    4. 托管「主程序输出」页：读取 main.py 镜像到 logs/main_console.log 的终端日志

多项目支持方式：每个支持"图形化编排"的项目提供一个 adapter 模块（当前只有
``programs/WRC_FLOW/dryrun_adapter.py``），在下面的 ``PROJECT_ADAPTERS`` 里注册一行即可，
本文件不需要认识任何项目的具体业务。

启动方式：
    python3 -m network.flow_api_server
或在 main.py 里跟命令 HTTP 服务器一起启动（可选）。
"""

from __future__ import annotations

import atexit
import copy
import errno
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, quote, unquote, urlparse

from infrastructure.error_logger import get_error_logger
from infrastructure.config_loader import get_flow_api_server_config
from core.common_nodes import COMMON_NODE_TYPE_SCHEMAS
from core.flow_options import build_services, get_signal_params, merge_signal_options, normalize_signal_names
from infrastructure.auth import (
    Perm, PROJECT_SCOPED_PERMS, ROLE_LABELS, Role,
    has_any_account, load_auth_config, login as auth_login,
    login_mode as auth_login_mode, logout as auth_logout, principal_for_token,
    status_line as auth_status_line,
)
from core.flow_engine import (
    FlowEngine, FlowResult, NodeRecord, SignalBus,
    validate_flow_graph, BUILTIN_NODE_TYPE_SCHEMAS,
)
from core.flow_store import (
    canonical_flow_id,
    safe_flow_id,
    list_flow_summaries as _store_list_flow_summaries,
    load_flow as _store_load_flow,
)

FLOW_PACK_FORMAT = "robot_connect.flow_pack"
FLOW_PACK_VERSION = 1

logger = get_error_logger()
_LOG = "FlowAPIServer"

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_EDITOR_STATIC_DIR = os.path.join(_REPO_ROOT, "flow_editor")
_CONSOLE_LOG = os.path.join(_REPO_ROOT, "logs", "main_console.log")
_CONSOLE_CHUNK = 256 * 1024

# 编辑器保存流程 / 配置 / 点位时，把旧文件拷到同目录 ``.backups/``，只留最近若干份。
_BACKUP_DIR_NAME = ".backups"
_BACKUP_KEEP = 10

# Docker 外部挂载的流程配置目录优先级高于项目内置目录，与 core/FLOW_ENGINE_GUIDE.md 第 7 节一致
_EXTERNAL_FLOWS_DIR = "/config/flows"


# ──────────────────────────────────────────────────────────────────────────────
# 项目适配器注册表——新增一个支持图形化编排的项目时，在这里加一行即可
# ──────────────────────────────────────────────────────────────────────────────

def _load_wrc_flow_adapter():
    from programs.WRC_FLOW import dryrun_adapter, node_handlers
    return {
        "display_name": "WRC",
        "local_flows_dir": os.path.join(_REPO_ROOT, "programs", "WRC_FLOW", "flows"),
        "project_node_schemas": node_handlers.NODE_TYPE_SCHEMAS,
        "common_nodes": node_handlers.COMMON_NODES,
        "hidden_node_types": node_handlers.HIDDEN_NODE_TYPES,
        "known_handler_types": (
            list(node_handlers.NODE_TYPE_SCHEMAS.keys()) + list(node_handlers.COMMON_NODES)
        ),
        "dryrun_adapter": dryrun_adapter,
        "poses_project": "WRC_FLOW",
        "poses_config_dir": os.path.join(_REPO_ROOT, "programs", "WRC_FLOW"),
        "robot_options": ["robot_a", "robot_b", "robot_c"],
        "step_options": [],   # WRC 的步骤名是自由文本，不做枚举
        "service_options": node_handlers.SERVICE_OPTIONS,
        # WRC_FLOW 的流程靠 PROCESS_BEGINS 常驻循环，中途只等人工复位这一个信号
        "command_options": ["PROCESS_BEGINS", "MANUAL_RESET_COMPLETED", "manual_reset"],
        "exclusive_enabled_flow": True,
        "run_control": {
            "hint": (
                "START_WORKING 只连机器人。「流程开始」才打开已激活的那份展会图。"
                "图上等待人工复位时点「人工复位」，不要再发 PROCESS_BEGINS。"
                "备选图关掉「激活」。main.py 的 active_project 必须是 WRC_FLOW。"
            ),
            "buttons": [
                {"action": "begin", "text": "启动", "cmd": "START_WORKING", "group": "power",
                 "hint": "连接机器人、下发导航地图等初始化。完成后即可随时接收业务命令。"},
                {"action": "reset_system", "text": "重置系统", "cmd": "RESET_SYSTEM",
                 "group": "power", "confirm": True, "danger": True,
                 "hint": "清调度侧记忆（任务状态、忙闲等）并休眠。需再次启动才能收命令。",
                 "confirm_message": (
                     "重置主要作用于调度系统本身：抹掉任务状态、忙闲等记忆参数，"
                     "断开连接并回到休眠。\n"
                     "不是一条发给机器人的业务动作。重置后需再次「启动」才能收命令。\n\n"
                     "确定发送 RESET_SYSTEM？"
                 )},
                {"action": "process_begins", "text": "流程开始", "cmd": "PROCESS_BEGINS",
                 "group": "flow",
                 "hint": "打开已激活的流程图。先「启动」连上机器人，本条只发一次；之后用「人工复位」。"},
                {"action": "pause", "text": "流程暂停", "cmd": "PROCESS_PAUSED", "group": "flow",
                 "hint": "暂停正在跑的调度流程，机器人保持已连接。"},
                {"action": "resume", "text": "流程恢复", "cmd": "PROCESS_RESUMED", "group": "flow",
                 "hint": "从暂停处继续调度流程。"},
                {"action": "end", "text": "流程结束", "cmd": "PROCESS_ENDED", "group": "flow",
                 "confirm": True,
                 "hint": "安全终止当前调度流程。",
                 "confirm_message": "确定发送 PROCESS_ENDED、结束当前调度流程吗？"},
                {"action": "manual_reset", "text": "人工复位",
                 "cmd": "MANUAL_RESET_COMPLETED", "group": "flow",
                 "hint": "唤醒流程里等待人工复位的节点。"},
                {"action": "cancel_op", "text": "操作取消", "group": "interrupt",
                 "disabled": True,
                 "hint": "取消当前操作动作。需要操作以 Action 方式调用，并且操作代码支持。"},
                {"action": "cancel_nav", "text": "导航取消", "group": "interrupt",
                 "disabled": True,
                 "hint": "取消当前正在运行的导航任务。本项目暂未开放该命令。"},
            ],
            "command_templates": [
                {"label": "PROCESS_BEGINS",
                 "path": "test_commands/PROCESS_BEGINS_command.json"},
                {"label": "PROCESS_PAUSED",
                 "path": "test_commands/PROCESS_PAUSED_command.json"},
                {"label": "PROCESS_RESUMED",
                 "path": "test_commands/PROCESS_RESUMED_command.json"},
                {"label": "PROCESS_ENDED",
                 "path": "test_commands/PROCESS_ENDED_command.json"},
                {"label": "MANUAL_RESET_COMPLETED",
                 "path": "test_commands/MANUAL_RESET_COMPLETED_command.json"},
            ],
            "allowed_commands": [
                "PROCESS_BEGINS", "PROCESS_PAUSED", "PROCESS_RESUMED",
                "PROCESS_ENDED", "MANUAL_RESET_COMPLETED",
                "START_WORKING", "RESET_SYSTEM", "GET_TASK_STATE",
            ],
        },
    }


def _load_kaiao_flow_adapter():
    from programs.KAIAO_FLOW import dryrun_adapter, node_handlers
    from programs.KAIAO_FLOW import KAIAO_FLOW
    return {
        "display_name": "KAIAO",
        "local_flows_dir": os.path.join(_REPO_ROOT, "programs", "KAIAO_FLOW", "flows"),
        "project_node_schemas": node_handlers.NODE_TYPE_SCHEMAS,
        "common_nodes": node_handlers.COMMON_NODES,
        "hidden_node_types": node_handlers.HIDDEN_NODE_TYPES,
        "known_handler_types": (
            list(node_handlers.NODE_TYPE_SCHEMAS.keys()) + list(node_handlers.COMMON_NODES)
        ),
        "dryrun_adapter": dryrun_adapter,
        "robot_options": ["robot_a", "robot_b"],
        "step_options": node_handlers.STEP_OPTIONS,
        "service_options": node_handlers.SERVICE_OPTIONS,
        "command_options": list(KAIAO_FLOW.ALL_COMMANDS) + [
            "PROCESS_BEGINS", "PROCESS_PAUSED", "PROCESS_RESUMED", "PROCESS_ENDED",
        ],
        "exclusive_enabled_flow": False,
        # 段名仍是 navigation_poses.KAIAO。文件在 programs/KAIAO_FLOW/robot_config.json，
        # 与「配置文件」和运行时点位加载同一份；有 /config/robot_config.json 时改那一份。
        "poses_project": "KAIAO",
        "poses_config_dir": os.path.join(_REPO_ROOT, "programs", "KAIAO_FLOW"),
        "waypoint_config_key": "kaiao_waypoint",
        "run_control": {
            "hint": (
                "PROCESS_BEGINS / PAUSED / ENDED 控制流程开关。"
                "本项目默认不强制 PROCESS_BEGINS（上位机用 PICK_BOX_TO_SP 等开任务）；"
                "若 robot_config.flow_control.require_process_begins=true 则必须先开开关。"
            ),
            "buttons": [
                {"action": "begin", "text": "启动", "cmd": "START_WORKING", "group": "power",
                 "hint": "连接机器人、下发导航地图等初始化。完成后即可随时接收业务命令。"},
                {"action": "reset_system", "text": "重置系统", "cmd": "RESET_SYSTEM",
                 "group": "power", "confirm": True, "danger": True,
                 "hint": "清调度侧记忆（任务状态、持箱、货架重量等）并休眠。需再次启动才能收命令。",
                 "confirm_message": (
                     "重置主要作用于调度系统本身：抹掉任务状态、忙闲、持箱、货架重量等记忆参数，"
                     "断开连接并回到休眠。\n"
                     "不是一条发给机器人的业务动作。重置后需再次「启动」才能收命令。\n\n"
                     "确定发送 RESET_SYSTEM？"
                 )},
                {"action": "pause", "text": "流程暂停", "cmd": "PROCESS_PAUSED", "group": "flow",
                 "hint": "暂停正在跑的流程图。"},
                {"action": "resume", "text": "流程恢复", "cmd": "PROCESS_RESUMED", "group": "flow",
                 "hint": "从暂停处继续。"},
                {"action": "end", "text": "流程结束", "cmd": "PROCESS_ENDED", "group": "flow",
                 "confirm": True,
                 "hint": "结束当前流程图任务。",
                 "confirm_message": "确定发送 PROCESS_ENDED、结束当前流程图吗？"},
                {"action": "cancel_op", "text": "操作取消", "group": "interrupt",
                 "disabled": True,
                 "hint": "取消当前操作动作。需要操作以 Action 方式调用，并且操作代码支持。"},
                {"action": "cancel_nav", "text": "导航取消", "cmd": "CANCEL_NAVIGATION",
                 "group": "interrupt",
                 "hint": "取消当前正在运行的导航任务。",
                 "command": {
                     "cmd_type": "CANCEL_NAVIGATION",
                     "params": {"robot_id": "robot_a", "goal_id": ""},
                 }},
            ],
            "command_templates": [
                {"label": "PROCESS_BEGINS",
                 "path": "test_commands/PROCESS_BEGINS_command.json"},
                {"label": "PICK_BOX_TO_SP（货架→AGV）",
                 "path": "test_commands/KAIAO_PICK_BOX_TO_SP_command.json"},
                {"label": "PICK_COMPONENT_TO_SP",
                 "path": "test_commands/KAIAO_PICK_COMPONENT_TO_SP_command.json"},
                {"label": "NAVIGATION",
                 "path": "test_commands/KAIAO_NAVIGATION_command.json"},
                {"label": "PICK_UP_BOX",
                 "path": "test_commands/KAIAO_PICK_UP_BOX_command.json"},
                {"label": "PUT_DOWN_BOX",
                 "path": "test_commands/KAIAO_PUT_DOWN_BOX_command.json"},
                {"label": "CANCEL_NAVIGATION",
                 "path": "test_commands/KAIAO_CANCEL_NAVIGATION_command.json"},
            ],
            "allowed_commands": [
                "PROCESS_BEGINS", "PROCESS_PAUSED", "PROCESS_RESUMED", "PROCESS_ENDED",
                "PICK_BOX_TO_SP", "PICK_COMPONENT_TO_SP", "NAVIGATION",
                "PICK_UP_BOX", "PUT_DOWN_BOX", "CANCEL_NAVIGATION",
                "START_WORKING", "RESET_SYSTEM", "GET_TASK_STATE",
            ],
        },
    }


def _load_const_flow_adapter():
    from programs.CONST_FLOW import dryrun_adapter, node_handlers
    return {
        "display_name": "ConST",
        "local_flows_dir": os.path.join(_REPO_ROOT, "programs", "CONST_FLOW", "flows"),
        "project_node_schemas": node_handlers.NODE_TYPE_SCHEMAS,
        "common_nodes": node_handlers.COMMON_NODES,
        # 处理器仍注册着（旧流程图能跑），只是不希望有人再拖它到新图上，
        # 理由见 node_handlers.HIDDEN_NODE_TYPES 的说明
        "hidden_node_types": node_handlers.HIDDEN_NODE_TYPES,
        "graph_validator": node_handlers.validate_graph,
        "known_handler_types": (
            list(node_handlers.NODE_TYPE_SCHEMAS.keys()) + list(node_handlers.COMMON_NODES)
        ),
        "dryrun_adapter": dryrun_adapter,
        "poses_project": "CONST_FLOW",
        "poses_config_dir": os.path.join(_REPO_ROOT, "programs", "CONST_FLOW"),
        "robot_options": ["robot_a"],
        "step_options": node_handlers.STEP_OPTIONS,
        "service_options": node_handlers.SERVICE_OPTIONS,
        "command_options": ["PROCESS_BEGINS", "CONST_HUMAN_HANDLED", "MANUAL_RESET_COMPLETED", "manual_reset"],
        "exclusive_enabled_flow": True,
        "run_control": {
            "hint": (
                "PROCESS_BEGINS 打开检定循环。去来料货架前会停在「等待人工复位完成」，"
                "这时点「人工复位完成」或发送 MANUAL_RESET_COMPLETED。本项目默认不强制 PROCESS_BEGINS（上位机/MQTT）；"
                "robot_config.flow_control.require_process_begins=true 时必须先发 PROCESS_BEGINS。"
            ),
            "buttons": [
                {"action": "begin", "text": "启动", "cmd": "START_WORKING", "group": "power",
                 "hint": "连接机器人。是否立刻开跑检定循环，看 flow_control.require_process_begins。"},
                {"action": "reset_system", "text": "重置系统", "cmd": "RESET_SYSTEM",
                 "group": "power", "confirm": True, "danger": True,
                 "hint": "停自动流程、断开 MQTT 与机器人，回到休眠。",
                 "confirm_message": "确定发送 RESET_SYSTEM？自动检定循环会停。"},
                {"action": "pause", "text": "流程暂停", "cmd": "PROCESS_PAUSED", "group": "flow",
                 "hint": "暂停正在跑的检定循环。"},
                {"action": "resume", "text": "流程恢复", "cmd": "PROCESS_RESUMED", "group": "flow",
                 "hint": "从暂停处继续。"},
                {"action": "end", "text": "流程结束", "cmd": "PROCESS_ENDED", "group": "flow",
                 "confirm": True,
                 "hint": "停止自动循环，需再次启动才会再跑。",
                 "confirm_message": "确定结束当前 ConST 自动循环吗？"},
                {"action": "human_handled", "text": "人工复位完成",
                 "cmd": "MANUAL_RESET_COMPLETED", "group": "flow",
                 "hint": "发送 MANUAL_RESET_COMPLETED：唤醒「等待人工复位完成」，然后才会导航到来料货架。同时清除心跳里的 needHuman。"},
                {"action": "cancel_op", "text": "操作取消", "group": "interrupt",
                 "disabled": True,
                 "hint": "当前动作走 Service，没有操作取消。"},
                {"action": "cancel_nav", "text": "导航取消", "cmd": "CANCEL_NAVIGATION",
                 "group": "interrupt",
                 "hint": "取消当前正在运行的导航任务。",
                 "command": {
                     "cmd_type": "CANCEL_NAVIGATION",
                     "params": {"robot_id": "robot_a", "goal_id": ""},
                 }},
            ],
            "command_templates": [
                {"label": "PROCESS_BEGINS",
                 "path": "test_commands/PROCESS_BEGINS_command.json"},
                {"label": "MANUAL_RESET_COMPLETED",
                 "path": "test_commands/MANUAL_RESET_COMPLETED_command.json"},
            ],
            "allowed_commands": [
                "START_WORKING", "RESET_SYSTEM", "GET_TASK_STATE",
                "PROCESS_BEGINS", "PROCESS_PAUSED", "PROCESS_RESUMED", "PROCESS_ENDED",
                "CONST_HUMAN_HANDLED", "MANUAL_RESET_COMPLETED", "CANCEL_NAVIGATION",
            ],
        },
    }


def _load_xinxiang_adapter():
    from programs.XINXIANG import dryrun_adapter, node_handlers
    return {
        "display_name": "新乡",
        "local_flows_dir": os.path.join(_REPO_ROOT, "programs", "XINXIANG", "flows"),
        "project_node_schemas": node_handlers.NODE_TYPE_SCHEMAS,
        "common_nodes": node_handlers.COMMON_NODES,
        "known_handler_types": (
            list(node_handlers.NODE_TYPE_SCHEMAS.keys()) + list(node_handlers.COMMON_NODES)
        ),
        "dryrun_adapter": dryrun_adapter,
        "poses_project": "XINXIANG",
        "poses_config_dir": os.path.join(_REPO_ROOT, "programs", "XINXIANG"),
        "robot_options": ["robot_a"],
        "step_options": node_handlers.STEP_OPTIONS,
        "service_options": node_handlers.SERVICE_OPTIONS,
        "command_options": ["PROCESS_BEGINS"],
        "exclusive_enabled_flow": True,
        "run_control": {
            "hint": (
                "「启动」只连机器人。「流程开始」发 PROCESS_BEGINS，打开已激活的线性流程。"
                "也可在「模拟 HTTP 发送」里下发同一条。main.py 的 active_project 必须是 XINXIANG。"
            ),
            "buttons": [
                {"action": "begin", "text": "启动", "cmd": "START_WORKING", "group": "power",
                 "hint": "连接机器人、下发导航地图。完成后发 PROCESS_BEGINS 才开跑流程。"},
                {"action": "reset_system", "text": "重置系统", "cmd": "RESET_SYSTEM",
                 "group": "power", "confirm": True, "danger": True,
                 "hint": "停自动流程、断开机器人，回到休眠。",
                 "confirm_message": "确定发送 RESET_SYSTEM？自动循环会停。"},
                {"action": "process_begins", "text": "流程开始", "cmd": "PROCESS_BEGINS",
                 "group": "flow",
                 "hint": "打开已激活的流程图。先「启动」连上机器人，再点本按钮或发 HTTP。"},
                {"action": "pause", "text": "流程暂停", "cmd": "PROCESS_PAUSED", "group": "flow",
                 "hint": "暂停正在跑的流程。"},
                {"action": "resume", "text": "流程恢复", "cmd": "PROCESS_RESUMED", "group": "flow",
                 "hint": "从暂停处继续。"},
                {"action": "end", "text": "流程结束", "cmd": "PROCESS_ENDED", "group": "flow",
                 "confirm": True,
                 "hint": "停止自动循环，需再次「流程开始」才会再跑。",
                 "confirm_message": "确定结束当前新乡流程吗？"},
                {"action": "cancel_op", "text": "操作取消", "group": "interrupt",
                 "disabled": True,
                 "hint": "当前动作走 Service，没有操作取消。"},
                {"action": "cancel_nav", "text": "导航取消", "group": "interrupt",
                 "disabled": True,
                 "hint": "本项目暂未开放导航取消。"},
            ],
            "command_templates": [
                {"label": "PROCESS_BEGINS",
                 "path": "test_commands/PROCESS_BEGINS_command.json"},
            ],
            "allowed_commands": [
                "START_WORKING", "RESET_SYSTEM", "GET_TASK_STATE",
                "PROCESS_BEGINS", "PROCESS_PAUSED", "PROCESS_RESUMED", "PROCESS_ENDED",
            ],
        },
    }


def _load_zhanting_adapter():
    from programs.ZHANTING import dryrun_adapter, node_handlers
    return {
        "display_name": "展厅",
        "local_flows_dir": os.path.join(_REPO_ROOT, "programs", "ZHANTING", "flows"),
        "project_node_schemas": node_handlers.NODE_TYPE_SCHEMAS,
        "common_nodes": node_handlers.COMMON_NODES,
        "known_handler_types": list(node_handlers.NODE_TYPE_SCHEMAS) + list(node_handlers.COMMON_NODES),
        "dryrun_adapter": dryrun_adapter,
        "poses_project": "ZHANTING",
        "poses_config_dir": os.path.join(_REPO_ROOT, "programs", "ZHANTING"),
        "robot_options": ["robot_a", "robot_b"],
        "step_options": node_handlers.STEP_OPTIONS,
        "service_options": node_handlers.SERVICE_OPTIONS,
        "command_options": ["PROCESS_BEGINS", "ZHANTING_LOADED"],
        "exclusive_enabled_flow": True,
        "run_control": {
            "hint": "启动连接机器人；流程开始后等待人工上料，放好瓶子再点「上料完成」。实机 active_project 设为 ZHANTING。",
            "buttons": [
                {"action": "begin", "text": "启动", "cmd": "START_WORKING", "group": "power"},
                {"action": "reset_system", "text": "重置系统", "cmd": "RESET_SYSTEM", "group": "power", "confirm": True, "danger": True},
                {"action": "process_begins", "text": "流程开始", "cmd": "PROCESS_BEGINS", "group": "flow"},
                {"action": "loaded", "text": "上料完成", "cmd": "ZHANTING_LOADED", "group": "flow",
                 "hint": "人工放好瓶子后确认，仅在流程等待上料时有效。"},
                {"action": "pause", "text": "流程暂停", "cmd": "PROCESS_PAUSED", "group": "flow"},
                {"action": "resume", "text": "流程恢复", "cmd": "PROCESS_RESUMED", "group": "flow"},
                {"action": "end", "text": "流程结束", "cmd": "PROCESS_ENDED", "group": "flow", "confirm": True},
            ],
            "command_templates": [
                {"label": "PROCESS_BEGINS", "path": "test_commands/PROCESS_BEGINS_command.json"},
                {"label": "人工上料完成", "path": "test_commands/ZHANTING_LOADED_command.json"},
            ],
            "allowed_commands": ["START_WORKING", "RESET_SYSTEM", "GET_TASK_STATE", "PROCESS_BEGINS",
                                 "ZHANTING_LOADED", "PROCESS_PAUSED", "PROCESS_RESUMED", "PROCESS_ENDED"],
        },
    }


def _load_zhongliang_adapter():
    from programs.ZHONGLIANG import dryrun_adapter, node_handlers
    return {
        "display_name": "中粮",
        "local_flows_dir": os.path.join(_REPO_ROOT, "programs", "ZHONGLIANG", "flows"),
        "project_node_schemas": node_handlers.NODE_TYPE_SCHEMAS,
        "common_nodes": node_handlers.COMMON_NODES,
        "hidden_node_types": node_handlers.HIDDEN_NODE_TYPES,
        "known_handler_types": list(node_handlers.NODE_TYPE_SCHEMAS) + list(node_handlers.COMMON_NODES),
        "dryrun_adapter": dryrun_adapter,
        "poses_project": "ZHONGLIANG",
        "poses_config_dir": os.path.join(_REPO_ROOT, "programs", "ZHONGLIANG"),
        "robot_options": ["robot_a"],
        "step_options": node_handlers.STEP_OPTIONS,
        "service_options": node_handlers.SERVICE_OPTIONS,
        "command_options": [
            "PROCESS_BEGINS", "ZL_MATERIAL", "ZL_SCAN_RESULT", "ZL_CAN_PLACE",
        ],
        "exclusive_enabled_flow": True,
        "run_control": {
            "hint": "启动连接机器人；流程开始后等待上位机 ZL_MATERIAL。实机把 active_project 设为 ZHONGLIANG，并填写 zhongliang.upper_url。",
            "buttons": [
                {"action": "begin", "text": "启动", "cmd": "START_WORKING", "group": "power"},
                {"action": "reset_system", "text": "重置系统", "cmd": "RESET_SYSTEM", "group": "power", "confirm": True, "danger": True},
                {"action": "process_begins", "text": "流程开始", "cmd": "PROCESS_BEGINS", "group": "flow"},
                {"action": "pause", "text": "流程暂停", "cmd": "PROCESS_PAUSED", "group": "flow"},
                {"action": "resume", "text": "流程恢复", "cmd": "PROCESS_RESUMED", "group": "flow"},
                {"action": "end", "text": "流程结束", "cmd": "PROCESS_ENDED", "group": "flow", "confirm": True},
            ],
            "command_templates": [
                {"label": "告知有物料", "path": "test_commands/ZHONGLIANG_MATERIAL_command.json"},
                {"label": "A点无料，开始放置", "path": "test_commands/ZHONGLIANG_PLACE_command.json"},
                {"label": "扫码结果", "path": "test_commands/ZHONGLIANG_SCAN_command.json"},
                {"label": "可以放置", "path": "test_commands/ZHONGLIANG_CAN_PLACE_command.json"},
            ],
            "allowed_commands": [
                "START_WORKING", "RESET_SYSTEM", "GET_TASK_STATE",
                "PROCESS_BEGINS", "PROCESS_PAUSED", "PROCESS_RESUMED", "PROCESS_ENDED",
                "ZL_MATERIAL", "ZL_SCAN_RESULT", "ZL_CAN_PLACE",
            ],
        },
    }


def _load_block_test_adapter():
    from programs.BLOCK_TEST import dryrun_adapter, node_handlers
    return {
        "display_name": "功能块测试",
        "local_flows_dir": os.path.join(_REPO_ROOT, "programs", "BLOCK_TEST", "flows"),
        "project_node_schemas": node_handlers.NODE_TYPE_SCHEMAS,
        "common_nodes": node_handlers.COMMON_NODES,
        "hidden_node_types": node_handlers.HIDDEN_NODE_TYPES,
        "known_handler_types": (
            list(node_handlers.NODE_TYPE_SCHEMAS) + list(node_handlers.COMMON_NODES)
        ),
        "dryrun_adapter": dryrun_adapter,
        "poses_project": "BLOCK_TEST",
        "poses_config_dir": os.path.join(_REPO_ROOT, "programs", "BLOCK_TEST"),
        "robot_options": ["robot_a"],
        "step_options": node_handlers.STEP_OPTIONS,
        "service_options": node_handlers.SERVICE_OPTIONS,
        "command_options": ["MANUAL_RESET_COMPLETED", "manual_reset"],
        "exclusive_enabled_flow": True,
        "run_control": {
            "hint": "启动只连接机器人。流程开始才执行已激活的那一张图，并按节点上的地址真实发送。演练仍然不向外发送。同一时间只激活一张图。",
            "buttons": [
                {"action": "begin", "text": "启动", "cmd": "START_WORKING", "group": "power",
                 "hint": "连接机器人。完成后点「流程开始」才会跑已激活的图。"},
                {"action": "reset_system", "text": "重置系统", "cmd": "RESET_SYSTEM", "group": "power",
                 "confirm": True, "danger": True},
                {"action": "process_begins", "text": "流程开始", "cmd": "PROCESS_BEGINS", "group": "flow",
                 "hint": "执行当前已激活的那一张功能块图。先启动连上机器人。"},
                {"action": "pause", "text": "流程暂停", "cmd": "PROCESS_PAUSED", "group": "flow"},
                {"action": "resume", "text": "流程恢复", "cmd": "PROCESS_RESUMED", "group": "flow"},
                {"action": "end", "text": "流程结束", "cmd": "PROCESS_ENDED", "group": "flow",
                 "confirm": True},
            ],
            "command_templates": [
                {"label": "人工复位完成",
                 "path": "test_commands/MANUAL_RESET_COMPLETED_command.json"},
            ],
            "allowed_commands": [
                "START_WORKING", "RESET_SYSTEM", "GET_TASK_STATE",
                "PROCESS_BEGINS", "PROCESS_PAUSED", "PROCESS_RESUMED", "PROCESS_ENDED",
                "MANUAL_RESET_COMPLETED",
            ],
        },
    }


PROJECT_ADAPTERS = {
    "BLOCK_TEST": _load_block_test_adapter,
    "WRC_FLOW": _load_wrc_flow_adapter,
    "KAIAO_FLOW": _load_kaiao_flow_adapter,
    "CONST_FLOW": _load_const_flow_adapter,
    "XINXIANG": _load_xinxiang_adapter,
    "ZHANTING": _load_zhanting_adapter,
    "ZHONGLIANG": _load_zhongliang_adapter,
}

# 缓存已加载的 adapter（避免每个请求都重新 import）
_adapter_cache: Dict[str, Dict[str, Any]] = {}


def _get_adapter(project: str) -> Optional[Dict[str, Any]]:
    if project not in PROJECT_ADAPTERS:
        return None
    if project not in _adapter_cache:
        _adapter_cache[project] = PROJECT_ADAPTERS[project]()
    return _adapter_cache[project]


# ──────────────────────────────────────────────────────────────────────────────
# 流程文件读写（沿用现有配置分层习惯：docker 外部优先，项目内置兜底）
# ──────────────────────────────────────────────────────────────────────────────

def _project_path_parts(path: str) -> List[str]:
    """/api/projects/{project}/... 按段拆开，并把百分号编码还原成中文。"""
    raw = path[len("/api/projects/"):].strip("/")
    return [unquote(p) for p in raw.split("/") if p]


def _list_flow_ids(adapter: Dict[str, Any]) -> List[str]:
    return [row["id"] for row in _list_flow_summaries(adapter)]


def _list_flow_summaries(adapter: Dict[str, Any]) -> List[Dict[str, Any]]:
    return _store_list_flow_summaries(adapter["local_flows_dir"], _EXTERNAL_FLOWS_DIR)


def _disable_other_enabled_flows(adapter: Dict[str, Any], keep_id: str) -> List[str]:
    """同一项目只允许一份激活时，把其它已激活的图关掉。"""
    disabled = []
    for flow_id in _list_flow_ids(adapter):
        if flow_id == keep_id:
            continue
        graph = _read_flow(adapter, flow_id)
        if not graph or not graph.get("enabled"):
            continue
        graph["enabled"] = False
        _write_flow(adapter, flow_id, graph)
        disabled.append(flow_id)
    return disabled


def _read_flow(adapter: Dict[str, Any], flow_id: str) -> Optional[Dict[str, Any]]:
    return _store_load_flow(flow_id, adapter["local_flows_dir"], _EXTERNAL_FLOWS_DIR)


#: 保存时不能丢的元信息字段。role 尤其要紧：它标记一张图是子流程还是可独立运行的
#: 入口，丢了会被当成入口，导致单入口项目报"同时激活了多份流程"而跑不起来。
#: layout 是编辑器的流向（上→下 / 左→右），丢了就按坐标重新猜，可能和作者选的不一样。
_META_FIELDS = ("id", "name", "description", "role", "layout", "review_items")


def _keep_meta_fields(adapter: Dict[str, Any], flow_id: str, graph: Dict[str, Any]):
    """
    客户端没带元信息字段时，从磁盘上的旧版本补回来。

    前端已经会透传这些字段，这里是第二道保险：导入流程包、第三方脚本直接 POST
    这类路径未必带全，而丢一次 role 的代价是现场主流程起不来。
    """
    if not isinstance(graph, dict):
        return
    missing = [f for f in _META_FIELDS if f not in graph]
    if not missing:
        return
    old = _read_flow(adapter, flow_id)
    if not isinstance(old, dict):
        return
    for field in missing:
        if field in old:
            graph[field] = old[field]
            logger.info(_LOG, f"流程 '{flow_id}' 保存时补回元信息字段 {field}")


def _backup_dir_for(path: str) -> str:
    return os.path.join(os.path.dirname(path) or ".", _BACKUP_DIR_NAME)


def _backup_sidecars(path: str) -> List[str]:
    """同一原文件的备份（``.backups/`` 与旧的旁路 ``.bak.``），按时间戳从新到旧。"""
    prefix = os.path.basename(path) + ".bak."
    directory = os.path.dirname(path) or "."
    found: List[str] = []
    for folder in (_backup_dir_for(path), directory):
        try:
            names = os.listdir(folder)
        except OSError:
            continue
        for name in names:
            if name.startswith(prefix):
                found.append(os.path.join(folder, name))
    found.sort(key=os.path.basename, reverse=True)
    return found


def _prune_backups(path: str, keep: int = _BACKUP_KEEP) -> List[str]:
    """删除超出保留份数的旧备份，返回被删路径。"""
    keep = max(0, int(keep))
    removed: List[str] = []
    for old in _backup_sidecars(path)[keep:]:
        try:
            os.remove(old)
            removed.append(old)
            logger.info(_LOG, f"删除过期备份: {old}")
        except OSError as e:
            logger.warning(_LOG, f"删除过期备份失败 {old}: {e}")
    return removed


def _backup_existing_file(
    src_path: str,
    log_label: str,
    dest_base: Optional[str] = None,
) -> Optional[str]:
    """保存前把现有文件拷成带时间戳的备份，并只留最近 ``_BACKUP_KEEP`` 份。"""
    if not os.path.isfile(src_path):
        return None
    base = dest_base or src_path
    bak_dir = _backup_dir_for(base)
    os.makedirs(bak_dir, exist_ok=True)
    backup_path = os.path.join(
        bak_dir,
        os.path.basename(base) + ".bak." + datetime.now().strftime("%Y%m%d_%H%M%S"),
    )
    shutil.copy2(src_path, backup_path)
    logger.info(_LOG, f"{log_label}: {backup_path}")
    _prune_backups(base)
    return backup_path


def _write_flow(adapter: Dict[str, Any], flow_id: str, graph: Dict[str, Any]) -> str:
    """
    保存流程：若 /config/flows/ 目录存在（说明是挂载了外部配置的生产部署），写到外部目录；
    否则写回项目内置目录（本地开发场景）。保存前把旧文件拷到同目录 ``.backups/``，
    只留最近 10 份。
    中文流程名按原文写文件，不再把 URL 编码写进文件名。
    """
    flow_id = canonical_flow_id(flow_id)
    if os.path.isdir(_EXTERNAL_FLOWS_DIR):
        target_dir = _EXTERNAL_FLOWS_DIR
    else:
        target_dir = adapter["local_flows_dir"]
    os.makedirs(target_dir, exist_ok=True)

    path = os.path.join(target_dir, f"{flow_id}.json")
    legacy_encoded = os.path.join(target_dir, quote(flow_id, safe="") + ".json")
    existing = path if os.path.exists(path) else (
        legacy_encoded if os.path.abspath(legacy_encoded) != os.path.abspath(path)
        and os.path.exists(legacy_encoded) else None
    )
    if existing:
        _backup_existing_file(existing, "保存前备份旧版本", dest_base=path)

    with open(path, "w", encoding="utf-8") as f:
        json.dump(graph, f, ensure_ascii=False, indent=2)
    if os.path.abspath(legacy_encoded) != os.path.abspath(path) and os.path.exists(legacy_encoded):
        try:
            os.remove(legacy_encoded)
            logger.info(_LOG, f"已删除旧版 URL 编码文件名: {legacy_encoded}")
        except OSError as e:
            logger.warning(_LOG, f"删除旧版编码文件名失败 {legacy_encoded}: {e}")
    logger.info(_LOG, f"流程 '{flow_id}' 已保存 -> {path}")
    return path


def _build_flow_pack(adapter: Dict[str, Any], project: str) -> Dict[str, Any]:
    """本项目全部流程图打成一份迁移包，给软件更新后导回用。"""
    flows: Dict[str, Any] = {}
    for row in _list_flow_summaries(adapter):
        fid = row.get("id")
        if not fid:
            continue
        graph = _read_flow(adapter, fid)
        if isinstance(graph, dict):
            flows[fid] = graph
    return {
        "format": FLOW_PACK_FORMAT,
        "version": FLOW_PACK_VERSION,
        "exported_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "project": project,
        "flows": flows,
    }


def _import_flow_pack(adapter: Dict[str, Any], payload: Dict[str, Any]) -> Dict[str, Any]:
    """
    把输出的 JSON 写回当前项目。不因校验失败拒绝写入——软件更新后节点 schema
    可能变了，先保住现场图画，校验问题当作警告让人在编辑器里修。
    """
    raw_flows = payload.get("flows")
    if not isinstance(raw_flows, dict) or not raw_flows:
        return {"success": False, "message": "文件里没有可导入的流程（缺少 flows）"}

    written: List[Dict[str, str]] = []
    skipped: List[str] = []
    warnings: List[str] = []
    known = adapter.get("known_handler_types")

    for raw_id, graph in raw_flows.items():
        fid = safe_flow_id(str(raw_id))
        if not fid:
            skipped.append(str(raw_id))
            warnings.append("跳过非法流程 id: " + str(raw_id))
            continue
        if not isinstance(graph, dict) or not isinstance(graph.get("nodes"), list):
            skipped.append(str(raw_id))
            warnings.append("'" + fid + "' 不是有效流程图，已跳过")
            continue
        try:
            errors = validate_flow_graph(graph, known_handler_types=known)
        except Exception as e:  # noqa: BLE001
            errors = ["校验异常: " + str(e)]
        path = _write_flow(adapter, fid, graph)
        written.append({"id": fid, "path": path})
        if errors:
            warnings.append("'" + fid + "' 已写入，但校验有问题: " + "；".join(errors))

    if not written:
        return {
            "success": False,
            "message": "没有写入任何流程",
            "skipped": skipped,
            "warnings": warnings,
        }
    return {
        "success": True,
        "message": "已导入 " + str(len(written)) + " 份流程",
        "written": written,
        "skipped": skipped,
        "warnings": warnings,
        "source_project": payload.get("project"),
    }


# ──────────────────────────────────────────────────────────────────────────────
# 导航点位读写（robot_config.json 的 navigation_poses.<项目> 段）
# ──────────────────────────────────────────────────────────────────────────────
#
# 点位坐标本来只能手改 robot_config.json，现场调试很不方便。这里提供读写接口，
# 让编辑器可以直接改点位。写入目标沿用与流程文件一致的分层习惯：
# 挂载了 /config/robot_config.json 的生产部署写外部文件，否则写项目内置文件。

_EXTERNAL_ROBOT_CONFIG = "/config/robot_config.json"


def _poses_target(adapter: Optional[Dict[str, Any]], project: str) -> Tuple[str, str]:
    """
    点位存在哪：返回 (navigation_poses 里的段名, 项目配置目录)。

    通常两者都等于项目名，但 KAIAO_FLOW 这类"图形化试点"项目复用原项目的点位，
    所以由 adapter 显式指定，避免编辑器改的和运行时读的不是同一份。
    """
    if adapter:
        return (
            adapter.get("poses_project", project),
            adapter.get("poses_config_dir", os.path.join(_REPO_ROOT, "programs", project)),
        )
    return project, os.path.join(_REPO_ROOT, "programs", project)


def _pose_config_path(adapter: Optional[Dict[str, Any]], project: str) -> str:
    """点位写到哪个文件：外部挂载配置优先，否则项目内置配置。"""
    if os.path.isfile(_EXTERNAL_ROBOT_CONFIG):
        return _EXTERNAL_ROBOT_CONFIG
    _, config_dir = _poses_target(adapter, project)
    return os.path.join(config_dir, "robot_config.json")


def _robot_config_path(project: str) -> str:
    """
    运行控制里编辑的 robot_config：Docker 挂载的 /config 优先（运行时最高层），
    否则写当前图形化项目自己的 programs/<project>/robot_config.json。

    注意不要复用点位路径：KAIAO_FLOW 的点位在 programs/KAIAO/，但 robots / IP
    写在 programs/KAIAO_FLOW/。这里改的是后者。
    """
    if os.path.isfile(_EXTERNAL_ROBOT_CONFIG):
        return _EXTERNAL_ROBOT_CONFIG
    return os.path.join(_REPO_ROOT, "programs", project, "robot_config.json")


def _read_robot_config(project: str) -> Dict[str, Any]:
    path = _robot_config_path(project)
    if not os.path.isfile(path):
        return {"success": True, "path": path, "exists": False, "config": {}, "text": "{\n}\n"}
    try:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
        cfg = json.loads(text)
    except json.JSONDecodeError as e:
        return {"success": False, "path": path, "message": f"配置文件不是合法 JSON: {e}"}
    except Exception as e:  # noqa: BLE001
        return {"success": False, "path": path, "message": f"读取失败: {e}"}
    if not isinstance(cfg, dict):
        return {"success": False, "path": path, "message": "配置文件必须是 JSON 对象"}
    indent = _detect_json_indent(path)
    return {
        "success": True, "path": path, "exists": True, "config": cfg,
        "text": _dump_config_json(cfg, indent),
    }


#: robot_config 里一旦丢掉就起不来的段。整份配置写入是全量覆盖，
#: 少传一段就等于删掉它，所以对着旧配置比一遍。
_ROBOT_CONFIG_CRITICAL_KEYS = ("robots", "active_project")


_ROBOT_ID_RE = __import__("re").compile(r"^[A-Za-z][A-Za-z0-9_\-]{0,31}$")


def _robots_errors(robots: Any) -> List[str]:
    """机器人表格式校验：编号合法、host 非空、port 是 1-65535 的整数。"""
    if robots is None:
        return []
    if not isinstance(robots, dict):
        return ["robots 必须是对象（机器人编号 -> 连接信息）"]
    errors: List[str] = []
    for rid, rc in robots.items():
        if isinstance(rid, str) and rid.startswith("_"):
            continue  # 注释键
        if not isinstance(rid, str) or not _ROBOT_ID_RE.match(rid):
            errors.append(f"机器人编号 '{rid}' 不合法：以字母开头，只能含字母/数字/下划线/连字符")
            continue
        if not isinstance(rc, dict):
            errors.append(f"{rid}: 必须是对象")
            continue
        if not str(rc.get("host") or "").strip():
            errors.append(f"{rid}: host 不能为空")
        try:
            port = int(str(rc.get("port")).strip())
            if not 1 <= port <= 65535:
                raise ValueError
        except (TypeError, ValueError):
            errors.append(f"{rid}: port 必须是 1-65535 的整数")
        if "enabled" in rc and not isinstance(rc["enabled"], bool):
            errors.append(f"{rid}: enabled 必须是 true/false")
    return errors


def _update_flow_signals(project: str, name: str, action: str,
                         params: Any = None, builtin: Optional[List[str]] = None) -> Dict[str, Any]:
    """
    在 robot_config.flow_signals 里加 / 改 / 删一个外部值，其余配置原样保留。
    存成 {名字: 示例 params}：params 会出现在「模拟 HTTP 发送」的模板里，也是演练用的默认入参。
    """
    name = (name or "").strip()
    if not name:
        return {"success": False, "message": "命令名（cmd_type）不能为空"}
    if action == "add":
        if len(name) > 64 or any(ch.isspace() or ch in '{}"\\' for ch in name):
            return {"success": False, "message": "命令名不能含空白、引号、花括号，且不超过 64 个字符"}
        if name in (builtin or []):
            return {"success": False, "message": f"{name} 是本项目内置命令，不用添加，直接在下拉框选"}
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return {"success": False, "message": "params 必须是 JSON 对象"}
        try:
            json.dumps(params, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError) as e:
            return {"success": False, "message": f"params 不是合法 JSON: {e}"}
    info = _read_robot_config(project)
    if not info.get("success"):
        return {"success": False, "message": info.get("message") or "读取配置失败"}
    cfg = info.get("config") or {}
    if not cfg:
        return {"success": False, "message": "项目 robot_config.json 还不存在或为空，先在「配置文件」里保存一份"}
    current = get_signal_params(cfg.get("flow_signals"))
    if action == "add":
        existed = name in current
        if existed and current[name] == params:
            return {"success": True, "message": f"外部值 {name} 已存在", "signals": list(current), "changed": False}
        current[name] = params
        verb = "已更新" if existed else "已添加"
    elif action == "remove":
        if name not in current:
            return {"success": False, "message": f"{name} 不是自定义外部值（内置命令不能删除）"}
        del current[name]
        verb = "已删除"
    else:
        return {"success": False, "message": "action 只能是 add 或 remove"}
    cfg["flow_signals"] = current
    path = _write_robot_config(project, cfg)
    return {"success": True, "path": path, "signals": list(current), "params": current,
            "changed": True, "message": f"外部值 {name} {verb}"}


def _robot_config_sanity_errors(project: str, cfg: Dict[str, Any]) -> List[str]:
    """
    挡住"看起来是误操作"的整份覆盖。

    这个接口是全量覆盖：传 {} 进来就会把现场的机器人地址、端口全部抹掉，
    系统下次启动直接起不来。虽然写入前会备份，但现场未必知道去哪找备份，
    所以明显不合理的写入直接拒掉。
    """
    errors: List[str] = []
    if not cfg:
        return ["配置是空的。整份保存会覆盖现有配置，不能传空对象"]
    errors.extend(_robots_errors(cfg.get("robots")))
    try:
        # _read_robot_config 返回的是给前端的包装结构，真正的配置在 config 里
        old = (_read_robot_config(project) or {}).get("config") or {}
    except Exception:  # noqa: BLE001
        return errors
    for key in _ROBOT_CONFIG_CRITICAL_KEYS:
        if old.get(key) and key not in cfg:
            errors.append(
                f"缺少 '{key}' 段，而现有配置里有。整份保存是全量覆盖，"
                f"少传这一段等于把它删掉"
            )
    return errors


def _write_robot_config(project: str, cfg: Dict[str, Any]) -> str:
    path = _robot_config_path(project)
    target_dir = os.path.dirname(path)
    os.makedirs(target_dir, exist_ok=True)
    indent = _detect_json_indent(path) if os.path.isfile(path) else 4
    if os.path.isfile(path):
        _backup_existing_file(path, "保存 robot_config 前备份")
    with open(path, "w", encoding="utf-8") as f:
        f.write(_dump_config_json(cfg, indent))
    try:
        from infrastructure.config_loader import reload_config
        reload_config()
    except Exception as e:  # noqa: BLE001
        logger.warning(_LOG, f"配置已写入但编辑器进程 reload_config 失败: {e}")
    logger.info(_LOG, f"[{project}] robot_config 已保存 -> {path}")
    return path


def _waypoint_schema_bundle():
    from programs.KAIAO.constants import (
        KAIAO_WAYPOINT_FIELDS,
        KAIAO_WAYPOINT_INTRO,
        KAIAO_WAYPOINT_KEY,
        kaiao_waypoint_comments,
        kaiao_waypoint_defaults,
        merge_kaiao_waypoint_config,
    )
    return {
        "key": KAIAO_WAYPOINT_KEY,
        "title": "走廊导航中间点（kaiao_waypoint）",
        "intro": KAIAO_WAYPOINT_INTRO,
        "fields": KAIAO_WAYPOINT_FIELDS,
        "defaults": kaiao_waypoint_defaults(),
        "comments": kaiao_waypoint_comments(),
        "merge": merge_kaiao_waypoint_config,
        "log_label": "走廊导航参数",
    }


def _read_schema_section(
    adapter: Optional[Dict[str, Any]],
    project: str,
    adapter_key: str,
    bundle: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """读 KAIAO 共用配置段（走廊中间点）。外部 /config 优先，否则 programs/KAIAO。"""
    key = (adapter or {}).get(adapter_key)
    if not key:
        return None
    found_path = _pose_config_path(adapter, project)
    raw: Dict[str, Any] = {}
    _, config_dir = _poses_target(adapter, project)
    for path in (_EXTERNAL_ROBOT_CONFIG, os.path.join(config_dir, "robot_config.json")):
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception as e:  # noqa: BLE001
            logger.warning(_LOG, f"读取{bundle.get('log_label') or key}失败 {path}: {e}")
            continue
        section = cfg.get(key)
        if isinstance(section, dict):
            raw = section
            found_path = path
            break
    values = bundle["merge"](raw)
    return {
        "key": key,
        "path": found_path,
        "title": bundle.get("title") or key,
        "intro": bundle["intro"],
        "schema": bundle["fields"],
        "values": values,
    }


def _read_waypoint_config(adapter: Optional[Dict[str, Any]], project: str) -> Optional[Dict[str, Any]]:
    return _read_schema_section(adapter, project, "waypoint_config_key", _waypoint_schema_bundle())


def _validate_waypoint_values(values: Any, schema: List[Dict[str, Any]]) -> List[str]:
    errors: List[str] = []
    if not isinstance(values, dict):
        return ["配置段必须是对象"]
    by_key = {f["key"]: f for f in schema}
    for key, field in by_key.items():
        if key not in values:
            continue
        val = values[key]
        ftype = field.get("type")
        label = field.get("label") or key
        if ftype == "number":
            if not isinstance(val, (int, float)) or isinstance(val, bool):
                errors.append(f"{label}（{key}）必须是数字")
        elif ftype == "boolean":
            if not isinstance(val, bool):
                errors.append(f"{label}（{key}）必须是 true 或 false")
        elif ftype == "string":
            if not isinstance(val, str):
                errors.append(f"{label}（{key}）必须是字符串")
        elif ftype == "string_list":
            if not isinstance(val, list) or not all(isinstance(x, str) and x.strip() for x in val):
                errors.append(f"{label}（{key}）必须是非空字符串数组，例如 [\"shelf0_3\",\"shelf1_3\"]")
        elif ftype == "json":
            if not isinstance(val, list):
                errors.append(f"{label}（{key}）必须是 JSON 数组")
    return errors


def _write_schema_section(
    adapter: Optional[Dict[str, Any]],
    project: str,
    values: Dict[str, Any],
    adapter_key: str,
    bundle: Dict[str, Any],
) -> str:
    """只改指定段，其余配置原样保留。写入点位同一文件。"""
    key = (adapter or {}).get(adapter_key) or bundle["key"]
    path = _pose_config_path(adapter, project)
    label = bundle.get("log_label") or key
    cfg: Dict[str, Any] = {}
    indent = 4
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        indent = _detect_json_indent(path)
        _backup_existing_file(path, f"保存{label}前备份")

    current = cfg.get(key) if isinstance(cfg.get(key), dict) else {}
    merged = bundle["merge"](current)
    for field in bundle["fields"]:
        fname = field["key"]
        if fname in values:
            merged[fname] = values[fname]
    section: Dict[str, Any] = {
        "_comment": bundle["intro"],
        "_comments": bundle["comments"],
    }
    for field in bundle["fields"]:
        section[field["key"]] = merged[field["key"]]
    cfg[key] = section

    target_dir = os.path.dirname(path)
    os.makedirs(target_dir, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(_dump_config_json(cfg, indent))
    try:
        from infrastructure.config_loader import reload_config
        reload_config()
    except Exception as e:  # noqa: BLE001
        logger.warning(_LOG, f"{label}已写入但 reload_config 失败: {e}")
    logger.info(_LOG, f"[{project}] {label}已保存 -> {path} 的 {key} 段")
    return path


def _write_waypoint_config(
    adapter: Optional[Dict[str, Any]],
    project: str,
    values: Dict[str, Any],
) -> str:
    return _write_schema_section(
        adapter, project, values, "waypoint_config_key", _waypoint_schema_bundle(),
    )


def _plc_device_options() -> List[str]:
    """PLC 节点「PLC 设备」下拉。第一项 shiyanshi_s7 表示默认 plc，后面是 plc_devices 里启用的设备。"""
    from infrastructure.config_loader import load_config
    cfg = load_config() or {}
    names = ["shiyanshi_s7"]
    devices = cfg.get("plc_devices") or {}
    if isinstance(devices, dict):
        for name, spec in devices.items():
            if not isinstance(name, str) or not name or name.startswith("_"):
                continue
            if isinstance(spec, dict) and spec.get("enabled") is not False:
                names.append(name)
    return names


def _read_poses(project: str, adapter: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """
    按 infrastructure/pose_loader.py 的同一套优先级读点位（外部 > 项目内置）。
    这里直接读文件而不复用 pose_loader，是因为它带进程级缓存、且会用硬编码默认值
    补全缺失项；编辑器要展示的是"配置文件里真实写了什么"。
    """
    poses_project, config_dir = _poses_target(adapter, project)
    for path in (_EXTERNAL_ROBOT_CONFIG, os.path.join(config_dir, "robot_config.json")):
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception as e:  # noqa: BLE001
            logger.warning(_LOG, f"读取点位配置失败 {path}: {e}")
            continue
        poses = (cfg.get("navigation_poses") or {}).get(poses_project)
        if isinstance(poses, dict):
            return {"path": path, "poses": poses, "poses_project": poses_project}
    return {"path": _pose_config_path(adapter, project), "poses": {}, "poses_project": poses_project}


def _validate_poses(poses: Any) -> List[str]:
    """校验点位格式，规则与 pose_loader._is_valid_pose 保持一致（7 元坐标或其列表）。"""
    errors: List[str] = []
    if not isinstance(poses, dict):
        return ["点位数据必须是对象 {点位名: 坐标}"]
    for name, value in poses.items():
        if not isinstance(name, str) or not name:
            errors.append(f"非法点位名: {name!r}")
            continue
        if not isinstance(value, list) or not value:
            errors.append(f"点位 '{name}': 坐标必须是非空数组")
            continue
        segments = value if isinstance(value[0], list) else [value]
        for i, seg in enumerate(segments):
            if not isinstance(seg, list) or len(seg) != 7:
                errors.append(f"点位 '{name}' 第 {i + 1} 段: 需要 7 个数字 [x,y,z,qx,qy,qz,qw]")
                continue
            if not all(isinstance(v, (int, float)) for v in seg):
                errors.append(f"点位 '{name}' 第 {i + 1} 段: 坐标必须全部是数字")
    return errors


def _detect_json_indent(path: str, default: int = 4) -> int:
    """
    探测已有 JSON 文件的缩进宽度。

    robot_config.json 是人工维护的文件，写回时若换一种缩进会把整个文件重排，
    git diff 里几百行全是空格变化，真正的改动反而被淹没。所以沿用原有风格。
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                stripped = line.lstrip(" ")
                if stripped.startswith('"') and stripped != line:
                    return len(line) - len(stripped)
    except Exception:  # noqa: BLE001
        pass
    return default


def _is_compact_numeric_array(value: Any) -> bool:
    """点位坐标这类纯数字数组（含一段或多段 7 元组）适合压成单行。"""
    if not isinstance(value, list) or not value:
        return False
    return all(
        isinstance(x, (int, float))
        or (isinstance(x, list) and x and all(isinstance(n, (int, float)) for n in x))
        for x in value
    )


def _dump_config_json(cfg: Dict[str, Any], indent: int) -> str:
    """
    序列化配置文件，但让点位坐标等数字数组保持单行。

    `json.dump` 会把 ``[[x, y, z, qx, qy, qz, qw]]`` 摊成十几行，于是每次在界面上
    改一个点位，整个 navigation_poses 段都会被重排——git diff 里几百行噪音，
    现场想对照"这次到底改了哪个点"根本看不出来。

    做法是先把纯数字数组换成占位符，正常序列化之后再替换回单行写法。
    """
    frozen: Dict[str, str] = {}
    counter = 0

    def freeze(obj: Any) -> Any:
        nonlocal counter
        if _is_compact_numeric_array(obj):
            token = f"__NUMARR_{counter}__"
            counter += 1
            frozen[token] = json.dumps(obj, ensure_ascii=False)
            return token
        if isinstance(obj, dict):
            return {k: freeze(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [freeze(x) for x in obj]
        return obj

    text = json.dumps(freeze(copy.deepcopy(cfg)), ensure_ascii=False, indent=indent)
    for token, compact in frozen.items():
        text = text.replace(f'"{token}"', compact)
    return text + "\n"


def _write_poses(project: str, poses: Dict[str, Any],
                 adapter: Optional[Dict[str, Any]] = None) -> str:
    """把点位写回 robot_config.json，只替换 navigation_poses.<段名> 段，其余配置原样保留。"""
    poses_project, _ = _poses_target(adapter, project)
    path = _pose_config_path(adapter, project)
    cfg: Dict[str, Any] = {}
    indent = 4
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        indent = _detect_json_indent(path)
        _backup_existing_file(path, "保存点位前备份旧配置")

    nav = cfg.get("navigation_poses")
    if not isinstance(nav, dict):
        nav = {}
    nav[poses_project] = poses
    cfg["navigation_poses"] = nav

    with open(path, "w", encoding="utf-8") as f:
        f.write(_dump_config_json(cfg, indent))
    logger.info(_LOG, f"[{project}] 导航点位已保存 -> {path} 的 {poses_project} 段（{len(poses)} 个）")
    return path


def _robot_conn_info(robot_id: str, project: str = "") -> Optional[Dict[str, Any]]:
    """
    取一台机器人的连接信息。给了 project 就读编辑器正在编辑的那个项目的 robots
    （下拉框里的编号就来自那里），读不到再用运行时合并后的配置。
    """
    from infrastructure.config_loader import load_config
    robots: Dict[str, Any] = {}
    if project:
        try:
            robots = ((_read_robot_config(project) or {}).get("config") or {}).get("robots") or {}
        except Exception:  # noqa: BLE001
            robots = {}
    if not robots:
        robots = (load_config() or {}).get("robots") or {}
    if robot_id and robot_id in robots:
        info = dict(robots[robot_id])
        info["id"] = robot_id
        return info
    if robot_id:
        return None   # 明确指定了编号就不能悄悄换成别的机器人
    for rid, rc in robots.items():
        if isinstance(rc, dict) and rc.get("enabled", True):
            info = dict(rc)
            info["id"] = rid
            return info
    return None


def _with_live_robot(robot_id: str, project: str = ""):
    """
    临时连一台真机。navigation_map=None，避免这次只读位姿时再触发自动 set_map。
    返回 (robot, info, error)；error 非空时 robot 为 None。
    """
    from hardware.robot_controller import RobotController

    info = _robot_conn_info(robot_id, project)
    if not info:
        return None, None, "未找到机器人配置"
    host = info.get("host")
    try:
        port = int(info.get("port") or 9090)
    except (TypeError, ValueError):
        port = 9090
    robot = RobotController(
        host=host, port=port, robot_type=info["id"],
        max_retry_attempts=1, retry_interval=1,
        navigation_map=None,
    )
    try:
        if not robot.connect():
            return None, info, f"无法连接 {info['id']} ({host}:{port})"
        return robot, info, None
    except Exception as e:  # noqa: BLE001
        return None, info, str(e)


def _close_live_robot(robot) -> None:
    if robot is None:
        return
    try:
        robot.stop_reconnect()
        robot.close()
    except Exception:  # noqa: BLE001
        pass


def _live_current_pose(robot_id: str, project: str = "") -> Dict[str, Any]:
    from hardware.navigation_utils import get_robot_odom

    robot, info, err = _with_live_robot(robot_id, project)
    if err:
        return {"success": False, "message": err}
    try:
        odom = get_robot_odom(robot, timeout=4.0)
        if not odom:
            return {"success": False, "message": "未收到导航里程计 /zj_humanoid/navigation/odom_info（导航可能未开）"}
        pose = [[
            float(odom.get("Position_Point_X_In") or 0),
            float(odom.get("Position_Point_Y_In") or 0),
            float(odom.get("Position_Point_Z_In") or 0),
            float(odom.get("Orientation_X_In") or 0),
            float(odom.get("Orientation_Y_In") or 0),
            float(odom.get("Orientation_Z_In") or 0),
            float(odom.get("Orientation_W_In") or 1),
        ]]
        return {
            "success": True,
            "robot_id": info["id"],
            "host": info.get("host"),
            "pose": pose,
            "odom": odom,
        }
    finally:
        _close_live_robot(robot)


def _field_is_blank(value: Any) -> bool:
    return value is None or value == "" or value == []


def _schema_field_errors(graph: Dict[str, Any], adapter: Dict[str, Any],
                         extra_flow_ids: Optional[List[str]] = None) -> List[str]:
    """必填参数没填、子流程还不存在时，告诉用户在属性面板里改哪一项。"""
    schemas: Dict[str, Any] = {}
    schemas.update(BUILTIN_NODE_TYPE_SCHEMAS)
    enabled = set(adapter.get("common_nodes") or COMMON_NODE_TYPE_SCHEMAS.keys())
    schemas.update({k: v for k, v in COMMON_NODE_TYPE_SCHEMAS.items() if k in enabled})
    schemas.update(adapter.get("project_node_schemas") or {})
    known_flows = set(_flow_ids(adapter))
    known_flows.update(extra_flow_ids or [])
    errors: List[str] = []
    for node in graph.get("nodes") or []:
        if not isinstance(node, dict):
            continue
        schema = schemas.get(node.get("type")) or {}
        title = node.get("label") or node.get("id") or "未命名"
        params = node.get("params") or {}
        for field in schema.get("fields") or []:
            if not field.get("required"):
                continue
            # 引擎已经对条件和等待命令写了怎么改，这里不再重复。
            if (node.get("type"), field.get("name")) in (
                ("condition", "var"), ("condition", "op"),
                ("wait_for_command", "event_name"),
            ):
                continue
            if _field_is_blank(params.get(field.get("name"))):
                label = field.get("label") or field.get("name")
                errors.append(
                    f"「{title}」的「{label}」还没填。"
                    "选中这块，在右侧属性里填上后再校验。"
                )
        if node.get("type") == "sub_flow":
            flow_id = str(params.get("flow") or "").strip()
            if flow_id and flow_id not in known_flows:
                errors.append(
                    f"「{title}」要调用的子流程「{flow_id}」还不在本项目。"
                    "从下拉框另选一张已保存的图；还没保存的子流程，演练时放在 subflows 里一起提交。"
                )
    return errors


def _validate_graph(graph: Dict[str, Any], adapter: Dict[str, Any],
                    extra_flow_ids: Optional[List[str]] = None) -> List[str]:
    """通用结构校验 + 必填项说明 + 项目自定义校验。"""
    errors = validate_flow_graph(graph, known_handler_types=adapter["known_handler_types"])
    errors.extend(_schema_field_errors(graph, adapter, extra_flow_ids))
    validator = adapter.get("graph_validator")
    if validator:
        try:
            errors = errors + list(validator(graph) or [])
        except Exception as exc:  # noqa: BLE001
            logger.error(_LOG, f"项目自定义校验异常: {exc}")
    return errors


def _flow_ids(adapter: Dict[str, Any]) -> List[str]:
    """本项目现有的流程图 id，供「调用子流程」节点做下拉。"""
    ids = []
    for d in (adapter.get("local_flows_dir"), _EXTERNAL_FLOWS_DIR):
        if not d or not os.path.isdir(d):
            continue
        for fn in os.listdir(d):
            if fn.endswith(".json") and fn[:-5] not in ids:
                ids.append(fn[:-5])
    return ids


def _node_types_with_dynamic_options(project: str, adapter: Dict[str, Any]) -> Dict[str, Any]:
    """
    组装返回给编辑器的节点 schema：按来源打上 scope 标记，并把"选项来自实时配置"
    的字段填上当前值。

    **scope** 决定节点在编辑器面板里归到哪一栏，三层的含义见 core/common_nodes.py：
        builtin —— 引擎内置          common —— 跨项目通用          project —— 本项目专有
    分栏是为了避免"同名不同参"的坑：不同项目对同一概念的参数可能完全不同
    （KAIAO 的导航要选走廊中间点策略，WRC 的导航没有这些），混在一起容易用错。

    **options_source** 让选项跟着配置走，不必改代码重启：
        poses  —— robot_config.json 当前的导航点位
        steps  —— 项目的任务步骤枚举（adapter 提供，为空则前端降级成自由文本）
        robots —— 项目的机器人列表

    注意要深拷贝：adapter 是进程级缓存的，直接改会把注入结果永久写进缓存，
    后面点位变了也刷不掉。
    """
    # 通用节点是"项目可选实现"：只给出项目在 common_nodes 里声明支持的那几个，
    # 否则面板上会出现本项目没有处理器的块，拖上去要等跑起来才报"未知节点类型"。
    enabled_common = set(adapter.get("common_nodes") or COMMON_NODE_TYPE_SCHEMAS.keys())
    common_schemas = {k: v for k, v in COMMON_NODE_TYPE_SCHEMAS.items() if k in enabled_common}

    from core.node_field_hints import fill_schema_hints
    schemas: Dict[str, Any] = {}
    for scope, source in (
        ("builtin", BUILTIN_NODE_TYPE_SCHEMAS),
        ("common", common_schemas),
        ("project", adapter.get("project_node_schemas") or {}),
    ):
        for name, schema in copy.deepcopy(source).items():
            schema["scope"] = scope
            if scope == "project":
                schema["project"] = adapter.get("display_name", project)
            fill_schema_hints(name, schema)
            schemas[name] = schema

    # 处理器还注册着（旧流程图要能跑），但不希望有人再拖到新图上的节点
    for name in (adapter.get("hidden_node_types") or []):
        schemas.pop(name, None)

    try:
        project_cfg = (_read_robot_config(project) or {}).get("config") or {}
    except Exception:  # noqa: BLE001
        project_cfg = {}
    cfg_robots = project_cfg.get("robots")
    robot_choices = (
        [rid for rid in cfg_robots if isinstance(rid, str) and not rid.startswith("_")]
        if isinstance(cfg_robots, dict) and cfg_robots else list(adapter.get("robot_options") or [])
    )

    option_sources = {
        "poses": sorted((_read_poses(project, adapter).get("poses") or {}).keys()),
        "steps": list(adapter.get("step_options") or []),
        "robots": robot_choices,
        # 机器人 / Service 通道 / 外部值：所有项目通用，优先读本项目 robot_config 里的配置，
        # 没配才用 adapter 里的内置清单。编辑器里保存配置后下拉框立即刷新。
        "services": list(build_services(
            project_cfg.get("flow_services"),
            {a: f"/{a}" for a in (adapter.get("service_options") or [])},
        )),
        # 外部值：项目内置命令 + robot_config.flow_signals（编辑器里「＋添加外部值」写入）
        "commands": merge_signal_options(adapter.get("command_options") or [], project_cfg.get("flow_signals")),
        # 「调用子流程」的可选项：本项目已有的流程图，省得手敲 flow_id 敲错
        "flows": sorted(_flow_ids(adapter)),
        # 留空和 shiyanshi_s7 都是默认 plc。其余名字来自 plc_devices。
        "plc_devices": _plc_device_options(),
    }

    for schema in schemas.values():
        for field in schema.get("fields", []):
            options = option_sources.get(field.get("options_source"))
            if not options:
                continue
            # extra_options 是固定附加项，用于让操作人员能直接选到流程变量模板
            # （KAIAO 这类项目的目标点位是命令参数算出来的，画图时并不确定）
            field["options"] = options + list(field.get("extra_options") or [])

    dryrun_defaults = dict(getattr(adapter.get("dryrun_adapter"), "DEFAULT_DRYRUN_SIGNALS", None) or {})
    wait_schema = schemas.get("wait_for_command")
    if wait_schema:
        for field in wait_schema.get("fields") or []:
            if field.get("name") != "event_name":
                continue
            # 前端据此判断哪些选项是用户自己加的（只有这些能改、能删），
            # 并在切换到它时带出添加时填的 params。
            custom_params = get_signal_params(project_cfg.get("flow_signals"))
            field["custom_options"] = list(custom_params)
            merged_defaults = copy.deepcopy(dryrun_defaults)
            merged_defaults.update(copy.deepcopy(custom_params))
            if merged_defaults:
                field["option_defaults"] = merged_defaults
            break
    return schemas


# ──────────────────────────────────────────────────────────────────────────────
# 转发业务命令到命令端口（供编辑器启动/暂停/结束"真实"流程）
# ──────────────────────────────────────────────────────────────────────────────
#
# 真实调度流程跑在 main.py 那个进程里（命令端口默认 8090），和本编辑器服务
# （默认 8099）是两个完全独立的进程。编辑器不直接碰机器人，而是把命令按现有的
# HTTP 命令协议转发过去，因此不会绕过任何既有的校验、状态机和日志。
#
# 「启动」一律只发 START_WORKING。业务命令（WRC 的 PROCESS_BEGINS、
# KAIAO 的 PICK_BOX_TO_SP 等）由外部设备或 /control/send 模拟下发。

_CONTROL_ACTIONS = {
    "begin": "START_WORKING",
    "reset_system": "RESET_SYSTEM",
    "process_begins": "PROCESS_BEGINS",
    "pause": "PROCESS_PAUSED",
    "resume": "PROCESS_RESUMED",
    "end": "PROCESS_ENDED",
    "manual_reset": "MANUAL_RESET_COMPLETED",
    "human_handled": "CONST_HUMAN_HANDLED",
}


def _command_server_url() -> str:
    try:
        from infrastructure.config_loader import get_http_server_port
        port = get_http_server_port()
    except Exception:  # noqa: BLE001
        port = 8090
    return f"http://127.0.0.1:{port}"


def _forward_payload(payload: Dict[str, Any], timeout: float = 10.0) -> Dict[str, Any]:
    cmd_type = payload.get("cmd_type") or ""
    url = _command_server_url()
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
        logger.info(_LOG, f"转发命令 {cmd_type} -> {url} 成功")
        return {"success": True, "command": payload, "response": json.loads(body)}
    except urllib.error.HTTPError as e:
        # 业务失败（休眠 409 等）仍然带 JSON 体，不能当成"连不上命令端口"。
        raw = e.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw else {}
        except Exception:  # noqa: BLE001
            parsed = {"success": False, "message": raw or f"HTTP {e.code}: {e.reason}"}
        if "success" not in parsed:
            parsed["success"] = False
        logger.info(_LOG, f"转发命令 {cmd_type} -> {url} HTTP {e.code}: {parsed.get('message')}")
        return {"success": True, "command": payload, "response": parsed}
    except urllib.error.URLError as e:
        reason = getattr(e, "reason", e)
        msg = (f"无法连接业务命令服务 {url}（{reason}）。"
               f"请确认主程序 main.py 已启动，且 robot_config.json 的 http_server.port 与之一致。")
        logger.error(_LOG, f"转发命令 {cmd_type} 失败: {msg}")
        return {"success": False, "message": msg}
    except Exception as e:  # noqa: BLE001
        logger.error(_LOG, f"转发命令 {cmd_type} 异常: {e}")
        return {"success": False, "message": f"转发命令失败: {e}"}


def _forward_command(cmd_type: str, params: Optional[Dict[str, Any]] = None,
                     timeout: float = 10.0) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "cmd_type": cmd_type,
        "cmd_id": f"flow_editor_{datetime.now().strftime('%Y%m%d%H%M%S%f')}",
    }
    if params:
        payload.update(params)
    return _forward_payload(payload, timeout=timeout)


def _task_state_brief(payload: Dict[str, Any]) -> str:
    """把 GET_TASK_STATE 回传收成一行：状态、各机器人当前步骤、错误。"""
    response = payload.get("response") if isinstance(payload, dict) else None
    if not isinstance(response, dict):
        return payload.get("message") if isinstance(payload, dict) else "无回传"
    data = response.get("data") if isinstance(response.get("data"), dict) else response
    status = data.get("status") or response.get("message") or ""
    error = data.get("error_message") or ""
    robots = data.get("robots") if isinstance(data.get("robots"), dict) else {}
    steps = []
    for rid, info in robots.items():
        if isinstance(info, dict):
            steps.append(f"{rid}={info.get('current_step') or '空闲'}")
    step_text = "，".join(steps) if steps else "无步骤"
    text = f"status={status} 当前步骤: {step_text}"
    if error:
        text += f" error={error}"
    return text


def _forward_raw_command(command: Dict[str, Any], timeout: float = 10.0) -> Dict[str, Any]:
    payload = dict(command)
    payload["cmd_id"] = f"flow_editor_{datetime.now().strftime('%Y%m%d%H%M%S%f')}"
    return _forward_payload(payload, timeout=timeout)


def _project_signal_params(project: str) -> Dict[str, Dict[str, Any]]:
    try:
        cfg = (_read_robot_config(project) or {}).get("config") or {}
    except Exception:  # noqa: BLE001
        cfg = {}
    return get_signal_params(cfg.get("flow_signals"))


def _extra_allowed_commands(project: str, rc: Dict[str, Any]) -> List[str]:
    """项目开放了模拟发送时，自定义外部值（flow_signals）和通用 FLOW_SIGNAL 也能发。"""
    if not (rc.get("allowed_commands") or []):
        return []
    return ["FLOW_SIGNAL"] + list(_project_signal_params(project))


def _extra_command_templates(project: str, rc: Dict[str, Any]) -> List[Dict[str, Any]]:
    """每个自定义外部值在「模拟 HTTP 发送」里自动有一个模板，params 用添加时填的内容。"""
    if not (rc.get("allowed_commands") or []):
        return []
    return [
        {"label": f"{name}（自定义外部值）",
         "command": {"cmd_id": f"{name}_001", "cmd_type": name, "params": params, "extra": {}}}
        for name, params in _project_signal_params(project).items()
    ]


def _run_control_payload(adapter: Dict[str, Any], project: str = "") -> Dict[str, Any]:
    rc = adapter.get("run_control") or {}
    templates: List[Dict[str, Any]] = []
    repo_root = os.path.normpath(_REPO_ROOT)
    for t in rc.get("command_templates") or []:
        item: Dict[str, Any] = {
            "label": t.get("label") or t.get("path"),
            "path": t.get("path"),
            "command": None,
        }
        rel = t.get("path") or ""
        path = os.path.normpath(os.path.join(_REPO_ROOT, rel))
        if not path.startswith(repo_root + os.sep) and path != repo_root:
            item["error"] = "非法模板路径"
            templates.append(item)
            continue
        if not os.path.isfile(path):
            item["error"] = f"文件不存在: {rel}"
            templates.append(item)
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                item["command"] = json.load(f)
        except Exception as e:  # noqa: BLE001
            item["error"] = f"读取失败: {e}"
        templates.append(item)
    runtime_project = ""
    try:
        from infrastructure.pose_loader import get_active_project
        runtime_project = get_active_project() or ""
    except Exception:  # noqa: BLE001
        runtime_project = ""
    return {
        "hint": rc.get("hint") or "",
        "buttons": rc.get("buttons") or [],
        "command_templates": templates + _extra_command_templates(project, rc),
        "allowed_commands": list(dict.fromkeys(
            list(rc.get("allowed_commands") or []) + _extra_allowed_commands(project, rc))),
        "config_active_project": runtime_project,
    }


def _read_console_log(qs: Dict[str, List[str]]) -> Dict[str, Any]:
    """
    读取 main.py 镜像出来的控制台日志。
    after = 已读到的字节偏移；tail = 首次加载时从文件尾往前取的字节数。
    文件被轮转导致 after 超过当前大小时，从尾部重新跟。
    """
    path = _CONSOLE_LOG
    if not os.path.isfile(path):
        return {
            "success": True, "exists": False, "offset": 0, "text": "",
            "path": path,
            "hint": "还没有主程序控制台日志。请启动 main.py（不要只开编辑器进程）。",
        }
    size = os.path.getsize(path)
    try:
        after = int((qs.get("after") or ["0"])[0])
    except (TypeError, ValueError):
        after = 0
    try:
        tail = int((qs.get("tail") or ["0"])[0])
    except (TypeError, ValueError):
        tail = 0
    tail = max(0, min(tail, _CONSOLE_CHUNK * 4))

    if after > size:
        after = 0
        tail = tail or _CONSOLE_CHUNK
    if after < 0:
        after = 0

    start = after
    if tail and after == 0:
        start = max(0, size - tail)

    with open(path, "rb") as f:
        f.seek(start)
        chunk = f.read(_CONSOLE_CHUNK)
    text = chunk.decode("utf-8", errors="replace")
    return {
        "success": True,
        "exists": True,
        "offset": start + len(chunk),
        "size": size,
        "text": text,
        "truncated": start > 0 and after == 0,
        "path": path,
    }


# ──────────────────────────────────────────────────────────────────────────────
# 演练（dry-run）
# ──────────────────────────────────────────────────────────────────────────────

_MOCK_SCRIPT = os.path.join(_REPO_ROOT, "mock_rosbridge", "mock_rosbridge_server.py")
_MOCK_HTTP_SCRIPT = os.path.join(_REPO_ROOT, "mock_http", "mock_http_service.py")
_MOCK_HTTP_HOST = "127.0.0.1"
_MOCK_HTTP_PORT = 18080
_MOCK_HTTP_URL = f"http://{_MOCK_HTTP_HOST}:{_MOCK_HTTP_PORT}/"
_MOCK_READY_TIMEOUT = 6.0
_owned_mock_lock = threading.Lock()
_owned_mock_proc: Optional[subprocess.Popen] = None
_owned_http_mock_proc: Optional[subprocess.Popen] = None
_mock_keep_alive = False
_LOCALHOST_NAMES = frozenset({"127.0.0.1", "localhost", "::1", "0.0.0.0"})
_active_mock_ports: Optional[List[Tuple[str, int]]] = None


def _tcp_open(host: str, port: int, timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _fmt_ports(ports: List[Tuple[str, int]]) -> str:
    return ", ".join(f"{rid}:{port}" for rid, port in ports)


def _all_listening(ports: List[Tuple[str, int]]) -> bool:
    return bool(ports) and all(_tcp_open("127.0.0.1", port) for _, port in ports)


def _localhost_robots_from_config() -> List[Tuple[str, int]]:
    """
    当前运行配置里、地址为本机的机器人：[(robot_id, port), ...]。
    Mock 按这个列表开端口，不写死 robot_a/b/c。
    """
    try:
        from infrastructure.config_loader import load_config
        cfg = load_config() or {}
    except Exception:  # noqa: BLE001
        cfg = {}
    robots = cfg.get("robots") if isinstance(cfg, dict) else None
    if not isinstance(robots, dict):
        return []
    out: List[Tuple[str, int]] = []
    seen_ports: Dict[int, str] = {}
    for rid, robot in robots.items():
        if not isinstance(robot, dict) or not robot.get("enabled", True):
            continue
        if str(robot.get("host") or "") not in _LOCALHOST_NAMES:
            continue
        try:
            port = int(robot.get("port"))
        except (TypeError, ValueError):
            continue
        if port in seen_ports:
            logger.warning(
                _LOG,
                f"配置里 {rid} 与 {seen_ports[port]} 共用端口 {port}，mock 只保留后者",
            )
            continue
        seen_ports[port] = str(rid)
        out.append((str(rid), port))
    return out


def _wanted_mock_ports(dryrun_mod=None) -> List[Tuple[str, int]]:
    from_cfg = _localhost_robots_from_config()
    if from_cfg:
        return from_cfg
    mapping = getattr(dryrun_mod, "MOCK_ROBOTS", None) or {} if dryrun_mod is not None else {}
    specs: List[Tuple[str, int]] = []
    for rid, addr in mapping.items():
        if not isinstance(addr, (tuple, list)) or len(addr) < 2:
            continue
        host, port = str(addr[0]), int(addr[1])
        if host in _LOCALHOST_NAMES:
            specs.append((str(rid), port))
    return specs


def _localhost_mock_specs(dryrun_mod) -> List[Tuple[str, str, int]]:
    """演练需要的本机 mock 端口：[(robot_id, host, port), ...]。"""
    mapping = getattr(dryrun_mod, "MOCK_ROBOTS", None) or {}
    specs: List[Tuple[str, str, int]] = []
    for rid, addr in mapping.items():
        if not isinstance(addr, (tuple, list)) or len(addr) < 2:
            continue
        host, port = str(addr[0]), int(addr[1])
        if host in _LOCALHOST_NAMES:
            specs.append((str(rid), "127.0.0.1", port))
    if specs:
        return specs
    return [(rid, "127.0.0.1", port) for rid, port in _localhost_robots_from_config()]


def _offline_mock_targets(dryrun_mod) -> List[str]:
    offline: List[str] = []
    for rid, host, port in _localhost_mock_specs(dryrun_mod):
        if not _tcp_open(host, port):
            offline.append(f"{rid} ({host}:{port})")
    return offline


def _find_script_pids(script_name: str) -> List[int]:
    """找出本机正在跑的指定脚本（不含当前编辑器进程）。"""
    pids: List[int] = []
    my_pid = os.getpid()
    try:
        entries = os.listdir("/proc")
    except OSError:
        return pids
    for name in entries:
        if not name.isdigit():
            continue
        pid = int(name)
        if pid == my_pid:
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                cmd = f.read().replace(b"\x00", b" ").decode("utf-8", errors="replace")
        except (FileNotFoundError, PermissionError, ProcessLookupError, OSError):
            continue
        if script_name in cmd:
            pids.append(pid)
    return pids


def _find_mock_pids() -> List[int]:
    """找出本机正在跑的 mock_rosbridge_server.py（不含当前编辑器进程）。"""
    return _find_script_pids("mock_rosbridge_server.py")


def _http_mock_listening() -> bool:
    return _tcp_open(_MOCK_HTTP_HOST, _MOCK_HTTP_PORT)


def _kill_pids(pids: List[int], timeout: float = 3.0) -> None:
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            continue
    deadline = time.time() + timeout
    pending = set(pids)
    while pending and time.time() < deadline:
        still = set()
        for pid in pending:
            try:
                os.kill(pid, 0)
                still.add(pid)
            except (ProcessLookupError, OSError):
                pass
        pending = still
        if pending:
            time.sleep(0.1)
    for pid in pending:
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass


def _stop_owned_mock(force: bool = False):
    """关掉本服务 Popen 记下的那份 mock。"""
    global _owned_mock_proc, _active_mock_ports
    if _mock_keep_alive and not force:
        return
    with _owned_mock_lock:
        proc = _owned_mock_proc
        _owned_mock_proc = None
    if proc is None or proc.poll() is not None:
        if not _mock_script_running():
            _active_mock_ports = None
        return
    logger.info(_LOG, f"关闭自动启动的 mock pid={proc.pid}")
    _kill_pids([proc.pid])
    if not _mock_script_running():
        _active_mock_ports = None


def _mock_owned_alive() -> bool:
    with _owned_mock_lock:
        proc = _owned_mock_proc
    return proc is not None and proc.poll() is None


def _mock_script_running() -> bool:
    return _mock_owned_alive() or bool(_find_mock_pids())


def _tcp_listener_pids(port: int) -> List[int]:
    """本机正在监听该 TCP 端口的进程。看不到进程时返回空列表。"""
    inodes = set()
    port_hex = f"{int(port):04X}"
    for name in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(name, "r", encoding="utf-8", errors="replace") as f:
                next(f, None)
                for line in f:
                    parts = line.split()
                    if len(parts) < 10 or parts[3] != "0A":
                        continue
                    local = parts[1]
                    if ":" not in local:
                        continue
                    if local.rsplit(":", 1)[1].upper() != port_hex:
                        continue
                    inodes.add(parts[9])
        except OSError:
            continue
    if not inodes:
        return []
    pids: List[int] = []
    try:
        entries = os.listdir("/proc")
    except OSError:
        return pids
    for name in entries:
        if not name.isdigit():
            continue
        fd_dir = f"/proc/{name}/fd"
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            continue
        for fd in fds:
            try:
                target = os.readlink(os.path.join(fd_dir, fd))
            except OSError:
                continue
            if target.startswith("socket:[") and target[8:-1] in inodes:
                pids.append(int(name))
                break
    return pids


def _port_held_by_our_mock(port: int) -> bool:
    if not _tcp_open("127.0.0.1", port):
        return False
    mock_pids = set(_find_mock_pids())
    if not mock_pids:
        return False
    return any(pid in mock_pids for pid in _tcp_listener_pids(port))


def _choose_mock_ports(
    wanted: List[Tuple[str, int]],
) -> Tuple[Optional[List[Tuple[str, int]]], Optional[str]]:
    """
    只用配置文件里的端口。空闲，或已是本程序的 mock，就用它。
    被别的进程占用则失败，提示去改配置，不自动换端口、不改配置文件。
    """
    if not wanted:
        return [], None
    blocked = [
        (rid, port) for rid, port in wanted
        if _tcp_open("127.0.0.1", port) and not _port_held_by_our_mock(port)
    ]
    if blocked:
        detail = "、".join(f"{rid} 的 {port}" for rid, port in blocked)
        return None, (
            f"端口已被占用：{detail}。"
            f"Mock 不会自动换端口，也不会改配置文件。"
            f"请把这些机器人的 port 改成空闲端口后再打开 Mock。"
        )
    return list(wanted), None


def _apply_mock_ports_to_dryrun(
    dryrun_mod, ports: List[Tuple[str, int]],
) -> Optional[Dict[str, Tuple[str, int]]]:
    mapping = getattr(dryrun_mod, "MOCK_ROBOTS", None)
    if not isinstance(mapping, dict):
        return None
    original = dict(mapping)
    mapping.clear()
    for rid, port in ports:
        mapping[str(rid)] = ("127.0.0.1", int(port))
    return original


def _restore_mock_ports_to_dryrun(dryrun_mod, original) -> None:
    mapping = getattr(dryrun_mod, "MOCK_ROBOTS", None)
    if not isinstance(mapping, dict) or not isinstance(original, dict):
        return
    mapping.clear()
    mapping.update(original)


def _mock_port_status() -> List[Dict[str, Any]]:
    ports = _active_mock_ports or _wanted_mock_ports()
    return [
        {"robot_id": rid, "port": port, "listening": _tcp_open("127.0.0.1", port)}
        for rid, port in ports
    ]


def _mock_status_payload(message: str = "") -> Dict[str, Any]:
    ports = _mock_port_status()
    running = _mock_script_running()
    owned = _mock_owned_alive()
    http_up = _http_mock_listening()
    payload: Dict[str, Any] = {
        "success": True,
        "running": running,
        "owned": owned,
        "keep": _mock_keep_alive,
        "script": _MOCK_SCRIPT,
        "ports": ports,
        "http": {"url": _MOCK_HTTP_URL, "listening": http_up},
    }
    if message:
        text = message
    elif not running:
        text = (
            "mock 未运行。打开开关将按配置文件里的本机机器人名和端口启动 mock_rosbridge。"
            "端口被占用时不会自动换端口，需要先改配置。"
            f"同时启动机械臂 HTTP mock（{_MOCK_HTTP_URL}）。"
        )
    elif owned:
        text = "mock 由本面板启动，关闭开关会停掉 rosbridge 和 HTTP mock。"
        if _active_mock_ports:
            text += f" 当前 {_fmt_ports(_active_mock_ports)}。"
    else:
        text = "mock 已在运行（可能是上次残留或别处启动）。关闭开关会停掉本机 mock。"
        if _active_mock_ports:
            text += f" 当前 {_fmt_ports(_active_mock_ports)}。"
    if running and not http_up:
        text += " HTTP mock 未在听，请关闭开关后再打开一次。"
    elif http_up and "HTTP" not in text:
        text += f" HTTP mock: {_MOCK_HTTP_URL}"
    payload["message"] = text
    return payload


def _mock_fail(message: str) -> Dict[str, Any]:
    payload = _mock_status_payload(message)
    payload["success"] = False
    return payload


def _ensure_editor_http_mock() -> Optional[str]:
    """运行控制开关附带拉起机械臂 HTTP mock。已在听则复用。返回错误信息或 None。"""
    global _owned_http_mock_proc
    if _http_mock_listening():
        if _find_script_pids("mock_http_service.py"):
            return None
        return f"HTTP mock 端口 {_MOCK_HTTP_PORT} 已被其他进程占用，无法启动 mock_http_service。"
    if not os.path.isfile(_MOCK_HTTP_SCRIPT):
        return f"找不到 HTTP mock 脚本: {_MOCK_HTTP_SCRIPT}"
    cmd = [sys.executable, _MOCK_HTTP_SCRIPT, "--host", _MOCK_HTTP_HOST, "--port", str(_MOCK_HTTP_PORT)]
    logger.info(_LOG, "面板启动 HTTP mock: " + " ".join(cmd))
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=_REPO_ROOT,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as e:
        return f"启动 HTTP mock 失败: {e}"
    with _owned_mock_lock:
        _owned_http_mock_proc = proc
    deadline = time.time() + _MOCK_READY_TIMEOUT
    while time.time() < deadline:
        if proc.poll() is not None:
            return f"HTTP mock 启动后立刻退出（exit={proc.returncode}）。请检查端口 {_MOCK_HTTP_PORT}。"
        if _http_mock_listening():
            return None
        time.sleep(0.15)
    return f"已启动 HTTP mock 但 {_MOCK_READY_TIMEOUT:.0f}s 内 {_MOCK_HTTP_URL} 仍不可达"


def _stop_editor_http_mock() -> None:
    global _owned_http_mock_proc
    pids = set(_find_script_pids("mock_http_service.py"))
    with _owned_mock_lock:
        proc = _owned_http_mock_proc
        _owned_http_mock_proc = None
    if proc is not None and proc.poll() is None:
        pids.add(proc.pid)
    if pids:
        logger.info(_LOG, f"面板关闭 HTTP mock pids={sorted(pids)}")
        _kill_pids(sorted(pids))


def _finish_editor_mock(message: str) -> Dict[str, Any]:
    err = _ensure_editor_http_mock()
    if err:
        return _mock_fail(err)
    return _mock_status_payload(message)


def _launch_mock_process(ports: List[Tuple[str, int]]) -> Tuple[Optional[str], bool]:
    """ports 已在听则复用。否则按 robot_id:port 拉起 mock_rosbridge_server.py。"""
    global _owned_mock_proc, _active_mock_ports
    if not ports:
        return None, False
    if _all_listening(ports):
        _active_mock_ports = list(ports)
        return None, False
    if not os.path.isfile(_MOCK_SCRIPT):
        return f"找不到 mock 脚本: {_MOCK_SCRIPT}", False

    robots_cli = [f"{rid}:{port}" for rid, port in ports]
    cmd = [sys.executable, _MOCK_SCRIPT, "--robots", *robots_cli]
    logger.info(_LOG, "启动 mock: " + " ".join(cmd))
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=os.path.dirname(_MOCK_SCRIPT),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as e:
        return f"启动 mock 失败: {e}", False

    with _owned_mock_lock:
        _owned_mock_proc = proc

    deadline = time.time() + _MOCK_READY_TIMEOUT
    while time.time() < deadline:
        if proc.poll() is not None:
            return (
                f"mock 进程启动后立刻退出（exit={proc.returncode}）。"
                f"请检查端口 {_fmt_ports(ports)} 是否被占用，或 websockets 依赖是否可用。",
                True,
            )
        if _all_listening(ports):
            _active_mock_ports = list(ports)
            return None, True
        time.sleep(0.15)

    missing = [f"{rid}:{port}" for rid, port in ports if not _tcp_open("127.0.0.1", port)]
    return (
        f"已启动 mock 但 {_MOCK_READY_TIMEOUT:.0f}s 内端口仍不可达（{', '.join(missing)}）",
        True,
    )


def _start_editor_mock() -> Dict[str, Any]:
    """运行控制开关：只按配置文件的本机端口起 mock。端口被占用则失败，不改配置。"""
    global _mock_keep_alive, _active_mock_ports
    wanted = _wanted_mock_ports()
    if not wanted:
        return _mock_fail(
            "配置里没有本机（127.0.0.1）且已启用的机器人，无法启动 mock rosbridge。"
        )

    chosen, choose_err = _choose_mock_ports(wanted)
    if choose_err or chosen is None:
        return _mock_fail(choose_err or "无法选择 mock 端口")

    if _mock_script_running() and not _all_listening(chosen):
        _mock_keep_alive = False
        pids = set(_find_mock_pids())
        _stop_owned_mock(force=True)
        if pids:
            _kill_pids(sorted(pids))
        _active_mock_ports = None

    err, started = _launch_mock_process(chosen)
    if err:
        if started:
            _stop_owned_mock(force=True)
        return _mock_fail(err)

    _mock_keep_alive = True
    _active_mock_ports = list(chosen)
    msg = f"mock 已启动（{_fmt_ports(chosen)}）" if started else f"mock 已在运行（{_fmt_ports(chosen)}）"
    return _finish_editor_mock(msg)


def _stop_editor_mock() -> Dict[str, Any]:
    """面板关闭开关：停掉本程序拉起的 mock。配置文件里的端口不动。"""
    global _mock_keep_alive, _active_mock_ports
    watched = list(_active_mock_ports or [])
    _mock_keep_alive = False
    _stop_editor_http_mock()
    pids = set(_find_mock_pids())
    with _owned_mock_lock:
        proc = _owned_mock_proc
        if proc is not None and proc.poll() is None:
            pids.add(proc.pid)
    if pids:
        logger.info(_LOG, f"面板关闭 mock pids={sorted(pids)}")
        _kill_pids(sorted(pids))
    _stop_owned_mock(force=True)
    deadline = time.time() + 2.0
    while time.time() < deadline and any(_tcp_open("127.0.0.1", port) for _rid, port in watched):
        time.sleep(0.1)
    leftover = [f"{rid}:{port}" for rid, port in watched if _tcp_open("127.0.0.1", port)]
    _active_mock_ports = None
    if leftover or _http_mock_listening():
        still = ", ".join(leftover)
        if _http_mock_listening():
            still = (still + ", " if still else "") + f"http:{_MOCK_HTTP_PORT}"
        return _mock_fail(f"已发停止信号，但 mock 端口仍在听（{still}）。")
    return _mock_status_payload("已关闭 mock")


def _ensure_dryrun_mock(dryrun_mod) -> Tuple[Optional[str], bool]:
    """
    按配置文件的本机端口复用或拉起 mock。端口被其他进程占用则失败，避免连上真机。
    返回 (错误信息或 None, 是否由本进程启动)。
    """
    wanted = _wanted_mock_ports(dryrun_mod)
    if not wanted:
        return "配置里没有本机机器人，无法为演练启动 mock", False
    chosen, choose_err = _choose_mock_ports(wanted)
    if choose_err or chosen is None:
        return choose_err or "无法选择 mock 端口", False
    _apply_mock_ports_to_dryrun(dryrun_mod, chosen)
    return _launch_mock_process(chosen)


atexit.register(lambda: _stop_owned_mock(force=True))


def _connected_robot_ids(robots: Dict[str, Any]) -> List[str]:
    connected: List[str] = []
    for rid, robot in (robots or {}).items():
        check = getattr(robot, "is_connected", None)
        if callable(check) and check():
            connected.append(str(rid))
    return connected


def _dryrun_timeout_message(timeout: float, trace: List[Dict[str, Any]]) -> str:
    stuck = None
    for rec in reversed(trace or []):
        if rec.get("status") == "running":
            stuck = rec
            break
    if stuck:
        label = stuck.get("label") or stuck.get("type") or stuck.get("node_id")
        return (
            f"演练达到 {timeout}s 上限，节点「{label}」仍在执行。"
            "打开这块把超时改短，或勾选「演练时跳过」。"
            "若是导航或动作，确认 mock 能返回结果后再演练。"
        )
    return (
        f"演练达到 {timeout}s 上限，已安全停止。"
        "若卡在等待命令，检查演练参数里有没有这条命令；"
        "若卡在延时，勾选「演练时跳过」。"
    )


def _as_signal_data(raw: Any) -> Dict[str, Any]:
    """把演练弹窗 / 节点上的 JSON 收成 SignalBus.fire 用的 dict。"""
    if raw is None or raw == "":
        return {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return {}
    if isinstance(raw, list):
        return {"jobs": raw}
    if isinstance(raw, dict):
        # 允许直接粘贴 test_commands/*.json 整包
        if "cmd_type" in raw and ("params" in raw or "extra" in raw):
            data: Dict[str, Any] = {}
            params = raw.get("params")
            extra = raw.get("extra") if isinstance(raw.get("extra"), dict) else {}
            if isinstance(params, list):
                data["jobs"] = params
            elif isinstance(params, dict):
                data.update(params)
            for k, v in extra.items():
                data.setdefault(k, v)
            return data
        return raw
    return {}


def _resolve_dryrun_signals(
    graph: Dict[str, Any],
    override: Optional[List[Any]],
    dryrun_mod,
) -> List[Dict[str, Any]]:
    """
    演练要 fire 的信号：优先用 POST body.signals（弹窗里刚改的），
    否则读图上每个 wait_for_command 的 dryrun_params。
    """
    defaults = getattr(dryrun_mod, "DEFAULT_DRYRUN_SIGNALS", None) or {}
    if override:
        out: List[Dict[str, Any]] = []
        for item in override:
            if not isinstance(item, dict):
                continue
            event = item.get("event") or item.get("event_name")
            if not event:
                continue
            raw = item["data"] if "data" in item else item.get("params")
            out.append({"event": str(event), "data": _as_signal_data(raw)})
        return out

    out = []
    for node in graph.get("nodes") or []:
        if node.get("type") != "wait_for_command":
            continue
        params = node.get("params") or {}
        event = params.get("event_name")
        if not event:
            continue
        if "dryrun_params" in params and params.get("dryrun_params") not in (None, ""):
            data = _as_signal_data(params.get("dryrun_params"))
        elif event in defaults:
            data = dict(defaults[event] or {})
        else:
            data = {}
        out.append({"event": str(event), "data": data})
    return out


_active_dryrun_lock = threading.Lock()
_active_dryrun_stop: Optional[threading.Event] = None


def _register_dryrun_stop(stop_event: threading.Event) -> None:
    global _active_dryrun_stop
    with _active_dryrun_lock:
        prev = _active_dryrun_stop
        _active_dryrun_stop = stop_event
    if prev is not None and prev is not stop_event:
        prev.set()


def _clear_dryrun_stop(stop_event: threading.Event) -> None:
    global _active_dryrun_stop
    with _active_dryrun_lock:
        if _active_dryrun_stop is stop_event:
            _active_dryrun_stop = None


def _cancel_active_dryrun() -> bool:
    with _active_dryrun_lock:
        ev = _active_dryrun_stop
    if ev is None:
        return False
    ev.set()
    return True


def _draft_flow_loader(base_loader, drafts: Optional[Dict[str, Any]]):
    """未保存的子流程优先。编辑器演练时把还在内存里的子图放进 drafts。"""
    drafts = drafts or {}

    def load(flow_id: str):
        draft = drafts.get(flow_id)
        if isinstance(draft, dict) and draft.get("nodes"):
            return draft
        if base_loader is None:
            return None
        return base_loader(flow_id)

    return load


def _run_dryrun(adapter: Dict[str, Any], graph: Dict[str, Any], timeout: float = 60.0,
                event_sink: Optional[Any] = None,
                signals: Optional[List[Any]] = None,
                subflows: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """
    用项目 adapter 提供的"临时机器人 + handler 注册表"跑一遍流程，最多跑 timeout 秒
    （演示循环流程时到时间即安全停止），返回逐节点执行轨迹。

    event_sink 若给出，每个节点开始/结束立刻回调一行（供 HTTP 流式推给编辑器），
    最后再回调一次 type=done 的汇总。浏览器不必等整趟跑完才看到高亮。
    """
    dryrun_mod = adapter["dryrun_adapter"]
    signal_bus = SignalBus()
    stop_event = threading.Event()
    _register_dryrun_stop(stop_event)
    pause_event = threading.Event()
    pause_event.set()
    sink_failed = threading.Event()

    def _emit_sink(payload: Dict[str, Any]) -> None:
        if event_sink is None or sink_failed.is_set():
            return
        try:
            event_sink(payload)
        except Exception:  # noqa: BLE001 —— 浏览器断开就停演练，不必再写
            sink_failed.set()
            stop_event.set()

    def _fail_payload(message: str, status: str = "error") -> Dict[str, Any]:
        payload = {
            "finished": True,
            "status": status,
            "success": False,
            "message": message,
            "context": {},
            "trace": [],
        }
        _emit_sink({"type": "done", "dryrun": payload})
        return payload

    started_mock = False
    robots: Dict[str, Any] = {}
    mapping = getattr(dryrun_mod, "MOCK_ROBOTS", None)
    dryrun_ports_orig = dict(mapping) if isinstance(mapping, dict) else None
    try:
        mock_err, started_mock = _ensure_dryrun_mock(dryrun_mod)
        if mock_err:
            return _fail_payload(mock_err)

        handlers, robots, task_state_machine, auto_fire_thread = dryrun_mod.build_dryrun_engine_inputs(
            signal_bus, stop_event,
        )

        if not _connected_robot_ids(robots):
            names = ", ".join(str(rid) for rid in (robots or {})) or "none"
            offline = ", ".join(_offline_mock_targets(dryrun_mod)) or names
            return _fail_payload(
                f"演练机器人未连上 mock rosbridge（{offline}）。"
                f"已尝试自动启动 {_MOCK_SCRIPT}。"
            )

        # 先把演练入参打进总线，再跑图：wait_for_command 一到就能拿到。
        # 入参来自弹窗 / 节点 dryrun_params，不再写死在 adapter 的 Python 里。
        resolved = _resolve_dryrun_signals(graph, signals, dryrun_mod)
        for sig in resolved:
            signal_bus.fire(sig["event"], data=sig["data"])
            logger.info(_LOG, f"演练注入命令 {sig['event']}: {list((sig['data'] or {}).keys())}")

        auto_fire_thread.start()

        trace: List[Dict[str, Any]] = []
        trace_lock = threading.Lock()

        def on_event(node_id: str, status: str, record: NodeRecord):
            rec = {
                "node_id": record.node_id, "type": record.type, "label": record.label,
                "status": record.status, "message": record.message,
                "started_at": record.started_at, "ended_at": record.ended_at,
            }
            with trace_lock:
                trace.append(rec)
            _emit_sink({"type": "node", "record": rec})

        engine = FlowEngine(
            graph, handlers=handlers, pause_event=pause_event, stop_event=stop_event,
            on_event=on_event, signal_bus=signal_bus,
            flow_loader=_draft_flow_loader(getattr(dryrun_mod, "load_flow", None), subflows),
        )

        # 参数化的流程（如 KAIAO 的每条命令一张图）真实运行时靠 HTTP 入参填充变量，
        # 演练时用 dryrun_params / 弹窗 JSON 代替；这里只预置 robot_id 等兜底。
        dryrun_context = dict(getattr(dryrun_mod, "DRYRUN_CONTEXT", None) or {})
        if resolved:
            first = resolved[0].get("data") or {}
            if isinstance(first, dict) and first.get("robot_id"):
                dryrun_context["robot_id"] = first["robot_id"]
            dryrun_context["action_type"] = resolved[0].get("event") or dryrun_context.get("action_type")

        result_box: Dict[str, Any] = {}

        def _runner():
            result_box["result"] = engine.run(
                initial_context=dryrun_context, extra={"dryrun": True, "stop_event": stop_event},
            )

        t = threading.Thread(target=_runner, daemon=True, name="flow-dryrun-runner")
        t.start()
        t.join(timeout=timeout)
        stop_event.set()
        t.join(timeout=5)

        result: Optional[FlowResult] = result_box.get("result")
        payload = {
            "finished": not t.is_alive(),
            "status": result.status if result else "timeout",
            "success": result.success if result else False,
            "message": result.message if result else _dryrun_timeout_message(timeout, trace),
            "context": result.context if result else {},
            "trace": trace,
        }
        _emit_sink({"type": "done", "dryrun": payload})
        return payload
    finally:
        _restore_mock_ports_to_dryrun(dryrun_mod, dryrun_ports_orig)
        _clear_dryrun_stop(stop_event)
        if robots:
            try:
                dryrun_mod.disconnect_dryrun_robots(robots)
            except Exception as e:  # noqa: BLE001
                logger.warning(_LOG, f"演练断开机器人失败: {e}")
        if started_mock:
            _stop_owned_mock()


# ──────────────────────────────────────────────────────────────────────────────
# HTTP handler
# ──────────────────────────────────────────────────────────────────────────────

# ──────────────────────────────────────────────────────────────────────────────
# 接口权限表
# ──────────────────────────────────────────────────────────────────────────────
#
# 按"方法 + 路径形状"给每个接口标一个权限点，请求进来先过一遍 _require()。
# 只在前端隐藏按钮是不够的——会用 curl 的人直接绕过，所以拦截必须在后端。
#
# 路径形状里 <p> 是项目名，<id> 是流程 id。带项目的写操作会再查一次项目范围：
# 开发者只能动 allowed_projects 里的项目，别的项目一律只读。
#
# 静态资源（编辑器页面本身）和 /api/auth/* 不在表里，任何人可访问，
# 否则登录页都加载不出来。

_PERM_GET = {
    "projects": None,                      # 项目列表：进页面就要用
    "console": Perm.VIEW,
    "mock-rosbridge": Perm.VIEW,
    "node-types": Perm.VIEW,
    "flows": Perm.VIEW,
    "flow": Perm.VIEW,                     # flows/<id>
    "poses": Perm.VIEW,
    "run-control": Perm.VIEW,
    "runtime-state": Perm.VIEW,
    "robot-config": Perm.VIEW,             # 只读看配置；改要 EDIT_ROBOT_CONFIG
    "current-pose": Perm.VIEW,
    "export": Perm.IMPORT_EXPORT,
}

_PERM_POST = {
    "mock-rosbridge": Perm.DRYRUN,         # 起/停演练用的 mock 服务
    "dryrun-cancel": Perm.DRYRUN,
    "import": Perm.IMPORT_EXPORT,
    "flow-save": Perm.EDIT_FLOW,           # flows/<id>
    "flow-enabled": Perm.EDIT_FLOW,        # flows/<id>/enabled
    "flow-validate": Perm.VIEW,            # 纯校验，无副作用
    "flow-proposal": Perm.VIEW,            # 只预览或演算一条提案，不落盘
    "flow-dryrun": Perm.DRYRUN,
    "poses": Perm.EDIT_POSES,
    "current-pose": Perm.EDIT_POSES,       # 把机器人当前位姿写成点位
    "robot-config": Perm.EDIT_ROBOT_CONFIG,
    "robots": Perm.EDIT_ROBOT_CONFIG,      # 机器人增删（只改 robots 段）
    "flow-signals": Perm.EDIT_FLOW,        # 给「等待外部命令」下拉框加/删外部值
    "control": Perm.RUN_CONTROL,           # 启停真实调度：使用者也可以
}


def _post_action_key(parts: List[str]) -> Optional[str]:
    """把 /api/projects/<p>/... 的 POST 路径归一成 _PERM_POST 的键。"""
    if len(parts) == 2:
        return {"import": "import", "poses": "poses",
                "robot-config": "robot-config",
                "flow-signals": "flow-signals",
                "robots": "robots"}.get(parts[1])
    if len(parts) == 3:
        if parts[1] == "flows":
            return "flow-save"
        if parts[1] == "poses" and parts[2] == "current":
            return "current-pose"
        if parts[1] == "control":
            return "control"
    if len(parts) == 4 and parts[1] == "flows":
        return {"enabled": "flow-enabled", "validate": "flow-validate",
                "dryrun": "flow-dryrun", "proposal": "flow-proposal"}.get(parts[3])
    return None


def _get_action_key(parts: List[str]) -> Optional[str]:
    if len(parts) == 2:
        return parts[1] if parts[1] in _PERM_GET else None
    if len(parts) == 3:
        if parts[1] == "flows":
            return "flow"
        if parts[1] == "poses" and parts[2] == "current":
            return "current-pose"
    return None


def _assistant_endpoint(cfg: Dict[str, Any]) -> str:
    host = str(cfg.get("listen_host") or "127.0.0.1")
    if host in ("0.0.0.0", "::"):
        host = "127.0.0.1"
    return f"http://{host}:{int(cfg.get('listen_port') or 8100)}"


def _assistant_reachable(cfg: Dict[str, Any]) -> bool:
    if not cfg.get("enabled"):
        return False
    host = str(cfg.get("listen_host") or "127.0.0.1")
    if host in ("0.0.0.0", "::"):
        host = "127.0.0.1"
    port = int(cfg.get("listen_port") or 8100)
    try:
        with socket.create_connection((host, port), timeout=0.3):
            return True
    except OSError:
        return False


def _assistant_status() -> Dict[str, Any]:
    from flow_assistant.config import load_assistant_config, public_status
    cfg = load_assistant_config()
    return public_status(cfg, _assistant_reachable(cfg))


def _assistant_settings_get(principal: Any) -> Dict[str, Any]:
    """配置窗口的内容。不是维护者时不返回接口地址和模型，密钥在任何情况下都不返回。"""
    if principal.role != Role.MAINTAINER:
        return {
            "success": True,
            "can_edit": False,
            "message": "只有维护者能查看和修改助手的接口配置。",
        }
    from flow_assistant.config import settings_for_editor
    data = settings_for_editor()
    data["can_edit"] = True
    return data


def _assistant_settings_save(body: Dict[str, Any], principal: Any) -> Tuple[Dict[str, Any], int]:
    if principal.role != Role.MAINTAINER:
        return {"success": False, "message": "只有维护者能改助手的接口配置。"}, 403
    from flow_assistant.config import apply_editor_settings
    try:
        data = apply_editor_settings(body)
    except ValueError as exc:
        return {"success": False, "message": str(exc)}, 400
    except OSError as exc:
        return {"success": False, "message": f"配置没有写入：{exc}"}, 500
    data["can_edit"] = True
    logger.info(_LOG, "助手接口配置已更新")
    return data, 200


def _assistant_answer(body: Dict[str, Any], token: str) -> Dict[str, Any]:
    """把用户对选择题的回答转给助手进程。令牌原样带过去，助手核对它与开启这一轮的是同一个人。"""
    from flow_assistant.config import load_assistant_config
    cfg = load_assistant_config()
    if not cfg.get("enabled"):
        return {"success": False, "message": "助手没启用"}
    headers = {"Content-Type": "application/json"}
    if token:
        headers["X-Auth-Token"] = token
    req = urllib.request.Request(
        _assistant_endpoint(cfg) + "/answer",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        return {"success": False, "message": f"助手没有响应: {exc}"}


def _assistant_cancel(body: Dict[str, Any]) -> Dict[str, Any]:
    from flow_assistant.config import load_assistant_config
    cfg = load_assistant_config()
    if not cfg.get("enabled"):
        return {"success": False, "message": "助手没启用"}
    payload = json.dumps({"session_id": body.get("session_id") or ""}).encode("utf-8")
    req = urllib.request.Request(
        _assistant_endpoint(cfg) + "/cancel",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=3) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        return {"success": False, "message": f"助手没有响应: {exc}"}


class FlowAPIHandler(BaseHTTPRequestHandler):

    # ── 鉴权 ─────────────────────────────────────────────────────────────────

    def _principal(self):
        """本次请求的身份。没带 token 就是匿名使用者，不是错误。"""
        token = self.headers.get("X-Auth-Token") or ""
        if not token:
            auth = self.headers.get("Authorization") or ""
            if auth.lower().startswith("bearer "):
                token = auth[7:].strip()
        return principal_for_token(token)

    def _require(self, perm: Optional[str], project: Optional[str] = None) -> bool:
        """
        校验权限。够就返回 True；不够则已经把 403 发出去了，调用方直接 return。

        perm 为 None 表示不设限（项目列表这类进页面就要用的接口）。
        """
        if perm is None:
            return True
        principal = self._principal()
        if principal.can(perm, project):
            return True
        if perm in PROJECT_SCOPED_PERMS and project and principal.can(perm):
            # 权限本身有，只是这个项目没授权——分开提示，否则用户以为是没登录
            message = (
                f"当前身份（{principal.role_label}）没有项目 {project} 的修改权限。"
                f"已授权的项目：{', '.join(principal.allowed_projects) or '无'}"
            )
        elif principal.is_anonymous:
            message = f"该操作需要登录（当前为{principal.role_label}，未登录）"
        else:
            message = f"当前身份（{principal.role_label}）没有此操作的权限"
        logger.warning(
            _LOG,
            f"拒绝越权操作: {self.command} {self.path} "
            f"身份={principal.name or '匿名'}({principal.role}) 需要={perm}",
        )
        self._send_json({
            "success": False, "message": message,
            "error": "forbidden", "required_permission": perm,
            "principal": principal.describe(),
        }, 403)
        return False

    def _send_json(self, payload: Dict[str, Any], status: int = 200):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _begin_ndjson(self):
        """演练流式输出：每行一个 JSON，浏览器边收边画。"""
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-cache, no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        self._ndjson_lock = threading.Lock()
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except Exception:  # noqa: BLE001
            pass

    def _write_ndjson(self, payload: Dict[str, Any]) -> None:
        line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        lock = getattr(self, "_ndjson_lock", None)
        if lock is None:
            self.wfile.write(line)
            self.wfile.flush()
            return
        with lock:
            self.wfile.write(line)
            self.wfile.flush()

    def _proxy_assistant_chat(self, body: Dict[str, Any]) -> None:
        """把对话原样转给本机助手进程，密钥不到这里。"""
        from flow_assistant.config import load_assistant_config
        cfg = load_assistant_config()
        if not cfg.get("enabled"):
            self._send_json({
                "success": False,
                "message": "助手没启用。维护者要在 infrastructure/assistant_config.json 里打开。",
            }, 404)
            return
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json", "Accept": "application/x-ndjson"}
        token = self.headers.get("X-Auth-Token") or ""
        if token:
            headers["X-Auth-Token"] = token
        req = urllib.request.Request(
            _assistant_endpoint(cfg) + "/chat",
            data=payload,
            headers=headers,
            method="POST",
        )
        timeout = float(cfg.get("request_timeout_seconds") or 120) + 30
        try:
            upstream = urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            try:
                message = json.loads(detail).get("message") or detail
            except json.JSONDecodeError:
                message = detail or str(exc)
            self._send_json({"success": False, "message": message}, exc.code)
            return
        except (urllib.error.URLError, TimeoutError) as exc:
            self._send_json({"success": False, "message": f"助手服务没开: {exc}"}, 503)
            return
        self._begin_ndjson()
        try:
            while True:
                line = upstream.readline()
                if not line:
                    break
                self.wfile.write(line if line.endswith(b"\n") else line + b"\n")
                self.wfile.flush()
        finally:
            upstream.close()

    def _send_static(self, rel_path: str):
        rel_path = rel_path.lstrip("/") or "index.html"
        abs_path = os.path.normpath(os.path.join(_EDITOR_STATIC_DIR, rel_path))
        # 防止路径穿越
        if not abs_path.startswith(os.path.normpath(_EDITOR_STATIC_DIR)):
            self.send_error(403, "Forbidden")
            return
        if not os.path.isfile(abs_path):
            self.send_error(404, f"Not Found: {rel_path}")
            return
        ext = os.path.splitext(abs_path)[1]
        content_type = {
            ".html": "text/html; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".json": "application/json; charset=utf-8",
        }.get(ext, "application/octet-stream")
        with open(abs_path, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        # 编辑器的 html/js/css 会随版本更新，浏览器缓存住旧版会让人以为"改了没生效"
        # （还得教现场人员按 Ctrl+F5）。这几个文件都很小，直接禁用缓存更省事。
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.end_headers()
        self.wfile.write(body)

    @staticmethod
    def _is_current_pose_path(parts: List[str]) -> bool:
        # /api/projects/<p>/current-pose  或  /api/projects/<p>/poses/current
        return (
            (len(parts) == 2 and parts[1] == "current-pose")
            or (len(parts) == 3 and parts[1] == "poses" and parts[2] == "current")
        )

    def _read_json_body(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8")) if raw else {}

    def do_OPTIONS(self):  # CORS 预检
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Auth-Token, Authorization")
        self.end_headers()

    # ── GET ──────────────────────────────────────────────────────────────────

    def do_GET(self):
        try:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            robot_id = (qs.get("robot_id") or [""])[0]

            # 身份查询：前端据此显示当前角色、隐藏没权限的按钮。任何人可访问
            if path == "/api/auth/whoami":
                principal = self._principal()
                return self._send_json({
                    "success": True,
                    "principal": principal.describe(),
                    "login_required": has_any_account(),
                    "login_mode": auth_login_mode(),
                    "session_timeout_minutes": load_auth_config().get(
                        "session_timeout_minutes", 480),
                    "roles": ROLE_LABELS,
                })

            if path == "/api/projects":
                from infrastructure.pose_loader import get_active_project
                return self._send_json({
                    "success": True,
                    "projects": list(PROJECT_ADAPTERS.keys()),
                    "active_project": get_active_project() or "",
                })

            if path == "/api/assistant/status":
                return self._send_json(_assistant_status())

            if path == "/api/assistant/settings":
                return self._send_json(_assistant_settings_get(self._principal()))

            if path == "/api/console":
                if not self._require(_PERM_GET["console"]):
                    return
                return self._send_json(_read_console_log(qs))

            if path == "/api/mock-rosbridge":
                if not self._require(_PERM_GET["mock-rosbridge"]):
                    return
                return self._send_json(_mock_status_payload())

            if path.startswith("/api/projects/"):
                parts = _project_path_parts(path)
                project = parts[0]
                adapter = _get_adapter(project)
                if adapter is None:
                    return self._send_json({"success": False, "message": f"未知项目: {project}"}, 404)

                if not self._require(_PERM_GET.get(_get_action_key(parts), Perm.VIEW), project):
                    return

                if len(parts) == 2 and parts[1] == "node-types":
                    return self._send_json({
                        "success": True,
                        "node_types": _node_types_with_dynamic_options(project, adapter),
                    })

                if len(parts) == 2 and parts[1] == "flows":
                    return self._send_json({
                        "success": True,
                        "flows": _list_flow_summaries(adapter),
                        "exclusive_enabled": bool(adapter.get("exclusive_enabled_flow")),
                    })

                if len(parts) == 3 and parts[1] == "flows":
                    flow_id = parts[2]
                    graph = _read_flow(adapter, flow_id)
                    if graph is None:
                        return self._send_json({"success": False, "message": f"流程 '{flow_id}' 不存在"}, 404)
                    return self._send_json({"success": True, "flow_id": flow_id, "graph": graph})

                if len(parts) == 2 and parts[1] == "poses":
                    info = _read_poses(project, adapter)
                    return self._send_json({
                        "success": True, "poses": info["poses"], "path": info["path"],
                        "poses_project": info["poses_project"],
                    })

                if self._is_current_pose_path(parts):
                    return self._send_json(_live_current_pose(robot_id, project))

                # 真实流程的运行状态：直接向命令端口查 GET_TASK_STATE
                if len(parts) == 2 and parts[1] == "run-control":
                    return self._send_json({
                        "success": True,
                        **_run_control_payload(adapter, project),
                    })

                if len(parts) == 2 and parts[1] == "runtime-state":
                    logger.info(
                        _LOG,
                        "编辑器刷新「机器人状态」，向命令端口发送 GET_TASK_STATE。"
                        "这不是 reset_system，也不执行流程节点。",
                    )
                    payload = _forward_command("GET_TASK_STATE")
                    logger.info(_LOG, "GET_TASK_STATE 回传: " + _task_state_brief(payload))
                    return self._send_json(payload)

                if len(parts) == 2 and parts[1] == "robot-config":
                    payload = _read_robot_config(project)
                    wp = _read_waypoint_config(adapter, project)
                    if wp:
                        payload["waypoint"] = wp
                    return self._send_json(payload)

                if len(parts) == 2 and parts[1] == "export":
                    pack = _build_flow_pack(adapter, project)
                    return self._send_json({
                        "success": True,
                        "pack": pack,
                        "count": len(pack.get("flows") or {}),
                    })

                return self._send_json({"success": False, "message": f"Not Found: {path}"}, 404)

            if path == "/" or not path.startswith("/api/"):
                return self._send_static(path if path != "/" else "index.html")

            return self._send_json({"success": False, "message": f"Not Found: {path}"}, 404)
        except Exception as e:  # noqa: BLE001
            logger.exception_occurred(_LOG, "处理GET请求", e)
            self.send_error(500, f"Internal Server Error: {e}")

    # ── POST ─────────────────────────────────────────────────────────────────

    def do_POST(self):
        try:
            parsed = urlparse(self.path)
            path = parsed.path

            # 登录/登出：任何人可访问，否则没法提权
            if path == "/api/auth/login":
                body = self._read_json_body()
                name = str((body or {}).get("name") or "").strip()
                password = str((body or {}).get("password") or "")
                mode = str((body or {}).get("mode") or "").strip()
                available = auth_login_mode()
                if mode not in ("key", "user"):
                    mode = "key" if not name else "user"
                if available == "off":
                    return self._send_json({"success": False, "message": "权限管理未启用"}, 400)
                if mode == "key" and available == "user":
                    return self._send_json(
                        {"success": False, "message": "未配置口令登录，请用账号登录"}, 400)
                if mode == "user" and available == "key":
                    return self._send_json(
                        {"success": False, "message": "未配置账号登录，请用口令登录"}, 400)
                if not password:
                    return self._send_json({"success": False, "message": "请填口令"}, 400)
                if mode == "user" and not name:
                    return self._send_json({"success": False, "message": "请填账号和口令"}, 400)
                if mode == "key":
                    name = ""
                token = auth_login(name, password)
                if not token:
                    return self._send_json(
                        {"success": False,
                         "message": "口令不正确" if mode == "key" else "账号或口令不正确"}, 401)
                principal = principal_for_token(token)
                return self._send_json({
                    "success": True, "token": token,
                    "principal": principal.describe(),
                })

            if path == "/api/auth/logout":
                token = self.headers.get("X-Auth-Token") or ""
                auth_logout(token)
                return self._send_json({
                    "success": True, "principal": self._principal().describe(),
                })

            if path == "/api/mock-rosbridge":
                if not self._require(_PERM_POST["mock-rosbridge"]):
                    return
                body = self._read_json_body()
                enabled = body.get("enabled")
                if enabled is True:
                    return self._send_json(_start_editor_mock())
                if enabled is False:
                    return self._send_json(_stop_editor_mock())
                return self._send_json(
                    {"success": False, "message": "请传 {\"enabled\": true} 或 {\"enabled\": false}"}, 400)

            if path == "/api/dryrun/cancel":
                if not self._require(_PERM_POST["dryrun-cancel"]):
                    return
                cancelled = _cancel_active_dryrun()
                return self._send_json({
                    "success": True,
                    "cancelled": cancelled,
                    "message": "已请求停止演练" if cancelled else "当前没有正在进行的演练",
                })

            if path == "/api/assistant/status":
                return self._send_json(_assistant_status())

            if path == "/api/assistant/settings":
                body = self._read_json_body()
                payload, status = _assistant_settings_save(
                    body if isinstance(body, dict) else {}, self._principal(),
                )
                return self._send_json(payload, status)

            if path == "/api/assistant/cancel":
                body = self._read_json_body()
                return self._send_json(_assistant_cancel(body if isinstance(body, dict) else {}))

            if path == "/api/assistant/answer":
                body = self._read_json_body()
                return self._send_json(_assistant_answer(
                    body if isinstance(body, dict) else {}, self.headers.get("X-Auth-Token") or "",
                ))

            if path == "/api/assistant/chat":
                body = self._read_json_body()
                return self._proxy_assistant_chat(body if isinstance(body, dict) else {})

            if not path.startswith("/api/projects/"):
                return self._send_json({"success": False, "message": f"Not Found: {path}"}, 404)

            parts = _project_path_parts(path)
            project = parts[0]
            adapter = _get_adapter(project)
            if adapter is None:
                return self._send_json({"success": False, "message": f"未知项目: {project}"}, 404)

            action = _post_action_key(parts)
            if action is None:
                return self._send_json({"success": False, "message": f"Not Found: {path}"}, 404)
            if not self._require(_PERM_POST[action], project):
                return

            if len(parts) == 2 and parts[1] == "import":
                body = self._read_json_body()
                result = _import_flow_pack(adapter, body if isinstance(body, dict) else {})
                status = 200 if result.get("success") else 400
                return self._send_json(result, status)

            if len(parts) >= 3 and parts[1] == "flows":
                flow_id = parts[2]
                body = self._read_json_body()
                graph = body.get("graph", body)

                if len(parts) == 4 and parts[3] == "enabled":
                    enabled = bool(body.get("enabled"))
                    current = _read_flow(adapter, flow_id)
                    if current is None:
                        return self._send_json(
                            {"success": False, "message": f"流程 '{flow_id}' 不存在，请先保存"}, 404)
                    current["enabled"] = enabled
                    saved_path = _write_flow(adapter, flow_id, current)
                    disabled = []
                    if enabled and adapter.get("exclusive_enabled_flow"):
                        disabled = _disable_other_enabled_flows(adapter, flow_id)
                    who = self._principal()
                    logger.info(
                        _LOG,
                        f"流程 '{flow_id}' 激活={enabled} 由 {who.name or '匿名'}({who.role})",
                    )
                    return self._send_json({
                        "success": True, "path": saved_path, "enabled": enabled,
                        "disabled": disabled,
                        "exclusive_enabled": bool(adapter.get("exclusive_enabled_flow")),
                    })

                if len(parts) == 4 and parts[3] == "validate":
                    subflows = body.get("subflows") if isinstance(body.get("subflows"), dict) else {}
                    errors = _validate_graph(graph, adapter, extra_flow_ids=list(subflows))
                    return self._send_json({"success": len(errors) == 0, "errors": errors})

                if len(parts) == 4 and parts[3] == "proposal":
                    from core.flow_proposal import apply_one, preview_proposal
                    proposal = body.get("proposal") if isinstance(body.get("proposal"), dict) else {}
                    if body.get("apply"):
                        result = apply_one(graph if isinstance(graph, dict) else {}, body.get("op") or {})
                        if result["ok"] and body.get("session_id"):
                            # 助手提案被用户接受：谁、哪条、助手会话号，和助手侧的提案记录用会话号对上。
                            who = self._principal()
                            op_view = body.get("op") or {}
                            logger.info(
                                "ASSISTANT_AUDIT",
                                f"接受提案 用户={who.name or '匿名'}({who.role}) 流程={parts[2]} "
                                f"会话={str(body.get('session_id'))[:40]} 操作={op_view.get('op')} "
                                f"块={op_view.get('id') or op_view.get('source')} 待核对={len(result.get('gaps') or [])}",
                            )
                        return self._send_json({
                            "success": result["ok"],
                            "message": result["error"],
                            "graph": result["graph"],
                            "subflows": result["subflows"],
                            "gaps": result.get("gaps") or [],
                        }, 200 if result["ok"] else 400)
                    preview = preview_proposal(
                        graph if isinstance(graph, dict) else {},
                        proposal,
                        check_hash=body.get("check_hash", True) is not False,
                    )
                    return self._send_json({
                        "success": preview["ok"],
                        "errors": preview["errors"],
                        "base_hash": preview["base_hash"],
                        "graph": preview["graph"],
                        "marks": preview["marks"],
                        "subflows": preview["subflows"],
                        "review_items": preview["review_items"],
                        "ops": preview["ops"],
                        "gaps": preview["gaps"],
                    }, 200 if preview["ok"] else 400)

                if len(parts) == 4 and parts[3] == "dryrun":
                    subflows = body.get("subflows") if isinstance(body.get("subflows"), dict) else {}
                    errors = _validate_graph(graph, adapter, extra_flow_ids=list(subflows))
                    if errors:
                        return self._send_json({"success": False, "message": "流程校验未通过，无法演练", "errors": errors}, 400)
                    timeout = float(body.get("timeout", 60.0))
                    self._begin_ndjson()
                    try:
                        _run_dryrun(
                            adapter, graph, timeout=timeout,
                            event_sink=self._write_ndjson,
                            signals=body.get("signals"),
                            subflows=subflows,
                        )
                    except Exception as e:  # noqa: BLE001
                        logger.exception_occurred(_LOG, "演练流式输出", e)
                        try:
                            self._write_ndjson({
                                "type": "done",
                                "dryrun": {
                                    "finished": False, "status": "error",
                                    "success": False, "message": str(e),
                                    "context": {}, "trace": [],
                                },
                            })
                        except Exception:  # noqa: BLE001
                            pass
                    return

                if len(parts) == 3:  # 保存
                    errors = _validate_graph(graph, adapter)
                    if errors:
                        return self._send_json({"success": False, "message": "流程校验未通过，未保存", "errors": errors}, 400)
                    _keep_meta_fields(adapter, flow_id, graph)
                    saved_path = _write_flow(adapter, flow_id, graph)
                    if graph.get("enabled") and adapter.get("exclusive_enabled_flow"):
                        _disable_other_enabled_flows(adapter, flow_id)
                    who = self._principal()
                    logger.info(
                        _LOG,
                        f"流程 '{flow_id}' 由 {who.name or '匿名'}({who.role}) 保存",
                    )
                    return self._send_json({"success": True, "message": "保存成功", "path": saved_path})

            if self._is_current_pose_path(parts):
                body = self._read_json_body()
                qs = parse_qs(parsed.query)
                rid = ((body.get("robot_id") if isinstance(body, dict) else None)
                       or (qs.get("robot_id") or [None])[0]
                       or "")
                return self._send_json(_live_current_pose(rid, project))

            if len(parts) == 2 and parts[1] == "poses":
                body = self._read_json_body()
                poses = body.get("poses", body)
                errors = _validate_poses(poses)
                if errors:
                    return self._send_json(
                        {"success": False, "message": "点位格式校验未通过，未保存", "errors": errors}, 400)
                saved_path = _write_poses(project, poses, adapter)
                who = self._principal()
                logger.info(
                    _LOG,
                    f"[{project}] 点位由 {who.name or '匿名'}({who.role}) 保存",
                )
                return self._send_json({
                    "success": True, "path": saved_path,
                    "message": ("点位已保存。注意：正在运行的主程序仍在用启动时加载的旧点位，"
                                "需要发送 RESET_SYSTEM 命令或重启主程序后才会生效。"),
                })

            if len(parts) == 2 and parts[1] == "robots":
                body = self._read_json_body()
                robots = body.get("robots")
                if not isinstance(robots, dict):
                    return self._send_json({"success": False, "message": "robots 必须是对象"}, 400)
                errors = _robots_errors(robots)
                if errors:
                    return self._send_json(
                        {"success": False, "message": "机器人配置校验未通过，未保存", "errors": errors}, 400)
                info = _read_robot_config(project)
                if not info.get("success"):
                    return self._send_json({"success": False, "message": info.get("message") or "读取配置失败"}, 400)
                cfg = info.get("config") or {}
                if not cfg:
                    return self._send_json(
                        {"success": False, "message": "项目 robot_config.json 还不存在或为空，先在「配置文件」里保存一份"}, 400)
                cfg["robots"] = robots
                saved_path = _write_robot_config(project, cfg)
                who = self._principal()
                logger.info(_LOG, f"[{project}] 机器人表由 {who.name or '匿名'}({who.role}) 保存，共 {len([k for k in robots if not k.startswith('_')])} 台")
                return self._send_json({
                    "success": True, "path": saved_path,
                    "message": "机器人已保存。运行中的主程序需「重置系统」或重启后才会用新配置。",
                })

            if len(parts) == 2 and parts[1] == "flow-signals":
                body = self._read_json_body()
                res = _update_flow_signals(
                    project, body.get("name"), body.get("action") or "add",
                    params=body.get("params"), builtin=list(adapter.get("command_options") or []),
                )
                return self._send_json(res, 200 if res.get("success") else 400)

            if len(parts) == 2 and parts[1] == "robot-config":
                body = self._read_json_body()
                cfg = body.get("config") if isinstance(body.get("config"), dict) else body
                if not isinstance(cfg, dict):
                    return self._send_json(
                        {"success": False, "message": "配置必须是 JSON 对象"}, 400)
                sanity = _robot_config_sanity_errors(project, cfg)
                if sanity:
                    return self._send_json(
                        {"success": False, "message": "配置像是被清空了，未保存",
                         "errors": sanity}, 400)
                wp_key = (adapter or {}).get("waypoint_config_key")
                waypoint = body.get("waypoint") if isinstance(body.get("waypoint"), dict) else None
                if wp_key and wp_key in cfg:
                    extracted = cfg.pop(wp_key)
                    if waypoint is None and isinstance(extracted, dict):
                        waypoint = extracted
                if waypoint is not None:
                    if not wp_key:
                        return self._send_json(
                            {"success": False, "message": "本项目没有走廊导航参数段，请不要提交 waypoint"}, 400)
                    errors = _validate_waypoint_values(waypoint, _waypoint_schema_bundle()["fields"])
                    if errors:
                        return self._send_json(
                            {"success": False, "message": "走廊导航参数校验未通过，未保存",
                             "errors": errors}, 400)
                saved_path = _write_robot_config(project, cfg)
                wp_path = None
                if waypoint is not None:
                    wp_path = _write_waypoint_config(adapter, project, waypoint)
                msg = ("配置已保存。正在运行的 main.py 仍用启动时加载的旧配置，"
                       "需要发送 RESET_SYSTEM 或重启主程序后才会生效。")
                if wp_path and wp_path != saved_path:
                    msg += f" 走廊导航参数写在 {wp_path}。"
                return self._send_json({
                    "success": True, "path": saved_path,
                    "waypoint_path": wp_path,
                    "message": msg,
                })

            # 控制"真实"流程：转发到业务命令端口（不经过本服务的机器人连接）
            if len(parts) == 3 and parts[1] == "control":
                action = parts[2]
                body = self._read_json_body()
                rc = adapter.get("run_control") or {}

                if action == "send":
                    allowed = set(rc.get("allowed_commands") or [])
                    allowed.update(_extra_allowed_commands(project, rc))
                    if not allowed:
                        return self._send_json(
                            {"success": False,
                             "message": "本项目不开放模拟 HTTP 发送"}, 400)
                    command = body.get("command") if isinstance(body.get("command"), dict) else body
                    cmd_type = command.get("cmd_type")
                    if not cmd_type:
                        return self._send_json(
                            {"success": False, "message": "命令缺少 cmd_type"}, 400)
                    if cmd_type not in allowed:
                        return self._send_json(
                            {"success": False,
                             "message": f"不允许发送 '{cmd_type}'，本项目开放: {sorted(allowed)}"}, 400)
                    return self._send_json(_forward_raw_command(command))

                cmd_type = _CONTROL_ACTIONS.get(action)
                if cmd_type is None:
                    return self._send_json(
                        {"success": False,
                         "message": f"未知控制动作 '{action}'，支持: "
                                    f"{sorted(list(_CONTROL_ACTIONS) + ['send'])}"}, 400)
                return self._send_json(_forward_command(cmd_type, body.get("params")))

            return self._send_json({"success": False, "message": f"Not Found: {path}"}, 404)
        except Exception as e:  # noqa: BLE001
            logger.exception_occurred(_LOG, "处理POST请求", e)
            self.send_error(500, f"Internal Server Error: {e}")

    def log_message(self, format, *args):  # noqa: A002
        msg = format % args
        if any(p in msg for p in ("/api/console", "/api/mock-rosbridge")):
            return
        logger.info(_LOG, "HTTP请求: " + msg)


# ──────────────────────────────────────────────────────────────────────────────
# 服务器生命周期（风格与 network/http_server.py 的 HTTPCommandServer 一致）
# ──────────────────────────────────────────────────────────────────────────────

class ThreadingFlowAPIServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True


class FlowAPIServer:
    def __init__(self, host: str = "0.0.0.0", port: Optional[int] = None):
        cfg = get_flow_api_server_config()
        self.host = host
        self.port = port or cfg.get("port", 8099)
        self.server: Optional[HTTPServer] = None
        self.server_thread: Optional[threading.Thread] = None
        self.running = False

    def start(self):
        if self.running:
            logger.warning(_LOG, "服务器已在运行中")
            return
        try:
            self.server = ThreadingFlowAPIServer((self.host, self.port), FlowAPIHandler)
        except OSError as e:
            if e.errno == errno.EADDRINUSE:
                # 最常见的情况是上一次启动的本服务还在后台跑着（比如用 & / nohup 起的，
                # 或者上次终端关掉了但进程没退），端口被自己占着。直接给出排查命令，
                # 免得只看到一串 socketserver 内部调用栈不知道从哪下手。
                self._log_port_in_use()
            raise
        self.running = True
        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True,
                                               name="FlowAPIServer")
        self.server_thread.start()
        logger.info(_LOG, f"Flow API 服务器启动成功: {self.host}:{self.port}")
        print(f"图形化流程编辑器运行在: http://{self.host}:{self.port}/  "
              f"（API 前缀 /api/projects/<project>/...，与命令端口完全分开）")
        auth_status = auth_status_line()
        print(auth_status)
        logger.info(_LOG, auth_status)

    def _log_port_in_use(self):
        msg = (
            f"端口 {self.port} 已被占用，Flow API 服务器启动失败。\n"
            f"  多半是上一次启动的本服务还在后台运行。排查/处理：\n"
            f"    1) 查看谁占用：  ss -lptn 'sport = :{self.port}'\n"
            f"    2) 停掉旧进程：  pkill -f 'network.flow_api_server'\n"
            f"    3) 或换个端口：  改 robot_config.json 的 flow_api_server.port\n"
            f"  如果旧进程本来就在正常服务，直接浏览器打开 http://<本机IP>:{self.port}/ 即可，"
            f"不需要再启动一份。"
        )
        logger.error(_LOG, msg)
        print(msg)

    def stop(self):
        if not self.running:
            return
        if self.server:
            self.server.shutdown()
            self.server.server_close()
        if self.server_thread:
            self.server_thread.join(timeout=5)
        self.running = False
        _stop_owned_mock()
        logger.info(_LOG, "Flow API 服务器已停止")


if __name__ == "__main__":
    server = FlowAPIServer()
    try:
        server.start()
    except OSError:
        # 启动失败的原因已经在 start() 里打印成了可读的中文提示，这里不再抛一遍调用栈
        sys.exit(1)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        server.stop()