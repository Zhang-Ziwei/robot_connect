"""三套运行时（自写循环 / OpenAI Agents SDK / PydanticAI）的对比评分。

用法（仓库根目录，flow_assistant 环境）：

    export ARK_API_KEY=你的密钥
    conda run -n flow_assistant python -m flow_assistant.compare --check     # 只检查准备工作，不调用模型
    conda run -n flow_assistant python -m flow_assistant.compare             # 3 套 × 6 题，各 1 轮
    conda run -n flow_assistant python -m flow_assistant.compare --repeat 3  # 每题重复 3 次，取平均

三套运行时拿到的条件完全一样：同一个端点、同一批只读工具、同一份请求（和编辑器发给助手的一样）、
关闭难度分流、开启深度思考、最多 6 轮。每次都会：

1. 按 eval_set 里的关键词打 0 到 2 分；
2. 记首字时间、总用时、流式分段数、是否调了工具、页面是否会显示「深度思考中」；
3. 单独做一次取消测试，在模型思考期间点停止，看多久停下来；
4. 最后列出依赖个数、体积和许可证。

结果写到 flow_assistant/eval_reports/，不入库。
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from flow_assistant.config import CONFIG_PATH, api_key_from, load_assistant_config
from flow_assistant.eval_set import CASES, build_request, score_answer
from flow_assistant.loop import Cancelled, MinimalLoop
from flow_assistant.sdk_agents import AgentsSdkRuntime
from flow_assistant.sdk_pydantic import PydanticAiRuntime
from flow_assistant.service import _build_messages
from flow_assistant.tools import EditorClient, ToolBox

REPORT_DIR = Path(__file__).resolve().parent / "eval_reports"
RUNTIME_NAMES = ["minimal", "agents_sdk", "pydantic_ai"]
LABELS = {"minimal": "自写循环", "agents_sdk": "OpenAI Agents SDK", "pydantic_ai": "PydanticAI"}
CANCEL_AFTER_SECONDS = 1.5
CANCEL_MUST_STOP_WITHIN = 3.0


def make_runtimes(cfg: Dict[str, Any], names: List[str]) -> Dict[str, Any]:
    base_url = str(cfg.get("base_url") or "")
    key = api_key_from(cfg)
    model = str(cfg.get("model") or "")
    timeout = float(cfg.get("request_timeout_seconds") or 120)
    built: Dict[str, Any] = {}
    for name in names:
        if name == "minimal":
            # 评测时固定用一个模型，不做难度分流，三套才可比。
            built[name] = MinimalLoop(base_url, key, model, timeout=timeout, provider="ark", routing={})
        elif name == "agents_sdk":
            built[name] = AgentsSdkRuntime(base_url, key, model, timeout)
        elif name == "pydantic_ai":
            built[name] = PydanticAiRuntime(base_url, key, model, timeout)
    return built


def editor_state(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """编辑器没开，工具会返回「读取编辑器失败」。评测仍能跑，但要让人知道。"""
    client = EditorClient(str(cfg.get("editor_base_url") or "http://127.0.0.1:8099"), _editor_token())
    try:
        client.refresh_identity()
    except (urllib.error.URLError, OSError) as exc:
        return {"ok": False, "client": client, "detail": f"连不上编辑器 {client.base_url}: {exc}"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "client": client, "detail": f"读登录身份失败: {exc}"}
    return {"ok": True, "client": client, "detail": f"身份={client.role or 'anonymous'} 权限={client.permissions}"}


def _editor_token() -> str:
    import os
    return os.environ.get("FLOW_EDITOR_TOKEN", "")


def run_case(runtime: Any, case: Dict[str, Any], toolbox: Any) -> Dict[str, Any]:
    messages = _build_messages(build_request(case))
    cancel = threading.Event()
    started = time.perf_counter()
    marks: Dict[str, Any] = {"first": None, "deltas": 0, "statuses": []}

    def on_delta(text: str) -> None:
        if marks["first"] is None:
            marks["first"] = time.perf_counter() - started
        marks["deltas"] += 1

    def on_status(text: str) -> None:
        if text:
            marks["statuses"].append(text)

    answer, error = "", ""
    try:
        answer = runtime.reply(messages, toolbox, cancel, on_delta, on_status=on_status)
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"[:400]
    total = time.perf_counter() - started
    scored = score_answer(case, answer) if not error else {"score": 0, "missing": ["调用失败"]}
    return {
        "case": case["id"],
        "accept": bool(case.get("accept")),
        "score": scored["score"],
        "missing": scored["missing"],
        "first_token_s": None if marks["first"] is None else round(marks["first"], 2),
        "total_s": round(total, 2),
        "deltas": marks["deltas"],
        "tools": list(getattr(runtime, "last_tools", []) or []),
        "thinking_shown": "深度思考中" in marks["statuses"],
        "answer": answer,
        "error": error,
    }


def run_cancel_test(runtime: Any, toolbox: Any) -> Dict[str, Any]:
    """思考期间点停止。CANCEL_MUST_STOP_WITHIN 秒内停下来才算通过。"""
    case = next(c for c in CASES if c["id"] == "dual_wait")
    messages = _build_messages(build_request(case))
    cancel = threading.Event()
    outcome: Dict[str, Any] = {}

    def work() -> None:
        try:
            outcome["answer"] = runtime.reply(messages, toolbox, cancel, lambda text: None)
        except Cancelled:
            outcome["cancelled_at"] = time.perf_counter()
        except Exception as exc:  # noqa: BLE001
            outcome["error"] = f"{type(exc).__name__}: {exc}"[:300]

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(CANCEL_AFTER_SECONDS)
    if not thread.is_alive():
        detail = outcome.get("error") or "在点停止之前就已经答完，这次没测到取消"
        return {"passed": False, "stop_s": None, "detail": detail}
    pressed = time.perf_counter()
    cancel.set()
    thread.join(CANCEL_MUST_STOP_WITHIN + 2)
    if "cancelled_at" in outcome:
        stop = round(outcome["cancelled_at"] - pressed, 2)
        return {"passed": stop <= CANCEL_MUST_STOP_WITHIN, "stop_s": stop, "detail": f"{stop} 秒后停下"}
    return {"passed": False, "stop_s": None, "detail": outcome.get("error") or "点停止后没有及时停下"}


def dependency_rows() -> List[Dict[str, Any]]:
    """依赖个数、体积、许可证。自写循环只用标准库。"""
    from importlib import metadata

    def closure(root: str, extras: List[str]) -> List[str]:
        try:
            from packaging.requirements import Requirement
        except Exception:  # noqa: BLE001
            return [root]
        seen: List[str] = []
        queue = [(root, extras)]
        while queue:
            name, wanted = queue.pop()
            key = name.lower().replace("_", "-")
            if key in seen:
                continue
            try:
                dist = metadata.distribution(name)
            except metadata.PackageNotFoundError:
                continue
            seen.append(key)
            for text in dist.requires or []:
                req = Requirement(text)
                if req.marker is not None and not any(
                    req.marker.evaluate({"extra": extra}) for extra in ([""] + wanted)
                ):
                    continue
                queue.append((req.name, list(req.extras)))
        return seen

    def size_mb(names: List[str]) -> float:
        total = 0
        for name in names:
            try:
                dist = metadata.distribution(name)
            except metadata.PackageNotFoundError:
                continue
            for file in dist.files or []:
                try:
                    total += Path(dist.locate_file(file)).stat().st_size
                except OSError:
                    continue
        return round(total / 1024 / 1024, 1)

    def license_of(name: str) -> str:
        try:
            meta = metadata.metadata(name)
        except metadata.PackageNotFoundError:
            return "未安装"
        text = (meta.get("License-Expression") or "").strip()
        if not text:
            text = (meta.get("License") or "").strip()
        if not text or len(text) > 60:
            classes = [c.split("::")[-1].strip() for c in meta.get_all("Classifier") or [] if c.startswith("License ::")]
            text = classes[0] if classes else (text[:40] or "未标明")
        return text

    rows = [{"runtime": "minimal", "package": "（只用标准库）", "version": "-", "license": "-", "deps": 0, "size_mb": 0.0}]
    for runtime, package, extras in (
        ("agents_sdk", "openai-agents", []),
        ("pydantic_ai", "pydantic-ai-slim", ["openai"]),
    ):
        try:
            version = metadata.version(package)
        except metadata.PackageNotFoundError:
            rows.append({"runtime": runtime, "package": package, "version": "未安装", "license": "-", "deps": None, "size_mb": None})
            continue
        names = closure(package, extras)
        rows.append({
            "runtime": runtime,
            "package": package,
            "version": version,
            "license": license_of(package),
            "deps": len(names) - 1,
            "size_mb": size_mb(names),
        })
    return rows


def _quota_exhausted(error: str) -> bool:
    return "SetLimitExceeded" in (error or "") or "reached the set usage limit" in (error or "")


def summarize(results: Dict[str, List[Dict[str, Any]]], cancels: Dict[str, Dict[str, Any]], deps: List[Dict[str, Any]], repeat: int, cases: Optional[List[Dict[str, Any]]] = None) -> str:
    dep_by = {row["runtime"]: row for row in deps}
    lines = [
        "| 运行时 | 总分 | 验收题 | 首字(秒) | 总用时(秒) | 流式分段 | 用工具的题 | 出错 | 深度思考提示 | 取消 | 依赖(个/MB) | 许可证 |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    used = cases or CASES
    full = 2 * len(used)
    accept_full = 2 * sum(1 for c in used if c.get("accept"))
    for name, rows in results.items():
        if not rows:
            continue
        # 调用出错的题（额度用完、网络断了）不是运行时的成绩，不计入平均，只在「出错」列里体现。
        valid = [r for r in rows if not r["error"]]
        per_case = len(used)
        scale = per_case / len(valid) if valid else 0.0
        total = sum(r["score"] for r in valid) * scale
        accept_rows = [r for r in valid if r["accept"]]
        accept = (sum(r["score"] for r in accept_rows) / len(accept_rows) * (accept_full / 2)) if accept_rows else 0.0
        rows_for_time = valid or rows
        firsts = [r["first_token_s"] for r in rows_for_time if r["first_token_s"] is not None]
        totals = [r["total_s"] for r in rows_for_time]
        cancel = cancels.get(name)
        cancel_text = "未测" if not cancel else (f"通过 {cancel['stop_s']}s" if cancel["passed"] else "未通过")
        dep = dep_by.get(name, {})
        dep_text = "标准库" if name == "minimal" else (
            "未安装" if dep.get("deps") is None else f"{dep['deps']} / {dep['size_mb']}"
        )
        lines.append("| " + " | ".join([
            LABELS[name],
            f"{total:.1f} / {full}" + (f"（有效 {len(valid)}/{len(rows)} 次）" if len(valid) != len(rows) else ""),
            f"{accept:.1f} / {accept_full}",
            f"{sum(firsts) / len(firsts):.1f}" if firsts else "-",
            f"{sum(totals) / len(totals):.1f}",
            f"{sum(r['deltas'] for r in rows_for_time) / len(rows_for_time):.1f}",
            str(sum(1 for r in rows if r["tools"])),
            str(sum(1 for r in rows if r["error"])),
            f"{sum(1 for r in rows if r['thinking_shown'])}/{len(rows)}",
            cancel_text,
            dep_text,
            str(dep.get("license") or "-"),
        ]) + " |")
    return "\n".join(lines)


def per_case_table(results: Dict[str, List[Dict[str, Any]]]) -> str:
    names = [name for name, rows in results.items() if rows]
    if not names:
        return ""
    lines = ["| 题目 | " + " | ".join(LABELS[n] for n in names) + " |", "|---|" + "---|" * len(names)]
    for case in CASES:
        cells = []
        for name in names:
            mine = [r for r in results[name] if r["case"] == case["id"]]
            scores = [r["score"] for r in mine if not r["error"]]
            missing = sorted({m for r in mine if not r["error"] for m in r["missing"]})
            cells.append(f"{sum(scores) / len(scores):.1f}" + (f"（缺：{'、'.join(missing)}）" if missing else "") if scores else "-")
        lines.append(f"| {case['id']} | " + " | ".join(cells) + " |")
    return "\n".join(lines)


def preflight(cfg: Dict[str, Any], runtimes: Dict[str, Any], editor: Dict[str, Any]) -> bool:
    ok = True

    def line(good: bool, text: str) -> None:
        nonlocal ok
        ok = ok and good
        print(("  通过  " if good else "  需要处理  ") + text)

    print("准备情况检查")
    line(CONFIG_PATH.is_file(), f"配置文件 {CONFIG_PATH}")
    line(cfg.get("provider") == "ark", f"provider = {cfg.get('provider')}（评测走方舟 Responses 接口，要写 ark）")
    line(bool(cfg.get("base_url")), f"base_url = {cfg.get('base_url') or '（空）'}")
    line(bool(cfg.get("model")), f"评测用的模型 = {cfg.get('model') or '（空）'}")
    env_name = str(cfg.get("api_key_env") or "")
    line(bool(api_key_from(cfg)), f"密钥环境变量 {env_name or '（没写 api_key_env）'} 已设置" if api_key_from(cfg) else f"没读到密钥。先在这个终端执行：export {env_name or 'ARK_API_KEY'}=你的密钥")
    for name, runtime in runtimes.items():
        line(runtime.available(), f"{LABELS[name]}：{runtime.describe()}")
    if editor["ok"]:
        line(True, f"编辑器可连：{editor['detail']}")
    else:
        line(False, f"{editor['detail']}。工具会拿不到数据；请先启动编辑器（python main.py）")
    print(f"  共 {len(CASES)} 题，每题发给三套运行时的请求完全相同。")
    return ok


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="三套运行时评分")
    parser.add_argument("--runtimes", default=",".join(RUNTIME_NAMES), help="逗号分隔：minimal,agents_sdk,pydantic_ai")
    parser.add_argument("--cases", default="all", help="all 或逗号分隔的题目 id")
    parser.add_argument("--repeat", type=int, default=1, help="每题重复几次（模型有随机性，建议 3）")
    parser.add_argument("--model", default="", help="覆盖配置里的 model（评测用的端点 ID）")
    parser.add_argument("--config", default="", help="助手配置文件，默认 infrastructure/assistant_config.json")
    parser.add_argument("--no-cancel", action="store_true", help="跳过取消测试")
    parser.add_argument("--out", default="", help="报告目录，默认 flow_assistant/eval_reports/")
    parser.add_argument("--check", action="store_true", help="只检查准备情况，不调用模型")
    args = parser.parse_args(argv)

    cfg = load_assistant_config(Path(args.config) if args.config else None)
    if args.model:
        cfg["model"] = args.model
    names = [n.strip() for n in args.runtimes.split(",") if n.strip() in RUNTIME_NAMES]
    runtimes = make_runtimes(cfg, names)
    editor = editor_state(cfg)
    ready = preflight(cfg, runtimes, editor)
    deps = dependency_rows()
    if args.check:
        print("\n依赖：")
        for row in deps:
            print(f"  {LABELS[row['runtime']]}: {row['package']} {row['version']} 许可证={row['license']} 依赖={row['deps']} 体积={row['size_mb']}MB")
        return 0 if ready else 1
    usable = {name: rt for name, rt in runtimes.items() if rt.available()}
    if not usable or not api_key_from(cfg):
        print("\n还不能评分，先按上面的提示处理。")
        return 1

    wanted = None if args.cases == "all" else {c.strip() for c in args.cases.split(",")}
    cases = [c for c in CASES if wanted is None or c["id"] in wanted]
    toolbox = ToolBox(editor["client"])
    results: Dict[str, List[Dict[str, Any]]] = {name: [] for name in names}
    cancels: Dict[str, Dict[str, Any]] = {}
    quota_hit = False
    for name, runtime in usable.items():
        if quota_hit:
            break
        print(f"\n=== {LABELS[name]} ===")
        for round_no in range(max(1, args.repeat)):
            if quota_hit:
                break
            for case in cases:
                row = run_case(runtime, case, toolbox)
                if _quota_exhausted(row["error"]):
                    # 额度用完不是这套运行时的成绩，这一条不记入。
                    print("\n方舟返回额度已用完（429 SetLimitExceeded）。这不是运行时的问题，已停止评分。"
                          "\n到方舟控制台「开通管理」调整或关闭「安全体验模式」后再跑。已跑完的结果照常保存。")
                    quota_hit = True
                    break
                row["round"] = round_no + 1
                results[name].append(row)
                state = row["error"] or f"{row['score']} 分" + (f"，缺 {row['missing']}" if row["missing"] else "")
                print(f"  [{round_no + 1}] {case['id']}: {state}  首字 {row['first_token_s']}s  总 {row['total_s']}s  工具 {row['tools']}")
        if not args.no_cancel and not quota_hit:
            cancels[name] = run_cancel_test(runtime, toolbox)
            print(f"  取消测试: {cancels[name]['detail']}")

    summary = summarize(results, cancels, deps, args.repeat, cases)
    detail = per_case_table(results)
    print("\n总表\n" + summary + "\n\n分题\n" + detail)

    report_dir = Path(args.out) if args.out else REPORT_DIR
    report_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    payload = {
        "time": stamp,
        "model": cfg.get("model"),
        "repeat": args.repeat,
        "results": results,
        "cancel": cancels,
        "dependencies": deps,
    }
    (report_dir / f"{stamp}.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    (report_dir / f"{stamp}.md").write_text(
        f"# 三套运行时评分 {stamp}\n\n模型: {cfg.get('model')}　每题重复: {args.repeat}\n\n## 总表\n\n{summary}\n\n## 分题\n\n{detail}\n",
        encoding="utf-8",
    )
    print(f"\n已保存：{report_dir / (stamp + '.json')}（含每次的完整回答），同名 .md 是表格。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
