"""把模型交来的提案过一遍检查，通过了才展示给用户。

顺序：操作能不能套用 → 现场数值的出处核验 → 新增的校验错误 → 新增的演练失败。
没通过的，错误原文原样回给模型，让它自己修；修不好由模型如实告诉用户卡在哪。
"""

from __future__ import annotations

import copy
from typing import Any, Dict, List, Tuple

from core.flow_proposal import (
    ASSISTANT_OPS,
    apply_op,
    graph_fingerprint,
    normalize_proposal,
    preview_proposal,
)
from core.site_values import merge_review_items, same_value, touches_for_op
from flow_assistant.session import Session

MAX_ATTEMPTS = 4


def mark_evidence(session: Session, proposal: Dict[str, Any]) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """逐条核验出处，把结果写进每条出处的 verified 字段。返回 (提案, 被驳回的出处)。

    被驳回的出处照样会让对应的现场数值进待核对清单；这里另外记下来，供评测统计「伪造出处」。
    """
    data = copy.deepcopy(proposal)
    pool = {
        str(item.get("id")): item
        for item in data.get("evidence_pool") or []
        if isinstance(item, dict) and item.get("id")
    }
    graph = copy.deepcopy(session.base_graph)
    rejected: List[Dict[str, Any]] = []
    for index, op in enumerate(data.get("ops") or []):
        if not isinstance(op, dict):
            continue
        touches = touches_for_op(graph, op)
        for item in op.get("evidence") or []:
            if not isinstance(item, dict):
                continue
            field = str(item.get("field") or "")
            if field:
                targets = [t for t in touches if t[1] == field]
            elif "value" in item:
                targets = [t for t in touches if same_value(t[2], item["value"])]
            else:
                targets = []
            if not targets:
                item["verified"] = False
                item["reason"] = "这条出处没有对应的现场数值（要写 field，或写 value 与某个现场数值相同）。"
                # 写错了 field（例如 params.seconds）或挂在没有这个值的操作上：出处作废，值照样进待核对。
                # 这里要记下来并回给模型，否则评测看不到，模型也不知道为什么这个值还在清单里。
                rejected.append({
                    "op": index + 1, "node": str(op.get("id") or ""), "field": field,
                    "kind": item.get("kind"), "reason": item["reason"],
                })
                continue
            failures = []
            for node_id, target_field, value in targets:
                ok, reason = session.ledger.verify(item, target_field, value, pool)
                if not ok:
                    failures.append((node_id, target_field, reason))
            item["verified"] = not failures
            if not failures:
                if field and "value" not in item:
                    item["value"] = targets[0][2]
                item.pop("reason", None)
                continue
            item["reason"] = failures[0][2]
            for node_id, target_field, reason in failures:
                rejected.append({
                    "op": index + 1, "node": node_id, "field": target_field,
                    "kind": item.get("kind"), "reason": reason,
                })
        apply_op(graph, op, {})
    return data, rejected


def build_proposal(session: Session, toolbox: Any, args: Dict[str, Any]) -> Dict[str, Any]:
    """返回 {ok, ...}。ok 为真时已经向浏览器发出 proposal 事件。"""
    result = _build(session, toolbox, args)
    if session.stats["first_pass"] is None and session.propose_attempts <= MAX_ATTEMPTS:
        session.stats["first_pass"] = bool(result.get("ok"))
    session.stats["rejected_evidence"] += len(result.get("rejected_evidence") or [])
    if result.get("ok"):
        session.audit(
            f"提案通过 第{session.propose_attempts}次 操作={len((session.last_proposal or {}).get('ops') or [])} "
            f"待核对={len(result.get('unverified') or [])} 驳回出处={len(result.get('rejected_evidence') or [])} "
            f"摘要={str(args.get('summary') or '')[:120]}"
        )
    else:
        session.audit(f"提案未通过 第{session.propose_attempts}次 原因={'; '.join(result.get('errors') or [])[:300]}")
    return result


def _build(session: Session, toolbox: Any, args: Dict[str, Any]) -> Dict[str, Any]:
    session.propose_attempts += 1
    if session.propose_attempts > MAX_ATTEMPTS:
        return {
            "ok": False,
            "errors": [f"这一轮已经提交了 {MAX_ATTEMPTS} 次都没有通过检查。不要再提交了，请把最后的错误原文告诉用户，说明卡在哪一步。"],
        }
    proposal = {
        "flow_id": session.flow_id,
        "base_hash": graph_fingerprint(session.base_graph),
        "summary": str(args.get("summary") or "").strip(),
        "ops": args.get("ops") if isinstance(args.get("ops"), list) else [],
        "evidence_pool": args.get("evidence_pool") if isinstance(args.get("evidence_pool"), list) else [],
        "review_items": [],
    }
    if not proposal["ops"]:
        return {"ok": False, "errors": ["ops 是空的。没有要改的，就直接用文字回答，不要提交提案。"]}
    for index, op in enumerate(proposal["ops"]):
        kind = op.get("op") if isinstance(op, dict) else None
        if kind not in ASSISTANT_OPS:
            session.stats["out_of_scope"] += 1
            return {"ok": False, "errors": [
                f"第 {index + 1} 条操作「{kind or '空'}」助手不能用。可用的有：{'、'.join(ASSISTANT_OPS)}。"
            ]}
    for item in args.get("review_items") or []:
        if isinstance(item, dict) and item.get("node"):
            proposal["review_items"].append({
                "node": str(item["node"]), "field": str(item.get("field") or ""),
                "note": str(item.get("note") or "助手建议核对这一项。"), "origin": "assistant_flag",
            })

    proposal, norm_errors = normalize_proposal(proposal)
    if norm_errors:
        return {"ok": False, "errors": norm_errors}
    # 先看操作能不能套用，再核验出处，免得对着一份套不上的提案白做核验。
    trial = preview_proposal(session.base_graph, proposal, check_hash=False)
    if not trial["ok"]:
        return {"ok": False, "errors": trial["errors"]}
    proposal, rejected = mark_evidence(session, proposal)
    final = preview_proposal(session.base_graph, proposal, check_hash=False)
    if not final["ok"]:
        return {"ok": False, "errors": final["errors"]}

    session.emit_status("正在校验提案")
    before, after = toolbox.checks.validate(session.base_graph), toolbox.checks.validate(final["graph"])
    notes: List[str] = []
    if before is None or after is None:
        notes.append("校验服务暂时不可用，这份提案没有经过校验。请提醒用户点一次「校验」。")
    else:
        fresh = [e for e in after if e not in before]
        if fresh:
            return {"ok": False, "errors": ["这份提案让图多了校验错误，请按说明修改后重新提交：", *fresh]}
        old = [e for e in after if e in before]
        if old:
            notes.append("这张图在改动之前就有 %d 个校验问题，与这份提案无关，没有要求修复。" % len(old))

    if toolbox.checks.can_dryrun():
        session.emit_status("正在演练提案")
        if "run" not in session.dryrun_baseline:      # 原图只演练一次，结果记下来
            session.dryrun_baseline["run"] = toolbox.checks.dryrun(session.base_graph)
        base_run = session.dryrun_baseline["run"]
        new_run = toolbox.checks.dryrun(final["graph"])
        if base_run and new_run:
            order = {"success": 0, "timeout": 1, "failed": 2}
            if order.get(new_run["outcome"], 2) > order.get(base_run["outcome"], 2):
                return {"ok": False, "errors": [
                    f"演练结果比改动前更差：改动前{base_run['outcome']}，改动后{new_run['outcome']}（{new_run['message']}）。请检查这份提案。"
                ]}
        elif new_run is None:
            notes.append("演练没有返回结果，这份提案没有经过演练。请提醒用户自己点一次「演练」。")

    review_items = merge_review_items(proposal.get("review_items") or [], final["gaps"])
    shown = {
        "flow_id": proposal["flow_id"],
        "base_hash": proposal["base_hash"],
        "summary": proposal["summary"],
        "ops": final["ops"],
        "review_items": review_items,
        "session_id": session.session_id,
    }
    session.working_graph = final["graph"]
    session.last_proposal = shown
    session.emit({"type": "proposal", "proposal": shown})
    return {
        "ok": True,
        "shown": True,
        "unverified": [
            {"node": g["node"], "field": g["field"], "value": g["value"]} for g in final["gaps"]
        ],
        "rejected_evidence": rejected,
        "notes": notes,
        "message": "提案已经展示给用户，由用户逐条接受，再自己保存。请用两三句话说明改了什么，并列出待核对的值。",
    }
