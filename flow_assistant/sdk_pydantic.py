"""PydanticAI 运行时。没安装时同样不参加打分。

接口：方舟 Responses（普通 HTTP，不走 WebSocket）。
工具：和自写循环同一个 ToolBox。
流式：run_stream_events 里的文本增量逐段交给 on_delta。
取消：cancel 置位后打断正在进行的请求。
"""

from __future__ import annotations

import threading
import json
import os
from typing import Any, Callable, List, Optional

from flow_assistant.sdk_common import (
    MAX_OUTPUT_TOKENS,
    MAX_TURNS,
    THINKING_BODY,
    THINKING_TEXT,
    http_module,
    make_http_client,
    make_tool_caller,
    run_cancellable,
    split_messages,
    tool_definitions,
)

# 评测时不要每次都打印一大段横幅。
os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")


def _ark_stream_shim(base_url: str, timeout: float):
    """方舟的 function_call 在 output_item.added 里不带 arguments 字段，
    PydanticAI 会把它当成 None 拼接而崩溃（TypeError）。这里在响应流里补上空串，
    其余内容一字不改。OpenAI Agents SDK 和自写循环不需要这一步。"""
    httpx = http_module()

    def fix(line: bytes) -> bytes:
        if not line.startswith(b"data:") or b"response.output_item.added" not in line:
            return line
        try:
            event = json.loads(line[5:].decode("utf-8"))
        except ValueError:
            return line
        item = event.get("item") if isinstance(event, dict) else None
        if isinstance(item, dict) and item.get("type") == "function_call" and item.get("arguments") is None:
            item["arguments"] = ""
            return b"data: " + json.dumps(event, ensure_ascii=False).encode("utf-8")
        return line

    class Stream(httpx.AsyncByteStream):
        def __init__(self, inner: Any):
            self._inner = inner

        async def __aiter__(self):
            pending = b""
            async for chunk in self._inner:
                pending += chunk
                *lines, pending = pending.split(b"\n")
                if lines:
                    yield b"".join(fix(line) + b"\n" for line in lines)
            if pending:
                yield fix(pending)

        async def aclose(self) -> None:
            await self._inner.aclose()

    class Transport(httpx.AsyncBaseTransport):
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        async def handle_async_request(self, request: Any) -> Any:
            response = await self._inner.handle_async_request(request)
            if "text/event-stream" not in response.headers.get("content-type", ""):
                return response
            return httpx.Response(
                response.status_code,
                headers=response.headers,
                stream=Stream(response.stream),
                extensions=response.extensions,
            )

        async def aclose(self) -> None:
            await self._inner.aclose()

    return make_http_client(base_url, timeout, shim=Transport)


class PydanticAiRuntime:
    name = "pydantic_ai"

    def __init__(self, base_url: str, api_key: str, model: str, timeout: float = 120):
        self.base_url = base_url
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self.last_model = model
        self.last_tier = ""
        self.last_tools: List[str] = []
        self._import_error = ""
        try:
            import pydantic_ai  # noqa: F401
        except Exception as exc:  # noqa: BLE001
            self._import_error = str(exc)

    def available(self) -> bool:
        return not self._import_error and bool(self.base_url and self.api_key and self.model)

    def describe(self) -> str:
        if self._import_error:
            return "未安装 pydantic-ai，这轮不能打分。安装见 requirements-assistant.txt。"
        if not self.available():
            return "已安装 PydanticAI，但模型配置不完整。"
        return "PydanticAI，经 Responses 接口调用，带只读工具和深度思考。"

    def reply(
        self,
        messages: List[dict],
        toolbox: Any,
        cancel: threading.Event,
        on_delta: Callable[[str], None],
        on_status: Optional[Callable[[str], None]] = None,
    ) -> str:
        if not self.available():
            raise RuntimeError(self.describe())
        self.last_tools = []
        return run_cancellable(lambda: self._run(messages, toolbox, cancel, on_delta, on_status), cancel)

    async def _run(self, messages, toolbox, cancel, on_delta, on_status) -> str:
        from openai import AsyncOpenAI
        from pydantic_ai import Agent, AgentRunResultEvent, Tool
        from pydantic_ai.messages import (
            ModelRequest,
            ModelResponse,
            PartDeltaEvent,
            PartStartEvent,
            TextPart,
            TextPartDelta,
            UserPromptPart,
        )
        from pydantic_ai.models.openai import OpenAIResponsesModel
        from pydantic_ai.providers.openai import OpenAIProvider
        from pydantic_ai.usage import UsageLimits

        system, items = split_messages(messages)
        prompt = items[-1]["content"] if items else ""
        history: List[Any] = []
        for item in items[:-1]:
            if item["role"] == "user":
                history.append(ModelRequest(parts=[UserPromptPart(content=item["content"])]))
            else:
                history.append(ModelResponse(parts=[TextPart(content=item["content"])]))

        call_tool = make_tool_caller(toolbox, self.last_tools, cancel)

        def build(defn: dict) -> Any:
            name = defn["name"]

            async def run(**kwargs: Any) -> str:
                return await call_tool(name, kwargs)

            return Tool.from_schema(
                run,
                name=name,
                description=defn["description"],
                json_schema=defn["parameters"],
            )

        http = _ark_stream_shim(self.base_url, self.timeout)
        client = AsyncOpenAI(base_url=self.base_url, api_key=self.api_key, timeout=self.timeout, http_client=http)
        model = OpenAIResponsesModel(self.model, provider=OpenAIProvider(openai_client=client))
        agent = Agent(
            model,
            instructions=system,
            tools=[build(d) for d in tool_definitions(toolbox)],
            model_settings={"max_tokens": MAX_OUTPUT_TOKENS, "extra_body": dict(THINKING_BODY)},
        )
        try:
            if on_status:
                on_status(THINKING_TEXT)
            saw_text = False
            final = ""
            async with agent.run_stream_events(
                prompt,
                message_history=history or None,
                usage_limits=UsageLimits(request_limit=int(getattr(toolbox, "max_rounds", MAX_TURNS) or MAX_TURNS)),
            ) as events:
                async for event in events:
                    if isinstance(event, PartStartEvent) and isinstance(event.part, TextPart):
                        if event.part.content:
                            saw_text = True
                            on_delta(event.part.content)
                    elif isinstance(event, PartDeltaEvent) and isinstance(event.delta, TextPartDelta):
                        if event.delta.content_delta:
                            saw_text = True
                            on_delta(event.delta.content_delta)
                    elif isinstance(event, AgentRunResultEvent):
                        final = str(event.result.output or "")
            if final and not saw_text:
                on_delta(final)
            return final
        finally:
            await client.close()
            await http.aclose()
