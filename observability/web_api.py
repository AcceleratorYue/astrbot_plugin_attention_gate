"""v0.10.0 Phase 4 / v0.11.0：WebUI 后端 API。

主程序在插件激活时调用 :func:`register_web_apis` 注册 trace 读取路由，
以及判断模型状态/保存/测试路由；页面 ``views/attention-gate/index.html``
通过 AstrBot bridge SDK 调用。

约定：

- route 前缀带插件名：``/{plugin_name}/webui/...``；
- handler 只负责读取 query 与包装 ``json_response``，业务逻辑放在
  ``build_*`` 纯函数里，便于在没有 AstrBot 的环境做单元测试；
- SQLite 读取统一通过 ``asyncio.to_thread`` 执行，不阻塞事件循环；
- 任何异常都收敛成 ``{"ok": False, "error": ...}``，不向 AstrBot 抛出；
- 导出接口脱敏：删除正文原文，只保留 hash / len，不生成 zip。

路由列表::

    /{plugin_name}/webui/status   GET  （无 query）
    /{plugin_name}/webui/stats    GET  （window=1h|24h|7d）
    /{plugin_name}/webui/traces   GET  （limit / group / action / since）
    /{plugin_name}/webui/trace    GET  （trace_id）
    /{plugin_name}/webui/export   GET  （days=3）
    /{plugin_name}/webui/decision GET/POST（读取状态；POST 保存 backend/provider_id）
    /{plugin_name}/webui/decision-test POST（判断模型连通性测试）
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
import math
import re
import time
from typing import Any, Callable

try:  # pragma: no cover - 有 AstrBot 运行时一定可用
    from astrbot.api.web import json_response as _astrbot_json_response
    from astrbot.api.web import request as _astrbot_request
except ImportError:  # 独立运行单元测试时的降级路径
    _astrbot_json_response = None
    _astrbot_request = None

_LOGGER = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

WINDOW_CHOICES = ("1h", "24h", "7d")
DEFAULT_WINDOW = "24h"
WINDOW_SECONDS = {
    "1h": 3600.0,
    "24h": 86400.0,
    "7d": 604800.0,
}

DEFAULT_TRACES_LIMIT = 50
MAX_TRACES_LIMIT = 200
DEFAULT_EXPORT_DAYS = 3
MAX_EXPORT_DAYS = 30
MAX_EXPORT_TRACES = 500

#: status 里 recent_count 使用的窗口：近 1 小时。
RECENT_WINDOW_SECONDS = 3600.0

#: 列表 content_preview 的正文字数上限。
CONTENT_PREVIEW_CHARS = 60

#: trace 存储中的正文字段，导出时一律脱敏。
_TEXT_FIELDS = frozenset({"content", "text", "prompt", "completion_text"})

_TRUE_TEXT = frozenset({"1", "true", "yes", "on", "是", "开", "enabled"})
_FALSE_TEXT = frozenset({"0", "false", "no", "off", "否", "关", "disabled"})

_SINCE_UNITS = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0, "w": 604800.0}
_SINCE_RE = re.compile(r"^(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>[smhdw])$")

_ROUTE_SUFFIXES = (
    "webui/status",
    "webui/stats",
    "webui/traces",
    "webui/trace",
    "webui/export",
    "webui/decision",
    "webui/decision-test",
)

#: 判断模型后端可选项。
DECISION_BACKENDS = ("auto", "astrbot", "legacy")


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------


def _safe_call(
    func: Callable[..., Any] | None,
    default: Any = None,
    *args: Any,
    **kwargs: Any,
) -> Any:
    """调用任意回调；任何异常都返回 ``default``。"""
    if not callable(func):
        return default
    try:
        return func(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001 - 只读接口不允许把异常抛出去
        _LOGGER.debug("web_api 回调 %s 失败: %s", getattr(func, "__name__", func), exc)
        return default


def _as_text(value: Any, default: str = "") -> str:
    if value is None:
        return default
    if isinstance(value, str):
        return value
    try:
        return str(value)
    except Exception:  # noqa: BLE001
        return default


def _opt_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(result):
        return None
    return result


def _opt_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(result):
        return None
    try:
        return int(result)
    except (OverflowError, ValueError):
        return None


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    text = _as_text(value).strip().lower()
    if not text:
        return default
    if text in _TRUE_TEXT:
        return True
    if text in _FALSE_TEXT:
        return False
    return default


def _content_hash(text: str) -> str:
    """与 TraceStore 相同的正文哈希（sha256 前 16 位）。"""
    data = text.encode("utf-8", "surrogatepass")
    return hashlib.sha256(data).hexdigest()[:16]


def format_ts(ts: Any) -> str:
    """把 unix 时间戳格式化为本地时间文本；非法值返回空串。"""
    value = _opt_float(ts)
    if value is None:
        return ""
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(value))
    except (OverflowError, OSError, ValueError):
        return ""


def _json_safe(value: Any, _depth: int = 0) -> Any:
    """把任意对象收敛成可 JSON 序列化的形状。"""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if _depth >= 4:
        return _as_text(value)[:200]
    if isinstance(value, dict):
        items = list(value.items())[:50]
        return {_as_text(key): _json_safe(item, _depth + 1) for key, item in items}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_json_safe(item, _depth + 1) for item in list(value)[:100]]
    return _as_text(value)[:200]


# ---------------------------------------------------------------------------
# query 解析（纯函数，便于单元测试）
# ---------------------------------------------------------------------------


def normalize_window(window: Any) -> str:
    """把 window 参数归一化为 ``1h`` / ``24h`` / ``7d``，非法值回落 24h。"""
    text = _as_text(window).strip().lower()
    if text in WINDOW_SECONDS:
        return text
    return DEFAULT_WINDOW


def window_seconds(window: Any) -> float:
    return WINDOW_SECONDS[normalize_window(window)]


def parse_limit(raw: Any, default: int = DEFAULT_TRACES_LIMIT) -> int:
    """解析 limit：非正数/非法值回落默认值，上限 ``MAX_TRACES_LIMIT``。"""
    value = _opt_int(raw)
    if value is None or value <= 0:
        return default
    return min(value, MAX_TRACES_LIMIT)


def parse_days(raw: Any, default: int = DEFAULT_EXPORT_DAYS) -> int:
    """解析导出天数：限制在 1..MAX_EXPORT_DAYS。"""
    value = _opt_int(raw)
    if value is None or value <= 0:
        return default
    return max(1, min(value, MAX_EXPORT_DAYS))


def parse_since(raw: Any, now: Any = None) -> float:
    """解析 since 参数。

    支持 unix 时间戳（数字）与相对时长（``90s`` / ``30m`` / ``1h`` /
    ``2d`` / ``1w``）。无法解析时返回 ``0.0``（等价于不过滤）。
    """
    text = _as_text(raw).strip().lower()
    if not text:
        return 0.0
    direct = _opt_float(text)
    if direct is not None:
        return max(0.0, direct)
    matched = _SINCE_RE.match(text)
    if matched is None:
        return 0.0
    seconds = float(matched.group("value")) * _SINCE_UNITS[matched.group("unit")]
    base = _opt_float(now)
    if base is None:
        base = time.time()
    return max(0.0, base - seconds)


def _config_value(config_getter: Any, key: str, default: Any) -> Any:
    """兼容 ``(key, default)`` 与单参 ``(key)`` 两种 config getter。"""
    if not callable(config_getter):
        return default
    try:
        value = config_getter(key, default)
    except TypeError:
        value = _safe_call(config_getter, default, key)
    except Exception:  # noqa: BLE001
        return default
    return default if value is None else value


# ---------------------------------------------------------------------------
# 载荷构造（纯函数，handler 只做 IO 与包装）
# ---------------------------------------------------------------------------


def _empty_stats() -> dict[str, Any]:
    """与 TraceStore.stats 空结果的形状保持一致。"""
    return {
        "total": 0,
        "by_action": {},
        "by_mode": {},
        "send_ok": 0,
        "send_failed": 0,
        "avg_score": None,
    }


def build_status(
    store: Any = None,
    *,
    version: str = "",
    mode: str = "",
    config_getter: Any = None,
    stats_getter: Any = None,
    now: Any = None,
) -> dict[str, Any]:
    """构造 ``webui/status`` 载荷。"""
    current = _opt_float(now)
    if current is None:
        current = time.time()

    trace_enabled = bool(store is not None and getattr(store, "enabled", True))
    recent_count = 0
    if store is not None:
        recent = _safe_call(store.stats, None, window_seconds=RECENT_WINDOW_SECONDS)
        if isinstance(recent, dict):
            recent_count = max(0, _opt_int(recent.get("total")) or 0)

    payload: dict[str, Any] = {
        "ok": True,
        "version": _as_text(version),
        "mode": _as_text(mode),
        "trace_enabled": trace_enabled,
        "store_available": store is not None,
        "now": current,
        "now_text": format_ts(current),
        "recent_count": recent_count,
        "config": {
            "precheck_enable": _as_bool(
                _config_value(config_getter, "precheck_enable", True), True
            ),
            "vision_enable": _as_bool(
                _config_value(config_getter, "vision_enable", False), False
            ),
            "decision_policy": _as_text(
                _config_value(config_getter, "decision_policy", "balanced"),
                "balanced",
            ),
        },
    }
    runtime = _safe_call(stats_getter, None)
    if runtime is not None:
        payload["runtime"] = _json_safe(runtime)
    return payload


def build_stats(store: Any = None, *, window: Any = DEFAULT_WINDOW) -> dict[str, Any]:
    """构造 ``webui/stats`` 载荷：透传 TraceStore.stats 并加 ok/window。"""
    name = normalize_window(window)
    seconds = WINDOW_SECONDS[name]
    if store is None:
        payload = _empty_stats()
        payload.update({"ok": False, "window": name, "error": "trace 存储不可用"})
        return payload
    stats = _safe_call(store.stats, None, window_seconds=seconds)
    if not isinstance(stats, dict):
        stats = _empty_stats()
    payload = dict(stats)
    payload["ok"] = True
    payload["window"] = name
    return payload


def content_preview(trace: dict[str, Any], limit: int = CONTENT_PREVIEW_CHARS) -> str:
    """返回正文预览；没有正文时给 ``content_hash`` 前缀。"""
    content = trace.get("content")
    if isinstance(content, str):
        text = " ".join(content.split())
        if text:
            return text[:limit] + ("…" if len(text) > limit else "")
    raw_hash = _as_text(trace.get("content_hash")).strip()
    if raw_hash:
        return "hash:" + raw_hash[:8]
    return ""


def _event_count(store: Any, trace: dict[str, Any], trace_id: str) -> int:
    """优先用行内 event_count；否则回退到 get_trace 数 events。"""
    inline = _opt_int(trace.get("event_count"))
    if inline is not None and inline >= 0:
        return inline
    if store is None or not trace_id:
        return 0
    detail = _safe_call(store.get_trace, None, trace_id=trace_id)
    if not isinstance(detail, dict):
        return 0
    events = detail.get("events")
    return len(events) if isinstance(events, list) else 0


def summarize_trace(
    trace: Any,
    *,
    store: Any = None,
    preview_chars: int = CONTENT_PREVIEW_CHARS,
) -> dict[str, Any]:
    """把一条 trace 行压缩成列表用的摘要（不返回完整 events）。"""
    row: dict[str, Any] = trace if isinstance(trace, dict) else {}
    trace_id = _as_text(row.get("trace_id")).strip()
    ts = _opt_float(row.get("ts"))
    return {
        "trace_id": trace_id,
        "ts": ts,
        "time": format_ts(ts),
        "mode": _as_text(row.get("mode")),
        "group_id": _as_text(row.get("group_id")),
        "kind": _as_text(row.get("kind")),
        "action": _as_text(row.get("action")),
        "score": _opt_float(row.get("score")),
        "reason": _as_text(row.get("reason")),
        "content_preview": content_preview(row, preview_chars),
        "content_hash": _as_text(row.get("content_hash")),
        "content_len": _opt_int(row.get("content_len")),
        "event_count": _event_count(store, row, trace_id),
        "send_ok": row.get("send_ok"),
    }


def build_traces(
    store: Any = None,
    *,
    limit: Any = DEFAULT_TRACES_LIMIT,
    group: Any = "",
    action: Any = "",
    since: Any = "",
    now: Any = None,
) -> dict[str, Any]:
    """构造 ``webui/traces`` 载荷。"""
    limit_value = parse_limit(limit)
    since_value = parse_since(since, now)
    group_text = _as_text(group).strip()
    action_text = _as_text(action).strip()
    if store is None:
        return {
            "ok": False,
            "error": "trace 存储不可用",
            "traces": [],
            "count": 0,
            "limit": limit_value,
            "since": since_value,
        }
    rows = _safe_call(
        store.list_traces,
        None,
        limit=limit_value,
        group_id=group_text,
        action=action_text,
        since=since_value,
    )
    if not isinstance(rows, list):
        rows = []
    traces = [
        summarize_trace(row, store=store) for row in rows if isinstance(row, dict)
    ]
    return {
        "ok": True,
        "traces": traces,
        "count": len(traces),
        "limit": limit_value,
        "since": since_value,
    }


def build_trace(store: Any = None, trace_id: Any = "") -> dict[str, Any]:
    """构造 ``webui/trace`` 载荷：get_trace 结果 + ok。"""
    tid = _as_text(trace_id).strip()
    if not tid:
        return {"ok": False, "error": "缺少 trace_id 参数"}
    if store is None:
        return {"ok": False, "error": "trace 存储不可用", "trace_id": tid}
    trace = _safe_call(store.get_trace, None, trace_id=tid)
    if not isinstance(trace, dict) or not trace:
        return {"ok": False, "error": "没找到该 trace", "trace_id": tid}
    payload = dict(trace)
    events = payload.get("events")
    payload["events"] = events if isinstance(events, list) else []
    payload["trace_id"] = _as_text(payload.get("trace_id")).strip() or tid
    payload["ok"] = True
    return payload


def redact_text_fields(value: Any, _depth: int = 0) -> Any:
    """递归删除正文字段，必要时补 content_hash / content_len。"""
    if _depth > 8:
        return _as_text(value)[:200]
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        texts: list[str] = []
        for key, item in value.items():
            name = _as_text(key)
            if name in _TEXT_FIELDS:
                if isinstance(item, str):
                    texts.append(item)
                continue
            result[name] = redact_text_fields(item, _depth + 1)
        if texts:
            joined = "\n".join(texts)
            result.setdefault("content_hash", _content_hash(joined))
            result.setdefault("content_len", len(joined))
        return result
    if isinstance(value, (list, tuple)):
        return [redact_text_fields(item, _depth + 1) for item in value]
    return value


def build_export(
    store: Any = None,
    *,
    days: Any = DEFAULT_EXPORT_DAYS,
    now: Any = None,
) -> dict[str, Any]:
    """构造 ``webui/export`` 脱敏 JSON 包（最多 500 条，不含正文原文）。"""
    days_value = parse_days(days)
    current = _opt_float(now)
    if current is None:
        current = time.time()
    exported_at = format_ts(current)
    base: dict[str, Any] = {
        "exported_at": exported_at,
        "exported_ts": current,
        "days": days_value,
    }
    if store is None:
        payload = dict(base)
        payload.update(
            {"ok": False, "error": "trace 存储不可用", "traces": [], "count": 0}
        )
        return payload
    since = max(0.0, current - days_value * 86400.0)
    rows = _safe_call(
        store.list_traces,
        None,
        limit=MAX_EXPORT_TRACES,
        group_id="",
        action="",
        since=since,
    )
    if not isinstance(rows, list):
        rows = []
    traces = [redact_text_fields(row) for row in rows if isinstance(row, dict)]
    payload = dict(base)
    payload.update({"ok": True, "traces": traces, "count": len(traces)})
    return payload


# ---------------------------------------------------------------------------
# handler 与注册
# ---------------------------------------------------------------------------


def _query_value(key: str, default: str = "") -> str:
    """安全读取当前插件请求的 query 参数（无请求上下文时返回默认值）。"""
    proxy = _astrbot_request
    if proxy is None:
        return default
    try:
        value = proxy.query.get(key, default)
    except Exception:  # noqa: BLE001 - 无请求上下文/代理不可用
        return default
    if value is None:
        return default
    return _as_text(value, default)


def _respond(payload: Any) -> Any:
    """包装 ``json_response``；序列化异常时退化为错误载荷。"""
    if _astrbot_json_response is None:
        return payload
    try:
        return _astrbot_json_response(payload)
    except Exception as exc:  # noqa: BLE001
        _LOGGER.debug("web_api 响应序列化失败: %s", exc)
        fallback = {"ok": False, "error": "响应序列化失败"}
        try:
            return _astrbot_json_response(fallback)
        except Exception:  # noqa: BLE001
            return fallback


def normalize_decision_backend(value: Any, default: str = "auto") -> str:
    """归一化判断模型后端；未知值回退到默认值。"""

    text = _as_text(value, default).strip().lower()
    return text if text in DECISION_BACKENDS else default


def build_decision_payload(decision_getter: Callable[[], Any] | None) -> dict[str, Any]:
    """读取判断模型状态并包装成 WebUI 载荷。"""

    data = _safe_call(decision_getter, None)
    if not isinstance(data, dict):
        return {"ok": False, "error": "判断模型状态不可用"}
    payload = {"ok": True}
    payload.update(data)
    return payload


def _failure(action: str, exc: Any) -> dict[str, Any]:
    detail = _as_text(exc).strip()
    message = action if not detail else f"{action}：{detail}"
    return {"ok": False, "error": message[:300]}


def register_web_apis(
    context: Any,
    *,
    plugin_name: str,
    version: str,
    store_getter: Callable[[], Any],
    mode_getter: Callable[[], str] | None = None,
    config_getter: Callable[[str, Any], Any] | None = None,
    stats_getter: Callable[[], Any] | None = None,
    decision_getter: Callable[[], Any] | None = None,
    decision_setter: Callable[[dict[str, Any]], Any] | None = None,
    decision_tester: Callable[[], Any] | None = None,
) -> int:
    """注册 WebUI 只读路由，返回成功注册的路由数。

    Args:
        context: AstrBot ``Context``，需提供 ``register_web_api``。
        plugin_name: 插件名，用于路由前缀。
        version: 插件版本号，供 status 展示。
        store_getter: ``callable() -> TraceStore | None``。
        mode_getter: ``callable() -> str``，运行模式（off/shadow/enforce）。
        config_getter: ``callable(key, default)``，读取插件配置。
        stats_getter: ``callable() -> dict``，可选运行统计。
        decision_getter: ``callable() -> dict``，判断模型状态（后端/Provider 列表/默认项）。
        decision_setter: ``callable(payload) -> dict``，保存判断模型配置；可为协程。
        decision_tester: ``callable() -> dict``，判断模型连通性测试；可为协程。

    Returns:
        成功注册的路由数量（最多 7）。
    """
    base = "/" + _as_text(plugin_name).strip().strip("/")
    if base == "/":
        _LOGGER.warning("web_api 注册失败：plugin_name 为空")
        return 0
    if not callable(getattr(context, "register_web_api", None)):
        _LOGGER.warning("web_api 注册失败：context 不支持 register_web_api")
        return 0

    def _resolve_store() -> Any:
        return _safe_call(store_getter, None)

    def _status_job() -> dict[str, Any]:
        return build_status(
            _resolve_store(),
            version=version,
            mode=_as_text(_safe_call(mode_getter, "")),
            config_getter=config_getter,
            stats_getter=stats_getter,
        )

    def _stats_job(window: Any) -> dict[str, Any]:
        return build_stats(_resolve_store(), window=window)

    def _traces_job(limit: Any, group: Any, action: Any, since: Any) -> dict[str, Any]:
        return build_traces(
            _resolve_store(),
            limit=limit,
            group=group,
            action=action,
            since=since,
        )

    def _trace_job(trace_id: Any) -> dict[str, Any]:
        return build_trace(_resolve_store(), trace_id)

    def _export_job(days: Any) -> dict[str, Any]:
        return build_export(_resolve_store(), days=days)

    async def webui_status() -> Any:
        try:
            payload = await asyncio.to_thread(_status_job)
        except Exception as exc:  # noqa: BLE001
            payload = _failure("读取状态失败", exc)
        return _respond(payload)

    async def webui_stats() -> Any:
        try:
            payload = await asyncio.to_thread(
                _stats_job, _query_value("window", DEFAULT_WINDOW)
            )
        except Exception as exc:  # noqa: BLE001
            payload = _failure("读取统计失败", exc)
        return _respond(payload)

    async def webui_traces() -> Any:
        try:
            payload = await asyncio.to_thread(
                _traces_job,
                _query_value("limit", str(DEFAULT_TRACES_LIMIT)),
                _query_value("group", ""),
                _query_value("action", ""),
                _query_value("since", ""),
            )
        except Exception as exc:  # noqa: BLE001
            payload = _failure("读取 trace 列表失败", exc)
        return _respond(payload)

    async def webui_trace() -> Any:
        try:
            payload = await asyncio.to_thread(_trace_job, _query_value("trace_id", ""))
        except Exception as exc:  # noqa: BLE001
            payload = _failure("读取 trace 详情失败", exc)
        return _respond(payload)

    async def webui_export() -> Any:
        try:
            payload = await asyncio.to_thread(
                _export_job, _query_value("days", str(DEFAULT_EXPORT_DAYS))
            )
        except Exception as exc:  # noqa: BLE001
            payload = _failure("导出 trace 失败", exc)
        return _respond(payload)

    def _request_method() -> str:
        proxy = _astrbot_request
        if proxy is None:
            return ""
        try:
            return str(proxy.method or "").upper()
        except Exception:  # noqa: BLE001 - 无请求上下文
            return ""

    async def _request_body() -> dict[str, Any]:
        proxy = _astrbot_request
        if proxy is None:
            return {}
        try:
            body = await proxy.json(default={})
        except Exception:  # noqa: BLE001
            return {}
        return body if isinstance(body, dict) else {}

    async def webui_decision() -> Any:
        if _request_method() != "POST":
            return _respond(build_decision_payload(decision_getter))
        body = await _request_body()
        if not callable(decision_setter):
            return _respond({"ok": False, "error": "判断模型配置接口未启用"})
        payload = {
            "backend": normalize_decision_backend(body.get("backend")),
            "provider_id": _as_text(body.get("provider_id"), "").strip(),
        }
        try:
            result = decision_setter(payload)
            if inspect.isawaitable(result):
                result = await result
        except Exception as exc:  # noqa: BLE001
            return _respond(_failure("保存判断模型配置失败", exc))
        response: dict[str, Any] = {"ok": True}
        if isinstance(result, dict):
            response.update(result)
        return _respond(response)

    async def webui_decision_test() -> Any:
        if not callable(decision_tester):
            return _respond({"ok": False, "error": "判断模型测试接口未启用"})
        try:
            result = decision_tester()
            if inspect.isawaitable(result):
                result = await result
        except Exception as exc:  # noqa: BLE001
            return _respond(_failure("判断模型测试失败", exc))
        response = {"ok": True}
        if isinstance(result, dict):
            response.update(result)
        return _respond(response)

    specs = (
        ("webui/status", webui_status, ["GET"], "关注门控 WebUI：运行状态"),
        ("webui/stats", webui_stats, ["GET"], "关注门控 WebUI：窗口统计"),
        ("webui/traces", webui_traces, ["GET"], "关注门控 WebUI：最近判定列表"),
        ("webui/trace", webui_trace, ["GET"], "关注门控 WebUI：trace 详情"),
        ("webui/export", webui_export, ["GET"], "关注门控 WebUI：脱敏导出"),
        (
            "webui/decision",
            webui_decision,
            ["GET", "POST"],
            "关注门控 WebUI：判断模型状态与保存",
        ),
        (
            "webui/decision-test",
            webui_decision_test,
            ["POST"],
            "关注门控 WebUI：判断模型连通性测试",
        ),
    )
    registered = 0
    for suffix, handler, methods, desc in specs:
        route = f"{base}/{suffix}"
        try:
            context.register_web_api(route, handler, methods, desc)
        except Exception as exc:  # noqa: BLE001 - 单个路由失败不影响其它路由
            _LOGGER.warning("web_api 路由注册失败 %s: %s", route, exc)
            continue
        registered += 1
    return registered


__all__ = [
    "CONTENT_PREVIEW_CHARS",
    "DECISION_BACKENDS",
    "DEFAULT_EXPORT_DAYS",
    "DEFAULT_TRACES_LIMIT",
    "DEFAULT_WINDOW",
    "MAX_EXPORT_DAYS",
    "MAX_EXPORT_TRACES",
    "MAX_TRACES_LIMIT",
    "WINDOW_CHOICES",
    "WINDOW_SECONDS",
    "build_export",
    "build_stats",
    "build_status",
    "build_trace",
    "build_traces",
    "content_preview",
    "build_decision_payload",
    "format_ts",
    "normalize_decision_backend",
    "normalize_window",
    "parse_days",
    "parse_limit",
    "parse_since",
    "redact_text_fields",
    "register_web_apis",
    "summarize_trace",
    "window_seconds",
]
