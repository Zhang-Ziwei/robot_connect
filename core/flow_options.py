"""
所有流程图项目共用的「可配置选项」。

三类选项都写在各项目的 robot_config.json 里，编辑器的「配置文件」窗口可以直接改：

    flow_services  send_operation 节点「Service 通道」下拉框。别名 -> ROS service 路径。
                   robot_task 是默认通道，必须有，漏写会自动补回并排第一位。
    flow_signals   wait_for_command 节点「等待的命令」下拉框里，项目内置命令之外
                   额外加的外部值（命令名）。每项目各不相同，编辑器里可以直接加。
    robots         机器人表（编辑器里有增删表格）。

另外放两个所有项目通用的运行期检查：
    graph_robot_ids / check_graph_robots   开跑前按流程图实际用到的机器人校验，
                                           不再写死 robot_a / robot_b。
    make_signal_handler                    让自定义外部值能被外部系统触发。
"""

from __future__ import annotations

import inspect
import os
from typing import Any, Callable, Dict, Iterable, List, Optional

DEFAULT_SERVICE_ALIAS = "robot_task"
DEFAULT_SERVICE_PATH = "/robot_task"


# ──────────────────────────────────────────────────────────────────────────────
# Service 通道
# ──────────────────────────────────────────────────────────────────────────────

def build_services(raw: Any, builtin: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """
    由配置里的 flow_services 算出 {别名: ROS service 路径}，robot_task 恒在第一位。

    - raw 不是 dict（没写这一段）：用 builtin（项目内置通道，缺省只有 robot_task）。
    - raw 是 dict：以它为准，删掉哪项下拉框里就少哪项；robot_task 漏写自动补回。
    - 值留空时路径取 builtin 里的同名项，再没有就是 ``/<别名>``；``_`` 开头的键是注释。
    """
    base = dict(builtin or {})
    base.setdefault(DEFAULT_SERVICE_ALIAS, DEFAULT_SERVICE_PATH)
    if not isinstance(raw, dict):
        return _robot_task_first(base)

    services: Dict[str, str] = {DEFAULT_SERVICE_ALIAS: base[DEFAULT_SERVICE_ALIAS]}
    for alias, path in raw.items():
        alias = str(alias).strip()
        if not alias or alias.startswith("_"):
            continue
        path = path.strip() if isinstance(path, str) else ""
        if not path:
            path = base.get(alias, f"/{alias}")
        services[alias] = path if path.startswith("/") else f"/{path}"
    return services


def _robot_task_first(services: Dict[str, str]) -> Dict[str, str]:
    out = {DEFAULT_SERVICE_ALIAS: services[DEFAULT_SERVICE_ALIAS]}
    out.update({k: v for k, v in services.items() if k != DEFAULT_SERVICE_ALIAS})
    return out


def get_flow_services(builtin: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """运行期读当前生效配置里的 flow_services。"""
    try:
        from infrastructure.config_loader import load_config
        raw = (load_config() or {}).get("flow_services")
    except Exception:  # noqa: BLE001
        raw = None
    return build_services(raw, builtin)


def resolve_service_path(alias: Any, builtin: Optional[Dict[str, str]] = None) -> Optional[str]:
    """
    节点上的 service 字段 -> ROS service 路径。空值走 robot_task；
    直接写完整路径（/xxx）原样放行；别名没配置返回 None，由调用方报错。
    """
    name = str(alias or "").strip() or DEFAULT_SERVICE_ALIAS
    if name.startswith("/"):
        return name
    return get_flow_services(builtin).get(name)


# ──────────────────────────────────────────────────────────────────────────────
# 等待外部值（wait_for_command 的可选命令名）
# ──────────────────────────────────────────────────────────────────────────────

def normalize_signal_names(raw: Any) -> List[str]:
    """flow_signals 清洗：去空白、去重、丢掉非字符串和 ``_`` 开头的注释项，保持顺序。"""
    if isinstance(raw, dict):
        raw = list(raw.keys())
    if not isinstance(raw, (list, tuple)):
        return []
    out: List[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        name = item.strip()
        if name and not name.startswith("_") and name not in out:
            out.append(name)
    return out


def get_signal_params(raw: Any) -> Dict[str, Dict[str, Any]]:
    """
    flow_signals 里每个外部值附带的示例 params（模拟 HTTP 发送和演练用）。
    两种写法都认：``["A", "B"]``（没有 params）和 ``{"A": {"k": 1}, "B": {}}``。
    """
    out: Dict[str, Dict[str, Any]] = {}
    for name in normalize_signal_names(raw):
        value = raw.get(name) if isinstance(raw, dict) else None
        out[name] = dict(value) if isinstance(value, dict) else {}
    return out


def merge_signal_options(builtin: Iterable[str], extra: Any) -> List[str]:
    out: List[str] = []
    for name in list(builtin or []) + normalize_signal_names(extra):
        if name not in out:
            out.append(name)
    return out


def get_flow_signals() -> List[str]:
    try:
        from infrastructure.config_loader import load_config
        return normalize_signal_names((load_config() or {}).get("flow_signals"))
    except Exception:  # noqa: BLE001
        return []


#: 外部系统用它触发任意外部值：{"cmd_type": "FLOW_SIGNAL", "params": {"event_name": "XXX", ...}}
GENERIC_SIGNAL_COMMAND = "FLOW_SIGNAL"


def make_signal_handler(get_bus: Callable[[], Any], event_name: Optional[str] = None) -> Callable:
    """
    生成一个命令处理函数：把外部命令变成 SignalBus 信号，唤醒 wait_for_command 节点。

    event_name 固定时，命令名就是信号名（自定义外部值直接用它当 cmd_type）；
    为 None 时从 params.event_name 取（通用的 FLOW_SIGNAL 命令）。
    其余 params 原样作为信号数据写进流程上下文。
    信号在总线上是锁存的：先到的信号会留着，等节点跑到时直接通过。
    """
    from infrastructure.constants import ErrorCode, make_error_response, make_success_response

    def handler(cmd_data: Dict) -> Dict:
        cmd_id = cmd_data.get("cmd_id")
        params = cmd_data.get("params") if isinstance(cmd_data.get("params"), dict) else {}
        name = event_name or params.get("event_name") or params.get("event")
        if not name:
            return make_error_response(
                ErrorCode.INVALID_PARAMS,
                "缺少 params.event_name（要唤醒的外部值名称）", cmd_id=cmd_id,
            )
        bus = get_bus()
        if bus is None:
            return make_error_response(ErrorCode.TASK_NOT_FOUND, "当前项目没有可用的流程信号总线", cmd_id=cmd_id)
        payload = {k: v for k, v in params.items() if k not in ("event_name", "event")}
        bus.fire(name, data=payload)
        return make_success_response(f"外部值 '{name}' 已接收", cmd_id=cmd_id)

    return handler


# ──────────────────────────────────────────────────────────────────────────────
# 机器人：按流程图实际用到的判断
# ──────────────────────────────────────────────────────────────────────────────

def graph_robot_ids(graph: Optional[Dict]) -> List[str]:
    """流程图节点参数里显式写了的 robot_id（去重、保持顺序，忽略 {{变量}} 模板）。"""
    found: List[str] = []

    def walk(obj):
        if isinstance(obj, dict):
            rid = obj.get("robot_id")
            if isinstance(rid, str) and rid.strip() and "{{" not in rid and rid.strip() not in found:
                found.append(rid.strip())
            for value in obj.values():
                walk(value)
        elif isinstance(obj, list):
            for value in obj:
                walk(value)

    walk(graph)
    return found


def check_graph_robots(
    robots: Dict[str, Any],
    flow_id: str,
    graph: Optional[Dict],
    logger: Any = None,
    log_tag: str = "流程",
    default_robot: Optional[str] = None,
) -> Optional[str]:
    """
    开跑前按「激活的流程图实际用到的机器人」检查，返回错误文案（None=可以开跑）。

    - 一台机器人都没连上：拦下。
    - 图里用到的机器人一台都没连上：拦下并写明缺哪些。
    - 只缺其中几台：只告警，跑到那些节点才失败，其余部分照常。
    - 图里没写任何 robot_id：要求 default_robot（若给了）在线，否则不额外要求。

    文案都含「不存在」，调用方据此返回 ROBOT_NOT_FOUND。
    """
    if not robots:
        return "当前不存在已连接的机器人，请先 START_WORKING，并确认 robot_config 里至少有一台 enabled=true"
    used = graph_robot_ids(graph)
    if not used and default_robot:
        used = [default_robot]
    missing = [rid for rid in used if robots.get(rid) is None]
    if used and len(missing) == len(used):
        return f"机器人 {'、'.join(missing)} 不存在：流程图 '{flow_id}' 用到的机器人都未启用或未连接"
    if missing and logger is not None:
        logger.warning(
            log_tag,
            f"流程图 '{flow_id}' 用到 {'、'.join(missing)}，但它们未启用/未连接；"
            f"跑到这些机器人的节点会失败，其余机器人的部分不受影响",
        )
    return None


def make_launch_guard(
    owner: Any,
    get_robots: Callable[[], Dict[str, Any]],
    logger: Any = None,
    default_robot: str = "robot_a",
) -> Callable[[Dict], Optional[str]]:
    """
    所有图形化流程项目共用的「开跑前机器人检查」，注册成命令前检查（见 BaseCmdDispatcher）。

    owner 是项目的流程处理器，流程目录取它所在文件夹下的 ``flows``。检查本身
    不放进各项目目录：项目只管流程，机器人在不在线由这里统一判断。
    图本身的问题（没激活、激活了多份）不在这里报，交给项目处理器给出原有提示。
    """
    from core.flow_store import require_one_enabled

    flows_dir = os.path.join(os.path.dirname(inspect.getfile(type(owner))), "flows")

    def guard(cmd_data: Dict) -> Optional[str]:
        flow_id, graph, err = require_one_enabled(flows_dir)
        if err:
            return None
        return check_graph_robots(
            get_robots() or {}, flow_id, graph,
            logger=logger, log_tag="流程", default_robot=default_robot,
        )

    return guard
