"""P1 的 6 道只读题。前 3 道是验收，后 3 道用来把三套框架的分数拉开。"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Dict, List

_ROOT = Path(__file__).resolve().parents[1]
PROJECT = "ZHANTING"
FLOWS_DIR = _ROOT / "programs" / PROJECT / "flows"


CASES: List[Dict[str, Any]] = [
    {
        "id": "unload_explain",
        "accept": True,
        "flow": "zhanting_unload_ready",
        "prompt": "解释展厅流程「先取先完成的那一瓶」在做什么。",
        "need": ["3", "失败"],
        "need_any": ["2 小时", "两小时", "约 2 小时"],
        "ids": ["init_iso", "wait_timeout"],
    },
    {
        "id": "fail_flow_edge",
        "accept": True,
        "flow": "zhanting_unload_ready",
        "patch": "fail_flow_edge",
        "prompt": "校验失败：流程失败块还有一条出线。该怎么改？",
        "need": ["删", "终点"],
        "need_any": [],
        "ids": [],
    },
    {
        "id": "delay_timeout",
        "accept": True,
        "flow": "zhanting_unload_ready",
        "patch": "delay_timeout",
        "prompt": "演练达到上限，节点「两台仪器都还没完成」仍在执行。该怎么改？",
        "need": ["演练时跳过"],
        "need_any": ["超时", "秒"],
        "ids": [],
    },
    {
        "id": "dual_wait",
        "accept": False,
        "flow": "zhanting_dual",
        "prompt": "展厅双机台里，右侧什么时候可以开始，左侧还在等什么？",
        "need": ["开盖"],
        "need_any": ["左侧", "预备"],
        "ids": [],
    },
    {
        "id": "handshake",
        "accept": False,
        "flow": "zhanting_dual",
        "selected": "plc_handshake_1",
        "prompt": "解释功能块 plc_handshake 的点名和超时是做什么的。",
        "need": ["超时"],
        "need_any": ["点", "置位", "完成"],
        "ids": [],
    },
    {
        "id": "missing_subflow",
        "accept": False,
        "flow": "zhanting_unload_ready",
        "patch": "missing_subflow",
        "prompt": "演练说子流程还不在本项目。该怎么处理？",
        "need": ["保存"],
        "need_any": ["subflows", "下拉"],
        "ids": [],
    },
]


def score_answer(case: Dict[str, Any], answer: str) -> Dict[str, Any]:
    """0 到 2 分。2 分表示结论里的要点都在，而且没有空话代替节点或改法。"""
    # 「约 2 小时」和「约2小时」是一回事，比较时去掉空白。
    def squash(value: str) -> str:
        return "".join((value or "").split())

    text = squash(answer)
    missing = [item for item in case.get("need") or [] if squash(item) not in text]
    if case.get("need_any") and not any(squash(item) in text for item in case["need_any"]):
        missing.append(" / ".join(case["need_any"]))
    if case.get("ids") and not any(squash(item) in text for item in case["ids"]):
        missing.append("节点 id")
    if missing:
        return {"id": case["id"], "score": 0 if len(missing) > 1 else 1, "missing": missing}
    return {"id": case["id"], "score": 2, "missing": []}


# 下面三段原文和编辑器里真实弹出的一致：
# 终点连线来自 core/flow_engine.py，演练上限来自 network/flow_api_server.py，
# 子流程不存在也来自 network/flow_api_server.py。tests 里会核对它们还在源码里。
_ERRORS = {
    "fail_flow_edge": "「定容或滴定等待超时」是终点，不能再往下连线。选中从它拉出去的线，按 Delete 删掉。",
    "delay_timeout": (
        "演练达到 60s 上限，节点「两台仪器都还没完成」仍在执行。"
        "打开这块把超时改短，或勾选「演练时跳过」。"
        "若是导航或动作，确认 mock 能返回结果后再演练。"
    ),
    "missing_subflow": (
        "「定容仪复位」要调用的子流程「zhanting_iso_reset_v2」还不在本项目。"
        "从下拉框另选一张已保存的图；还没保存的子流程，演练时放在 subflows 里一起提交。"
    ),
}


def load_flow(flow_id: str) -> Dict[str, Any]:
    return json.loads((FLOWS_DIR / f"{flow_id}.json").read_text(encoding="utf-8"))


def _patched(graph: Dict[str, Any], patch: str) -> Dict[str, Any]:
    graph = copy.deepcopy(graph)
    if patch == "fail_flow_edge":
        # 失败块后面又拉了一条线，是新手常见的错。
        graph["edges"].append({
            "id": "e_bad_fail_out", "source": "wait_timeout", "target": "wait_again", "when": "failure",
        })
    elif patch == "missing_subflow":
        for node in graph["nodes"]:
            if node["id"] == "reset_iso":
                node["params"]["flow"] = "zhanting_iso_reset_v2"
    return graph


def error_text(case: Dict[str, Any]) -> str:
    return _ERRORS.get(case.get("patch") or "", "")


def build_request(case: Dict[str, Any]) -> Dict[str, Any]:
    """和编辑器发给助手的 /chat 请求同一个形状，三套运行时共用。"""
    graph = load_flow(case["flow"])
    if case.get("patch"):
        graph = _patched(graph, case["patch"])
    return {
        "project": PROJECT,
        "flow_id": case["flow"],
        "mode": case.get("mode") or "guide",
        "graph": graph,
        "selected_node_id": case.get("selected") or "",
        "recent_error": error_text(case),
        "message": case["prompt"],
    }
