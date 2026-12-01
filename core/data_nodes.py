"""只读写流程变量的内置节点：取字段、取列表项、修改列表。

这些节点不碰机器人、PLC 或 HTTP。项目里「解析返回值、按条件取一项、
往列表里追加」原先各写一个专用块，现在用这三个组合。
"""

from __future__ import annotations

import json
from typing import Any, List, Tuple

_MISSING = object()


def _empty(value: Any) -> bool:
    return value is None or value == ""


def _same(left: Any, right: Any) -> bool:
    """相等。数字和数字字符串视为相等，但 true 不等于 1。"""
    if left == right and not (isinstance(left, bool) ^ isinstance(right, bool)):
        return True
    if isinstance(left, bool) or isinstance(right, bool):
        return False
    try:
        return float(left) == float(right)
    except (TypeError, ValueError):
        return False


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "y"):
        return True
    if text in ("0", "false", "no", "n", ""):
        return False
    return bool(value)


def _as_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return int(value)
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return float(int(value))
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return default


def _cast(value: Any, kind: str, default: Any) -> Any:
    kind = (kind or "raw").strip().lower()
    if kind in ("", "raw", "原样"):
        return value
    if kind in ("bool", "布尔"):
        return _as_bool(value)
    if kind in ("int", "整数"):
        return _as_int(value, _as_int(default, 0))
    if kind in ("float", "数字"):
        return _as_float(value, _as_float(default, 0.0))
    if kind in ("str", "文本"):
        return "" if value is None else str(value)
    return value


def _lookup(obj: Any, path: str) -> Any:
    if obj is _MISSING or _empty(path):
        return _MISSING
    current = obj
    for part in str(path).split("."):
        if isinstance(current, dict) and part in current:
            current = current[part]
        else:
            return _MISSING
    return current


def _paths(raw: Any) -> List[str]:
    if isinstance(raw, list):
        return [str(item).strip() for item in raw if str(item).strip()]
    text = str(raw or "").strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, list):
            return [str(item).strip() for item in parsed if str(item).strip()]
    return [part.strip() for part in text.replace("，", ",").split(",") if part.strip()]


def _as_list(ctx, raw: Any) -> List[Any]:
    rendered = ctx.render(raw)
    if isinstance(rendered, list):
        return rendered
    if isinstance(rendered, str):
        text = rendered.strip()
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except (TypeError, ValueError):
                parsed = None
            if isinstance(parsed, list):
                return ctx.render(parsed)
        stored = ctx.get(text, _MISSING)
        if isinstance(stored, list):
            return stored
    if isinstance(raw, str) and "{{" not in raw:
        stored = ctx.get(raw.strip(), _MISSING)
        if isinstance(stored, list):
            return stored
    return []


def _index(ctx, raw: Any) -> Tuple[int, str]:
    """返回 (序号, 可回写的变量名)。纯数字没有变量名。"""
    if raw in (None, ""):
        return 0, ""
    rendered = ctx.render(raw)
    if isinstance(rendered, bool):
        return int(rendered), ""
    if isinstance(rendered, (int, float)):
        return int(rendered), ""
    if isinstance(rendered, str):
        text = rendered.strip()
        if text.lstrip("-").isdigit():
            return int(text), ""
    if isinstance(raw, str) and raw.strip() and "{{" not in raw:
        name = raw.strip()
        return _as_int(ctx.get(name, 0), 0), name
    return 0, ""


def _render_item(ctx, template: Any, item: Any) -> Any:
    if not isinstance(template, str):
        return ctx.render(template)
    text = template.replace("{{item}}", "" if item is None else str(item))
    return ctx.render(text)


def get_field(ctx, params: dict) -> Tuple[bool, str]:
    into = str(params.get("var") or "").strip()
    if not into:
        return False, "取字段必须填写写入变量"
    source_name = str(params.get("source") or "").strip()
    source = ctx.snapshot() if not source_name else ctx.get(source_name, _MISSING)
    found = _MISSING
    for path in _paths(params.get("paths") or params.get("path")):
        if source_name:
            current = _lookup(source, path)
        else:
            current = ctx.get(path, _MISSING)
            if current is _MISSING:
                current = _lookup(ctx.snapshot(), path)
        if current is not _MISSING and not _empty(current):
            found = current
            break
    default = ctx.render(params.get("default"))
    value = default if found is _MISSING else found
    value = _cast(value, str(params.get("cast") or "raw"), default)
    ctx.set(into, value)
    return True, f"{into} = {value!r}"


def list_get(ctx, params: dict) -> Tuple[bool, str]:
    items = _as_list(ctx, params.get("list"))
    matched = []
    filter_field = str(params.get("filter_field") or "").strip()
    filter_value = ctx.render(params.get("filter_value"))
    exclude_field = str(params.get("exclude_field") or "").strip()
    exclude_value = ctx.render(params.get("exclude_value"))
    match_var = params.get("match_var") or ""
    match_value = ctx.render(params.get("match_value"))
    for item in items:
        if filter_field:
            if not isinstance(item, dict) or not _same(item.get(filter_field), filter_value):
                continue
        if exclude_field:
            if isinstance(item, dict) and _same(item.get(exclude_field), exclude_value):
                continue
        if match_var:
            # {{item}}_state 先替换成槽位名，再去读这个流程变量。
            name = _render_item(ctx, match_var, item)
            actual = ctx.get(str(name), _MISSING) if isinstance(name, str) else name
            if not _same(actual, match_value):
                continue
        matched.append(item)

    index, index_var = _index(ctx, params.get("index", 0))
    found_var = str(params.get("found_var") or "has_item").strip()
    total_var = str(params.get("total_var") or "").strip()
    found = 0 <= index < len(matched)
    if found_var:
        ctx.set(found_var, found)
    assignments = params.get("assign") or []
    if isinstance(assignments, str) and assignments.strip():
        try:
            assignments = json.loads(assignments)
        except (TypeError, ValueError):
            assignments = []
    if not isinstance(assignments, list):
        assignments = []

    if not found:
        into = str(params.get("into") or "").strip()
        if into:
            ctx.set(into, None)
        for item in assignments:
            if isinstance(item, dict) and item.get("to"):
                ctx.set(str(item["to"]), None)
        missing = str(params.get("missing") or "success").strip().lower()
        if missing in ("failure", "fail", "失败"):
            return False, "没有匹配的列表项"
        return True, "没有匹配的列表项"

    chosen = matched[index]
    if total_var:
        ctx.set(total_var, len(matched))
    if _truthy(params.get("increment")) and index_var:
        ctx.set(index_var, index + 1)
        alias = str(params.get("index_alias") or "").strip()
        if alias:
            ctx.set(alias, index + 1)
    into = str(params.get("into") or "").strip()
    if into:
        ctx.set(into, chosen)
    if _truthy(params.get("expand")) and isinstance(chosen, dict):
        for key, value in chosen.items():
            ctx.set(str(key), value)
    for item in assignments:
        if not isinstance(item, dict) or not item.get("to"):
            continue
        source = item.get("from")
        value = chosen.get(source) if isinstance(chosen, dict) else None
        ctx.set(str(item["to"]), value)
    return True, f"取到第 {index} 项"


def list_update(ctx, params: dict) -> Tuple[bool, str]:
    name = str(params.get("list") or "").strip()
    if not name:
        return False, "修改列表必须填写列表变量"
    action = str(params.get("action") or "append").strip()
    current = ctx.get(name, _MISSING)
    items = list(current) if isinstance(current, list) else []
    if action == "clear":
        ctx.set(name, [])
        return True, f"{name} 已清空"
    if action in ("append", "append_unique"):
        value = ctx.render(params.get("value"))
        if action == "append" or value not in items:
            items.append(value)
        ctx.set(name, items)
        return True, f"{name} 现有 {len(items)} 项"
    field = str(params.get("match_field") or "").strip()
    expect = ctx.render(params.get("match_value"))
    found = False
    kept = []
    for item in items:
        hit = isinstance(item, dict) and field and _same(item.get(field), expect)
        if action == "delete" and hit and not found:
            found = True
            continue
        if action == "update" and hit and not found:
            updated = dict(item)
            updated[str(params.get("set_field") or "")] = ctx.render(params.get("set_value"))
            kept.append(updated)
            found = True
            continue
        kept.append(item)
    if action in ("delete", "update") and not found:
        missing = str(params.get("missing") or "failure").strip().lower()
        if missing not in ("success", "成功"):
            return False, f"{name} 里没有匹配项"
    ctx.set(name, kept)
    return True, f"{name} 现有 {len(kept)} 项"


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "no")
    return bool(value)
