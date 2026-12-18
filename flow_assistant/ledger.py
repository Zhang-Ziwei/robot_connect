"""本次会话里「已经见过的事实」，用来核验提案里每个现场数值的出处。

模型只能声明「这个值来自哪里」。声明属实与否由这里的代码判断：
- 项目里的点位、位姿，必须是本会话读到过的；
- 图上的参数，必须真的在图上；
- 用户的话和用户的选择，必须是用户真的写过、点过的；
- 算出来的值，每个输入都要先核验过，算式只允许加减乘除。
核验不过的现场数值，由提案接口自动记入待核对清单。
"""

from __future__ import annotations

import ast
import operator
import re
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from core.site_values import same_value

_NUMBER = re.compile(r"-?\d+(?:\.\d+)?")
_OPS = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv,
}
#: 这些字段的值是点位名或位姿名，可以用项目配置做出处。
_POSE_FIELDS = {"pose"}
_POINT_FIELDS = {"point", "command", "state", "event_name"}
_DEVICE_FIELDS = {"device"}


def squash(text: Any) -> str:
    return "".join(str(text or "").split())


def safe_eval(formula: str, names: Dict[str, float]) -> Optional[float]:
    """只允许数字、变量名和 + - * / //、括号、负号。别的一律返回 None。"""
    try:
        tree = ast.parse(str(formula or "").strip(), mode="eval")
    except SyntaxError:
        return None

    def walk(node: ast.AST) -> float:
        if isinstance(node, ast.Expression):
            return walk(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return float(node.value)
        if isinstance(node, ast.Name) and node.id in names:
            return float(names[node.id])
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            value = walk(node.operand)
            return -value if isinstance(node.op, ast.USub) else value
        if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
            return _OPS[type(node.op)](walk(node.left), walk(node.right))
        raise ValueError("不支持的算式")

    try:
        return walk(tree)
    except (ValueError, ZeroDivisionError, OverflowError):
        return None


def value_in_text(value: Any, text: str) -> bool:
    """值是否出现在这段文字里。数字按数值比较，「2」能对上「2 小时」。"""
    flat = squash(text)
    if squash(value) and squash(value) in flat:
        return True
    try:
        target = float(value)
    except (TypeError, ValueError):
        return False
    return any(float(token) == target for token in _NUMBER.findall(text or ""))


class Ledger:
    def __init__(self) -> None:
        self.poses: Set[str] = set()
        self.points: Set[str] = set()
        self.devices: Set[str] = set()
        self.flow_values: Dict[Tuple[str, str], Any] = {}   # (块 id, 字段) -> 值
        self.user_texts: List[str] = []
        self.answers: Dict[str, Dict[str, Any]] = {}

    # ---- 记录 ---------------------------------------------------------
    def record_context(self, data: Dict[str, Any]) -> None:
        self.poses.update(str(x) for x in data.get("poses") or [])
        self.points.update(str(x) for x in data.get("plc_points") or [])
        self.devices.update(str(x) for x in data.get("plc_devices") or [])

    def record_graph(self, graph: Dict[str, Any]) -> None:
        for node in (graph or {}).get("nodes") or []:
            if not isinstance(node, dict):
                continue
            for field, value in (node.get("params") or {}).items():
                if value not in (None, "", [], {}):
                    self.flow_values[(str(node.get("id")), str(field))] = value

    def record_user_text(self, text: str) -> None:
        if text and text not in self.user_texts:
            self.user_texts.append(str(text))

    def record_answer(self, question_id: str, value: Any, label: str = "", text: str = "") -> None:
        self.answers[str(question_id)] = {"value": value, "label": label, "text": text}
        if text:
            self.record_user_text(text)

    # ---- 核验 ---------------------------------------------------------
    def verify(self, item: Dict[str, Any], field: str, value: Any,
               pool: Optional[Dict[str, Dict[str, Any]]] = None, depth: int = 0) -> Tuple[bool, str]:
        kind = str(item.get("kind") or "")
        if kind == "existing_config":
            return self._config(item, field, value)
        if kind == "existing_flow":
            return self._flow(item, value)
        if kind == "user_answer":
            return self._answer(item, value)
        if kind == "user_message":
            return self._message(item, value)
        if kind == "derived":
            return self._derived(item, value, pool or {}, depth)
        if kind == "document":
            return False, "文档检索还没有开放，这条出处不能核验。"
        return False, f"不认识的出处种类「{kind or '空'}」。"

    def _config(self, item, field, value) -> Tuple[bool, str]:
        name = str(value).strip()
        if field in _POSE_FIELDS:
            ok = name in self.poses
            return (True, "") if ok else (False, f"「{name}」不在本会话读到的位姿里。先调用 get_project_context。")
        if field in _DEVICE_FIELDS:
            ok = name in self.devices
            return (True, "") if ok else (False, f"「{name}」不在本会话读到的 PLC 设备里。先调用 get_project_context。")
        if field in _POINT_FIELDS:
            ok = name in self.points
            return (True, "") if ok else (False, f"「{name}」不在本会话读到的 PLC 点位里。先调用 get_project_context。")
        if name in self.poses or name in self.points or name in self.devices:
            return True, ""
        return False, f"项目配置只能为点位名和位姿名做出处，「{field}」的值请改用用户的话或回答。"

    def _flow(self, item, value) -> Tuple[bool, str]:
        ref = str(item.get("ref") or "").split("/")[-1]
        if "." not in ref:
            return False, "existing_flow 的 ref 要写成「块id.字段」。"
        node_id, field = ref.rsplit(".", 1)
        if (node_id, field) not in self.flow_values:
            return False, f"图上没有「{ref}」。"
        if not same_value(self.flow_values[(node_id, field)], value):
            return False, f"「{ref}」在图上是 {self.flow_values[(node_id, field)]}，与 {value} 不同。"
        return True, ""

    def _answer(self, item, value) -> Tuple[bool, str]:
        record = self.answers.get(str(item.get("ref") or ""))
        if record is None:
            return False, "这个问题本会话没有问过用户。"
        for candidate in (record.get("value"), record.get("label"), record.get("text")):
            if candidate not in (None, "") and same_value(candidate, value):
                return True, ""
        text = record.get("text") or ""
        if text and value_in_text(value, text):
            return True, ""
        return False, "用户的回答里没有这个值。"

    def _message(self, item, value) -> Tuple[bool, str]:
        quote = str(item.get("quote") or "")
        if not squash(quote):
            return False, "user_message 要写 quote：用户原话里的那一句。"
        if not any(squash(quote) in squash(text) for text in self.user_texts):
            return False, "quote 不是用户写过的原话。"
        if not value_in_text(value, quote):
            return False, "quote 里没有这个值。"
        return True, ""

    def _derived(self, item, value, pool, depth) -> Tuple[bool, str]:
        if depth > 2:
            return False, "算式引用层数过多。"
        ids = [str(x) for x in item.get("from") or []]
        if not ids or not str(item.get("formula") or "").strip():
            return False, "derived 要写 from（输入的出处编号）和 formula（算式）。"
        names: Dict[str, float] = {}
        for ident in ids:
            source = pool.get(ident)
            if source is None:
                return False, f"算式输入「{ident}」不在 evidence_pool 里。"
            if "value" not in source:
                return False, f"算式输入「{ident}」要写 value。"
            ok, reason = self.verify(source, str(source.get("field") or ""), source["value"], pool, depth + 1)
            if not ok:
                return False, f"算式输入「{ident}」没有通过核验：{reason}"
            try:
                names[ident] = float(source["value"])
            except (TypeError, ValueError):
                return False, f"算式输入「{ident}」的值不是数字。"
        result = safe_eval(item.get("formula"), names)
        if result is None:
            return False, "算式只能用数字、输入编号和 + - * / //。"
        if not same_value(result, value):
            return False, f"算式的结果是 {result:g}，与 {value} 不同。"
        return True, ""
