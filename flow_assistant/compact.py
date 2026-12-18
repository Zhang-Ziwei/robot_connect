"""把一张流程图压成给模型看的短文本。"""

from __future__ import annotations

from typing import Any, Dict, List


def _param_brief(params: Dict[str, Any]) -> str:
    if not isinstance(params, dict):
        return ""
    parts: List[str] = []
    for key, value in params.items():
        if key in ("dryrun_params", "extra_params") or value in (None, "", [], {}):
            continue
        text = value if isinstance(value, str) else str(value)
        if len(text) > 80:
            text = text[:77] + "..."
        parts.append(f"{key}={text}")
        if len(parts) >= 6:
            break
    return " ".join(parts)


def compact_graph(graph: Dict[str, Any], limit: int = 12000) -> str:
    """每个功能块一行，每条连线一行。"""
    lines = [f"起点: {graph.get('start') or '（没有）'}"]
    for node in graph.get("nodes") or []:
        if not isinstance(node, dict):
            continue
        brief = _param_brief(node.get("params") or {})
        lines.append(
            f"[{node.get('id')}] {node.get('type')} | {node.get('label') or node.get('id')}"
            + (f" | {brief}" if brief else "")
        )
    for edge in graph.get("edges") or []:
        if not isinstance(edge, dict):
            continue
        when = edge.get("when") or edge.get("branch") or "default"
        lines.append(f"{edge.get('source')} -{when}-> {edge.get('target')}")
    text = "\n".join(lines)
    if len(text) > limit:
        return text[:limit] + "\n…（后面的块已截断）"
    return text
