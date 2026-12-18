"""流程图助手的配置。只读仓库里的固定文件，不看 /config，也不把密钥交给浏览器。"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, Optional

_REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = _REPO_ROOT / "infrastructure" / "assistant_config.json"

_DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "base_url": "",
    "api_key_env": "FLOW_ASSISTANT_API_KEY",
    "model": "",
    "runtime": "minimal",
    "provider": "openai",
    "max_context_tokens": 64000,
    "request_timeout_seconds": 120,
    "daily_token_budget": 2000000,
    "listen_host": "127.0.0.1",
    "listen_port": 8100,
    "editor_base_url": "http://127.0.0.1:8099",
    # 改图回合：固定用 routing 里的哪一档（simple/normal/hard），不再先判断难度；没开分流时用主模型。
    "edit_tier": "normal",
    "edit_turn_timeout_seconds": 900,
    "ask_timeout_seconds": 600,
}


def normalize_provider(value: str) -> str:
    name = str(value or "openai").strip().lower()
    if name in ("anthropic", "claude"):
        return "anthropic"
    if name in ("ark", "volcengine", "volces", "doubao"):
        return "ark"
    return "openai"


def resolve_endpoint(parent: Dict[str, Any], spec: Any, fallback_model: str) -> Dict[str, Any]:
    """一档模型。没写的地址和密钥沿用上一层，只写 model 就表示换模型、不换接口。"""
    endpoint = {
        "provider": parent.get("provider") or "openai",
        "base_url": str(parent.get("base_url") or "").rstrip("/"),
        "api_key_env": str(parent.get("api_key_env") or ""),
        "api_key": str(parent.get("api_key") or ""),
        "model": fallback_model or str(parent.get("model") or ""),
    }
    if isinstance(spec, str) and spec.strip():
        endpoint["model"] = spec.strip()
    elif isinstance(spec, dict):
        if spec.get("provider"):
            endpoint["provider"] = spec.get("provider")
        if spec.get("base_url"):
            endpoint["base_url"] = str(spec.get("base_url") or "").rstrip("/")
        if spec.get("api_key_env"):
            endpoint["api_key_env"] = str(spec.get("api_key_env") or "")
            if "api_key" not in spec:
                endpoint["api_key"] = ""
        if spec.get("api_key"):
            endpoint["api_key"] = str(spec.get("api_key") or "")
        if spec.get("model"):
            endpoint["model"] = str(spec.get("model") or "")
    endpoint["provider"] = normalize_provider(str(endpoint.get("provider") or "openai"))
    if endpoint["provider"] == "anthropic" and not endpoint["base_url"]:
        endpoint["base_url"] = "https://api.anthropic.com"
    if endpoint["provider"] == "ark" and not endpoint["base_url"]:
        endpoint["base_url"] = "https://ark.cn-beijing.volces.com/api/v3"
    return endpoint


def normalize_routing(routing: Any, parent: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(routing, dict) or not routing.get("enabled"):
        return {"enabled": False}
    out: Dict[str, Any] = {"enabled": True}
    for name in ("router", "simple", "normal", "hard"):
        spec = routing.get(name)
        if spec is None:
            spec = routing.get(f"{name}_model")
        fallback = str(parent.get("model") or "")
        out[name] = resolve_endpoint(parent, spec, fallback)
    return out


def routing_config(cfg: Dict[str, Any], raw: Any) -> Dict[str, Any]:
    """分流对所有提供方可用。Claude 没写 routing 时仍按 Haiku / Sonnet / Opus 打开。"""
    provider = cfg.get("provider") or "openai"
    parent = {
        "provider": provider,
        "base_url": cfg.get("base_url") or "",
        "api_key_env": cfg.get("api_key_env") or "",
        "api_key": cfg.get("api_key") or "",
        "model": cfg.get("model") or "",
    }
    if not isinstance(raw, dict):
        if provider != "anthropic":
            return {"enabled": False}
        raw = {}
    elif "enabled" in raw and not raw.get("enabled"):
        return {"enabled": False}
    elif not raw.get("enabled") and provider != "anthropic":
        return {"enabled": False}
    raw = dict(raw)
    raw["enabled"] = True
    if provider == "anthropic":
        raw.setdefault("router_model", "claude-haiku-5-5")
        raw.setdefault("simple_model", "claude-haiku-5-5")
        raw.setdefault("normal_model", parent["model"] or "claude-sonnet-5-5")
        raw.setdefault("hard_model", "claude-opus-5-5")
    return normalize_routing(raw, parent)


def load_assistant_config(path: Path | None = None) -> Dict[str, Any]:
    """读助手配置。文件不存在就当作没启用。"""
    target = Path(path) if path is not None else CONFIG_PATH
    cfg = dict(_DEFAULTS)
    raw: Dict[str, Any] = {}
    if target.is_file():
        try:
            loaded = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            loaded = {}
        if isinstance(loaded, dict):
            raw = loaded
            cfg.update({k: raw[k] for k in _DEFAULTS if k in raw})
            if "api_key" in raw:
                cfg["api_key"] = raw.get("api_key") or ""
    cfg["enabled"] = bool(cfg.get("enabled"))
    cfg["runtime"] = str(cfg.get("runtime") or "minimal")
    cfg["provider"] = normalize_provider(str(cfg.get("provider") or "openai"))
    cfg["routing"] = routing_config(cfg, raw.get("routing"))
    return cfg


def api_key_from(cfg: Dict[str, Any]) -> str:
    env_name = str(cfg.get("api_key_env") or "")
    if env_name:
        from_env = os.environ.get(env_name, "")
        if from_env:
            return from_env
    return str(cfg.get("api_key") or "")


_RUNTIMES = ("minimal", "agents_sdk", "pydantic_ai")
_EDIT_TIERS = ("simple", "normal", "hard")
_ROUTING_SLOTS = ("router", "simple", "normal", "hard")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def read_raw_config(path: Optional[Path] = None) -> Dict[str, Any]:
    """配置文件原文。界面保存时在这份上改，避免把没在界面上的字段抹掉。"""
    target = Path(path) if path is not None else CONFIG_PATH
    if not target.is_file():
        return {}
    try:
        loaded = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _slot_model(routing: Dict[str, Any], name: str) -> str:
    spec = routing.get(name)
    if isinstance(spec, str):
        return spec.strip()
    if isinstance(spec, dict):
        return str(spec.get("model") or "").strip()
    legacy = routing.get(f"{name}_model")
    return str(legacy or "").strip() if isinstance(legacy, str) else ""


def settings_for_editor(path: Optional[Path] = None) -> Dict[str, Any]:
    """给配置窗口的内容。不含密钥本身，只说明密钥从哪来。"""
    raw = read_raw_config(path)
    cfg = load_assistant_config(path)
    routing = raw.get("routing") if isinstance(raw.get("routing"), dict) else {}
    env_name = str(cfg.get("api_key_env") or "")
    saved = bool(str(raw.get("api_key") or "").strip())
    # 密钥是否来自环境变量，要看助手进程，不看编辑器进程。窗口只报告文件里有没有。
    source = "file" if saved else "none"
    return {
        "success": True,
        "enabled": bool(cfg.get("enabled")),
        "provider": cfg.get("provider") or "openai",
        "base_url": str(raw.get("base_url") or ""),
        "model": str(raw.get("model") or ""),
        "api_key_env": env_name,
        "api_key_saved": saved,
        "key_source": source,
        "runtime": cfg.get("runtime") or "minimal",
        "routing_enabled": bool(routing.get("enabled")),
        "routing_models": {name: _slot_model(routing, name) for name in _ROUTING_SLOTS},
        "request_timeout_seconds": int(cfg.get("request_timeout_seconds") or 120),
        "edit_tier": str(raw.get("edit_tier") or _DEFAULTS["edit_tier"]),
        "edit_turn_timeout_seconds": int(cfg.get("edit_turn_timeout_seconds") or 900),
        "ask_timeout_seconds": int(cfg.get("ask_timeout_seconds") or 600),
    }


def _bounded_int(body: Dict[str, Any], raw: Dict[str, Any], name: str, default: int, low: int, high: int) -> int:
    value = body.get(name, raw.get(name, default))
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} 要填整数")
    if number < low or number > high:
        raise ValueError(f"{name} 要在 {low} 到 {high} 之间")
    return number


def _write_raw_config(target: Path, raw: Dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, (target.stat().st_mode & 0o777) if target.exists() else 0o600)
    os.replace(tmp, target)


def apply_editor_settings(body: Dict[str, Any], path: Optional[Path] = None) -> Dict[str, Any]:
    """把配置窗口的内容写进配置文件，返回写完后的窗口内容（仍然不含密钥）。"""
    if not isinstance(body, dict):
        raise ValueError("请求格式不对。")
    target = Path(path) if path is not None else CONFIG_PATH
    raw = read_raw_config(target)

    provider = normalize_provider(str(body.get("provider") or raw.get("provider") or "openai"))
    runtime = str(body.get("runtime") or raw.get("runtime") or "minimal").strip()
    if runtime not in _RUNTIMES:
        raise ValueError("运行时只能是 minimal、agents_sdk、pydantic_ai。")
    tier = str(body.get("edit_tier") or raw.get("edit_tier") or "normal").strip()
    if tier not in _EDIT_TIERS:
        raise ValueError("改图档位只能是 simple、normal、hard。")
    base_url = str(body.get("base_url") if "base_url" in body else raw.get("base_url") or "").strip().rstrip("/")
    if base_url and not base_url.startswith(("http://", "https://")):
        raise ValueError("接口地址要以 http:// 或 https:// 开头。")
    model = str(body.get("model") if "model" in body else raw.get("model") or "").strip()
    if len(model) > 200:
        raise ValueError("模型名过长。")
    env_name = str(body.get("api_key_env") if "api_key_env" in body else raw.get("api_key_env") or "").strip()
    if env_name and not _ENV_NAME.fullmatch(env_name):
        raise ValueError("密钥环境变量名只能包含字母、数字和下划线。")

    raw["enabled"] = bool(body.get("enabled")) if "enabled" in body else bool(raw.get("enabled"))
    raw["provider"] = provider
    raw["base_url"] = base_url
    raw["model"] = model
    raw["api_key_env"] = env_name or "ARK_API_KEY"
    raw["runtime"] = runtime
    raw["request_timeout_seconds"] = _bounded_int(body, raw, "request_timeout_seconds", 120, 10, 600)
    raw["edit_tier"] = tier
    raw["edit_turn_timeout_seconds"] = _bounded_int(body, raw, "edit_turn_timeout_seconds", 900, 60, 3600)
    raw["ask_timeout_seconds"] = _bounded_int(body, raw, "ask_timeout_seconds", 600, 30, 3600)

    routing = dict(raw.get("routing") if isinstance(raw.get("routing"), dict) else {})
    if "routing_enabled" in body:
        routing["enabled"] = bool(body.get("routing_enabled"))
    models = body.get("routing_models") if isinstance(body.get("routing_models"), dict) else {}
    for name in _ROUTING_SLOTS:
        if name not in models and f"{name}_model" not in routing:
            continue
        text = str(models.get(name) or "").strip()
        if len(text) > 200:
            raise ValueError("接入点编号过长。")
        current = routing.get(name)
        if isinstance(current, dict):
            slot = dict(current)
            if text:
                slot["model"] = text
            else:
                slot.pop("model", None)
            routing[name] = slot
        elif text:
            routing[name] = {"model": text}
        else:
            routing.pop(name, None)
        routing.pop(f"{name}_model", None)
    raw["routing"] = routing

    key = body.get("api_key")
    if isinstance(key, str) and key.strip():
        key = key.strip()
        if len(key) > 500 or "\n" in key or "\r" in key:
            raise ValueError("密钥格式不对。")
        raw["api_key"] = key
    elif body.get("clear_api_key"):
        raw.pop("api_key", None)
    _write_raw_config(target, raw)
    return settings_for_editor(target)


def public_status(cfg: Dict[str, Any], reachable: bool) -> Dict[str, Any]:
    """给浏览器的状态。不含密钥，也不含接口地址。"""
    return {
        "success": True,
        "enabled": bool(cfg.get("enabled")),
        "reachable": bool(reachable) if cfg.get("enabled") else False,
        "runtime": cfg.get("runtime") or "minimal",
        "provider": cfg.get("provider") or "openai",
        "model": cfg.get("model") or "",
        "routing": bool((cfg.get("routing") or {}).get("enabled")),
        "edit_supported": True,
        "cloud_notice": (
            "使用云端模型时，当前流程图和功能块说明会发给模型服务商。"
            "需要留在内网时，把 base_url 改成内网的 OpenAI 兼容接口。"
        ),
    }
