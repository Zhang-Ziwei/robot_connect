"""中粮节点：导航、操作、状态和 HTTP 用通用块；列表进退是仅有的项目块。"""

from __future__ import annotations

import time
from typing import Any, Dict, List

from core.http_nodes import build_http_handlers
from core.robot_nodes import build_robot_handlers
from infrastructure import system_interrupt
from programs.ZHONGLIANG.constants import NavigationPose


_BOTTLE_FIELDS = (
    "bottle_id", "volume_ml", "has_color_block", "mesh", "slot", "place_pose", "a_pose",
)


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "是")
    return bool(value)


def _as_number(value: Any) -> Any:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return value
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return value
    return int(number) if number.is_integer() else number


def _same(left: Any, right: Any) -> bool:
    if left == right:
        return True
    try:
        return float(left) == float(right)
    except (TypeError, ValueError):
        return str(left) == str(right)


def _bottles(ctx) -> List[Dict[str, Any]]:
    raw = ctx.get("rear_bottles") or []
    if not isinstance(raw, list):
        return []
    return [dict(item) for item in raw if isinstance(item, dict)]


def _store_bottles(ctx, items: List[Dict[str, Any]]) -> None:
    ctx.set("rear_bottles", items)
    state = ctx.extra.get("zhongliang_state")
    if isinstance(state, dict):
        state["rear_bottles"] = [dict(item) for item in items]


def _step(task_state_machine, ctx, step: str, message: str = "") -> None:
    if task_state_machine is None:
        return
    robot_id = ctx.get("robot_id") or "robot_a"
    task_state_machine.update_step(robot_id, step, message)


def normalize_material_params(params: Dict[str, Any]) -> Dict[str, Any]:
    """上位机 JSON 里的布尔和点位列表先整理成流程条件能直接判断的值。"""
    out = dict(params or {})
    if "a_has_material" in out:
        out["a_has_material"] = _as_bool(out["a_has_material"])
    if "has_color_block" in out:
        out["has_color_block"] = _as_bool(out["has_color_block"])
    if "keep_running" in out:
        out["keep_running"] = _as_bool(out["keep_running"])
    if "volume_ml" in out:
        out["volume_ml"] = _as_number(out["volume_ml"])
    for key, flag, pose in (("d_points", "has_d", "D"), ("c_points", "has_c", "C")):
        if key not in out and _as_bool(out.get(flag)):
            out[key] = [{"pose": pose}]
        elif key not in out:
            out[key] = []
        elif not isinstance(out.get(key), list):
            out[key] = []
    return out


def build_handler_registry(robots, task_state_machine, get_robot=None, stop_event=None):
    handlers = {
        **build_robot_handlers(
            robots, task_state_machine, NavigationPose,
            get_robot=get_robot, stop_event=stop_event,
        ),
        **build_http_handlers(stop_event=stop_event),
    }

    def handle_rear_buffer(node, ctx) -> bool:
        action = str((ctx.render(node.params) or {}).get("action") or "")
        if action == "record":
            bottle_id = ctx.get("bottle_id")
            if bottle_id in (None, ""):
                raise ValueError("记录后部暂存区需要 bottle_id")
            item = {"placed": False}
            for key in _BOTTLE_FIELDS:
                value = ctx.get(key)
                if key == "volume_ml":
                    value = _as_number(value)
                if key == "has_color_block":
                    value = _as_bool(value)
                item[key] = value
            items = _bottles(ctx)
            items.append(item)
            _store_bottles(ctx, items)
            _step(task_state_machine, ctx, "放置在后部暂存区", str(bottle_id))
            return True
        if action == "mark_placed":
            bottle_id = ctx.get("bound_bottle_id")
            if bottle_id in (None, ""):
                bottle_id = ctx.get("bottle_id")
            items = _bottles(ctx)
            for item in items:
                if not item.get("placed") and item.get("bottle_id") == bottle_id:
                    item["placed"] = True
                    _store_bottles(ctx, items)
                    return True
            raise ValueError(f"后部暂存区没有未放置的瓶子 {bottle_id}")
        if action == "clear":
            _store_bottles(ctx, [])
            return True
        raise ValueError("rear_buffer.action 必须是 record、mark_placed 或 clear")

    def handle_bind_item(node, ctx) -> bool:
        params = ctx.render(node.params) or {}
        raw = ctx.get(str(params.get("list") or ""))
        if not isinstance(raw, list):
            raw = []
        field = str(params.get("filter_field") or "")
        expected = params.get("filter_value")
        skip_placed = _as_bool(params.get("skip_placed", True))
        matched = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            if skip_placed and item.get("placed"):
                continue
            if field and not _same(item.get(field), expected):
                continue
            matched.append(item)
        index_name = str(params.get("index") or "")
        index = 0
        if index_name:
            index = _as_number(ctx.get(index_name, 0))
            try:
                index = int(index)
            except (TypeError, ValueError):
                index = 0
        if index < 0 or index >= len(matched):
            ctx.set("has_item", False)
            ctx.set("bound_bottle_id", None)
            return True
        for key, value in matched[index].items():
            ctx.set(key, value)
        ctx.set("bound_bottle_id", matched[index].get("bottle_id"))
        ctx.set("has_item", True)
        return True

    def handle_idle_wait(node, ctx) -> bool:
        # 演练走完整条收工支路，但不能真等 5 分钟。
        if ctx.extra.get("dryrun"):
            return True
        rendered = ctx.render(node.params.get("seconds", 300))
        seconds = float(rendered if rendered not in (None, "") else 0)
        if seconds < 0:
            raise ValueError("等待秒数不能为负")
        stop = ctx.extra.get("stop_event") or stop_event
        pause = ctx.extra.get("pause_event")
        token = system_interrupt.token()
        end = time.time() + seconds
        while True:
            if token.is_set() or (stop is not None and stop.is_set()):
                return False
            if pause is not None and not pause.is_set():
                pause.wait(timeout=0.2)
                continue
            remaining = end - time.time()
            if remaining <= 0:
                return True
            time.sleep(min(0.2, remaining))

    handlers["rear_buffer"] = handle_rear_buffer
    handlers["bind_item"] = handle_bind_item
    handlers["idle_wait"] = handle_idle_wait
    return handlers


NODE_TYPE_SCHEMAS = {
    "rear_buffer": {
        "label": "后部暂存区",
        "category": "中粮",
        "fields": [
            {"name": "action", "type": "select", "label": "动作", "required": True,
             "options": ["record", "mark_placed", "clear"],
             "hint": "record 记下当前瓶子；mark_placed 这瓶已经放到位；clear 本轮放置结束后清空"},
        ],
        "outputs": ["success", "failure"],
    },
    "bind_item": {
        "label": "取列表当前项",
        "category": "中粮",
        "fields": [
            {"name": "list", "type": "text", "label": "列表变量", "required": True,
             "hint": "例如 rear_bottles"},
            {"name": "index", "type": "text", "label": "序号变量",
             "hint": "留空表示取筛选后的第一项。跳过已放置时不要再加序号"},
            {"name": "filter_field", "type": "text", "label": "筛选字段",
             "hint": "例如 volume_ml"},
            {"name": "filter_value", "type": "text", "label": "筛选值"},
            {"name": "skip_placed", "type": "checkbox", "label": "跳过已放置", "default": True},
        ],
        "outputs": ["success"],
    },
    "idle_wait": {
        "label": "等待若干秒",
        "category": "中粮",
        "fields": [
            {"name": "seconds", "type": "number", "label": "秒数", "default": 300,
             "hint": "图上的 5 分钟收工等待。演练时立即通过，方便把后面的充电走完"},
        ],
        "outputs": ["success", "failure"],
    },
}

COMMON_NODES = ["navigate", "send_operation", "update_step", "send_http"]

# 已改成内置块。处理函数留着，现场旧图还能跑。
HIDDEN_NODE_TYPES = ["bind_item", "idle_wait"]
SERVICE_OPTIONS = ["robot_task"]
STEP_OPTIONS = [
    "抓取结束", "放置在后部暂存区", "等待扫码", "等待放置", "空闲", "充电",
]
