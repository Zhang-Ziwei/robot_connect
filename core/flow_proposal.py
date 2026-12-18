"""流程图修改提案：按顺序改一张图，不直接保存。

提案是一组操作。画布先按这些操作预览，用户逐条接受后才写进正在编辑的图。
保存仍然由编辑器原有的保存接口完成。
"""

from __future__ import annotations

import copy
import hashlib
import json
from typing import Any, Dict, List, Optional, Tuple

from core.site_values import gaps_for_op, merge_review_items

#: 一份提案最多几条操作。再多说明已经不是「小改动」，应当拆开提。
MAX_OPS = 40
#: 助手可以使用的操作。extract_subflow、insert_pattern 留到套路库，create_subflow 还没有保存通路。
ASSISTANT_OPS = ("add_node", "remove_node", "set_params", "set_label", "connect", "disconnect", "set_start")

_NODE_KEYS = ("id", "type", "label", "params", "x", "y")
_EDGE_KEYS = ("id", "source", "target", "when")


def _node_public(node: Dict[str, Any]) -> Dict[str, Any]:
    out = {key: node.get(key) for key in _NODE_KEYS if key in node or key in ("id", "type")}
    out["id"] = node.get("id")
    out["type"] = node.get("type")
    out["label"] = node.get("label") or node.get("id")
    out["params"] = node.get("params") or {}
    if "x" in node:
        out["x"] = node.get("x")
    if "y" in node:
        out["y"] = node.get("y")
    return out


def _edge_public(edge: Dict[str, Any]) -> Dict[str, Any]:
    when = edge.get("when")
    if when in (None, ""):
        when = edge.get("branch") or "default"
    if when in (None, ""):
        when = "default"
    return {
        "id": edge.get("id"),
        "source": edge.get("source"),
        "target": edge.get("target"),
        "when": when,
    }


def graph_fingerprint(graph: Dict[str, Any]) -> str:
    """当前图的内容哈希。节点或连线变了，哈希就变，用来拒绝套用过期提案。"""
    payload = {
        "start": (graph or {}).get("start"),
        "nodes": [_node_public(n) for n in (graph or {}).get("nodes") or [] if isinstance(n, dict)],
        "edges": [_edge_public(e) for e in (graph or {}).get("edges") or [] if isinstance(e, dict)],
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _nodes(graph: Dict[str, Any]) -> List[Dict[str, Any]]:
    graph.setdefault("nodes", [])
    return graph["nodes"]


def _edges(graph: Dict[str, Any]) -> List[Dict[str, Any]]:
    graph.setdefault("edges", [])
    return graph["edges"]


def _find_node(graph: Dict[str, Any], node_id: str) -> Optional[Dict[str, Any]]:
    for node in _nodes(graph):
        if isinstance(node, dict) and node.get("id") == node_id:
            return node
    return None


def auto_place(graph: Dict[str, Any], near: Optional[str] = None) -> Tuple[int, int]:
    """新块没写坐标时的落点：写了 near 就放在那块下方，否则放到现有块的下面。"""
    anchor = _find_node(graph, str(near or "")) if near else None
    if anchor is not None and isinstance(anchor.get("x"), (int, float)) and isinstance(anchor.get("y"), (int, float)):
        return int(anchor["x"]), int(anchor["y"]) + 120
    xs = [n.get("x") for n in _nodes(graph) if isinstance(n.get("x"), (int, float))]
    ys = [n.get("y") for n in _nodes(graph) if isinstance(n.get("y"), (int, float))]
    if not ys:
        return 80, 80
    return int(min(xs)) if xs else 80, int(max(ys)) + 120


def normalize_proposal(proposal: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    """展开出处引用、限制条数，返回规整后的提案和问题。不修改传入的提案。

    出处可以直接写在操作里，也可以先放进 evidence_pool，操作里写 {"use": "e1", "field": "value"}。
    """
    data = copy.deepcopy(proposal or {})
    errors: List[str] = []
    ops = data.get("ops")
    if not isinstance(ops, list):
        return data, ["提案里要有 ops 数组。"]
    if len(ops) > MAX_OPS:
        errors.append(f"一份提案最多 {MAX_OPS} 条操作，这份有 {len(ops)} 条。请拆成几份，每份只做一件事。")
    pool = {
        str(item.get("id")): item
        for item in data.get("evidence_pool") or []
        if isinstance(item, dict) and item.get("id")
    }
    for op in ops:
        if not isinstance(op, dict):
            continue
        expanded = []
        for item in op.get("evidence") or []:
            if isinstance(item, dict) and item.get("use") is not None:
                base = pool.get(str(item.get("use")))
                if base is None:
                    errors.append(f"出处引用「{item.get('use')}」不在 evidence_pool 里。")
                    continue
                merged = copy.deepcopy(base)
                merged.update({k: v for k, v in item.items() if k != "use"})
                expanded.append(merged)
            elif isinstance(item, dict):
                expanded.append(item)
        if "evidence" in op or expanded:
            op["evidence"] = expanded
    return data, errors


def apply_op(graph: Dict[str, Any], op: Dict[str, Any], subflows: Dict[str, Any]) -> Optional[str]:
    """把一条操作应用到图上。成功返回 None，失败返回给用户看的原因。"""
    kind = str(op.get("op") or "")
    if kind == "add_node":
        node_id = str(op.get("id") or "").strip()
        node_type = str(op.get("type") or "").strip()
        if not node_id or not node_type:
            return "添加功能块必须写 id 和 type。"
        if _find_node(graph, node_id):
            return f"已经有 id 为「{node_id}」的功能块。换一个 id，或改用 set_params。"
        if "x" in op and "y" in op:
            x, y = op.get("x"), op.get("y")
        else:
            x, y = auto_place(graph, op.get("near"))
        _nodes(graph).append({
            "id": node_id,
            "type": node_type,
            "label": op.get("label") or node_id,
            "params": copy.deepcopy(op.get("params") or {}),
            "x": x,
            "y": y,
        })
        return None
    if kind == "remove_node":
        node_id = str(op.get("id") or "").strip()
        if not _find_node(graph, node_id):
            return f"要删除的功能块「{node_id}」不在图上。"
        graph["nodes"] = [n for n in _nodes(graph) if n.get("id") != node_id]
        graph["edges"] = [
            e for e in _edges(graph)
            if e.get("source") != node_id and e.get("target") != node_id
        ]
        if graph.get("start") == node_id:
            graph["start"] = graph["nodes"][0]["id"] if graph["nodes"] else None
        return None
    if kind == "set_params":
        node = _find_node(graph, str(op.get("id") or ""))
        if node is None:
            return f"要改参数的功能块「{op.get('id')}」不在图上。"
        params = node.setdefault("params", {})
        incoming = op.get("params")
        if not isinstance(incoming, dict):
            return "set_params 的 params 必须是对象，只写要改的字段。"
        params.update(copy.deepcopy(incoming))
        return None
    if kind == "set_label":
        node = _find_node(graph, str(op.get("id") or ""))
        if node is None:
            return f"要改名称的功能块「{op.get('id')}」不在图上。"
        node["label"] = op.get("label") or node.get("id")
        return None
    if kind == "connect":
        source = str(op.get("source") or "").strip()
        target = str(op.get("target") or "").strip()
        if _find_node(graph, source) is None or _find_node(graph, target) is None:
            return f"连线 {source} → {target} 的一端不在图上。先添加功能块，再连线。"
        when = op.get("when") or "default"
        edge_id = str(op.get("id") or f"e_{source}_{target}_{when}")
        if any(e.get("id") == edge_id for e in _edges(graph)):
            return f"已经有 id 为「{edge_id}」的连线。"
        _edges(graph).append({
            "id": edge_id, "source": source, "target": target, "when": when,
        })
        return None
    if kind == "disconnect":
        edge_id = op.get("id")
        source, target, when = op.get("source"), op.get("target"), op.get("when")
        kept = []
        removed = 0
        for edge in _edges(graph):
            match = False
            if edge_id and edge.get("id") == edge_id:
                match = True
            elif source and target and edge.get("source") == source and edge.get("target") == target:
                if when in (None, "") or edge.get("when", "default") == when:
                    match = True
            if match:
                removed += 1
            else:
                kept.append(edge)
        if not removed:
            return "没有找到要删除的连线。写上连线 id，或同时写上 source、target。"
        graph["edges"] = kept
        return None
    if kind == "set_start":
        node_id = str(op.get("id") or "").strip()
        if _find_node(graph, node_id) is None:
            return f"起点「{node_id}」不在图上。先添加这块，再把它设为起点。"
        graph["start"] = node_id
        return None
    if kind == "create_subflow":
        flow_id = str(op.get("flow_id") or op.get("flow") or "").strip()
        sub = op.get("graph")
        if not flow_id or not isinstance(sub, dict):
            return "创建子流程要写 flow_id，并带上 graph。"
        if not sub.get("nodes"):
            return f"子流程「{flow_id}」里还没有功能块。"
        subflows[flow_id] = copy.deepcopy(sub)
        return None
    if kind in ("extract_subflow", "insert_pattern"):
        return f"操作「{kind}」这一版还不能用。请改成 add_node、connect 这些单步操作。"
    return f"不认识的操作「{kind or '空'}」。可用的有 add_node、remove_node、set_params、set_label、connect、disconnect、set_start、create_subflow。"


def _marks_for(op: Dict[str, Any]) -> List[Tuple[str, str]]:
    kind = op.get("op")
    if kind == "add_node" and op.get("id"):
        return [(str(op["id"]), "add")]
    if kind == "remove_node" and op.get("id"):
        return [(str(op["id"]), "remove")]
    if kind in ("set_params", "set_label") and op.get("id"):
        return [(str(op["id"]), "change")]
    if kind == "connect":
        marks = []
        if op.get("source"):
            marks.append((str(op["source"]), "change"))
        if op.get("target"):
            marks.append((str(op["target"]), "change"))
        return marks
    if kind == "set_start" and op.get("id"):
        return [(str(op["id"]), "change")]
    return []


def preview_proposal(
    graph: Dict[str, Any],
    proposal: Dict[str, Any],
    check_hash: bool = True,
) -> Dict[str, Any]:
    """预览整份提案。不修改传入的图。"""
    current = graph_fingerprint(graph)
    given = str((proposal or {}).get("base_hash") or "")
    if check_hash and given and given != current:
        return {
            "ok": False,
            "errors": ["图在提案生成之后又改过了。请基于现在这张图重新生成提案，不要覆盖手工修改。"],
            "base_hash": current,
            "graph": graph,
            "marks": {},
            "subflows": {},
            "review_items": [],
        }
    proposal, norm_errors = normalize_proposal(proposal or {})
    preview = copy.deepcopy(graph)
    subflows: Dict[str, Any] = {}
    marks: Dict[str, str] = {}
    errors: List[str] = list(norm_errors)
    gaps: List[Dict[str, Any]] = []
    for index, op in enumerate(proposal.get("ops") or []):
        if errors:
            break
        if not isinstance(op, dict):
            errors.append(f"第 {index + 1} 条操作不是对象。")
            break
        gaps.extend(gaps_for_op(preview, op))
        err = apply_op(preview, op, subflows)
        if err:
            errors.append(f"第 {index + 1} 条{err}")
            break
        for node_id, mark in _marks_for(op):
            marks.setdefault(node_id, mark)
    review_items: List[Dict[str, Any]] = []
    if not errors:
        review_items = merge_review_items(list(proposal.get("review_items") or []), gaps)
    return {
        "ok": not errors,
        "errors": errors,
        "base_hash": current,
        "graph": preview if not errors else graph,
        "marks": marks,
        "subflows": subflows,
        "review_items": review_items,
        "ops": proposal.get("ops") or [],
        "gaps": gaps if not errors else [],
    }


def apply_one(graph: Dict[str, Any], op: Dict[str, Any]) -> Dict[str, Any]:
    """接受一条操作，返回新图。失败时 graph 与传入的相同。"""
    updated = copy.deepcopy(graph)
    subflows: Dict[str, Any] = {}
    op = op or {}
    gaps = gaps_for_op(updated, op) if isinstance(op, dict) else []
    err = apply_op(updated, op, subflows)
    if err:
        return {"ok": False, "error": err, "graph": graph, "subflows": {}}
    extra = list(op.get("review_items") or []) + gaps
    updated["review_items"] = merge_review_items(list(graph.get("review_items") or []), extra)
    return {"ok": True, "error": "", "graph": updated, "subflows": subflows, "gaps": gaps}
