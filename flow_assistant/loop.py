"""自写的最小工具循环：OpenAI 兼容接口，流式读出文字，需要时再调用只读工具。"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional

from flow_assistant.config import api_key_from, normalize_routing
from flow_assistant.tools import ToolBox, tool_specs


class Cancelled(Exception):
    pass


_ROUTE_PROMPT = (
    "你只做难度分类，不回答问题。只输出一个词：simple、normal 或 hard。\n"
    "simple：解释某一个功能块、某个参数怎么填、很短的含义问题。\n"
    "normal：解释整张流程图，或根据一条校验错误说明怎么改。\n"
    "hard：演练失败且要顺着多步往上找原因，或用户明确要求深入分析整条产线逻辑。\n"
    "模式是简短回答、又没有报错时，输出 simple。"
)


def routing_brief(user_text: str) -> str:
    """路由只用问题、模式和报错摘要。整张图留在后面的答题请求里。"""
    kept = []
    in_graph = False
    in_error = False
    error_chars = 0
    graph_lines = 0
    for line in str(user_text or "").splitlines():
        if line.startswith("当前图:"):
            in_graph = True
            in_error = False
            continue
        if line.startswith("问题:"):
            in_graph = False
            in_error = False
            kept.append(line)
            continue
        if in_graph:
            graph_lines += 1
            continue
        if line.startswith("最近一次"):
            in_error = True
            kept.append(line)
            continue
        if in_error:
            if error_chars >= 300:
                continue
            error_chars += len(line)
            kept.append(line)
            continue
        kept.append(line)
    kept.append(f"图的行数: {graph_lines}")
    return "\n".join(kept)[:2000]


def tier_from_text(text: str) -> str:
    found = None
    for word in ("simple", "normal", "hard"):
        index = text.lower().rfind(word)
        if index >= 0 and (found is None or index > found[0]):
            found = (index, word)
    return found[1] if found else ""


class MinimalLoop:
    name = "minimal"

    def __init__(self, base_url: str, api_key: str, model: str, timeout: float = 120,
                 provider: str = "openai", routing: Optional[Dict[str, Any]] = None):
        from flow_assistant.config import normalize_provider
        self.provider = normalize_provider(provider)
        self.base_url = (base_url or "").rstrip("/")
        if self.provider == "anthropic" and not self.base_url:
            self.base_url = "https://api.anthropic.com"
        if self.provider == "ark" and not self.base_url:
            self.base_url = "https://ark.cn-beijing.volces.com/api/v3"
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self.routing = normalize_routing(routing, {
            "provider": self.provider,
            "base_url": self.base_url,
            "api_key": api_key,
            "model": model,
        })
        self.last_tier = ""
        self.last_model = model
        self.last_tools: List[str] = []

    def available(self) -> bool:
        if self.base_url and self.api_key and self.model:
            return True
        if not self.routing.get("enabled"):
            return False
        for name in ("normal", "simple", "hard", "router"):
            endpoint = self.routing.get(name) or {}
            if endpoint.get("base_url") and endpoint.get("model") and api_key_from(endpoint):
                return True
        return False

    def describe(self) -> str:
        if not self.available():
            return "还没配好接口地址、模型和密钥。密钥放在环境变量里，不要写进仓库。"
        if self.routing.get("enabled"):
            return "自写最小循环。先用配置的模型判断难度，再交给简单、常规或困难那一档。"
        if self.provider == "anthropic":
            return "自写最小循环，调用 Claude 的 Messages 接口。"
        if self.provider == "ark":
            return "自写最小循环，调用火山方舟的对话接口。"
        return "自写最小循环，调用 OpenAI 兼容接口。"

    def reply(
        self,
        messages: List[Dict[str, Any]],
        toolbox: ToolBox,
        cancel: threading.Event,
        on_delta: Callable[[str], None],
        on_status: Optional[Callable[[str], None]] = None,
    ) -> str:
        working = list(messages)
        # 工具集和最多几轮由 ToolBox 按模式给：解释模式 6 个只读工具 6 轮，改图模式多两个工具、12 轮。
        specs = toolbox.specs() if hasattr(toolbox, "specs") else tool_specs()
        rounds = int(getattr(toolbox, "max_rounds", 6) or 6)
        self._on_status = on_status
        self._cancel = cancel
        self.last_tools = []
        self._apply_route(working, cancel, str(getattr(toolbox, "forced_tier", "") or ""))
        final = ""
        for _ in range(rounds):
            if cancel.is_set():
                raise Cancelled()
            if self.provider == "anthropic":
                message = self._complete_anthropic(working, specs, cancel, on_delta)
            elif self.provider == "ark":
                message = self._complete_ark(working, specs, cancel, on_delta)
            else:
                message = self._complete_openai(working, specs, cancel, on_delta)
            tool_calls = message.get("tool_calls") or []
            content = message.get("content") or ""
            if not tool_calls:
                final = content
                break
            working.append({
                "role": "assistant",
                "content": content,
                "tool_calls": tool_calls,
            })
            for call in tool_calls:
                if cancel.is_set():
                    raise Cancelled()
                fn = (call.get("function") or {})
                name = fn.get("name") or ""
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except json.JSONDecodeError:
                    args = {}
                self.last_tools.append(name)
                result = toolbox.call(name, args if isinstance(args, dict) else {})
                working.append({
                    "role": "tool",
                    "tool_call_id": call.get("id") or name,
                    "content": result,
                })
        return final

    def _urlopen(self, req):
        """发出请求并等响应头。豆包深度思考时，响应头要等很久才来；
        这段时间里点「停止」也要立刻生效，所以请求放到后台线程，这里每 0.1 秒看一次取消。"""
        cancel = getattr(self, "_cancel", None)
        if cancel is None:
            return urllib.request.urlopen(req, timeout=self.timeout)
        box: Dict[str, Any] = {}
        finished = threading.Event()

        def work() -> None:
            # 连接层的瞬时错误（握手中断、连接被重置）再试两次；
            # HTTP 错误（401、404 等）是服务端的明确答复，不重试。
            # OpenAI Agents SDK 和 PydanticAI 的客户端本来就会这样重试，三套才一致。
            try:
                for attempt in range(3):
                    try:
                        box["resp"] = urllib.request.urlopen(req, timeout=self.timeout)
                        box.pop("err", None)
                        return
                    except urllib.error.HTTPError as exc:
                        box["err"] = exc
                        return
                    except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as exc:
                        box["err"] = exc
                        timed_out = isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError)
                        if timed_out or attempt == 2 or cancel.is_set():
                            return
                        time.sleep(1.0 + attempt)
            except BaseException as exc:  # noqa: BLE001
                box["err"] = exc
            finally:
                finished.set()

        threading.Thread(target=work, daemon=True).start()
        while not finished.wait(0.1):
            if cancel.is_set():
                def reap() -> None:
                    finished.wait()
                    late = box.get("resp")
                    if late is not None:
                        try:
                            late.close()
                        except Exception:  # noqa: BLE001
                            pass

                threading.Thread(target=reap, daemon=True).start()
                raise Cancelled()
        if "err" in box:
            raise box["err"]
        return box["resp"]

    def _use(self, endpoint: Dict[str, Any]) -> None:
        from flow_assistant.config import normalize_provider
        self.provider = normalize_provider(str(endpoint.get("provider") or "openai"))
        self.base_url = str(endpoint.get("base_url") or "").rstrip("/")
        if self.provider == "anthropic" and not self.base_url:
            self.base_url = "https://api.anthropic.com"
        if self.provider == "ark" and not self.base_url:
            self.base_url = "https://ark.cn-beijing.volces.com/api/v3"
        self.api_key = api_key_from(endpoint)
        self.model = str(endpoint.get("model") or "")

    def _apply_route(self, messages, cancel, forced_tier: str = "") -> None:
        self.last_model = self.model
        self.last_tier = ""
        if not self.routing.get("enabled"):
            return
        if cancel.is_set():
            raise Cancelled()
        if forced_tier:
            # 改图回合固定走配置里指定的一档，不再先花一次调用判断难度。
            chosen = self.routing.get(forced_tier)
            if isinstance(chosen, dict) and chosen.get("model"):
                self._use(chosen)
                self.last_model = self.model
                self.last_tier = forced_tier
                return
        user_text = ""
        for msg in messages:
            if msg.get("role") == "user":
                user_text = str(msg.get("content") or "")
        router = self.routing.get("router") or {}
        if not router.get("model"):
            return
        try:
            raw = self._complete_text(router, _ROUTE_PROMPT, routing_brief(user_text), cancel)
        except Cancelled:
            raise
        except Exception:
            self._use_fallback()
            return
        tier = tier_from_text(raw)
        chosen = self.routing.get(tier) if tier else None
        if isinstance(chosen, dict) and chosen.get("model"):
            self._use(chosen)
            self.last_model = self.model
            self.last_tier = tier
            return
        self._use_fallback()

    def _use_fallback(self) -> None:
        if self.model:
            self.last_model = self.model
            return
        normal = self.routing.get("normal") or {}
        if normal.get("model"):
            self._use(normal)
            self.last_model = self.model

    def _complete_text(self, endpoint, system, user_text, cancel) -> str:
        saved = (self.provider, self.base_url, self.api_key, self.model)
        self._use(endpoint)
        try:
            if self.provider == "anthropic":
                return self._anthropic_text(self.model, system, user_text, 256, cancel)
            if self.provider == "ark":
                return self._ark_text(system, user_text, cancel)
            return self._openai_text(system, user_text, cancel)
        finally:
            self.provider, self.base_url, self.api_key, self.model = saved

    def _openai_text(self, system, user_text, cancel) -> str:
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user_text},
            ],
            "stream": False,
        }
        req = urllib.request.Request(
            self.base_url + "/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
            method="POST",
        )
        try:
            with self._urlopen(req) as resp:
                if cancel.is_set():
                    raise Cancelled()
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"模型接口返回 {exc.code}: {detail[:300]}") from exc
        choices = data.get("choices") or []
        if not choices:
            return ""
        content = (choices[0].get("message") or {}).get("content") or ""
        if isinstance(content, list):
            texts = [
                part.get("text") or ""
                for part in content
                if isinstance(part, dict) and (part.get("text") or part.get("type") == "text")
            ]
            return "".join(texts)
        return str(content)

    def _ark_url(self) -> str:
        base = self.base_url.rstrip("/")
        if base.endswith("/responses"):
            return base
        return base + "/responses"

    def _to_responses(self, messages):
        instructions = []
        items = []
        for msg in messages:
            role = msg.get("role")
            if role == "system":
                instructions.append(str(msg.get("content") or ""))
                continue
            if role == "user":
                items.append({"role": "user", "content": msg.get("content") or ""})
                continue
            if role == "tool":
                items.append({
                    "type": "function_call_output",
                    "call_id": msg.get("tool_call_id") or "",
                    "output": msg.get("content") or "",
                })
                continue
            if msg.get("content"):
                items.append({
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": msg.get("content")}],
                })
            for call in msg.get("tool_calls") or []:
                fn = call.get("function") or {}
                items.append({
                    "type": "function_call",
                    "call_id": call.get("id") or fn.get("name") or "tool",
                    "name": fn.get("name") or "",
                    "arguments": fn.get("arguments") or "{}",
                })
        return "\n".join(part for part in instructions if part), items

    def _ark_tools(self, specs):
        tools = []
        for spec in specs or []:
            fn = spec.get("function") or {}
            tools.append({
                "type": "function",
                "name": fn.get("name"),
                "description": fn.get("description") or "",
                "parameters": fn.get("parameters") or {"type": "object", "properties": {}},
            })
        return tools

    def _ark_request(self, payload: Dict[str, Any]):
        return urllib.request.Request(
            self._ark_url(),
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
            method="POST",
        )

    def _responses_text(self, data: Dict[str, Any]) -> str:
        parts = []
        for item in data.get("output") or []:
            if not isinstance(item, dict):
                continue
            content = item.get("content")
            if isinstance(content, str) and item.get("type") in (None, "message"):
                parts.append(content)
            elif isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("text"):
                        parts.append(block.get("text") or "")
        return "".join(parts)

    def _ark_open(self, payload: Dict[str, Any]):
        """豆包先深度思考再给正文。思考阶段由页面显示「深度思考中」。"""
        body = dict(payload)
        body.setdefault("thinking", {"type": "enabled"})
        try:
            return self._urlopen(self._ark_request(body))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            if exc.code == 400 and "thinking" in body:
                body.pop("thinking", None)
                try:
                    return self._urlopen(self._ark_request(body))
                except urllib.error.HTTPError as again:
                    detail = again.read().decode("utf-8", errors="replace")
                    raise RuntimeError(f"方舟接口返回 {again.code}: {detail[:300]}") from again
            raise RuntimeError(f"方舟接口返回 {exc.code}: {detail[:300]}") from exc

    def _read_ark_stream(self, resp, cancel, on_delta):
        content_parts: List[str] = []
        tool_parts: Dict[int, Dict[str, Any]] = {}
        saw_text = False
        for raw in resp:
            if cancel.is_set():
                raise Cancelled()
            line = raw.decode("utf-8", errors="replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                event = json.loads(data)
            except json.JSONDecodeError:
                continue
            kind = event.get("type")
            if kind == "response.output_text.delta" and event.get("delta"):
                saw_text = True
                content_parts.append(event["delta"])
                if on_delta:
                    on_delta(event["delta"])
            elif kind == "response.output_text.done" and not saw_text and event.get("text"):
                saw_text = True
                content_parts.append(event["text"])
                if on_delta:
                    on_delta(event["text"])
            elif kind == "response.output_item.added":
                item = event.get("item") or {}
                if item.get("type") == "function_call":
                    index = int(event.get("output_index") or 0)
                    tool_parts[index] = {
                        "id": item.get("call_id") or item.get("id") or "",
                        "type": "function",
                        "function": {
                            "name": item.get("name") or "",
                            "arguments": item.get("arguments") or "",
                        },
                    }
            elif kind == "response.function_call_arguments.delta":
                index = int(event.get("output_index") or 0)
                slot = tool_parts.setdefault(index, {
                    "id": "", "type": "function",
                    "function": {"name": "", "arguments": ""},
                })
                slot["function"]["arguments"] += event.get("delta") or ""
        message: Dict[str, Any] = {"role": "assistant", "content": "".join(content_parts)}
        if tool_parts:
            message["tool_calls"] = [tool_parts[i] for i in sorted(tool_parts)]
        return message

    def _note_thinking(self) -> None:
        notify = getattr(self, "_on_status", None)
        if notify:
            notify("深度思考中")

    def _ark_text(self, system, user_text, cancel) -> str:
        self._note_thinking()
        payload = {
            "model": self.model,
            "instructions": system,
            "input": [{"role": "user", "content": user_text}],
            "max_output_tokens": 2048,
            "stream": True,
        }
        with self._ark_open(payload) as resp:
            if cancel.is_set():
                raise Cancelled()
            return self._read_ark_stream(resp, cancel, None).get("content") or ""

    def _complete_ark(self, messages, specs, cancel, on_delta):
        self._note_thinking()
        instructions, items = self._to_responses(messages)
        payload = {
            "model": self.model,
            "instructions": instructions,
            "input": items,
            "tools": self._ark_tools(specs),
            "max_output_tokens": 8192,
            "stream": True,
        }
        with self._ark_open(payload) as resp:
            return self._read_ark_stream(resp, cancel, on_delta)

    def _anthropic_text(self, model, system, user_text, max_tokens, cancel) -> str:
        payload = {
            "model": model,
            "max_tokens": max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": user_text}],
            "stream": False,
        }
        req = self._anthropic_request(payload)
        try:
            with self._urlopen(req) as resp:
                if cancel.is_set():
                    raise Cancelled()
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Claude 接口返回 {exc.code}: {detail[:300]}") from exc
        parts = []
        for block in data.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "text" and block.get("text"):
                parts.append(block["text"])
        return parts[-1] if parts else ""

    def _anthropic_request(self, payload: Dict[str, Any]):
        base = self.base_url.rstrip("/")
        url = base + "/messages" if base.endswith("/v1") else base + "/v1/messages"
        return urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "x-api-key": self.api_key,
                "anthropic-version": "2023-06-01",
            },
            method="POST",
        )

    def _complete_openai(self, messages, specs, cancel, on_delta):
        message, _usage = self._complete(messages, specs, cancel, on_delta)
        return message

    def _anthropic_tools(self, specs):
        tools = []
        for spec in specs:
            fn = spec.get("function") or {}
            tools.append({
                "name": fn.get("name"),
                "description": fn.get("description") or "",
                "input_schema": fn.get("parameters") or {"type": "object", "properties": {}},
            })
        return tools

    def _to_anthropic(self, messages):
        system_parts = []
        converted = []
        pending_tools = []

        def flush_tools():
            if not pending_tools:
                return
            converted.append({"role": "user", "content": list(pending_tools)})
            pending_tools.clear()

        for msg in messages:
            role = msg.get("role")
            if role == "system":
                flush_tools()
                system_parts.append(str(msg.get("content") or ""))
                continue
            if role == "tool":
                pending_tools.append({
                    "type": "tool_result",
                    "tool_use_id": msg.get("tool_call_id") or "",
                    "content": msg.get("content") or "",
                })
                continue
            flush_tools()
            if role == "user":
                converted.append({"role": "user", "content": msg.get("content") or ""})
                continue
            blocks = []
            if msg.get("content"):
                blocks.append({"type": "text", "text": msg.get("content")})
            for call in msg.get("tool_calls") or []:
                fn = call.get("function") or {}
                try:
                    tool_input = json.loads(fn.get("arguments") or "{}")
                except json.JSONDecodeError:
                    tool_input = {}
                if not isinstance(tool_input, dict):
                    tool_input = {}
                blocks.append({
                    "type": "tool_use",
                    "id": call.get("id") or fn.get("name") or "tool",
                    "name": fn.get("name") or "",
                    "input": tool_input,
                })
            converted.append({"role": "assistant", "content": blocks or ""})
        flush_tools()
        return "\n".join(part for part in system_parts if part), converted

    def _complete_anthropic(self, messages, specs, cancel, on_delta):
        system, converted = self._to_anthropic(messages)
        payload = {
            "model": self.model,
            "max_tokens": 4096,
            "system": system,
            "messages": converted,
            "tools": self._anthropic_tools(specs),
            "stream": True,
        }
        req = self._anthropic_request(payload)
        content_parts: List[str] = []
        tool_parts: Dict[int, Dict[str, Any]] = {}
        try:
            with self._urlopen(req) as resp:
                for raw in resp:
                    if cancel.is_set():
                        raise Cancelled()
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    try:
                        event = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    kind = event.get("type")
                    if kind == "content_block_start":
                        block = event.get("content_block") or {}
                        if block.get("type") == "tool_use":
                            index = int(event.get("index") or 0)
                            tool_parts[index] = {
                                "id": block.get("id") or "",
                                "type": "function",
                                "function": {"name": block.get("name") or "", "arguments": ""},
                            }
                    elif kind == "content_block_delta":
                        delta = event.get("delta") or {}
                        if delta.get("type") == "text_delta" and delta.get("text"):
                            content_parts.append(delta["text"])
                            on_delta(delta["text"])
                        elif delta.get("type") == "input_json_delta":
                            index = int(event.get("index") or 0)
                            slot = tool_parts.setdefault(index, {
                                "id": "", "type": "function",
                                "function": {"name": "", "arguments": ""},
                            })
                            slot["function"]["arguments"] += delta.get("partial_json") or ""
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Claude 接口返回 {exc.code}: {detail[:300]}") from exc
        message: Dict[str, Any] = {"role": "assistant", "content": "".join(content_parts)}
        if tool_parts:
            message["tool_calls"] = [tool_parts[i] for i in sorted(tool_parts)]
        return message

    def _complete(self, messages, specs, cancel, on_delta):
        payload = {
            "model": self.model,
            "messages": messages,
            "tools": specs,
            "stream": True,
        }
        req = urllib.request.Request(
            self.base_url + "/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
            method="POST",
        )
        content_parts: List[str] = []
        tool_parts: Dict[int, Dict[str, Any]] = {}
        usage = {}
        try:
            with self._urlopen(req) as resp:
                for raw in resp:
                    if cancel.is_set():
                        raise Cancelled()
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        event = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    usage = event.get("usage") or usage
                    choices = event.get("choices") or []
                    if not choices:
                        continue
                    delta = (choices[0].get("delta") or {})
                    text = delta.get("content") or ""
                    if text:
                        content_parts.append(text)
                        on_delta(text)
                    for piece in delta.get("tool_calls") or []:
                        index = int(piece.get("index") or 0)
                        slot = tool_parts.setdefault(index, {
                            "id": "", "type": "function", "function": {"name": "", "arguments": ""},
                        })
                        if piece.get("id"):
                            slot["id"] = piece["id"]
                        fn = piece.get("function") or {}
                        if fn.get("name"):
                            slot["function"]["name"] += fn["name"]
                        if fn.get("arguments"):
                            slot["function"]["arguments"] += fn["arguments"]
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"模型接口返回 {exc.code}: {detail[:300]}") from exc
        message: Dict[str, Any] = {"role": "assistant", "content": "".join(content_parts)}
        if tool_parts:
            message["tool_calls"] = [tool_parts[i] for i in sorted(tool_parts)]
        return message, usage
