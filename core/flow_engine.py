"""
core/flow_engine.py

通用流程图执行引擎（Flow Engine）
=================================

背景
----
现在每个项目（ATC.py / KAIAO.py / WRC.py …）的业务流程都是"写死在 Python 函数里的一串
顺序调用"：导航 → 抓取 → 更新状态机 → 导航 → 放置 → 等信号 → ... 每一步调用的其实都是几个
可复用的"原子能力"（导航、发送操作动作、状态机记录、等待外部命令……）。

FlowEngine 把"流程骨架"（先做什么、什么并行、什么等待、失败怎么办）从 Python 代码里拿出来，
变成一份可以被图形化编辑器拖拽生成的 JSON 数据（见下方《流程 JSON 规范》），运行时由本引擎
解释执行；而"动作原语"仍然是各项目自己实现、自己注册的函数，引擎不关心机器人/硬件细节。

设计原则
--------
1. 引擎只负责"控制流"：顺序执行、条件分支、并行/汇合、循环（用环形连线表达）、
   延时、变量赋值、等待外部事件——这些逻辑是通用的，写在引擎里，不需要每个项目重复实现。
2. 真正会碰机器人/硬件的"动作类"节点（navigate / send_operation / plc_action /
   update_step 等）由各项目自己实现处理函数，通过 ``NodeHandlerRegistry`` 注册进来，
   引擎执行到这类节点时按 ``node.type`` 查表调用，引擎本身不 import 任何硬件层代码。
3. 节点参数可以引用之前节点写入的上下文变量，用 ``"{{var_name}}"`` 模板语法。
4. 每个节点执行结果只有 成功 / 失败 两种。默认失败即整条流程失败并停止；
   如果该节点在图上有 ``when="failure"`` 的出边，则按此出边继续（例如"导航失败重试一次"）。
5. 支持暂停 / 恢复 / 结束：引擎在执行每个节点之前检查外部传入的
   ``pause_event`` / ``stop_event``（与现有 WRC.py 的 `_pause_event`/`_stop_event`
   语义完全一致），可以直接复用项目里已有的事件对象。
6. "演练模式"（dry-run）不需要引擎知道任何事情——只需要把 handler 注册表换成一套
   连接 mock 机器人的实现即可，引擎逻辑完全复用，见 ``programs/WRC_FLOW/README.md``。
7. 循环用"图上的环"表达（某节点的出边指回前面的节点），不需要专门的 loop 节点类型，
   这也是大多数图形化流程工具（Node-RED / n8n）的通用做法，图形编辑器画起来也直观。

────────────────────────────────────────────────────────────────────────────
流程 JSON 规范（FlowGraph）
────────────────────────────────────────────────────────────────────────────
{
  "flow_id": "wrc_trans_component_robot_a",
  "start": "n1",                       // 起始节点 id
  "context_vars": {"loop_count": 0},   // 初始上下文变量（可选）
  "nodes": [
    {"id": "n1", "type": "navigate", "label": "导航到P1", "params": {"pose": "P1"}},
    {"id": "n2", "type": "send_operation", "label": "抓取零件A",
     "params": {"call_type": "action", "task": "pick_up_component_A", "area": "P1"}},
    {"id": "n3", "type": "condition", "label": "P1是否有料",
     "params": {"var": "p1_state", "op": "==", "value": "FULL"}},
    {"id": "n4", "type": "parallel", "label": "并行示例",
     "params": {"branches": ["n5", "n6"], "join": "all"}}
  ],
  "edges": [
    {"source": "n1", "target": "n2"},                       // when 省略 = "default"
    {"source": "n2", "target": "n3", "when": "success"},
    {"source": "n2", "target": "nX", "when": "failure"},     // 失败分支（可选）
    {"source": "n3", "target": "n1", "when": "true"},        // 条件分支（条件节点专用）
    {"source": "n3", "target": "nY", "when": "false"}
  ]
}

内置节点类型（引擎自带实现，不需要项目注册 handler）：
    condition       —— 按 params.{var,op,value} 判定 true/false，走对应出边
    set_variable    —— 把 params.value（支持模板）写入 context[params.var]
    delay           —— 等待 params.seconds 秒（每 0.2s 检查一次 stop_event，可被及时打断）
    parallel        —— 并行分叉：从本节点拉出的每条边都是一条独立线程。
                        不汇合则各支路各自跑完；多条支路连到同一个 noop/汇合点时，
                        在汇合点用 params.join=all/any 决定何时从汇合点只往下走一次。
                        并行节点本身没有 success/failure 出边。
    wait_for_command—— 阻塞等待外部通过 SignalBus.fire() 触发的信号（比如 NEXT_STEP 命令）
    sub_flow        —— 调用另一个已注册的流程（通过构造函数传入的 flow_loader 获取）
    noop            —— 占位；作为并行汇合点时用 params.join（all/any）
    fail_flow       —— 终点：本张图以失败结束，失败原因取 params.message（支持模板）

需要项目自行注册 handler 的"动作类"节点类型（示例，实际类型名由项目自己定义）：
    navigate / send_operation / plc_action / update_step ...
    handler 签名：handler(node: FlowNode, ctx: "FlowContext") -> bool
"""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from infrastructure import system_interrupt
from infrastructure.error_logger import get_error_logger

logger = get_error_logger()
_LOG = "FlowEngine"

# 节点参数里引用上下文变量的模板语法：{{var_name}}
_TEMPLATE_RE = re.compile(r"\{\{\s*([A-Za-z0-9_.]+)\s*\}\}")

# 内置节点类型（不需要外部注册 handler）
_BUILTIN_TYPES = frozenset({
    "condition", "set_variable", "delay", "parallel", "wait_for_command",
    "sub_flow", "noop", "fail_flow", "get_field", "list_get", "list_update",
})

# 内部会执行其它节点的内置类型，派发时额外接收主 trace 用于登记。
_NESTED_BUILTIN_TYPES = frozenset({"parallel", "sub_flow"})

def _to_number(value):
    """尽量把上下文里的值当数字用，返回 (数值, 是否成功)。"""
    if isinstance(value, bool):
        return (int(value), True)
    if isinstance(value, (int, float)):
        return (value, True)
    try:
        return (float(str(value).strip()), True)
    except (TypeError, ValueError):
        return (0, False)


_CONDITION_OPS = {
    "==": lambda a, b: a == b,
    "!=": lambda a, b: a != b,
    ">":  lambda a, b: a > b,
    "<":  lambda a, b: a < b,
    ">=": lambda a, b: a >= b,
    "<=": lambda a, b: a <= b,
    "in": lambda a, b: a in b,
    "not_in": lambda a, b: a not in b,
    "truthy": lambda a, b: bool(a),
    "falsy": lambda a, b: not bool(a),
}


class FlowStopped(Exception):
    """内部信号：流程被 stop_event 中断，非错误，用于跳出执行循环。"""


class FlowRunFailed(Exception):
    """「流程失败」选择了整个流程：停掉所有支路，但结局仍是 failed 而不是 stopped。"""

    def __init__(self, message: str):
        self.message = message
        super().__init__(message)


# ──────────────────────────────────────────────────────────────────────────────
# 数据结构
# ──────────────────────────────────────────────────────────────────────────────

@dataclass
class FlowNode:
    id: str
    type: str
    label: str = ""
    params: Dict[str, Any] = field(default_factory=dict)


@dataclass
class FlowEdge:
    source: str
    target: str
    when: str = "default"   # default | success | failure | true | false


@dataclass
class NodeRecord:
    """一次节点执行的记录，用于状态查询接口 / GUI 高亮回放。"""
    node_id: str
    type: str
    label: str
    status: str              # running | success | failure | skipped
    message: str = ""
    started_at: str = ""
    ended_at: str = ""


@dataclass
class FlowResult:
    success: bool
    status: str               # completed | failed | stopped | paused_timeout
    message: str
    context: Dict[str, Any]
    trace: List[NodeRecord] = field(default_factory=list)


# 编辑器下拉框用命令名，旧流程图用短名。fire / consume / is_waiting_for 视作同一信号。
_SIGNAL_ALIAS_GROUPS = (
    frozenset({"manual_reset", "MANUAL_RESET_COMPLETED"}),
)


def signal_aliases(name: str) -> tuple:
    for group in _SIGNAL_ALIAS_GROUPS:
        if name in group:
            return tuple(group)
    return (name,)


class SignalBus:
    """
    命名信号总线，供 ``wait_for_command`` 节点与外部 HTTP 命令入口（比如 NEXT_STEP、
    MANUAL_RESET_COMPLETED）之间解耦通信。

    典型用法：
        bus = SignalBus()
        # 流程里某节点会调用 bus.wait("next_step", timeout=600)
        # HTTP 命令处理函数收到 NEXT_STEP 命令后调用：
        bus.fire("next_step", data={"foo": "bar"})
    """

    def __init__(self):
        self._events: Dict[str, threading.Event] = {}
        self._data: Dict[str, Any] = {}
        self._lock = threading.Lock()

    def _get_event(self, name: str) -> threading.Event:
        with self._lock:
            ev = self._events.get(name)
            if ev is None:
                ev = threading.Event()
                self._events[name] = ev
            return ev

    def fire(self, name: str, data: Any = None):
        for n in signal_aliases(name):
            with self._lock:
                self._data[n] = data
            self._get_event(n).set()

    def wait(self, name: str, timeout: Optional[float] = None) -> bool:
        """返回 True=收到信号，False=超时"""
        ok = self._get_event(name).wait(timeout=timeout)
        return ok

    def consume(self, name: str) -> Any:
        """取出信号携带的数据并清空事件（含别名），供下一次等待复用。"""
        data = None
        for n in signal_aliases(name):
            with self._lock:
                if data is None and n in self._data:
                    data = self._data.pop(n, None)
                else:
                    self._data.pop(n, None)
            self._get_event(n).clear()
        return data


# ──────────────────────────────────────────────────────────────────────────────
# 上下文（运行期共享状态，线程安全）
# ──────────────────────────────────────────────────────────────────────────────

# 变量可见性，与类的访问级别一致。没写 var_scope 的旧图保持「父子流程互相看见」。
SCOPE_PRIVATE = "private"        # 仅当前流程。子流程和其它流程不能直接访问
SCOPE_PROTECTED = "protected"    # 当前流程、同一次运行里的同项目流程、子流程。改完立刻可见
SCOPE_PUBLIC = "public"          # 所有流程。改完立刻可见
_SCOPE_ALIASES = {
    "graph": SCOPE_PRIVATE,
    "auto": SCOPE_PRIVATE,
    "child": SCOPE_PROTECTED,
    "static": SCOPE_PROTECTED,
    "global": SCOPE_PUBLIC,
    "extern": SCOPE_PUBLIC,
    SCOPE_PRIVATE: SCOPE_PRIVATE,
    SCOPE_PROTECTED: SCOPE_PROTECTED,
    SCOPE_PUBLIC: SCOPE_PUBLIC,
}
_SCOPE_VALUES = (SCOPE_PRIVATE, SCOPE_PROTECTED, SCOPE_PUBLIC)
_MISSING = object()


def variable_scopes(graph: Optional[Dict[str, Any]]) -> Dict[str, str]:
    """读取流程图上的 var_scope。非法取值忽略。"""
    raw = (graph or {}).get("var_scope") or {}
    if not isinstance(raw, dict):
        return {}
    scopes: Dict[str, str] = {}
    for key, value in raw.items():
        name = str(key).strip()
        scope = _SCOPE_ALIASES.get(value)
        if name and scope:
            scopes[name] = scope
    return scopes


class FlowContext:
    """
    流程运行期共享的上下文对象。

    - ``variables``：流程变量（节点参数里的 ``{{var}}`` 模板从这里取值）。
    - ``scopes``：变量可见性。private 只留在本图，protected / public 进共享字典。
    - ``protected`` / ``globals``：同一次运行共用的受保护变量和公共变量，子流程拿到的是同一个对象。
    - ``robot`` / ``robot_id`` / 项目自定义的其它引用（state_machine、slot_tracker
      等）都可以塞进 ``extra``，供各项目自己的 handler 使用；引擎不关心其内容。
    - 所有读写都加锁，允许并行分支节点同时访问。
    """

    def __init__(self, variables: Optional[Dict[str, Any]] = None, extra: Optional[Dict[str, Any]] = None,
                 scopes: Optional[Dict[str, str]] = None, globals_: Optional[Dict[str, Any]] = None,
                 protected_: Optional[Dict[str, Any]] = None):
        self._lock = threading.RLock()
        self.variables: Dict[str, Any] = dict(variables or {})
        self.extra: Dict[str, Any] = dict(extra or {})
        self.scopes: Dict[str, str] = dict(scopes or {})
        self.globals: Dict[str, Any] = globals_ if globals_ is not None else {}
        self.protected: Dict[str, Any] = protected_ if protected_ is not None else {}
        for name, scope in list(self.scopes.items()):
            if scope == SCOPE_PUBLIC and name in self.variables and name not in self.globals:
                self.globals[name] = self.variables.pop(name)
            elif scope == SCOPE_PROTECTED and name in self.variables and name not in self.protected:
                self.protected[name] = self.variables.pop(name)

    def _scope_of(self, name: str) -> Optional[str]:
        scope = self.scopes.get(name)
        if scope in _SCOPE_VALUES:
            return scope
        if name in self.globals:
            return SCOPE_PUBLIC
        if name in self.protected:
            return SCOPE_PROTECTED
        return None

    def _read_exact(self, name: str) -> Any:
        scope = self._scope_of(name)
        if scope == SCOPE_PUBLIC and name in self.globals:
            return self.globals[name]
        if scope == SCOPE_PROTECTED and name in self.protected:
            return self.protected[name]
        if name in self.variables:
            return self.variables[name]
        return _MISSING

    def get(self, name: str, default: Any = None) -> Any:
        """
        取流程变量。支持点号路径，例如 ``box_initial_area.shelf_type``
        会先精确匹配整个键，没有再沿 dict 逐层往下取。
        这样 HTTP 命令里的嵌套 params 可以直接用在条件判断和 ``{{ }}`` 模板里，
        新增字段不必再改 Python。
        """
        with self._lock:
            found = self._read_exact(name)
            if found is not _MISSING:
                return found
            if "." not in name:
                return default
            cur: Any = self.variables
            root = name.split(".", 1)[0]
            if root in self.globals:
                cur = self.globals
            elif root in self.protected:
                cur = self.protected
            for part in name.split("."):
                if isinstance(cur, dict) and part in cur:
                    cur = cur[part]
                else:
                    return default
            return cur

    def set(self, name: str, value: Any):
        with self._lock:
            scope = self._scope_of(name)
            if scope == SCOPE_PUBLIC:
                self.globals[name] = value
                self.variables.pop(name, None)
                self.scopes[name] = SCOPE_PUBLIC
                return
            if scope == SCOPE_PROTECTED:
                self.protected[name] = value
                self.variables.pop(name, None)
                self.scopes[name] = SCOPE_PROTECTED
                return
            self.variables[name] = value

    def update(self, values: Dict[str, Any]):
        for key, value in (values or {}).items():
            self.set(key, value)

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            merged = dict(self.variables)
            for name, value in self.protected.items():
                if self.scopes.get(name) != SCOPE_PRIVATE:
                    merged[name] = value
            for name, value in self.globals.items():
                if self.scopes.get(name) != SCOPE_PRIVATE:
                    merged[name] = value
            return merged

    # ── 模板渲染 ─────────────────────────────────────────────────────────────
    def render(self, value: Any) -> Any:
        """
        递归渲染 params 里的 ``{{var}}`` 模板：
            "P{{n}}"          -> 字符串替换
            {"a": "{{x}}"}    -> 递归处理 dict
            ["{{x}}", 1]      -> 递归处理 list
            其它类型原样返回
        """

        if isinstance(value, str):
            def _sub(m):
                key = m.group(1)
                v = self.get(key, "")
                return "" if v is None else str(v)
            # 整串恰好是单个模板变量时，保留原始类型（比如数字/布尔/dict）
            whole_match = _TEMPLATE_RE.fullmatch(value)
            if whole_match:
                return self.get(whole_match.group(1))
            return _TEMPLATE_RE.sub(_sub, value)
        if isinstance(value, dict):
            return {k: self.render(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.render(v) for v in value]
        return value


# ──────────────────────────────────────────────────────────────────────────────
# FlowEngine
# ──────────────────────────────────────────────────────────────────────────────

NodeHandler = Callable[[FlowNode, FlowContext], bool]


class FlowEngine:
    """
    通用流程图执行器。

    Parameters
    ----------
    graph:
        流程 JSON（见模块 docstring《流程 JSON 规范》），已解析为 dict。
    handlers:
        项目自定义"动作类"节点的处理函数注册表 {node_type: handler}。
        handler 签名：``handler(node, ctx) -> bool``，返回 True/False 表示该节点成功/失败，
        可以在 handler 内部调用 ``ctx.set(...)`` 把结果写回上下文供后续节点使用。
    pause_event / stop_event:
        与现有项目（如 WRC.py 的 `_pause_event` / `_stop_event`）语义一致的
        ``threading.Event``；可以直接把项目里已有的对象传进来复用，也可以不传
        （此时该流程不支持外部暂停/停止）。
        - pause_event：unset（clear）= 暂停中，引擎会阻塞在这里；set = 正常运行。
        - stop_event：set = 请求终止，引擎会在下一个节点执行前安全退出。
    on_event:
        可选回调 ``on_event(node_id, status, record: NodeRecord)``，每个节点开始/结束
        时调用一次，供 GUI 实时高亮、日志打印等用途。
    flow_loader:
        可选回调 ``flow_loader(flow_id) -> dict``，用于 ``sub_flow`` 节点按 id 加载
        另一份流程 JSON。
    signal_bus:
        可选 ``SignalBus`` 实例，供 ``wait_for_command`` 节点使用；未传入时自动创建一个
        仅本次运行有效的临时实例（适合非跨命令等待的场景）。
    """

    def __init__(
        self,
        graph: Dict[str, Any],
        handlers: Optional[Dict[str, NodeHandler]] = None,
        pause_event: Optional[threading.Event] = None,
        stop_event: Optional[threading.Event] = None,
        on_event: Optional[Callable[[str, str, NodeRecord], None]] = None,
        flow_loader: Optional[Callable[[str], Dict[str, Any]]] = None,
        signal_bus: Optional[SignalBus] = None,
    ):
        self.graph = graph
        self.handlers = dict(handlers or {})
        self.pause_event = pause_event
        self.stop_event = stop_event
        # 系统重置也要让引擎停下，且不依赖项目在重置时记得 set 自己的 stop_event。
        # run() 每次开跑时重新取，保证上一次重置不会把新一轮挡住。
        self._system_stop = system_interrupt.token()
        self.on_event = on_event
        self.flow_loader = flow_loader
        self.signal_bus = signal_bus or SignalBus()

        # 当前阻塞在 wait_for_command 上的信号名。外部命令入口据此判断
        # "这条命令是该唤醒流程，还是该当成一条新任务受理"（见 waiting_signals）。
        # 用集合是因为 parallel 分支下可能同时有多个节点在等不同信号。
        self._waiting_signals: Dict[str, int] = {}
        self._waiting_lock = threading.Lock()

        self._nodes: Dict[str, FlowNode] = {}
        self._edges_by_source: Dict[str, List[FlowEdge]] = {}
        self._parse_graph()

    # ── 等待中的外部信号（供命令入口查询）──────────────────────────────────

    def waiting_signals(self) -> set:
        """返回此刻有节点正阻塞等待的信号名集合（线程安全，返回快照）。"""
        with self._waiting_lock:
            return {name for name, cnt in self._waiting_signals.items() if cnt > 0}

    def is_waiting_for(self, name: str) -> bool:
        """是否有节点正在等待名为 name 的信号（含别名）。"""
        with self._waiting_lock:
            return any(self._waiting_signals.get(n, 0) > 0 for n in signal_aliases(name))

    def _mark_waiting(self, name: str, delta: int):
        with self._waiting_lock:
            cnt = self._waiting_signals.get(name, 0) + delta
            if cnt > 0:
                self._waiting_signals[name] = cnt
            else:
                self._waiting_signals.pop(name, None)

    # ── 图解析 & 校验 ────────────────────────────────────────────────────────
    
    def _parse_graph(self):
        for n in self.graph.get("nodes", []):
            node = FlowNode(id=n["id"], type=n["type"], label=n.get("label", ""), params=n.get("params", {}) or {})
            self._nodes[node.id] = node
        for e in self.graph.get("edges", []):
            when = e.get("when")
            if when in (None, ""):
                when = e.get("branch") or "default"
            edge = FlowEdge(source=e["source"], target=e["target"], when=when)
            self._edges_by_source.setdefault(edge.source, []).append(edge)
    
    def validate(self) -> List[str]:
        """
        静态校验流程图合法性，返回错误信息列表（空列表 = 校验通过）。
        供保存前 / GUI 编辑时调用，不依赖真实机器人环境。
        """
        errors: List[str] = []
        if "start" not in self.graph:
            errors.append("没有起点。选中要开始的那一块，在右侧属性里点「设为起点」。")
        elif self.graph["start"] not in self._nodes:
            errors.append(
                f"起点「{self.graph['start']}」已经不在图上。"
                "选中还在的一块，点「设为起点」。"
            )

        node_ids = set(self._nodes.keys())
        for node_id, node in self._nodes.items():
            title = node.label or node_id
            if node.type not in _BUILTIN_TYPES and node.type not in self.handlers:
                errors.append(
                    f"「{title}」的类型「{node.type}」当前项目不能用。"
                    "从左侧节点面板拖一个本项目有的功能块替换它，或确认没有选错项目。"
                )
            if node.type == "condition":
                if "var" not in node.params or "op" not in node.params:
                    errors.append(
                        f"「{title}」还没填要判断的变量或比较符。"
                        "选中这块，在右侧填上「变量名」和「比较符」。"
                    )
                elif node.params["op"] not in _CONDITION_OPS:
                    errors.append(
                        f"「{title}」的比较符「{node.params['op']}」不能用。"
                        "改成 ==、!=、>、<、>=、<=、in、not_in、truthy、falsy 里的一个。"
                    )
            if node.type == "parallel":
                branches = self._parallel_branch_starts(node)
                if not branches:
                    errors.append(
                        f"「{title}」没有分支。从这块的「分支」端口拉线到各支路的第一块，"
                        "或在参数 branches 里填上那些块的 id。"
                    )
                for b in branches:
                    if b not in node_ids:
                        errors.append(
                            f"「{title}」的分支「{b}」不在图上。"
                            "把这条支路改到还在的功能块，或删掉这条分支。"
                        )
            if node.type == "wait_for_command" and "event_name" not in node.params:
                errors.append(
                    f"「{title}」还没选要等的命令。"
                    "选中这块，在「等待的命令」里选一条。"
                )
            if node.type == "fail_flow" and self._edges_by_source.get(node_id):
                # 失败出边会把「判定失败」变成继续往下走，等于这块没放。
                errors.append(
                    f"「{title}」是终点，不能再往下连线。"
                    "选中从它拉出去的线，按 Delete 删掉。"
                )

        for src, edges in self._edges_by_source.items():
            if src not in node_ids:
                errors.append(
                    f"有一条线从已经不在图上的「{src}」出发。"
                    "选中这条线，按 Delete 删掉。"
                )
            for e in edges:
                if e.target not in node_ids:
                    errors.append(
                        f"从「{src}」拉出的线指向已经不在图上的「{e.target}」。"
                        "选中这条线按 Delete 删掉，再从还在的功能块重新拉。"
                    )

        return errors

    # ── 执行 ─────────────────────────────────────────────────────────────────

    def run(self, initial_context: Optional[Dict[str, Any]] = None, extra: Optional[Dict[str, Any]] = None,
            max_steps: int = 100000) -> FlowResult:
        """
        从 graph['start'] 开始执行整张图，直到走到没有下一个节点的地方、
        流程被判定失败（且无失败分支）、或收到 stop_event。

        max_steps 是安全阀（防止图配置错误导致死循环把线程堵死），默认十万步，
        真实业务流程正常执行数十到数百步就会结束一轮或进入下一次循环等待。
        """
        self._system_stop = system_interrupt.token()
        # 子流程进来之前会被标成沿用父流程的失败标志。最外层每次运行换一个新标志，
        # 否则上一次「整个流程失败」会让下一次一点就停。
        owns_run_failure = not getattr(self, "_run_failure_from_parent", False)
        if owns_run_failure:
            self._run_failure = {"message": "", "event": threading.Event()}
        merged_extra = dict(extra or {})
        merged_extra.setdefault("signal_bus", self.signal_bus)
        merged_extra.setdefault("flow_engine", self)
        scopes = dict(getattr(self, "_incoming_scopes", None) or {})
        scopes.update(variable_scopes(self.graph))
        if getattr(self, "_shared_globals", None) is None:
            self._shared_globals = {}
        if getattr(self, "_shared_protected", None) is None:
            self._shared_protected = {}
        ctx = FlowContext(
            variables={**self.graph.get("context_vars", {}), **(initial_context or {})},
            extra=merged_extra,
            scopes=scopes,
            globals_=self._shared_globals,
            protected_=self._shared_protected,
        )
        self._run_ctx = ctx
        trace: List[NodeRecord] = []
        errors = self.validate()
        if errors:
            return FlowResult(False, "invalid", "流程图校验失败: " + "; ".join(errors), ctx.snapshot(), trace)

        current = self.graph.get("start")
        steps = 0
        try:
            while current is not None:
                steps += 1
                if steps > max_steps:
                    return FlowResult(False, "failed", f"超过最大执行步数 {max_steps}，可能存在死循环", ctx.snapshot(), trace)
                self._check_pause_stop()
                success, message = self._execute_one(current, ctx, trace)
                self._raise_if_stopped_failure(success)
                nxt = self._pick_next(current, success, ctx)
                if nxt is None and not self._ends_normally(current, success):
                    node = self._nodes[current]
                    if node.type == "fail_flow":
                        return FlowResult(False, "failed", message, ctx.snapshot(), trace)
                    detail = f"：{message}" if message else ""
                    return FlowResult(False, "failed",
                                      f"节点 {node.label or node.id} 失败且没有失败分支{detail}",
                                      ctx.snapshot(), trace)
                current = nxt
            return FlowResult(True, "completed", "流程执行完成", ctx.snapshot(), trace)
        except FlowStopped:
            return FlowResult(False, "stopped", "流程被外部 stop_event 中断", ctx.snapshot(), trace)
        except FlowRunFailed as exc:
            # 子流程和父流程共用同一个标志。只有最外层把它收成失败结果，
            # 内层继续往上抛，避免父图用 failure 分支把「整个流程失败」接住。
            if owns_run_failure:
                return FlowResult(False, "failed", exc.message, ctx.snapshot(), trace)
            raise
        except Exception as e:  # noqa: BLE001 —— 顶层兜底，避免线程静默崩溃
            logger.error(_LOG, f"流程执行异常: {e}")
            return FlowResult(False, "error", f"流程执行异常: {e}", ctx.snapshot(), trace)

    def run_chain(
        self,
        start_node_id: str,
        ctx: FlowContext,
        trace: List[NodeRecord],
        max_steps: int = 10000,
        stop_before: Optional[set] = None,
        arrived_at: Optional[Dict[str, Optional[str]]] = None,
    ) -> bool:
        """
        执行以 start_node_id 起始的一条子链，直到无路可走或失败无失败分支为止。
        供顶层 run() 与 parallel 节点的分支线程共用。返回 True/False 表示这条子链
        最终是否以"成功"状态收尾。

        stop_before: 即将进入这些节点时停住（不执行），用于并行汇合点。
        arrived_at: 若因汇合点停下，写入 {start_node_id: 汇合节点 id}。
        """
        barriers = stop_before or set()
        current = start_node_id
        steps = 0
        success = True
        while current is not None:
            steps += 1
            if steps > max_steps:
                logger.warning(_LOG, f"子链 {start_node_id} 超过最大步数 {max_steps}")
                return False
            self._check_pause_stop()
            success, _ = self._execute_one(current, ctx, trace)
            self._raise_if_stopped_failure(success)
            nxt = self._pick_next(current, success, ctx)
            # 只要下一步是汇合点就停住，不看本节点成败：condition 判否走 false 分支、
            # 或失败后走 failure 分支抵达汇合点，都算这条支路走到了汇合点。
            # 这里若漏判，支路线程会越过屏障把汇合点及其后继也跑一遍。
            if nxt is not None and nxt in barriers:
                if arrived_at is not None:
                    arrived_at[start_node_id] = nxt
                return True
            if nxt is None:
                return self._ends_normally(current, success)
            current = nxt
        return success 

    # ── 内部工具 ─────────────────────────────────────────────────────────────

    def _stop_requested(self) -> bool:
        return self._system_stop.is_set() or (self.stop_event is not None and self.stop_event.is_set())

    def _raise_if_stopped_failure(self, success: bool):
        """节点失败时如果停止已被请求，按停止处理，不按失败。

        被停止的动作节点本来就返回失败，子流程、并行支路被停止时上层看到的也是
        「这个节点失败了」。不在这里拦下，没接失败分支时整张图会报 failed，项目
        会把一次正常的「流程结束 / 系统重置」记成故障。
        """
        if not success and self._stop_requested():
            raise FlowStopped()

    def _check_pause_stop(self):
        failure = getattr(self, "_run_failure", None)
        if failure is not None and failure["event"].is_set():
            raise FlowRunFailed(failure["message"] or "流程失败")
        if self._stop_requested():
            raise FlowStopped()
        if self.pause_event is not None:
            # pause_event 未 set 时会一直阻塞，期间每 0.5s 醒来检查一次停止，
            # 保证"暂停中"也能响应 PROCESS_ENDED 和系统重置。
            while not self.pause_event.wait(timeout=0.5):
                if self._stop_requested():
                    raise FlowStopped()

    def _emit(self, record: NodeRecord):
        if self.on_event:
            try:
                self.on_event(record.node_id, record.status, record)
            except Exception as e:  # noqa: BLE001
                logger.warning(_LOG, f"on_event 回调异常: {e}")

    def _execute_one(self, node_id: str, ctx: FlowContext, trace: List[NodeRecord]) -> (bool, str):
        node = self._nodes.get(node_id)
        if node is None:
            raise RuntimeError(f"节点 {node_id} 不存在")

        record = NodeRecord(node_id=node.id, type=node.type, label=node.label,
                             status="running", started_at=datetime.now().isoformat())
        trace.append(record)
        self._emit(record)

        try:
            success, message = self._dispatch(node, ctx, trace)
        except FlowStopped:
            raise
        except FlowRunFailed as exc:
            record.status = "failure"
            record.message = exc.message
            record.ended_at = datetime.now().isoformat()
            self._emit(record)
            raise
        except Exception as e:  # noqa: BLE001
            success, message = False, f"节点执行异常: {e}"
            logger.error(_LOG, f"节点 {node_id}({node.type}) 执行异常: {e}")

        record.status = "success" if success else "failure"
        record.message = message
        record.ended_at = datetime.now().isoformat()
        self._emit(record)
        return success, message

    def _dispatch(self, node: FlowNode, ctx: FlowContext, trace: List[NodeRecord]) -> (bool, str):
        if node.type in _BUILTIN_TYPES:
            builtin = getattr(self, f"_builtin_{node.type}")
            # 这两类会在内部跑起整条支路／整张子图，把主 trace 交给它们登记，
            # 否则并行和子流程里的节点不会出现在执行记录里。
            if node.type in _NESTED_BUILTIN_TYPES:
                return builtin(node, ctx, trace)
            return builtin(node, ctx)
        handler = self.handlers.get(node.type)
        if handler is None:
            return False, f"未注册节点类型 '{node.type}' 的处理函数"
        ok = handler(node, ctx)
        if node.type == "send_http":
            detail = str(ctx.get("last_http_log") or "")
            if detail:
                return bool(ok), detail
        if not ok and str(node.type).startswith("plc_"):
            err = ctx.get("last_plc_error") or ""
            if err:
                return False, str(err)
        return bool(ok), "" if ok else f"节点 {node.id} 处理函数返回失败"

    def _pick_next(self, node_id: str, outcome: Any, ctx: FlowContext) -> Optional[str]:
        edges = self._edges_by_source.get(node_id, [])
        if not edges:
            return None
        node = self._nodes[node_id]

        if node.type == "condition":
            want = "true" if outcome else "false"
            for e in edges:
                if e.when == want:
                    return e.target
            return None  # 没配对应分支，流程在此结束

        # parallel 只负责分叉，出边全是支路起点，执行完后不顺着它们再走。
        if node.type == "parallel":
            return None

        # 普通节点：成功优先走 success/default，失败走 failure（没配则终止）
        if outcome:
            for e in edges:
                if e.when in ("success", "default"):
                    return e.target
            return None
        else:
            for e in edges:
                if e.when == "failure":
                    return e.target
            return None

    def _ends_normally(self, node_id: str, success: bool) -> bool:
        """走到没有下一个节点时，判断这是正常收尾还是失败中断。

        condition 的 false 是分支结果而不是故障，false 分支没接线就是正常结束；
        其余节点失败又没有 failure 出边，流程必须报失败，不能当成跑完。
        """
        return success or self._nodes[node_id].type == "condition"

    # ── 内置节点实现 ─────────────────────────────────────────────────────────

    def _builtin_noop(self, node: FlowNode, ctx: FlowContext) -> (bool, str):
        return True, ""

    def _fail_message(self, node: FlowNode, ctx: FlowContext) -> str:
        reason = ctx.render(node.params.get("message"))
        reason = str(reason).strip() if reason not in (None, "") else ""
        title = node.label or "流程失败"
        return f"{title}：{reason}" if reason and reason != title else title

    def _builtin_fail_flow(self, node: FlowNode, ctx: FlowContext) -> (bool, str):
        scope = str(node.params.get("scope") or "graph").strip().lower()
        if scope in ("run", "whole"):
            # 任务错误用参数里的原因本身。不用 stop_event，否则会被改判成 stopped。
            reason = ctx.render(node.params.get("message"))
            reason = str(reason).strip() if reason not in (None, "") else ""
            message = reason or self._fail_message(node, ctx)
            failure = getattr(self, "_run_failure", None)
            if failure is None:
                failure = {"message": "", "event": threading.Event()}
                self._run_failure = failure
            failure["message"] = message
            failure["event"].set()
            raise FlowRunFailed(message)
        return False, self._fail_message(node, ctx)

    def _builtin_set_variable(self, node: FlowNode, ctx: FlowContext) -> (bool, str):
        var = node.params.get("var")
        if not var:
            return False, "set_variable 节点缺少 params.var"
        # 变量名本身也支持 {{var}} 模板，可以拼出动态变量名（比如按 find_slot 找到的
        # 槽位名拼 "{{p3_n}}_state"），用来表达"操作哪个具体槽位"这类动态分支逻辑，
        # 不需要为每个具体槽位单独画一份 condition/set_variable。
        var = ctx.render(var)
        value = ctx.render(node.params.get("value"))

        # op 默认 set（纯赋值），没写 op 的旧流程图行为完全不变。
        # add/sub 是为了让"重试计数"这类循环能在图上表达——否则每加一次 1
        # 都得回 Python 里写个专用节点。
        op = node.params.get("op") or "set"
        if op == "set":
            value = self._clamp_number(node, value)
            ctx.set(var, value)
            return True, f"{var} = {ctx.get(var)!r}"

        # 计数器还没写过时按 0 算。旧的「料箱表数 -1」也是这样。
        current = ctx.get(var)
        if current is None:
            current = 0
        cur, ok_cur = _to_number(current)
        delta, ok_delta = _to_number(value)
        if not ok_cur or not ok_delta:
            return False, (
                f"{var} 做 {op} 运算需要数字，当前 {var}={ctx.get(var)!r}、value={value!r}"
            )
        result = cur + delta if op == "add" else cur - delta
        if float(result).is_integer():
            result = int(result)
        result = self._clamp_number(node, result)
        ctx.set(var, result)
        return True, f"{var} = {result!r}（{op} {delta!r}）"

    def _clamp_number(self, node: FlowNode, value: Any) -> Any:
        """min / max 只在结果是数字时生效。留空表示不限制，旧图行为不变。"""
        low = node.params.get("min")
        high = node.params.get("max")
        if low in (None, "") and high in (None, ""):
            return value
        number, ok = _to_number(value)
        if not ok:
            return value
        if low not in (None, ""):
            limit, ok_limit = _to_number(low)
            if ok_limit:
                number = max(number, limit)
        if high not in (None, ""):
            limit, ok_limit = _to_number(high)
            if ok_limit:
                number = min(number, limit)
        if float(number).is_integer():
            number = int(number)
        return number

    def _builtin_delay(self, node: FlowNode, ctx: FlowContext) -> (bool, str):
        skip = node.params.get("skip_in_dryrun")
        if ctx.extra.get("dryrun") and skip not in (None, "", False, 0, "0", "false"):
            return True, "演练跳过延时"
        seconds = float(node.params.get("seconds", 0))
        end = time.time() + seconds
        while time.time() < end:
            self._check_pause_stop()
            time.sleep(min(0.2, max(0.0, end - time.time())))
        return True, f"等待 {seconds}s 完成"

    def _builtin_get_field(self, node: FlowNode, ctx: FlowContext) -> (bool, str):
        from core.data_nodes import get_field
        return get_field(ctx, node.params or {})

    def _builtin_list_get(self, node: FlowNode, ctx: FlowContext) -> (bool, str):
        from core.data_nodes import list_get
        return list_get(ctx, node.params or {})

    def _builtin_list_update(self, node: FlowNode, ctx: FlowContext) -> (bool, str):
        from core.data_nodes import list_update
        return list_update(ctx, node.params or {})

    def _builtin_condition(self, node: FlowNode, ctx: FlowContext) -> (bool, str):
        var = ctx.render(node.params.get("var"))  # 变量名支持模板，理由同 _builtin_set_variable
        op = node.params.get("op")
        expect = ctx.render(node.params.get("value"))
        actual = ctx.get(var)
        fn = _CONDITION_OPS.get(op)
        if fn is None:
            return False, f"不支持的 op: {op}"
        result = bool(fn(actual, expect))
        # 条件节点的“成功/失败”即 true/false 本身，交给 _pick_next 按 true/false 选边
        return result, f"{var}({actual!r}) {op} {expect!r} => {result}"

    def _builtin_wait_for_command(self, node: FlowNode, ctx: FlowContext) -> (bool, str):
        """
        阻塞等待 SignalBus 上的命名信号。

        没有直接用一次性的 ``signal_bus.wait(timeout=timeout)``，是因为那样在
        ``timeout=None``（无限等待）时，一旦外部发来 PROCESS_ENDED（``stop_event.set()``），
        本节点会因为还卡在一次长阻塞里而无法及时响应——必须每隔一小段时间醒一次，
        重新检查 pause/stop 状态，才能保证"暂停/结束"命令随时能打断等待。
        """
        event_name = node.params["event_name"]
        timeout = node.params.get("timeout")
        # 命令携带的参数写进上下文时的变量名前缀。默认用信号名，避免多个等待节点
        # 互相覆盖；填了 var_prefix 就用它，图上引用起来更短（{{cmd_shelf_level}}）。
        prefix = node.params.get("var_prefix") or event_name
        poll_interval = 0.3
        deadline = None if timeout is None else time.time() + timeout

        self._mark_waiting(event_name, +1)
        try:
            while True:
                self._check_pause_stop()  # stop_event 已 set 时在此抛出 FlowStopped
                if deadline is not None:
                    remaining = deadline - time.time()
                    if remaining <= 0:
                        return False, f"等待信号 '{event_name}' 超时（{timeout}s）"
                    wait_slice = min(poll_interval, remaining)
                else:
                    wait_slice = poll_interval

                if self.signal_bus.wait(event_name, timeout=wait_slice):
                    data = self.signal_bus.consume(event_name)
                    injected = []
                    if isinstance(data, dict):
                        # 命令 params 同时写两份：
                        #   1. 原键（含嵌套 dict）——图上直接用 {{box_initial_area}} /
                        #      {{box_initial_area.shelf_type}}，新增 HTTP 字段不用改代码
                        #   2. {prefix}_{键} ——多个等待节点并存时避免互相覆盖
                        for k, v in data.items():
                            ctx.set(k, v)
                            injected.append(k)
                            if isinstance(v, dict):
                                for nk, nv in v.items():
                                    dotted = f"{k}.{nk}"
                                    ctx.set(dotted, nv)
                                    injected.append(dotted)
                            if prefix:
                                prefixed = f"{prefix}_{k}"
                                if prefixed != k:
                                    ctx.set(prefixed, v)
                                    injected.append(prefixed)
                        ctx.set(f"{prefix}_payload", data)
                        ctx.set("cmd_payload", data)
                        # 调动作 / 导航节点默认读 {{robot_id}}，不带前缀。
                        # 唤醒命令里带了 robot_id 时同步写一份，否则图上只能手填。
                        if data.get("robot_id"):
                            ctx.set("robot_id", data["robot_id"])
                            injected.append("robot_id")
                    detail = f"，注入变量 {', '.join(injected)}" if injected else ""
                    return True, f"收到信号 '{event_name}'{detail}"
        finally:
            self._mark_waiting(event_name, -1)

    def _parallel_branch_starts(self, node: FlowNode) -> List[str]:
        """并行出边即支路；没有出边时才回退到旧的 params.branches。不存在的 id 丢弃。"""
        starts: List[str] = []
        for e in self._edges_by_source.get(node.id, []):
            if e.target in self._nodes and e.target not in starts:
                starts.append(e.target)
        if starts:
            return starts
        raw = node.params.get("branches") or []
        if isinstance(raw, str):
            raw = [part.strip() for part in raw.strip("[]").replace('"', "").split(",") if part.strip()]
        for b in raw:
            bid = str(b)
            if bid and bid in self._nodes and bid not in starts:
                starts.append(bid)
        return starts

    def _join_mode_of(self, node_id: Optional[str]) -> str:
        node = self._nodes.get(node_id) if node_id else None
        mode = ((node.params or {}).get("join") if node else None) or "all"
        return mode if mode in ("all", "any") else "all"

    def _reachable_from(self, start_id: str) -> set:
        seen = set()
        stack = [start_id]
        while stack:
            nid = stack.pop()
            if nid in seen or nid not in self._nodes:
                continue
            seen.add(nid)
            for e in self._edges_by_source.get(nid, []):
                if e.target not in seen:
                    stack.append(e.target)
        return seen

    def _parallel_join_barriers(self, branch_starts: List[str]) -> set:
        """多条支路都能走到、且有支路私有前驱的节点 = 图上的汇合点。"""
        if len(branch_starts) < 2:
            return set()
        reaches = [self._reachable_from(b) for b in branch_starts]
        shared = set.intersection(*reaches) if reaches else set()
        if not shared:
            return set()
        barriers = set()
        for src, edges in self._edges_by_source.items():
            for e in edges:
                if e.target in shared and src not in shared:
                    barriers.add(e.target)
        return barriers

    def _builtin_parallel(self, node: FlowNode, ctx: FlowContext,
                          trace: List[NodeRecord]) -> (bool, str):
        branches: List[str] = self._parallel_branch_starts(node)
        timeout = node.params.get("timeout")
        barriers = self._parallel_join_barriers(branches)

        results: Dict[str, bool] = {}
        arrived_at: Dict[str, Optional[str]] = {}
        run_failed: List[FlowRunFailed] = []
        lock = threading.Lock()

        def _run_branch(start_id: str):
            local_trace: List[NodeRecord] = []
            local_arrived: Dict[str, Optional[str]] = {}
            try:
                ok = self.run_chain(
                    start_id, ctx, local_trace,
                    stop_before=barriers, arrived_at=local_arrived,
                )
            except FlowStopped:
                ok = False
            except FlowRunFailed as exc:
                ok = False
                with lock:
                    run_failed.append(exc)
            with lock:
                results[start_id] = ok
                trace.extend(local_trace)
                if start_id in local_arrived:
                    arrived_at[start_id] = local_arrived[start_id]

        if not branches:
            return False, "parallel 没有分支起点"

        threads = [threading.Thread(target=_run_branch, args=(b,), daemon=True, name=f"flow-parallel-{b}")
                   for b in branches]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=timeout)
        if run_failed:
            raise run_failed[0]

        hits = [arrived_at[b] for b in branches if results.get(b) and arrived_at.get(b)]
        join_id = hits[0] if hits and len(set(hits)) == 1 else None
        join_mode = self._join_mode_of(join_id)

        if join_id:
            if join_mode == "any":
                success = True
            else:
                success = all(results.get(b, False) for b in branches) and len(hits) == len(branches)
        else:
            success = all(results.get(b, False) for b in branches)

        join_failed = False
        if join_id and success:
            if not self.run_chain(join_id, ctx, trace):
                success, join_failed = False, True

        msg = f"并行分支结果: {results}"
        if join_id:
            msg += f"；汇合({join_mode})后继续 {join_id}"
            # 分支全成功但汇合后的链失败时，光看分支结果会以为这里没出问题。
            if join_failed:
                msg += "，汇合后的节点失败（详见执行记录）"
        return success, msg

    def _builtin_sub_flow(self, node: FlowNode, ctx: FlowContext,
                          trace: List[NodeRecord]) -> (bool, str):
        if self.flow_loader is None:
            return False, "未提供 flow_loader，无法加载子流程"
        flow_id = node.params.get("flow")
        sub_graph = self.flow_loader(flow_id)
        if not sub_graph:
            return False, (
                f"子流程「{flow_id}」还没保存，演练找不到它。"
                "先保存这张子流程，或在演练请求的 subflows 里带上还没保存的图。"
            )
        sub_engine = FlowEngine(
            sub_graph, handlers=self.handlers, pause_event=self.pause_event,
            stop_event=self.stop_event, on_event=self.on_event,
            flow_loader=self.flow_loader, signal_bus=self.signal_bus,
        )
        # 整个流程失败要能从子流程传到最外层，并且让兄弟支路在下一块前停下。
        sub_engine._run_failure = getattr(self, "_run_failure", None)
        sub_engine._run_failure_from_parent = True
        # 子流程里的「等待人工复位」要让主流程的命令入口看得到，否则复位命令只被记下来。
        sub_engine._waiting_signals = self._waiting_signals
        sub_engine._waiting_lock = self._waiting_lock
        parent_ctx = getattr(self, "_run_ctx", None) or ctx
        incoming = parent_ctx.snapshot()
        inherited: Dict[str, str] = {}
        for name, scope in parent_ctx.scopes.items():
            if scope == SCOPE_PRIVATE:
                incoming.pop(name, None)
            elif scope in (SCOPE_PROTECTED, SCOPE_PUBLIC):
                inherited[name] = scope
        sub_engine._incoming_scopes = inherited
        sub_engine._shared_globals = parent_ctx.globals
        sub_engine._shared_protected = parent_ctx.protected
        result = sub_engine.run(initial_context=incoming, extra=ctx.extra)
        returned = dict(result.context or {})
        for name, scope in variable_scopes(sub_graph).items():
            if scope == SCOPE_PRIVATE:
                returned.pop(name, None)
        for name, scope in parent_ctx.scopes.items():
            if scope == SCOPE_PRIVATE:
                returned.pop(name, None)
        for name in list(parent_ctx.globals.keys()) + list(parent_ctx.protected.keys()):
            returned.pop(name, None)
        parent_ctx.update(returned)
        trace.extend(result.trace)
        return result.success, result.message


# ──────────────────────────────────────────────────────────────────────────────
# 便捷校验函数（不需要实例化引擎即可用于 GUI/保存前的快速校验）
# ──────────────────────────────────────────────────────────────────────────────

def validate_flow_graph(graph: Dict[str, Any], known_handler_types: Optional[List[str]] = None) -> List[str]:
    """
    独立的流程图静态校验函数，供 flow_api_server 在保存前调用（不需要真正跑一遍流程）。
    """
    engine = FlowEngine(graph, handlers={t: (lambda n, c: True) for t in (known_handler_types or [])})
    return engine.validate()


# ──────────────────────────────────────────────────────────────────────────────
# 内置节点类型的参数表单描述（供图形化编辑器动态生成参数面板用）
# ──────────────────────────────────────────────────────────────────────────────
#
# 每个类型是 {label, category, fields, outputs}：
#   - fields  : 有序数组，每项 {name, type, label, required?, options?, default?}，
#     前端（flow_editor/app.js）按数组顺序渲染表单，type 支持
#     text / number / select（配 options）/ checkbox / json（多行、按 JSON 解析）。
#   - category: 面板里分组显示用的类别名，纯展示，不影响执行。
#   - outputs : 出边可用的分支名列表（"success"/"failure"/"true"/"false"/"default"）。
# 项目自定义节点类型的 schema 由各项目自己在
# `programs/<project>/node_handlers.py` 里提供同样结构的 `NODE_TYPE_SCHEMAS`。

BUILTIN_NODE_TYPE_SCHEMAS: Dict[str, Dict[str, Any]] = {
    "condition": {
        "label": "条件分支",
        "category": "控制流",
        "fields": [
            {"name": "var", "type": "text", "label": "变量名", "required": True,
             "hint": "支持点号路径，如 box_initial_area.shelf_type（来自等待命令注入的嵌套 params）"},
            {"name": "op", "type": "select", "label": "比较符", "required": True,
             "options": list(_CONDITION_OPS.keys())},
            {"name": "value", "type": "text", "label": "比较值"},
        ],
        "outputs": ["true", "false"],
    },
    "set_variable": {
        "label": "设置变量",
        "category": "控制流",
        "fields": [
            {"name": "var", "type": "text", "label": "变量名", "required": True,
             "hint": "可输入新名字，或选择本图已有变量。新名字会出现在流程变量里，可见性默认是 protected。"},
            {"name": "op", "type": "select", "label": "运算方式",
             "options": ["set", "add", "sub"], "default": "set",
             "hint": "set=直接赋值；add/sub=在原值上加减，用来在图上做重试计数这类循环"},
            {"name": "value", "type": "text", "label": "值（支持 {{var}} 模板）"},
            {"name": "min", "type": "number", "label": "下限（可空）",
             "hint": "结果是数字时，小于下限就改成下限。留空不限制。"},
            {"name": "max", "type": "number", "label": "上限（可空）",
             "hint": "结果是数字时，大于上限就改成上限。留空不限制。"},
        ],
        "outputs": ["default"],
    },
    "delay": {
        "label": "延时等待",
        "category": "控制流",
        "fields": [
            {"name": "seconds", "type": "number", "label": "秒数", "default": 1},
            {"name": "skip_in_dryrun", "type": "checkbox", "label": "演练时跳过",
             "default": False,
             "hint": "勾上后演练不等待。真机运行仍按秒数等待。"},
        ],
        "outputs": ["default"],
    },
    "parallel": {
        "label": "并行执行",
        "category": "控制流",
        "fields": [
            {"name": "timeout", "type": "number", "label": "等待各支路结束的超时秒数（可空）"},
        ],
        "outputs": ["default"],
    },
    "wait_for_command": {
        "label": "等待外部命令",
        "category": "控制流",
        "fields": [
            {"name": "event_name", "type": "select", "label": "等待的命令", "required": True,
             "options_source": "commands", "allow_free_text": True,
             "hint": "下拉列出本项目已注册的外部命令。换一条命令会换成该命令的演练默认参数。"},
            {"name": "var_prefix", "type": "text", "label": "参数变量前缀",
             "hint": "命令 params 会原样写入上下文（含嵌套字段，可用 {{box_initial_area.shelf_type}}），"
                     "同时再写一份 {前缀}_{参数名}。留空则前缀用命令名。"},
            {"name": "timeout", "type": "number", "label": "超时秒数（留空=无限等待）"},
            {"name": "dryrun_params", "type": "json", "label": "演练用命令参数",
             "hint": "随上方「等待的命令」切换成该命令的默认入参，之后仍可改。"
                     "结构与 HTTP params 相同（可含 robot_id）；分拣任务放在 jobs 里。"},
        ],
        "outputs": ["success", "failure"],
    },
    "sub_flow": {
        "label": "调用子流程",
        "category": "控制流",
        "fields": [
            {"name": "flow", "type": "select", "label": "子流程", "required": True,
             "options_source": "flows", "allow_free_text": True,
             "hint": "子流程与父流程共享上下文变量；注意它的成功只代表图正常跑完，"
                     "业务结果要靠约定变量传回（例如 install_result）"},
        ],
        "outputs": ["success", "failure"],
    },
    "noop": {
        "label": "占位/汇合点",
        "category": "控制流",
        "fields": [
            {"name": "join", "type": "select", "label": "汇合策略",
             "options": ["all", "any"], "default": "all",
             "hint": "多条并行支路连到本节点时生效。all=全部到达且成功后继续；any=任一支路到达即可。"
                     "不汇合就不要把支路连到这里。"},
        ],
        "outputs": ["default"],
    },
    "fail_flow": {
        "label": "流程失败",
        "category": "控制流",
        "fields": [
            {"name": "message", "type": "text", "label": "失败原因", "required": True,
             "hint": "支持 {{变量}}。执行到这里本张图就以失败结束，原因写进流程结果；"
                     "在子流程里时，上层的「调用子流程」节点随之失败，接了 failure 分支就能接住。"
                     "这是终点，要先收尾（如上报状态）就把收尾节点放在它前面。"},
            {"name": "scope", "type": "select", "label": "范围",
             "options": ["graph", "run"], "default": "graph",
             "hint": "graph=只结束本张图，父图可以接失败分支。"
                     "run=结束整个流程并停下其它并行支路，父图的失败分支接不住。"
                     "正在执行的那一块会做完，不会中途打断机器人动作。"},
        ],
        "outputs": [],
    },
    "get_field": {
        "label": "取字段",
        "category": "数据",
        "fields": [
            {"name": "source", "type": "text", "label": "来源对象",
             "hint": "变量名。留空时下面的字段名直接当流程变量名。"},
            {"name": "paths", "type": "text", "label": "字段路径",
             "hint": "逗号分隔。按顺序取第一个存在且不是空的，用来兼容 has_box 和 hasBox。支持点号。"},
            {"name": "cast", "type": "select", "label": "转换成",
             "options": ["raw", "bool", "int", "float", "str"], "default": "raw"},
            {"name": "default", "type": "text", "label": "默认值",
             "hint": "都取不到时用它。支持 {{变量}}。"},
            {"name": "var", "type": "text", "label": "写入变量", "required": True},
        ],
        "outputs": ["default"],
    },
    "list_get": {
        "label": "取列表项",
        "category": "数据",
        "fields": [
            {"name": "list", "type": "text", "label": "列表", "required": True,
             "hint": "变量名，或 JSON 数组，例如 [\"P3_1\", \"P3_2\"]。"},
            {"name": "filter_field", "type": "text", "label": "筛选字段"},
            {"name": "filter_value", "type": "text", "label": "筛选值",
             "hint": "数字和数字字符串视为相等。"},
            {"name": "exclude_field", "type": "text", "label": "排除字段"},
            {"name": "exclude_value", "type": "text", "label": "排除值"},
            {"name": "match_var", "type": "text", "label": "按变量匹配",
             "hint": "用 {{item}} 代表当前项，例如 {{item}}_state。"},
            {"name": "match_value", "type": "text", "label": "匹配值"},
            {"name": "index", "type": "text", "label": "序号",
             "hint": "数字，或存序号的变量名。默认 0。"},
            {"name": "increment", "type": "checkbox", "label": "取完序号加 1", "default": False},
            {"name": "into", "type": "text", "label": "整项写入变量"},
            {"name": "expand", "type": "checkbox", "label": "展开对象字段", "default": False,
             "hint": "取到的是对象时，每个字段写成同名流程变量。"},
            {"name": "found_var", "type": "text", "label": "找到与否写入", "default": "has_item"},
            {"name": "total_var", "type": "text", "label": "总数写入"},
            {"name": "assign", "type": "json", "label": "额外赋值",
             "hint": "JSON 数组，例如 [{\"from\": \"bottle_id\", \"to\": \"bound_bottle_id\"}]。找不到时这些目标写成空。"},
            {"name": "missing", "type": "select", "label": "找不到时",
             "options": ["success", "failure"], "default": "success"},
        ],
        "outputs": ["success", "failure"],
    },
    "list_update": {
        "label": "修改列表",
        "category": "数据",
        "fields": [
            {"name": "list", "type": "text", "label": "列表变量", "required": True},
            {"name": "action", "type": "select", "label": "动作",
             "options": ["append", "append_unique", "update", "delete", "clear"],
             "default": "append",
             "hint": "append=追加；append_unique=已有相同值就不再追加；"
                     "update=改第一项匹配的字段；delete=删第一项匹配的；clear=清空。"},
            {"name": "value", "type": "text", "label": "追加的值",
             "hint": "支持 {{变量}}。整段正好是一个变量时保留原来的类型。"},
            {"name": "match_field", "type": "text", "label": "匹配字段"},
            {"name": "match_value", "type": "text", "label": "匹配值"},
            {"name": "set_field", "type": "text", "label": "改成的字段"},
            {"name": "set_value", "type": "text", "label": "改成的值"},
            {"name": "missing", "type": "select", "label": "没有匹配项时",
             "options": ["failure", "success"], "default": "failure"},
        ],
        "outputs": ["success", "failure"],
    },
}