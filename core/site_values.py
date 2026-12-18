"""现场数值与出处。

PLC 点名、状态值、动作名、超时、地址这类数值，由现场决定，不能凭空填写。
提案里碰到这些值时，每一个都要带一条已经核验过的出处；没有的，自动进入图顶层的
`review_items`（待核对清单）。引擎不读 `review_items`，编辑器透传保存。

这个模块只做判断，不改图，标准库实现，Python 3.9 可用。编辑器后端和助手服务共用。
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Tuple

#: 各类功能块里由现场决定的字段。不在表里的功能块，这一版不做出处检查。
SITE_FIELDS: Dict[str, Tuple[str, ...]] = {
    "plc_handshake": ("device", "command", "state", "ready_value", "done_value",
                      "timeout", "pulse_seconds", "poll"),
    "plc_read": ("device", "point", "count"),
    "plc_write": ("device", "point", "value"),
    "plc_wait": ("device", "point", "value", "timeout", "poll"),
    "send_operation": ("service", "task", "area", "timeout", "robot_id"),
    "navigate": ("pose", "timeout", "robot_id"),
    "send_http": ("url", "timeout", "success_field", "success_value"),
    "delay": ("seconds",),
    "wait_for_command": ("event_name", "timeout"),
}

#: 出处种类。document 要等文档检索（P3）才能核验。
EVIDENCE_KINDS = (
    "existing_config",   # 项目已有的点位、位姿、命令名
    "existing_flow",     # 图上已经存在的块参数
    "user_answer",       # 用户在选择题里的回答
    "user_message",      # 用户提问原文里写明的数值
    "derived",           # 由已核验的出处按算式算出
    "document",          # 接口文档的具体位置（P3）
)


def _blank(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


def same_value(a: Any, b: Any) -> bool:
    """3、3.0、"3" 视为同一个值；其余按去掉首尾空白的文本比较。"""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    try:
        return float(a) == float(b)
    except (TypeError, ValueError):
        return str(a).strip() == str(b).strip()


def plc_variables(graph: Dict[str, Any]) -> set:
    """图里由 PLC 读出来的变量名。拿它们做比较的条件值，也是现场数值。"""
    names = set()
    for node in (graph or {}).get("nodes") or []:
        if isinstance(node, dict) and node.get("type") == "plc_read":
            name = (node.get("params") or {}).get("variable")
            if name:
                names.add(str(name))
    return names


def site_fields(node: Dict[str, Any], graph: Optional[Dict[str, Any]] = None) -> List[str]:
    """这个块里哪些字段是现场数值。"""
    fields = list(SITE_FIELDS.get(str(node.get("type") or ""), ()))
    if node.get("type") == "condition":
        var = str((node.get("params") or {}).get("var") or "")
        if var and var in plc_variables(graph or {}):
            fields.append("value")
    return fields


def touches_for_op(graph: Dict[str, Any], op: Dict[str, Any]) -> List[Tuple[str, str, Any]]:
    """这条操作会碰到哪些现场数值。graph 是执行这条操作之前的图。

    返回 [(块 id, 字段, 新值)]。改参数只算值真的变了的字段。
    """
    kind = op.get("op")
    out: List[Tuple[str, str, Any]] = []
    if kind == "add_node":
        node = {"id": op.get("id"), "type": op.get("type"), "params": op.get("params") or {}}
        # 条件块的判定要看图里有没有 plc_read 同名变量；新块自己不会产生变量，用现图即可。
        for field in site_fields(node, graph):
            value = (node["params"] or {}).get(field)
            if not _blank(value):
                out.append((str(node["id"]), field, value))
    elif kind == "set_params":
        target = None
        for item in (graph or {}).get("nodes") or []:
            if isinstance(item, dict) and item.get("id") == op.get("id"):
                target = item
                break
        if target is None or not isinstance(op.get("params"), dict):
            return out
        merged = dict(target)
        merged["params"] = dict(target.get("params") or {}, **op["params"])
        old = target.get("params") or {}
        for field in site_fields(merged, graph):
            if field in op["params"] and not _blank(op["params"][field]):
                if field not in old or not same_value(old[field], op["params"][field]):
                    out.append((str(op.get("id")), field, op["params"][field]))
    return out


def evidence_covers(op: Dict[str, Any], field: str, value: Any) -> bool:
    """这条操作里有没有一条已核验的出处覆盖这个字段和这个值。"""
    for item in op.get("evidence") or []:
        if not isinstance(item, dict) or item.get("verified") is not True:
            continue
        named = str(item.get("field") or "")
        if named and named != field:
            continue
        if "value" in item:
            if not same_value(item["value"], value):
                continue
        elif not named:
            continue
        return True
    return False


def gap_item(node_id: str, field: str, value: Any, origin: str = "no_evidence") -> Dict[str, Any]:
    note = "没有找到这个值的出处，请对照现场确认。" if origin == "no_evidence" else "助手建议核对这个值。"
    return {"node": node_id, "field": field, "value": value, "origin": origin, "note": note}


def gaps_for_op(graph: Dict[str, Any], op: Dict[str, Any]) -> List[Dict[str, Any]]:
    """这条操作里没有已核验出处的现场数值，生成待核对条目。"""
    return [
        gap_item(node_id, field, value)
        for node_id, field, value in touches_for_op(graph, op)
        if not evidence_covers(op, field, value)
    ]


def merge_review_items(existing: Iterable[Dict[str, Any]], extra: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """同一块、同一字段已经有条目时不重复添加。"""
    merged = [item for item in existing if isinstance(item, dict)]
    seen = {(item.get("node"), item.get("field")) for item in merged}
    for item in extra:
        if not isinstance(item, dict):
            continue
        key = (item.get("node"), item.get("field"))
        if item.get("field") and key in seen:
            continue
        seen.add(key)
        merged.append(item)
    return merged
