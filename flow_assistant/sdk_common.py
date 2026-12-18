"""两套 SDK 运行时共用的东西：同一套工具、同一个深度思考开关、同一个取消办法。

三套运行时拿到的约束完全一样，评分才有可比性：
- 同一个模型、同一个端点（方舟 Responses 接口，走普通 HTTP）；
- 同一批 6 个只读工具，调用的是同一个 ToolBox；
- 最多 6 轮，单轮最多输出 8192；
- 开启深度思考，页面显示「深度思考中」。
"""

from __future__ import annotations

import asyncio
import json
import threading
import urllib.request
from urllib.parse import urlparse
from typing import Any, Awaitable, Callable, Dict, List, Tuple

from flow_assistant.loop import Cancelled
from flow_assistant.tools import tool_specs

MAX_TURNS = 6  # 解释模式；改图模式由 toolbox.max_rounds 决定
MAX_OUTPUT_TOKENS = 8192
THINKING_BODY: Dict[str, Any] = {"thinking": {"type": "enabled"}}
THINKING_TEXT = "深度思考中"


def split_messages(messages: List[dict]) -> Tuple[str, List[dict]]:
    """把 system 拿出来，其余按顺序交给 SDK。"""
    system = "\n".join(str(m.get("content") or "") for m in messages if m.get("role") == "system")
    rest = [
        {"role": m.get("role") or "user", "content": str(m.get("content") or "")}
        for m in messages
        if m.get("role") in ("user", "assistant")
    ]
    return system, rest


def tool_definitions(toolbox: Any = None) -> List[Dict[str, Any]]:
    """[{name, description, parameters}]，从 OpenAI 风格的定义里取平。工具集由 ToolBox 按模式给。"""
    out = []
    specs = toolbox.specs() if toolbox is not None and hasattr(toolbox, "specs") else tool_specs()
    for spec in specs:
        fn = spec.get("function") or {}
        out.append({
            "name": fn.get("name") or "",
            "description": fn.get("description") or "",
            "parameters": fn.get("parameters") or {"type": "object", "properties": {}},
        })
    return out


def make_tool_caller(toolbox: Any, trace: List[str], cancel: threading.Event) -> Callable[[str, Any], Awaitable[str]]:
    """异步包一层 ToolBox.call。工具是同步的网络请求，放到线程里跑，免得卡住事件循环。"""

    async def call(name: str, raw_args: Any) -> str:
        if cancel.is_set():
            raise Cancelled()
        if isinstance(raw_args, str):
            try:
                args = json.loads(raw_args or "{}")
            except json.JSONDecodeError:
                args = {}
        else:
            args = raw_args or {}
        trace.append(name)
        return await asyncio.to_thread(toolbox.call, name, args if isinstance(args, dict) else {})

    return call


def run_cancellable(make_coro: Callable[[], Awaitable[Any]], cancel: threading.Event, poll: float = 0.1) -> Any:
    """跑一个协程。cancel 一置位就打断正在进行的请求，抛 Cancelled。"""

    async def main() -> Any:
        task = asyncio.ensure_future(make_coro())
        while not task.done():
            if cancel.is_set():
                task.cancel()
                try:
                    await task
                except BaseException:  # noqa: BLE001 - 取消时什么都不再关心
                    pass
                raise Cancelled()
            await asyncio.wait({task}, timeout=poll)
        return task.result()

    # 不用 asyncio.run：它收尾时会等线程池里的 DNS 解析（getaddrinfo）做完，
    # 解析慢的时候点了停止也要多等十几秒。这里收尾时不等那些线程。
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(main())
    finally:
        try:
            loop.run_until_complete(loop.shutdown_asyncgens())
        finally:
            loop.close()


def http_module() -> Any:
    try:
        import httpx2 as httpx
    except Exception:  # noqa: BLE001
        import httpx  # type: ignore
    return httpx


def proxy_for(base_url: str) -> str:
    """和自写循环（urllib）同一套规则：只认 http_proxy / https_proxy，并遵守 no_proxy。
    ALL_PROXY=socks://… 这类写法 urllib 不会用，SDK 的默认客户端却会读到并报
    “Unknown scheme for proxy URL”，所以 SDK 不直接读环境变量，统一从这里取。"""
    parts = urlparse(base_url)
    host = parts.hostname or ""
    try:
        if host and urllib.request.proxy_bypass(host):
            return ""
    except Exception:  # noqa: BLE001
        pass
    proxy = urllib.request.getproxies().get(parts.scheme or "https", "")
    if proxy and urlparse(proxy).scheme in ("http", "https"):
        return proxy
    return ""


def make_http_client(base_url: str, timeout: float, shim: Any = None) -> Any:
    """SDK 用的 HTTP 客户端。shim 是可选的传输层包装（PydanticAI 的方舟补丁）。"""
    httpx = http_module()
    proxy = proxy_for(base_url)
    inner = httpx.AsyncHTTPTransport(proxy=proxy) if proxy else httpx.AsyncHTTPTransport()
    transport = shim(inner) if shim else inner
    return httpx.AsyncClient(transport=transport, timeout=timeout, trust_env=False)
