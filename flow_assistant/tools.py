"""助手能调用的只读工具。权限不够时在这里返回说明，不把请求发给会改数据的接口。"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import quote

from flow_assistant.compact import compact_graph

_READ_TOOLS = (
    "list_node_types",
    "list_flows",
    "get_flow",
    "get_project_context",
    "validate",
    "dryrun",
)


def tool_specs() -> List[Dict[str, Any]]:
    """OpenAI 兼容的工具定义。"""
    def fn(name: str, description: str, properties: Dict[str, Any], required: List[str]) -> Dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": name,
                "description": description,
                "parameters": {"type": "object", "properties": properties, "required": required},
            },
        }

    return [
        fn("list_node_types", "当前项目可用的功能块、参数和出口。", {"project": {"type": "string"}}, ["project"]),
        fn("list_flows", "当前项目的流程图列表。", {"project": {"type": "string"}}, ["project"]),
        fn("get_flow", "读取一张已保存的流程图，返回压缩后的块和连线。",
           {"project": {"type": "string"}, "flow_id": {"type": "string"}}, ["project", "flow_id"]),
        fn("get_project_context", "点位名、PLC 点名和命令名。不含密钥。",
           {"project": {"type": "string"}}, ["project"]),
        fn("validate", "校验一张图，返回怎么改的错误列表。不写 graph 时校验当前这张图（有提案时是提案预览）。",
           {"project": {"type": "string"}, "flow_id": {"type": "string"}, "graph": {"type": "object"}},
           ["project", "flow_id"]),
        fn("dryrun", "用 mock 演练一张图。不写 graph 时演练当前这张图（有提案时是提案预览）。没有演练权限时会直接拒绝。",
           {"project": {"type": "string"}, "flow_id": {"type": "string"}, "graph": {"type": "object"}},
           ["project", "flow_id"]),
    ]


EDIT_TOOLS = ("ask_user", "propose_changes")


def edit_tool_specs() -> List[Dict[str, Any]]:
    """改图模式多出来的两个工具。"""
    def fn(name: str, description: str, properties: Dict[str, Any], required: List[str]) -> Dict[str, Any]:
        return {"type": "function", "function": {
            "name": name, "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required},
        }}

    option = {
        "type": "object",
        "properties": {
            "value": {"type": "string", "description": "选中后回给你的值，例如数字或点位名。"},
            "label": {"type": "string", "description": "给用户看的选项文字，短一些。"},
            "detail": {"type": "string", "description": "这个选项意味着什么，一句话。"},
            "recommended": {"type": "boolean"},
        },
        "required": ["value", "label"],
    }
    return [
        fn("ask_user",
           "向用户出一道选择题，等用户点选后返回。只用于：图上和项目配置里都查不到、又会影响结果的值或做法。"
           "能从图、项目配置或用户原话里确定的，不要问。最多问 3 道。",
           {
               "question": {"type": "string"},
               "why": {"type": "string", "description": "为什么需要问，一句话。"},
               "options": {"type": "array", "items": option, "description": "2 到 4 个选项，把你推荐的标 recommended。"},
               "allow_other": {"type": "boolean", "description": "是否允许用户自己填写，默认 true。"},
           },
           ["question", "options"]),
        fn("propose_changes",
           "提交修改提案。提案不会写入图，用户在画布上逐条接受并自己保存。检查不过会返回错误原文，按错误修改后重新提交。"
           "ops 每条是 {op, ...}：add_node{id,type,label,params,near?}、remove_node{id}、set_params{id,params}、set_label{id,label}、"
           "connect{source,target,when}、disconnect{id 或 source+target}、set_start{id}。"
           "每个现场数值（点位名、状态值、超时、位姿等）要在该操作的 evidence 里给出出处。",
           {
               "summary": {"type": "string", "description": "一句话说明这份提案做什么。"},
               "ops": {"type": "array", "items": {"type": "object"}},
               "evidence_pool": {
                   "type": "array", "items": {"type": "object"},
                   "description": "可复用的出处，每条有 id；操作里用 {\"use\": id, \"field\": 字段} 引用。",
               },
               "review_items": {
                   "type": "array", "items": {"type": "object"},
                   "description": "你主动想让用户核对的项：{node, field, note}。",
               },
           },
           ["summary", "ops"]),
    ]


class EditorClient:
    """带用户令牌访问编辑器。只实现 GET 和只读 POST。"""

    def __init__(self, base_url: str, token: str = "", opener: Optional[Callable] = None):
        self.base_url = base_url.rstrip("/")
        self.token = token or ""
        self._opener = opener
        self.permissions: List[str] = []
        self.role = ""

    def _request(self, method: str, path: str, body: Optional[Dict[str, Any]] = None, timeout: float = 30) -> Dict[str, Any]:
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if self.token:
            headers["X-Auth-Token"] = self.token
        req = urllib.request.Request(self.base_url + path, data=data, headers=headers, method=method)
        open_fn = self._opener or urllib.request.urlopen
        try:
            with open_fn(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            text = exc.read().decode("utf-8", errors="replace")
            try:
                payload = json.loads(text)
            except json.JSONDecodeError:
                payload = {"success": False, "message": text or str(exc)}
            payload.setdefault("success", False)
            payload["status"] = exc.code
            return payload

    def read_ndjson(self, path: str, body: Dict[str, Any], timeout: float = 20) -> List[Dict[str, Any]]:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json", "Accept": "application/x-ndjson"}
        if self.token:
            headers["X-Auth-Token"] = self.token
        req = urllib.request.Request(self.base_url + path, data=data, headers=headers, method="POST")
        open_fn = self._opener or urllib.request.urlopen
        events: List[Dict[str, Any]] = []
        with open_fn(req, timeout=timeout) as resp:
            for raw in resp:
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
                if events[-1].get("type") == "done" or len(events) > 400:
                    break
        return events

    def refresh_identity(self) -> None:
        info = self._request("GET", "/api/auth/whoami")
        principal = info.get("principal") or {}
        self.role = str(principal.get("role") or "")
        self.permissions = list(principal.get("permissions") or [])

    def allowed(self, perm: str) -> bool:
        return perm in self.permissions


def _clip(text: str, limit: int = 8000) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "\n…（已截断）"


def _slim_types(payload: Dict[str, Any]) -> str:
    types = payload.get("node_types") or {}
    lines = []
    for name, schema in types.items():
        if not isinstance(schema, dict):
            continue
        fields = []
        for field in schema.get("fields") or []:
            if not isinstance(field, dict):
                continue
            fields.append(field.get("name") or "")
        outputs = ",".join(schema.get("outputs") or [])
        lines.append(f"{name} {schema.get('label') or ''} 出口:{outputs} 参数:{','.join(fields)}")
    return _clip("\n".join(lines))


def _point_names(config: Dict[str, Any]) -> List[str]:
    names: List[str] = []
    plc = config.get("plc") if isinstance(config.get("plc"), dict) else {}
    points = plc.get("points") if isinstance(plc, dict) else None
    if isinstance(points, dict):
        names.extend(list(points.keys())[:80])
    devices = config.get("plc_devices") if isinstance(config.get("plc_devices"), dict) else {}
    for device in devices.values():
        if isinstance(device, dict) and isinstance(device.get("points"), dict):
            names.extend(list(device["points"].keys())[:40])
    return names[:120]


def _device_names(config: Dict[str, Any]) -> List[str]:
    devices = config.get("plc_devices") if isinstance(config.get("plc_devices"), dict) else {}
    return [str(k) for k in list(devices.keys())[:40]]


class Checks:
    """给提案流水线用的校验和演练。与模型可调用的 validate、dryrun 走同一组接口。"""

    def __init__(self, client: EditorClient, project: str, flow_id: str):
        self.client, self.project, self.flow_id = client, project, flow_id

    def validate(self, graph: Dict[str, Any]) -> Optional[List[str]]:
        try:
            payload = self.client._request(
                "POST",
                f"/api/projects/{quote(self.project)}/flows/{quote(self.flow_id or 'tmp')}/validate",
                {"graph": graph},
            )
        except Exception:  # noqa: BLE001
            return None
        if "errors" not in payload:
            return None
        out = []
        for item in payload.get("errors") or []:
            out.append(item if isinstance(item, str) else json.dumps(item, ensure_ascii=False, sort_keys=True))
        return out

    def can_dryrun(self) -> bool:
        return self.client.allowed("dryrun")

    def dryrun(self, graph: Dict[str, Any]) -> Optional[Dict[str, str]]:
        """返回 {outcome: success|timeout|failed, message}；拿不到有效结果返回 None。

        演练一个块都没跑起来（trace 为空），说明是环境问题，例如 mock 端口还没释放，
        与提案无关。先等一下重试一次，仍然如此就当作没有结果，不拿它去拦提案。
        """
        for attempt in range(2):
            try:
                events = self.client.read_ndjson(
                    f"/api/projects/{quote(self.project)}/flows/{quote(self.flow_id or 'tmp')}/dryrun",
                    {"graph": graph, "timeout": 20},
                    timeout=25,
                )
            except Exception:  # noqa: BLE001
                return None
            done = next((e.get("dryrun") for e in reversed(events) if e.get("type") == "done"), None)
            if not isinstance(done, dict):
                return None
            if not done.get("trace") and not done.get("success"):
                if attempt == 0:
                    time.sleep(2.0)
                    continue
                return None
            if done.get("status") == "timeout" or not done.get("finished", True):
                outcome = "timeout"
            elif done.get("success"):
                outcome = "success"
            else:
                outcome = "failed"
            return {"outcome": outcome, "message": str(done.get("message") or "")}
        return None


class ToolBox:
    def __init__(self, client: EditorClient, session: Any = None):
        self.client = client
        self.session = session
        self.refused: List[str] = []     # 模型试图调用、但本回合没有开放的工具
        self.checks = Checks(
            client,
            getattr(session, "project", "") if session else "",
            getattr(session, "flow_id", "") if session else "",
        )

    # ---- 按模式给出的配置 -----------------------------------------------
    @property
    def edit(self) -> bool:
        return bool(self.session is not None and getattr(self.session, "edit", False))

    @property
    def max_rounds(self) -> int:
        return 12 if self.edit else 6

    @property
    def forced_tier(self) -> str:
        return str(getattr(self.session, "forced_tier", "") or "") if self.edit else ""

    def specs(self) -> List[Dict[str, Any]]:
        return tool_specs() + (edit_tool_specs() if self.edit else [])

    def _graph_arg(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        given = arguments.get("graph")
        if isinstance(given, dict) and given.get("nodes") is not None:
            return given
        if self.session is not None:
            return self.session.working_graph
        return {}

    def call(self, name: str, arguments: Dict[str, Any]) -> str:
        if name in EDIT_TOOLS:
            if not self.edit:
                self.refused.append(name)
                return "当前没有开放改图。请只解释，不要提出修改提案。"
            if name == "ask_user":
                return self.session.ask(arguments)
            from flow_assistant.proposals import build_proposal
            return _clip(json.dumps(build_proposal(self.session, self, arguments), ensure_ascii=False), 4000)
        if name not in _READ_TOOLS:
            self.refused.append(name)
            return f"工具 {name} 在这一阶段不能用。只能解释图、解释功能块、诊断校验或演练。"
        project = str(arguments.get("project") or getattr(self.session, "project", "") or "")
        if name == "dryrun" and not self.client.allowed("dryrun"):
            return "当前身份没有演练权限。请只根据用户已经贴出的报错说明原因，不要重新跑演练。"
        flow_default = str(getattr(self.session, "flow_id", "") or "")
        try:
            if name == "list_node_types":
                return _slim_types(self.client._request("GET", f"/api/projects/{quote(project)}/node-types"))
            if name == "list_flows":
                payload = self.client._request("GET", f"/api/projects/{quote(project)}/flows")
                flows = payload.get("flows") or []
                return _clip(json.dumps(flows, ensure_ascii=False))
            if name == "get_flow":
                flow_id = str(arguments.get("flow_id") or flow_default)
                payload = self.client._request("GET", f"/api/projects/{quote(project)}/flows/{quote(flow_id)}")
                if not payload.get("success", True) and payload.get("message"):
                    return str(payload.get("message"))
                graph = payload.get("graph") or {}
                if self.session is not None:
                    self.session.ledger.record_graph(graph)
                return compact_graph(graph)
            if name == "get_project_context":
                poses = self.client._request("GET", f"/api/projects/{quote(project)}/poses")
                config = self.client._request("GET", f"/api/projects/{quote(project)}/robot-config")
                pose_names = sorted((poses.get("poses") or {}).keys())
                cfg = config.get("config") if isinstance(config.get("config"), dict) else config
                cfg = cfg if isinstance(cfg, dict) else {}
                text = {
                    "poses": pose_names[:200],
                    "plc_points": _point_names(cfg),
                    "plc_devices": _device_names(cfg),
                }
                if self.session is not None:
                    self.session.ledger.record_context(text)
                return _clip(json.dumps(text, ensure_ascii=False))
            if name == "validate":
                payload = self.client._request(
                    "POST",
                    f"/api/projects/{quote(project)}/flows/{quote(str(arguments.get('flow_id') or flow_default or 'tmp'))}/validate",
                    {"graph": self._graph_arg(arguments)},
                )
                return _clip(json.dumps(
                    {"success": payload.get("success"), "errors": payload.get("errors"), "message": payload.get("message")},
                    ensure_ascii=False,
                ))
            if name == "dryrun":
                flow_id = quote(str(arguments.get("flow_id") or flow_default or "tmp"))
                events = self.client.read_ndjson(
                    f"/api/projects/{quote(project)}/flows/{flow_id}/dryrun",
                    {"graph": self._graph_arg(arguments), "timeout": 20},
                    timeout=25,
                )
                done = next((item.get("dryrun") for item in reversed(events) if item.get("type") == "done"), None)
                if not isinstance(done, dict):
                    return "演练没有返回结果。请让用户在编辑器里再点一次演练，把结束时的那一行发过来。"
                return _clip(json.dumps(
                    {"status": done.get("status"), "message": done.get("message"), "success": done.get("success")},
                    ensure_ascii=False,
                ))
        except Exception as exc:  # noqa: BLE001
            return f"读取编辑器失败: {exc}"
        return f"未知工具 {name}"
