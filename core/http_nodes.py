"""通用 HTTP 流程节点：明确验证业务完成结果，不重试有副作用的请求。"""

from __future__ import annotations

import json
import math
import threading
from typing import Any, Callable, Dict, Optional
from urllib.parse import urlsplit

import requests

from core.flow_engine import FlowContext, FlowNode
from infrastructure import system_interrupt
from infrastructure.error_logger import get_error_logger

logger = get_error_logger()
_LOG = "HTTPNode"
_MISSING = object()
_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
_INTERRUPT_POLL = 0.1


def _request_unless_reset(description: str, *args, **kwargs):
    """在后台线程里发请求，系统重置时立即放弃等待。

    requests 发出后无法中途取消，设备端也没有取消接口。重置的优先级高于任何
    在途任务，所以这里只能不等了：线程留在后台跑完，迟到的回传直接丢弃。
    """
    stop = system_interrupt.token()
    box: Dict[str, Any] = {}
    done = threading.Event()

    def run():
        try:
            box["response"] = requests.request(*args, **kwargs)
        except BaseException as exc:  # noqa: BLE001 - 交回调用线程原样抛出
            box["error"] = exc
        finally:
            done.set()

    threading.Thread(target=run, daemon=True, name="send_http").start()
    with system_interrupt.busy(description):
        while not done.wait(_INTERRUPT_POLL):
            if stop.is_set():
                raise system_interrupt.SystemInterrupted(description)
    if "error" in box:
        raise box["error"]
    return box["response"]


def _render_json(value: Any, ctx: FlowContext, name: str) -> Any:
    """先解析 JSON 再渲染，保留 {{cube}} 等完整模板的数字/布尔类型。"""
    if isinstance(value, str) and value.strip():
        try:
            value = json.loads(value)
        except ValueError:
            rendered = ctx.render(value)
            if isinstance(rendered, str):
                try:
                    rendered = json.loads(rendered)
                except ValueError as exc:
                    raise ValueError(f"{name} 必须是合法 JSON") from exc
            value = rendered
    return ctx.render(value)


def _unresolved(value: Any) -> bool:
    if isinstance(value, str):
        return "{{" in value or "}}" in value
    if isinstance(value, dict):
        return any(_unresolved(item) for item in value.values())
    if isinstance(value, list):
        return any(_unresolved(item) for item in value)
    return False


def _lookup(body: Any, path: str) -> Any:
    current = body
    for part in path.split("."):
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif isinstance(current, list) and part.isdigit() and int(part) < len(current):
            current = current[int(part)]
        else:
            return _MISSING
    return current


def _brief(value: Any, limit: int = 240) -> str:
    try:
        text = json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text = str(value)
    if len(text) > limit:
        return text[:limit] + "…"
    return text


def _task_name(body: Any) -> str:
    if isinstance(body, dict) and body.get("task") not in (None, ""):
        return str(body.get("task"))
    return ""


def _same_json_value(actual: Any, expected: Any) -> bool:
    # Python 中 True == 1；完成布尔值必须避免这种隐式等价。
    if isinstance(actual, bool) or isinstance(expected, bool):
        return type(actual) is type(expected) and actual == expected
    return actual == expected


def build_http_handlers(
    stop_event: Optional[threading.Event] = None,
) -> Dict[str, Callable]:
    def handle_send_http(node: FlowNode, ctx: FlowContext) -> bool:
        stopped = ctx.extra.get("stop_event") or stop_event
        result_var = ctx.render(node.params.get("result_var", ""))
        ctx.set("last_http_success", False)
        ctx.set("last_http_status", None)
        ctx.set("last_http_error", "")
        if isinstance(result_var, str) and result_var.strip():
            ctx.set(result_var.strip(), None)

        sent = ""

        def fail(message: str) -> bool:
            detail = f"{sent}，{message}" if sent else message
            ctx.set("last_http_error", message)
            ctx.set("last_http_log", detail)
            logger.error(_LOG, f"节点 {node.id}: {detail}")
            return False

        if stopped is not None and stopped.is_set():
            return fail("流程已停止")
        try:
            params = ctx.render(node.params)
            method = str(params.get("method", "POST")).strip().upper()
            if method not in _METHODS:
                raise ValueError(f"不支持的 HTTP method: {method}")
            timeout = float(params.get("timeout", 30))
            if not math.isfinite(timeout) or timeout <= 0:
                raise ValueError("timeout 必须是大于 0 的有限秒数")
            raw_headers = node.params.get("headers")
            headers = _render_json({} if raw_headers is None or raw_headers == "" else raw_headers,
                                   ctx, "headers")
            if not isinstance(headers, dict) or any(
                not isinstance(key, str) or not key.strip() or not isinstance(value, str)
                for key, value in headers.items()
            ):
                raise ValueError("headers 必须是字符串键值组成的 JSON 对象")
            body = _render_json(node.params.get("body"), ctx, "body")
            if body is not None and not isinstance(body, (dict, list)):
                raise ValueError("body 必须是 JSON 对象、数组或 null")
            json.dumps(body, allow_nan=False)
            success_field = params.get("success_field")
            success_value = params.get("success_value")

            if result_var is not None and not isinstance(result_var, str):
                raise ValueError("result_var 必须是变量名字符串")
            if isinstance(result_var, str):
                result_var = result_var.strip()

            if ctx.extra.get("dryrun"):
                # 演练不向任何地址发 HTTP，只模拟完成字段。
                path = success_field.strip() if isinstance(success_field, str) and success_field.strip() else "success"
                simulated: Dict[str, Any] = {}
                current = simulated
                parts = path.split(".")
                for part in parts[:-1]:
                    current[part] = {}
                    current = current[part]
                current[parts[-1]] = success_value if success_value is not None else True
                if result_var:
                    ctx.set(result_var, simulated)
                ctx.set("last_http_status", 200)
                ctx.set("last_http_success", True)
                summary = f"演练未发送 HTTP，模拟回传完成字段 {path}"
                ctx.set("last_http_log", summary)
                logger.info(_LOG, f"节点 {node.id}: {summary}")
                return True

            url = params.get("url")
            if not isinstance(url, str) or _unresolved(url):
                raise ValueError("未配置有效 HTTP URL")
            parsed = urlsplit(url)
            if parsed.scheme not in ("http", "https") or not parsed.hostname:
                raise ValueError("URL 必须是完整的 http/https 地址")
            if params.get("response_mode", "completed") != "completed":
                raise ValueError("仅支持响应表示动作已完成的 completed 模式")
            if not isinstance(success_field, str) or not success_field.strip() or _unresolved(success_field):
                raise ValueError("必须配置表示动作完成的 success_field")
            if "success_value" not in params or success_value is None or _unresolved(success_value):
                raise ValueError("必须配置表示动作完成的 success_value")
            if _unresolved(body) or _unresolved(headers):
                raise ValueError("请求仍包含未解析的模板")
            if isinstance(body, dict) and "task" in body:
                task = body["task"]
                if not isinstance(task, str) or not task.strip():
                    raise ValueError("task 不能为空，必须配置真实动作名称")
            if stopped is not None and stopped.is_set():
                return fail("流程已停止")

            task = _task_name(body)
            task_text = f" task={task}" if task else ""
            sent = f"已发送 {method} {url}{task_text} body={_brief(body)}"
            logger.info(_LOG, f"节点 {node.id}: {sent}")
            try:
                response = _request_unless_reset(
                    f"HTTP {method} {url}{task_text}",
                    method, url, headers=headers or None, json=body,
                    timeout=timeout, allow_redirects=False,
                )
            except system_interrupt.SystemInterrupted:
                return fail("系统重置，已放弃等待回传（设备端可能仍在执行这次动作）")
            except requests.RequestException as exc:
                return fail(f"未收到回传: {exc}")
            ctx.set("last_http_status", response.status_code)
            reply = f"收到回传 HTTP {response.status_code}"
            if stopped is not None and stopped.is_set():
                return fail(f"{reply}，但流程已停止，未确认动作完成")
            if not 200 <= response.status_code < 300 or response.status_code == 202:
                return fail(f"{reply}，未确认动作完成")
            try:
                response_body = response.json()
            except ValueError:
                return fail(f"{reply}，但响应不是 JSON，无法确认动作完成")
            if result_var:
                ctx.set(result_var.strip(), response_body)
            actual = _lookup(response_body, success_field.strip())
            reply_text = f"{reply} body={_brief(response_body)}"
            if actual is _MISSING:
                return fail(f"{reply_text}，缺少完成字段 {success_field}")
            if not _same_json_value(actual, success_value):
                return fail(
                    f"{reply_text}，字段 {success_field}={_brief(actual, 80)} 未达到完成值 {_brief(success_value, 80)}"
                )
            summary = f"{sent}，{reply_text}，完成字段 {success_field.strip()}={_brief(actual, 80)}"
            ctx.set("last_http_success", True)
            ctx.set("last_http_log", summary)
            logger.info(_LOG, f"节点 {node.id}: {summary}")
            return True
        except (ValueError, TypeError, OverflowError, requests.RequestException) as exc:
            return fail(f"HTTP 请求或参数错误: {exc}")

    return {"send_http": handle_send_http}


NODE_TYPE_SCHEMAS = {
    "send_http": {
        "label": "发送 HTTP 指令",
        "category": "HTTP 通信",
        "fields": [
            {"name": "url", "type": "text", "label": "请求 URL", "required": True},
            {"name": "method", "type": "select", "label": "请求方法", "default": "POST",
             "options": sorted(_METHODS)},
            {"name": "headers", "type": "json", "label": "请求头", "default": {}},
            {"name": "body", "type": "json", "label": "JSON 请求体", "default": {}},
            {"name": "timeout", "type": "number", "label": "超时秒数", "default": 30},
            {"name": "success_field", "type": "text", "label": "动作完成字段", "required": True,
             "hint": "发送 HTTP 之后，对方回传 JSON 里用来表示动作已经做完的参数名，按点路径填写。"
                     "例如回传 {\"success\": true}，这里填 success；"
                     "回传 {\"data\": {\"completed\": true}}，这里填 data.completed。"
                     "HTTP 200 只说明请求送到了，要靠这个参数名对上才算做完。"},
            {"name": "success_value", "type": "json", "label": "动作完成值", "required": True,
             "hint": "对方回传里，上面那个参数必须等于这个值，才算动作做完。按 JSON 填写，类型要和回传一致。"
                     "例如回传 {\"success\": true}，完成字段填 success，这里填 true。"
                     "true 不等于 1，也不等于字符串 \"true\"。对方只回复已收到或已排队，不能当成完成。"},
            {"name": "response_mode", "type": "select", "label": "响应语义",
             "options": ["completed"], "default": "completed"},
            {"name": "result_var", "type": "text", "label": "完整响应保存到变量"},
        ],
        "outputs": ["success", "failure"],
    },
}
