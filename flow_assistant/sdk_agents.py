"""OpenAI Agents SDK 运行时。没安装这个库时，选型记为不能打分，不影响自写循环。

接口：方舟 Responses（普通 HTTP，不走 WebSocket）。
工具：和自写循环同一个 ToolBox。
流式：raw_response_event 里的 output_text.delta 逐段交给 on_delta。
取消：cancel 置位后打断正在进行的请求。
"""

from __future__ import annotations

import threading
from typing import Any, Callable, List, Optional

from flow_assistant.sdk_common import (
    MAX_OUTPUT_TOKENS,
    MAX_TURNS,
    THINKING_BODY,
    THINKING_TEXT,
    make_http_client,
    make_tool_caller,
    run_cancellable,
    split_messages,
    tool_definitions,
)


_TRACING_OFF = False


def _turn_tracing_off() -> None:
    """换一个没有任何导出器的追踪提供方。
    只设 RunConfig(tracing_disabled=True) 不够：SDK 仍会先建默认的上传器，
    那个上传器读到 ALL_PROXY=socks://… 会直接报错，也有把对话发往 OpenAI 追踪服务的风险。"""
    global _TRACING_OFF
    if _TRACING_OFF:
        return
    from agents.tracing import set_trace_provider
    from agents.tracing.provider import DefaultTraceProvider

    provider = DefaultTraceProvider()
    provider.set_disabled(True)
    set_trace_provider(provider)
    _TRACING_OFF = True


class AgentsSdkRuntime:
    name = "agents_sdk"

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
            import agents  # noqa: F401
            import openai  # noqa: F401
        except Exception as exc:  # noqa: BLE001
            self._import_error = str(exc)

    def available(self) -> bool:
        return not self._import_error and bool(self.base_url and self.api_key and self.model)

    def describe(self) -> str:
        if self._import_error:
            return "未安装 openai-agents，这轮不能打分。安装见 requirements-assistant.txt。"
        if not self.available():
            return "已安装 Agents SDK，但模型配置不完整。"
        return "OpenAI Agents SDK，经 Responses 接口调用，带只读工具和深度思考。"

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
        from agents import Agent, FunctionTool, ModelSettings, RunConfig, Runner
        from agents.models.openai_responses import OpenAIResponsesModel
        from openai import AsyncOpenAI

        _turn_tracing_off()
        system, items = split_messages(messages)
        call_tool = make_tool_caller(toolbox, self.last_tools, cancel)

        def build(defn: dict) -> Any:
            name = defn["name"]

            async def invoke(_ctx: Any, raw_args: str) -> str:
                return await call_tool(name, raw_args)

            return FunctionTool(
                name=name,
                description=defn["description"],
                params_json_schema=defn["parameters"],
                on_invoke_tool=invoke,
                strict_json_schema=False,
            )

        http = make_http_client(self.base_url, self.timeout)
        client = AsyncOpenAI(base_url=self.base_url, api_key=self.api_key, timeout=self.timeout, http_client=http)
        agent = Agent(
            name="flow-assistant",
            instructions=system,
            model=OpenAIResponsesModel(model=self.model, openai_client=client),
            tools=[build(d) for d in tool_definitions(toolbox)],
            model_settings=ModelSettings(max_tokens=MAX_OUTPUT_TOKENS, extra_body=THINKING_BODY),
        )
        try:
            if on_status:
                on_status(THINKING_TEXT)
            result = Runner.run_streamed(
                agent,
                items,
                max_turns=int(getattr(toolbox, "max_rounds", MAX_TURNS) or MAX_TURNS),
                # 不把对话上传到 OpenAI 的追踪服务。
                run_config=RunConfig(tracing_disabled=True),
            )
            saw_text = False
            async for event in result.stream_events():
                if getattr(event, "type", "") != "raw_response_event":
                    continue
                data = event.data
                kind = getattr(data, "type", "")
                if kind == "response.created" and on_status:
                    on_status(THINKING_TEXT)
                elif kind == "response.output_text.delta" and getattr(data, "delta", ""):
                    saw_text = True
                    on_delta(data.delta)
            text = str(result.final_output or "")
            if text and not saw_text:
                on_delta(text)
            return text
        finally:
            await client.close()
            await http.aclose()
