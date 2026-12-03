"""流程图修改提案：按顺序改一张图，不直接保存。

提案是一组操作。画布先按这些操作预览，用户逐条接受后才写进正在编辑的图。
保存仍然由编辑器原有的保存接口完成。
"""

from __future__ import annotations

import copy
import hashlib
import json
from typing import Any, Dict, List, Optional, Tuple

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
        _nodes(graph).append({
            "id": node_id,
            "type": node_type,
            "label": op.get("label") or node_id,
            "params": copy.deepcopy(op.get("params") or {}),
            "x": op.get("x", 80),
            "y": op.get("y", 80),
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
    preview = copy.deepcopy(graph)
    subflows: Dict[str, Any] = {}
    marks: Dict[str, str] = {}
    errors: List[str] = []
    for index, op in enumerate((proposal or {}).get("ops") or []):
        if not isinstance(op, dict):
            errors.append(f"第 {index + 1} 条操作不是对象。")
            break
        err = apply_op(preview, op, subflows)
        if err:
            errors.append(f"第 {index + 1} 条{err}")
            break
        for node_id, mark in _marks_for(op):
            marks.setdefault(node_id, mark)
    review_items = []
    if not errors:
        review_items = list((proposal or {}).get("review_items") or [])
    return {
        "ok": not errors,
        "errors": errors,
        "base_hash": current,
        "graph": preview if not errors else graph,
        "marks": marks,
        "subflows": subflows,
        "review_items": review_items,
    }


def apply_one(graph: Dict[str, Any], op: Dict[str, Any]) -> Dict[str, Any]:
    """接受一条操作，返回新图。失败时 graph 与传入的相同。"""
    updated = copy.deepcopy(graph)
    subflows: Dict[str, Any] = {}
    err = apply_op(updated, op or {}, subflows)
    if err:
        return {"ok": False, "error": err, "graph": graph, "subflows": {}}
    items = updated.setdefault("review_items", list(graph.get("review_items") or []))
    for item in op.get("review_items") or []:
        if item not in items:
            items.append(item)
    return {"ok": True, "error": "", "graph": updated, "subflows": subflows}
