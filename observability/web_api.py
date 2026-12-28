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
    /{plugin_name}/webui/decision-test POST（判断模型连通性测试，消耗 1 次模型调用）
    /{plugin_name}/webui/overview GET （新版总览：漏斗/候选池/本地二筛/续聊实时快照）
    /{plugin_name}/webui/settings POST（保存白名单内的模块参数）
    /{plugin_name}/webui/followup-history GET（历史续聊判别记录）
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import hashlib
import inspect
import json
import math
import re
import time
from pathlib import Path
from typing import Any, Callable

from astrbot.api import logger

try:  # pragma: no cover - 有 AstrBot 运行时一定可用
    from astrbot.api.web import json_response as _astrbot_json_response
    from astrbot.api.web import request as _astrbot_request
except ImportError:  # 独立运行单元测试时的降级路径
    _astrbot_json_response = None
    _astrbot_request = None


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
    "webui/overview",
    "webui/settings",
    "webui/followup-history",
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
        logger.debug("web_api 回调 %s 失败: %s", getattr(func, "__name__", func), exc)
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
        "pending_judge": bool(row.get("pending_judge")),
        "aborted_candidate": bool(row.get("aborted_candidate")),
    }


def build_traces(
    store: Any = None,
    *,
    limit: Any = DEFAULT_TRACES_LIMIT,
    group: Any = "",
    action: Any = "",
    since: Any = "",
    now: Any = None,
    keyword: Any = "",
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
    kw = _as_text(keyword).strip().lower()
    fetch_limit = min(1000, max(limit_value, limit_value * 6)) if kw else limit_value
    rows = _safe_call(
        store.list_traces,
        None,
        limit=fetch_limit,
        group_id=group_text,
        action=action_text,
        since=since_value,
    )
    if not isinstance(rows, list):
        rows = []
    traces = [
        summarize_trace(row, store=store) for row in rows if isinstance(row, dict)
    ]
    if kw:
        traces = [
            item
            for item in traces
            if kw in item.get("reason", "").lower()
            or kw in item.get("action", "").lower()
        ][:limit_value]
    return {
        "ok": True,
        "traces": traces,
        "count": len(traces),
        "limit": limit_value,
        "since": since_value,
        "keyword": _as_text(keyword).strip(),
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
# 新版模块载荷（候选池 / 本地二筛 / 续聊窗口 / 漏斗）
# ---------------------------------------------------------------------------

MODULE_BACKENDS = ("off", "shadow", "enforce")
MAX_JSONL_LINES_PER_FILE = 60000


def _read_jsonl_window(
    path: Path,
    since_ts: float,
    max_lines: int = MAX_JSONL_LINES_PER_FILE,
    *,
    must_contain: str = "",
) -> list[dict[str, Any]]:
    """读取文件中 ts >= since_ts 的记录，限制最多扫描行数，供只读统计使用。"""

    out: list[dict[str, Any]] = []
    try:
        with Path(path).open("r", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh):
                if idx >= max_lines:
                    break
                if must_contain and must_contain not in line:
                    continue
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                if not isinstance(row, dict):
                    continue
                ts = _opt_float(row.get("ts"))
                if ts is not None and ts >= since_ts:
                    out.append(row)
    except OSError:
        return []
    return out


def _day_files(root: Path, prefix: str, since_ts: float, now: float) -> list[Path]:
    """找出时间窗口覆盖到的 ``prefix_YYYYMMDD.jsonl`` 文件。"""

    if not root.is_dir():
        return []
    first_day = _dt.datetime.fromtimestamp(max(0.0, since_ts)).date() - _dt.timedelta(days=1)
    last_day = _dt.datetime.fromtimestamp(now).date()
    files: list[Path] = []
    for path in sorted(root.glob(f"{prefix}_*.jsonl")):
        m = re.search(r"(\d{8})$", path.stem)
        if not m:
            continue
        try:
            d = _dt.datetime.strptime(m.group(1), "%Y%m%d").date()
        except ValueError:
            continue
        if first_day <= d <= last_day:
            files.append(path)
    return files


def _resolve_root(data_dir: Any) -> Path | None:
    raw = _safe_call(data_dir, None) if callable(data_dir) else data_dir
    if isinstance(raw, Path):
        return raw
    if isinstance(raw, str) and raw.strip():
        return Path(raw.strip())
    return None


def build_funnel(
    data_dir: Any,
    *,
    window: Any = DEFAULT_WINDOW,
    now: Any = None,
) -> dict[str, Any]:
    """从 ``decisions_*.jsonl`` 汇总当前窗口的真实漏斗（包含 pool_not_chosen 等非 trace 记录）。"""

    name = normalize_window(window)
    seconds = WINDOW_SECONDS[name]
    current = _opt_float(now) or time.time()
    since = current - seconds
    stats = {
        "pool_not_chosen": 0,
        "prefilter_blocked": 0,
        "local_gate_skipped": 0,
        "local_gate_would_skip": 0,
        "local_gate_scored": 0,
        "jev_judged": 0,
        "jev_acts": 0,
        "jev_errors": 0,
        "followup_judge_yes": 0,
        "followup_judge_no": 0,
        "followup_judge_error": 0,
        "total_records": 0,
    }
    root = _resolve_root(data_dir)
    if root is not None:
        for path in _day_files(root, "decisions", since, current):
            for row in _read_jsonl_window(path, since):
                stats["total_records"] += 1
                reason = _as_text(row.get("reason")).strip()
                rsn_lower = reason.lower()
                j = row.get("judge") if isinstance(row.get("judge"), dict) else {}
                lg = j.get("local_gate") if isinstance(j.get("local_gate"), dict) else None
                if lg is not None:
                    stats["local_gate_scored"] += 1
                    if lg.get("would_skip"):
                        stats["local_gate_would_skip"] += 1
                if rsn_lower in ("pool_not_chosen", "pool_fallback_not_chosen"):
                    stats["pool_not_chosen"] += 1
                elif rsn_lower.startswith(("prefilter_low", "rerank_low", "empty_text", "explicit_stop_cue")):
                    stats["prefilter_blocked"] += 1
                elif rsn_lower.startswith("local_gate_low"):
                    stats["local_gate_skipped"] += 1
                elif rsn_lower.startswith("followup_judge"):
                    if rsn_lower.startswith("followup_judge_error"):
                        stats["followup_judge_error"] += 1
                    elif rsn_lower.startswith("followup_judge_yes"):
                        stats["followup_judge_yes"] += 1
                    else:
                        stats["followup_judge_no"] += 1
                elif rsn_lower.startswith(("semantic:", "planner:", "planner_error", "jev_error")):
                    stats["jev_judged"] += 1
                    if row.get("act"):
                        stats["jev_acts"] += 1
                    if rsn_lower.startswith(("jev_error", "planner_error")):
                        stats["jev_errors"] += 1
    return {"ok": True, "window": name, "since": since, **stats, "planner_judged": stats.get("jev_judged", 0), "planner_acts": stats.get("jev_acts", 0), "planner_errors": stats.get("jev_errors", 0)}


def build_pool_stats(
    data_dir: Any,
    *,
    window: Any = DEFAULT_WINDOW,
    now: Any = None,
) -> dict[str, Any]:
    """从 ``candidate_pool_*.jsonl`` 汇总候选池窗口与覆盖替换统计。"""

    name = normalize_window(window)
    seconds = WINDOW_SECONDS[name]
    current = _opt_float(now) or time.time()
    since = current - seconds
    stats = {
        "windows": 0,
        "multi_windows": 0,
        "override_windows": 0,
        "candidate_items_total": 0,
        "active_candidates_total": 0,
    }
    root = _resolve_root(data_dir)
    if root is not None:
        for path in _day_files(root, "candidate_pool", since, current):
            for row in _read_jsonl_window(path, since):
                stats["windows"] += 1
                count = _opt_int(row.get("candidate_count")) or 0
                ranked = row.get("ranked") if isinstance(row.get("ranked"), list) else []
                active_n = len(ranked)
                stats["candidate_items_total"] += count
                stats["active_candidates_total"] += active_n
                if active_n > 1 or count > 1:
                    stats["multi_windows"] += 1
                if row.get("override"):
                    stats["override_windows"] += 1
    return {"ok": True, "window": name, **stats}


def normalize_module_settings(
    payload: Any, chat_provider_ids: list[str] | tuple[str, ...] | None = None
) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("请求体必须是 JSON 对象")
    allowed_keys = {
        "judge_provider_id", "judge_timeout_seconds", "planner_context_items",
        "candidate_pool_mode", "candidate_pool_window_seconds",
        "candidate_pool_merge_seconds", "candidate_pool_override_margin",
        "followup_enabled", "followup_after_main_reply", "followup_respect_quiet_hours",
        "followup_max_chain_rounds", "followup_max_chain_seconds",
        "followup_reply_timeout_seconds", "followup_backoff_seconds",
    }
    unknown = set(str(k) for k in payload.keys()) - allowed_keys
    if unknown:
        raise ValueError(f"不支持的配置字段: {', '.join(sorted(unknown))}")
    allowed: dict[str, Any] = {}
    bool_keys = ("followup_enabled", "followup_after_main_reply", "followup_respect_quiet_hours")
    for bk in bool_keys:
        if bk in payload:
            v = payload[bk]
            if isinstance(v, str):
                v = v.strip().lower() in ("1", "true", "yes", "on")
            allowed[bk] = bool(v)
    int_specs = {"judge_timeout_seconds": (2, 120), "planner_context_items": (4, 40), "followup_max_chain_rounds": (1, 20), "followup_max_chain_seconds": (60, 86400)}
    for ik, (lo, hi) in int_specs.items():
        if ik in payload:
            v = float(payload[ik])
            if not (lo <= v <= hi):
                raise ValueError(f"{ik} 必须在 [{lo}, {hi}] 范围内")
            allowed[ik] = int(v)
    float_specs = {"candidate_pool_window_seconds": (2, 120), "candidate_pool_merge_seconds": (0, 120), "candidate_pool_override_margin": (0, 20), "followup_reply_timeout_seconds": (5, 600)}
    for fk, (lo, hi) in float_specs.items():
        if fk in payload:
            v = float(payload[fk])
            if not (lo <= v <= hi):
                raise ValueError(f"{fk} 必须在 [{lo}, {hi}] 范围内")
            allowed[fk] = round(v, 6)
    if "candidate_pool_mode" in payload:
        m = str(payload["candidate_pool_mode"] or "").strip().lower()
        if m not in ("off", "shadow", "enforce"):
            raise ValueError("candidate_pool_mode 只能是 off / shadow / enforce")
        allowed["candidate_pool_mode"] = m
    if "judge_provider_id" in payload:
        pid = str(payload["judge_provider_id"] or "").strip()
        if pid and chat_provider_ids and pid not in chat_provider_ids:
            raise ValueError(f"judge_provider_id 不是可用的聊天模型 Provider: {pid}")
        allowed["judge_provider_id"] = pid
    if "followup_backoff_seconds" in payload:
        rv = payload["followup_backoff_seconds"]
        if isinstance(rv, str):
            rv = [x for x in re.split(r"[,，\s]+", rv.strip()) if x]
        nums = [int(float(x)) for x in rv]
        if not nums or len(nums) > 6 or any(x <= 0 for x in nums):
            raise ValueError("followup_backoff_seconds 必须是 1-6 个正数")
        allowed["followup_backoff_seconds"] = nums
    if not allowed:
        raise ValueError("没有可保存的配置项（仅支持白名单字段）")
    return allowed


def build_local_gate_info(status_getter: Any) -> dict[str, Any]:
    data = _safe_call(status_getter, None) if callable(status_getter) else None
    if not isinstance(data, dict):
        return {
            "mode": "off",
            "threshold": 0.04,
            "model_path": "",
            "model_valid": False,
            "model_exists": False,
            "model_meta": {},
        }
    return _json_safe(data)


def build_followup_info(
    config_getter: Any,
    snapshot_getter: Any,
    *,
    now: Any = None,
) -> dict[str, Any]:
    _ = now
    raw_backoff = _config_value(config_getter, "followup_backoff_seconds", [30, 60, 90])
    if isinstance(raw_backoff, str):
        backoff_items = [x for x in re.split(r"[,，\s]+", raw_backoff.strip()) if x]
    elif isinstance(raw_backoff, list):
        backoff_items = raw_backoff
    else:
        backoff_items = [30, 60, 90]
    backoffs = [
        v for v in (_opt_float(x) for x in backoff_items) if v is not None and v > 0
    ] or [30, 60, 90]
    provider_cfg = _as_text(
        _config_value(config_getter, "followup_judge_provider_id", ""), ""
    ).strip()

    snapshot = _safe_call(snapshot_getter, None)
    if not isinstance(snapshot, dict):
        snapshot = {"stats": {}, "sessions": []}
    sessions = snapshot.get("sessions") if isinstance(snapshot.get("sessions"), list) else []
    enriched: list[dict[str, Any]] = []
    for item in sessions:
        if not isinstance(item, dict):
            continue
        row = dict(item)
        seg_s = _opt_float(row.get("segment_seconds")) or 0.0
        next_in = _opt_float(row.get("next_judge_in_s"))
        if next_in is None and seg_s > 0:
            elapsed = _opt_float(row.get("elapsed_in_segment_s")) or 0.0
            next_in = max(0.0, seg_s - elapsed)
        row["next_judge_in_s"] = round(next_in, 1) if next_in is not None else None
        enriched.append(row)

    stats_raw = snapshot.get("stats") if isinstance(snapshot.get("stats"), dict) else {}
    stats = {str(k): max(0, _opt_int(v) or 0) for k, v in stats_raw.items()}
    return {
        "config": {
            "enabled": _as_bool(_config_value(config_getter, "followup_enabled", True), True),
            "after_main_reply": _as_bool(
                _config_value(config_getter, "followup_after_main_reply", True), True
            ),
            "backoffs": backoffs,
            "max_rounds": max(1, _opt_int(_config_value(config_getter, "followup_max_chain_rounds", 4)) or 4),
            "max_chain_seconds": max(
                60, _opt_int(_config_value(config_getter, "followup_max_chain_seconds", 900)) or 900
            ),
            "judge_provider_id": provider_cfg,
            "judge_provider_label": provider_cfg or "跟随当前主聊模型",
            "judge_timeout": _opt_float(
                _config_value(config_getter, "followup_judge_timeout_seconds", 30.0)
            )
            or 30.0,
            "respect_quiet_hours": _as_bool(
                _config_value(config_getter, "followup_respect_quiet_hours", True), True
            ),
        },
        "stats": stats,
        "active_sessions": enriched,
        "bot_filter": _json_safe(snapshot.get("bot_filter")) if isinstance(snapshot.get("bot_filter"), dict) else {"other_bot_ids_count": 0},
    }


def build_overview(
    *,
    data_dir_getter: Any = None,
    config_getter: Any = None,
    mode: str = "",
    version: str = "",
    local_gate_status_getter: Any = None,
    followup_snapshot_getter: Any = None,
    chat_providers_getter: Any = None,
    store: Any = None,
    window: Any = DEFAULT_WINDOW,
    now: Any = None,
) -> dict[str, Any]:
    name = normalize_window(window)
    current = _opt_float(now) or time.time()
    groups_raw = _config_value(config_getter, "candidate_pool_groups", [])
    if isinstance(groups_raw, list):
        pool_groups = [str(g).strip() for g in groups_raw if str(g).strip()]
    elif str(groups_raw or "").strip():
        pool_groups = [str(groups_raw).strip()]
    else:
        pool_groups = []

    q_raw = _config_value(config_getter, "judge_questions", None)
    q_count = len(q_raw) if isinstance(q_raw, list) else None
    chat_providers = _safe_call(chat_providers_getter, None) if callable(chat_providers_getter) else []
    if not isinstance(chat_providers, list):
        chat_providers = []

    trace_stats = _safe_call(store.stats, None, window_seconds=WINDOW_SECONDS[name]) if store is not None else _empty_stats()
    return {
        "ok": True,
        "version": _as_text(version),
        "mode": _as_text(mode),
        "window": name,
        "now": current,
        "now_text": format_ts(current),
        "funnel": build_funnel(data_dir_getter, window=name, now=current),
        "pool_stats": build_pool_stats(data_dir_getter, window=name, now=current),
        "trace_stats": _json_safe(trace_stats if isinstance(trace_stats, dict) else _empty_stats()),
        "candidate_pool": {
            "mode": _as_text(_config_value(config_getter, "candidate_pool_mode", "off")),
            "groups": pool_groups,
            "window_seconds": _opt_float(_config_value(config_getter, "candidate_pool_window_seconds", 8.0)) or 8.0,
            "merge_seconds": _opt_float(_config_value(config_getter, "candidate_pool_merge_seconds", 6.0)) or 0.0,
            "max_candidates": _opt_int(_config_value(config_getter, "candidate_pool_max", 8)) or 8,
            "override_margin": _opt_float(_config_value(config_getter, "candidate_pool_override_margin", 0.5)) or 0.0,
        },
        "local_gate": build_local_gate_info(local_gate_status_getter),
        "planner": {"provider_id": _as_text(_config_value(config_getter, "judge_provider_id", "") or _config_value(config_getter, "followup_judge_provider_id", "")), "context_items": _opt_int(_config_value(config_getter, "planner_context_items", 14)) or 14},
        "followup": build_followup_info(config_getter, followup_snapshot_getter, now=current),
        "judge": {
            "decision_backend": "llm_planner",
            "judge_provider_id": _as_text(_config_value(config_getter, "judge_provider_id", "") or _config_value(config_getter, "followup_judge_provider_id", "")),
            "judge_timeout_seconds": _opt_float(_config_value(config_getter, "judge_timeout_seconds", 20.0)) or 20.0,
            "question_count": q_count,
        },
        "chat_providers": _json_safe(chat_providers),
    }


def build_followup_history(
    data_dir: Any,
    *,
    limit: Any = 50,
    window: Any = "7d",
    verdict: Any = "",
    group: Any = "",
    now: Any = None,
) -> dict[str, Any]:
    """从 ``decisions_*.jsonl`` 读取历史续聊判别记录（只读，毫秒级子串预筛）。"""

    name = normalize_window(window)
    seconds = WINDOW_SECONDS[name]
    current = _opt_float(now) or time.time()
    since = current - seconds
    limit_value = parse_limit(limit)
    verdict_text = _as_text(verdict).strip().lower()
    if verdict_text not in ("", "yes", "no", "error"):
        verdict_text = ""
    group_text = _as_text(group).strip()

    matched: list[dict[str, Any]] = []
    root = _resolve_root(data_dir)
    if root is not None:
        for path in _day_files(root, "decisions", since, current):
            for row in _read_jsonl_window(
                path, since, must_contain="followup_judge"
            ):
                rsn = _as_text(row.get("reason")).strip()
                if not rsn.startswith("followup_judge"):
                    continue
                if verdict_text:
                    v_key = (
                        "yes" if rsn.startswith("followup_judge_yes")
                        else "error" if rsn.startswith("followup_judge_error")
                        else "no"
                    )
                    if v_key != verdict_text:
                        continue
                gid = _as_text(row.get("group")).strip()
                if group_text and gid != group_text:
                    continue
                f = row.get("followup") if isinstance(row.get("followup"), dict) else {}
                ts = _opt_float(row.get("ts"))
                verdict_key = (
                    "yes" if rsn.startswith("followup_judge_yes")
                    else "error" if rsn.startswith("followup_judge_error")
                    else "no"
                )
                judge_reason = (
                    _as_text(f.get("judge_reason")).strip()
                    or _as_text(f.get("error")).strip()
                    or _as_text(f.get("reason")).strip()
                    or rsn
                )
                matched.append(
                    {
                        "ts": ts,
                        "time": _as_text(row.get("time")).strip() or format_ts(ts),
                        "group_id": gid,
                        "verdict": verdict_key,
                        "act": bool(row.get("act")),
                        "batch_count": _opt_int(f.get("batch_count")) or 0,
                        "provider_id": _as_text(f.get("provider_id")).strip(),
                        "judge_reason": judge_reason,
                        "bot_text_preview": _as_text(f.get("bot_text_preview")).strip(),
                        "batch_preview": _as_text(f.get("batch_preview")).strip(),
                    }
                )
    matched.sort(key=lambda item: item["ts"] or 0.0, reverse=True)
    items = matched[:limit_value]
    return {
        "ok": True,
        "window": name,
        "count": len(items),
        "limit": limit_value,
        "verdict": verdict_text,
        "group": group_text,
        "total_matched": len(matched),
        "items": items,
    }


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
        logger.debug("web_api 响应序列化失败: %s", exc)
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
    data_dir_getter: Any = None,
    local_gate_status_getter: Callable[[], Any] | None = None,
    followup_snapshot_getter: Callable[[], Any] | None = None,
    chat_providers_getter: Callable[[], Any] | None = None,
    settings_setter: Callable[[dict[str, Any]], Any] | None = None,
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
        logger.warning("web_api 注册失败：plugin_name 为空")
        return 0
    if not callable(getattr(context, "register_web_api", None)):
        logger.warning("web_api 注册失败：context 不支持 register_web_api")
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

    def _traces_job(
        limit: Any, group: Any, action: Any, since: Any, keyword: Any = ""
    ) -> dict[str, Any]:
        return build_traces(
            _resolve_store(),
            limit=limit,
            group=group,
            action=action,
            since=since,
            keyword=keyword,
        )

    def _overview_job(window: Any) -> dict[str, Any]:
        return build_overview(
            data_dir_getter=data_dir_getter,
            config_getter=config_getter,
            mode=_as_text(_safe_call(mode_getter, "")),
            version=version,
            local_gate_status_getter=local_gate_status_getter,
            followup_snapshot_getter=followup_snapshot_getter,
            chat_providers_getter=chat_providers_getter,
            store=_resolve_store(),
            window=window,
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
                _query_value("keyword", ""),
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
        try:
            result = decision_setter(body)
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
        response = {"ok": True, "cost_notice": "已发起 1 次真实判断模型调用（可能产生计费/token 消耗）"}
        if isinstance(result, dict):
            response.update(result)
        return _respond(response)

    async def webui_overview() -> Any:
        try:
            payload = await asyncio.to_thread(
                _overview_job, _query_value("window", DEFAULT_WINDOW)
            )
        except Exception as exc:  # noqa: BLE001
            payload = _failure("读取总览失败", exc)
        return _respond(payload)

    async def webui_settings() -> Any:
        if _request_method() != "POST":
            return _respond({"ok": False, "error": "仅支持 POST"})
        if not callable(settings_setter):
            return _respond({"ok": False, "error": "模块参数保存接口未启用"})
        body = await _request_body()
        try:
            result = settings_setter(body)
            if inspect.isawaitable(result):
                result = await result
        except ValueError as exc:
            return _respond({"ok": False, "error": str(exc)[:300]})
        except Exception as exc:  # noqa: BLE001
            return _respond(_failure("保存模块配置失败", exc))
        response: dict[str, Any] = {"ok": True}
        if isinstance(result, dict):
            response.update(result)
        return _respond(response)

    async def webui_followup_history() -> Any:
        try:
            payload = await asyncio.to_thread(
                build_followup_history,
                data_dir_getter,
                limit=_query_value("limit", "50"),
                window=_query_value("window", "7d"),
                verdict=_query_value("verdict", ""),
                group=_query_value("group", ""),
            )
        except Exception as exc:  # noqa: BLE001
            payload = _failure("读取历史续聊记录失败", exc)
        return _respond(payload)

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
        ("webui/overview", webui_overview, ["GET"], "关注门控 WebUI：新版模块总览与漏斗"),
        ("webui/settings", webui_settings, ["POST"], "关注门控 WebUI：模块参数白名单保存"),
        ("webui/followup-history", webui_followup_history, ["GET"], "关注门控 WebUI：历史续聊判别记录"),
    )
    registered = 0
    for suffix, handler, methods, desc in specs:
        route = f"{base}/{suffix}"
        try:
            context.register_web_api(route, handler, methods, desc)
        except Exception as exc:  # noqa: BLE001 - 单个路由失败不影响其它路由
            logger.warning("web_api 路由注册失败 %s: %s", route, exc)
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
    "build_funnel",
    "build_followup_info",
    "build_local_gate_info",
    "build_overview",
    "build_followup_history",
    "build_pool_stats",
    "normalize_module_settings",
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
