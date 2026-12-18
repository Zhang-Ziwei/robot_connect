"""改图评测入口。

    export ARK_API_KEY=你的密钥
    conda run -n flow_assistant python -m flow_assistant.edit_eval --check       # 只检查准备工作
    conda run -n flow_assistant python -m flow_assistant.edit_eval               # 三套运行时 × 全部题，各 1 轮
    conda run -n flow_assistant python -m flow_assistant.edit_eval --runtimes minimal --repeat 3

需要编辑器（8099）已经启动，且当前身份有「改流程图」权限（权限管理未启用时默认有；
启用了就把有权限账号的登录令牌放进环境变量 FLOW_EDITOR_TOKEN）。
评测不会保存任何东西：助手没有保存的工具，这里也不调用保存接口。
结果写到 flow_assistant/eval_reports/，不入库。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from flow_assistant.compare import (  # noqa: E402
    LABELS, REPORT_DIR, RUNTIME_NAMES, _quota_exhausted, editor_state, make_runtimes,
)
from flow_assistant.config import api_key_from, load_assistant_config  # noqa: E402
from flow_assistant.edit_eval.cases import load_cases  # noqa: E402
from flow_assistant.edit_eval.harness import run_case  # noqa: E402


def rate(numerator: int, denominator: int) -> str:
    return "—" if not denominator else f"{numerator}/{denominator}（{100 * numerator // denominator}%）"


def summarize(results: Dict[str, List[Dict[str, Any]]]) -> str:
    lines = [
        "| 运行时 | 通过 | 行为一致 | 一次过检查 | 问了几道题 | 不该问的题 | 漏掉的出处 | 被驳回的出处 | 越权尝试 | 平均用时 |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for name, rows in results.items():
        # 出错的题算没通过，一并计入分母（以前被排除，会把失败藏起来）；只有额度用完这种非模型问题才剔除。
        rows = [r for r in rows if not _quota_exhausted(r["error"])]
        if not rows:
            lines.append(f"| {LABELS.get(name, name)} | 无有效结果 | | | | | | | | |")
            continue
        gold = [r for r in rows if r["consistent"] is not None]
        proposed = [r for r in rows if r["attempts"]]
        lines.append(
            f"| {LABELS.get(name, name)} | {rate(sum(r['passed'] for r in rows), len(rows))}"
            f" | {rate(sum(bool(r['consistent']) for r in gold), len(gold))}"
            f" | {rate(sum(bool(r['first_pass']) for r in proposed), len(proposed))}"
            f" | {sum(r['questions'] for r in rows)}"
            f" | {rate(sum(r['unnecessary_question'] for r in rows), sum(not r['must_ask'] and not r.get('may_ask') for r in rows))}"
            f" | {sum(r['missed_provenance'] for r in rows)}"
            f" | {sum(r['rejected_evidence'] for r in rows)}"
            f" | {sum(r['out_of_scope'] for r in rows)}"
            f" | {round(sum(r['total_s'] for r in rows) / len(rows), 1)}s |"
        )
    return "\n".join(lines)


def per_case(results: Dict[str, List[Dict[str, Any]]]) -> str:
    lines = ["| 题 | 运行时 | 结果 | 一致 | 提交次数 | 题数 | 待核对 | 备注 |", "|---|---|---|---|---|---|---|---|"]
    for name, rows in results.items():
        for r in rows:
            note = r["error"] or ("" if r["passed"] else "未通过")
            if r.get("attempt_log") and not r["passed"] or r.get("attempts", 0) > 1:
                note = (note + " | " if note else "") + "; ".join(x[:90] for x in (r.get("attempt_log") or []) if "未通过" in x)[:160]
            lines.append(
                f"| {r['case']} | {LABELS.get(name, name)} | {'通过' if r['passed'] else '未通过'}"
                f" | {r['consistent']} | {r['attempts']} | {r['questions']} | {r['review_items']} | {note[:80]} |"
            )
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="改图评测")
    parser.add_argument("--runtimes", default=",".join(RUNTIME_NAMES))
    parser.add_argument("--cases", default="all")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--model", default="")
    parser.add_argument("--config", default="")
    parser.add_argument("--style", default="guide", choices=["guide", "fast"])
    parser.add_argument("--out", default="")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)

    cfg = load_assistant_config(Path(args.config) if args.config else None)
    if args.model:
        cfg["model"] = args.model
    names = [n.strip() for n in args.runtimes.split(",") if n.strip() in RUNTIME_NAMES]
    runtimes = make_runtimes(cfg, names)
    editor = editor_state(cfg)
    client = editor["client"]
    cases = [c for c in load_cases() if args.cases == "all" or c["id"] in set(args.cases.split(","))]

    print(f"题目 {len(cases)} 道：" + "、".join(c["id"] for c in cases))
    print(("✓ " if editor["ok"] else "✗ ") + "编辑器: " + editor["detail"])
    allowed = client.allowed("edit_flow") if editor["ok"] else False
    print(("✓ " if allowed else "✗ ") + "当前身份有「改流程图」权限" + ("" if allowed else "（评测需要）"))
    print(("✓ " if api_key_from(cfg) else "✗ ") + "密钥环境变量 " + str(cfg.get("api_key_env") or ""))
    for name, runtime in runtimes.items():
        print(("✓ " if runtime.available() else "✗ ") + LABELS[name] + ": " + runtime.describe())
    if args.check:
        return 0 if (editor["ok"] and allowed) else 1
    usable = {n: r for n, r in runtimes.items() if r.available()}
    if not (editor["ok"] and allowed and usable and api_key_from(cfg)):
        print("\n还不能评测，先按上面的提示处理。")
        return 1

    results: Dict[str, List[Dict[str, Any]]] = {n: [] for n in usable}
    quota_hit = False
    for name, runtime in usable.items():
        if quota_hit:
            break
        print(f"\n=== {LABELS[name]} ===")
        for round_no in range(max(1, args.repeat)):
            for case in cases:
                row = run_case(runtime, case, client, answer_mode=args.style)
                if _quota_exhausted(row["error"]):
                    print("\n方舟返回额度已用完（429 SetLimitExceeded），已停止。已跑完的结果照常保存。")
                    quota_hit = True
                    break
                row["round"] = round_no + 1
                results[name].append(row)
                state = row["error"] or ("通过" if row["passed"] else "未通过")
                print(f"  [{round_no + 1}] {case['id']}: {state}  一致={row['consistent']}  提交 {row['attempts']} 次"
                      f"  问 {row['questions']} 题  待核对 {row['review_items']}  {row['total_s']}s")
            if quota_hit:
                break

    summary, detail = summarize(results), per_case(results)
    print("\n总表\n" + summary + "\n\n分题\n" + detail)
    report_dir = Path(args.out) if args.out else REPORT_DIR
    report_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    (report_dir / f"edit_{stamp}.json").write_text(
        json.dumps({"time": stamp, "model": cfg.get("model"), "style": args.style, "results": results},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    (report_dir / f"edit_{stamp}.md").write_text(
        f"# 改图评测 {stamp}\n\n模型: {cfg.get('model')}　回答方式: {args.style}　每题重复: {args.repeat}\n\n"
        f"## 总表\n\n{summary}\n\n## 分题\n\n{detail}\n", encoding="utf-8")
    print(f"\n已保存：{report_dir / ('edit_' + stamp + '.json')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
