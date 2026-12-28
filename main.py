"""AstrBot 主动回复与续聊门控（LLM Planner / Replyer 解耦架构）。

流程：
群消息 -> 本地冷却/候选池合并 -> LLM Planner 判词（统一判词模型，附上下文与图片）
-> 判 YES 投递原生管线给 Replyer（主聊天模型）生成 -> precheck 复核 -> 发送门控节奏输出
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import json
import os
import re
import time
import uuid
from collections import deque
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import At, Image, Plain, Reply
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, StarTools

try:  # 包内加载
    from . import followup as followup_mod
    from . import planner as planner_mod
    from .decision.features import answer_like, explicit_stop
    from .decision.result import ACTION_REPLY, ACTION_SILENCE, ACTION_WAIT
    from .observability import TraceStore
    from .observability.log_retention import cleanup_daily_logs
    from .observability.web_api import normalize_module_settings, register_web_apis
    from .send_gate import (
        ACTION_DROP,
        PRECHECK_SNAPSHOT_EXTRA,
        SendGateObserver,
        evaluate_precheck,
    )
    from .send_gate.followup_guard import (
        BLOCK_FOLLOWUP_EXTRA,
        install_guard,
        should_mark_private_followup,
    )
    from .send_gate.onnx_rhythm import OnnxRhythm
    from .service_compat import (
        ServiceRequirement,
        attach_component,
        probe_service,
        provide_services,
        require_service,
        requires_services,
    )
    from .service_protocol import SendGateControlService
except ImportError:  # 兼容测试直接 import main 的场景
    import followup as followup_mod  # type: ignore[no-redef]
    import planner as planner_mod  # type: ignore[no-redef]
    from decision.features import answer_like, explicit_stop  # type: ignore[no-redef]
    from decision.result import (  # type: ignore[no-redef]
        ACTION_REPLY,
        ACTION_SILENCE,
        ACTION_WAIT,
    )
    from observability import TraceStore  # type: ignore[no-redef]
    from observability.log_retention import cleanup_daily_logs  # type: ignore[no-redef]
    from observability.web_api import (  # type: ignore[no-redef]
        normalize_module_settings,
        register_web_apis,
    )
    from send_gate import (  # type: ignore[no-redef]
        ACTION_DROP,
        PRECHECK_SNAPSHOT_EXTRA,
        SendGateObserver,
        evaluate_precheck,
    )
    from send_gate.followup_guard import (  # type: ignore[no-redef]
        BLOCK_FOLLOWUP_EXTRA,
        install_guard,
        should_mark_private_followup,
    )
    from send_gate.onnx_rhythm import OnnxRhythm  # type: ignore[no-redef]
    from service_compat import (  # type: ignore[no-redef]
        ServiceRequirement,
        attach_component,
        probe_service,
        provide_services,
        require_service,
        requires_services,
    )
    from service_protocol import SendGateControlService  # type: ignore[no-redef]

class _SendGateControlImpl:
    def __init__(self, plugin: "AttentionGatePlugin") -> None:
        self._plugin = plugin

    async def drop_buffered_message(self, session_id: str, message_id: str) -> bool:
        return self._plugin.drop_buffered_message(session_id, message_id)

    async def stats(self) -> dict[str, Any]:
        try:
            data = self._plugin._send_gate.stats()
            return dict(data) if isinstance(data, dict) else {}
        except Exception:
            return {}


@requires_services(
    [ServiceRequirement("cleanup", "木有知/astrbot_plugin_context_aware", "context-cleanup")]
)
class _ContextAwareBridge:
    def __init__(self) -> None:
        self.ready = False

    async def on_services_ready(self) -> None:
        self.ready = True

    async def on_services_lost(self) -> None:
        self.ready = False


@requires_services(
    [ServiceRequirement("habitat", "acceleratoryue/astrbot_plugin_inner_habitat", "habitat-state")]
)
class _HabitatBridge:
    def __init__(self) -> None:
        self.ready = False

    async def on_services_ready(self) -> None:
        self.ready = True

    async def on_services_lost(self) -> None:
        self.ready = False


PLUGIN_NAME = "astrbot_plugin_attention_gate"
VERSION = "0.16.1"
LOG = f"[{PLUGIN_NAME}]"

TRIGGER_QUOTE_EXTRA = "attention_quote_target"
TRIGGER_MENTION_EXTRA = "attention_proactive_mention"
TRIGGER_TARGET_EXTRA = "attention_proactive_target"
PROACTIVE_REPLY_MODES = ("auto", "none", "at", "quote")
AUTO_QUOTE_REMINDER_AFTER = 2
CANDIDATE_POOL_MODES = ("off", "shadow", "enforce")
POOL_EXTRA = "attention_pool_pick"
_UNSET = object()
TRIGGER_MARK_EXTRA = "attention_gate_triggered"
ACTIVE_CANDIDATE_EXTRA = "send_gate_active_candidate"
HOUR_SECONDS = 3600.0
BUFFER_MAX = 100
DEFAULT_BOT_NAME = "机器人"

DEFAULT_PERSONA = (
    "群聊助手，语气自然、简洁、友好；先理解上下文，再决定是否参与；"
    "不主动刷屏，也不为了参与硬找话说。"
)
DEFAULT_GLOBAL_INTERESTS: list[dict[str, Any]] = []
DEFAULT_GROUP_TOPIC_SCHEMES: list[dict[str, Any]] = []

_IMPULSE_CUE_RE = re.compile(
    r"[?？!！]|哈哈|笑死|离谱|救命|卧槽|绝了|服了|真的假的|无语|"
    r"绷|破防|呜呜|好耶|可爱|摸鱼|难绷|草|啊这|不是吧|这也"
)


def impulse_cue(text: str) -> bool:
    return bool(_IMPULSE_CUE_RE.search(text or ""))

def _now_text(ts: float | None = None) -> str:
    return _dt.datetime.fromtimestamp(ts or time.time()).strftime("%m-%d %H:%M")

def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default

def _as_int(value: Any, default: int = 0, minimum: int = 0) -> int:
    try:
        return max(minimum, int(value))
    except (TypeError, ValueError):
        return max(minimum, default)

def _parse_json_value(raw: Any, default: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return default

def normalize_interests(value: Any) -> list[dict[str, Any]]:
    """把兴趣配置规范成 [{name, weight, keywords, aliases}]。"""
    if not isinstance(value, list):
        return []
    result: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        keywords = [str(k).strip() for k in item.get("keywords", []) if str(k).strip()]
        aliases_raw = item.get("aliases") or {}
        aliases: dict[str, list[str]] = {}
        if isinstance(aliases_raw, dict):
            for base, extra in aliases_raw.items():
                if isinstance(extra, list):
                    aliases[str(base)] = [
                        str(x).strip() for x in extra if str(x).strip()
                    ]
        result.append(
            {
                "name": name,
                "weight": _as_float(item.get("weight"), 50.0),
                "keywords": keywords,
                "aliases": aliases,
                "proactive": item.get("proactive", True) is not False,
            }
        )
    return result

def _split_keywords(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    if not isinstance(raw, str):
        return []
    return [x.strip() for x in re.split(r"[,，、]", raw) if x.strip()]

def normalize_interest_groups(value: Any) -> list[dict[str, Any]]:
    """模板列表格式的人格兴趣方向。"""
    if not isinstance(value, list):
        return []
    result: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        if item.get("enabled", True) is False:
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        aliases: dict[str, list[str]] = {}
        raw_aliases = item.get("aliases")
        if isinstance(raw_aliases, dict):
            for base, extra in raw_aliases.items():
                if isinstance(extra, list):
                    aliases[str(base)] = _split_keywords(extra)
        elif isinstance(raw_aliases, str):
            for line in raw_aliases.splitlines():
                if "=" not in line:
                    continue
                base, extra = line.split("=", 1)
                base = base.strip()
                if base:
                    aliases[base] = _split_keywords(extra)
        result.append(
            {
                "name": name,
                "weight": _as_float(item.get("weight"), 50.0),
                "keywords": _split_keywords(item.get("keywords")),
                "aliases": aliases,
                "proactive": item.get("proactive", True) is not False,
            }
        )
    return result

def parse_topic_lines(lines: Any) -> list[dict[str, Any]]:
    """解析群话题多行文本：方向名|权重|关键词1,关键词2。"""
    if isinstance(lines, str):
        lines = lines.splitlines()
    if not isinstance(lines, list):
        return []
    topics: list[dict[str, Any]] = []
    for line in lines:
        text = str(line).strip()
        if not text or text.startswith("#"):
            continue
        parts = text.split("|")
        if len(parts) < 2:
            continue
        name = parts[0].strip()
        if not name:
            continue
        weight = _as_float(parts[1].strip(), 50.0)
        keywords = _split_keywords(parts[2] if len(parts) > 2 else "")
        mode = parts[3].strip().lower() if len(parts) > 3 else ""
        proactive = mode not in {"被动", "passive", "false", "0", "否", "仅聊天"}
        topics.append(
            {
                "name": name,
                "weight": weight,
                "keywords": keywords,
                "aliases": {},
                "proactive": proactive,
            }
        )
    return topics

def normalize_group_schemes(value: Any) -> dict[str, dict[str, Any]]:
    """模板列表 -> {群号: {topics: [...]}}；同时兼容旧 group_profiles 字典。"""
    if isinstance(value, dict):
        result: dict[str, dict[str, Any]] = {}
        for group_id, profile in value.items():
            if not isinstance(profile, dict):
                continue
            topics = normalize_interests(profile.get("topics", []))
            result[str(group_id)] = {"topics": topics}
        return result
    if not isinstance(value, list):
        return {}
    result = {}
    for item in value:
        if not isinstance(item, dict):
            continue
        if item.get("enabled", True) is False:
            continue
        group_id = str(item.get("group_id") or "").strip()
        if not group_id:
            continue
        result[group_id] = {"topics": parse_topic_lines(item.get("topics", []))}
    return result

def profile_text(interests: list[dict[str, Any]]) -> str:
    if not interests:
        return "（未配置）"
    lines = []
    for item in interests:
        words = "、".join(item["keywords"][:12]) or "（无关键词）"
        lines.append(f"- {item['name']}（权重 {item['weight']:.0f}）：{words}")
    return "\n".join(lines)


class AttentionGatePlugin(Star):
    POOL_STRONG_SIGNALS = ("keyword", "impulse", "bot_name", "quote_same")


    def __init__(self, context: Context, config: AstrBotConfig | None = None) -> None:
        super().__init__(context)
        self.config = config or {}
        self._data_dir: Path | None = None
        self._states: dict[str, dict[str, Any]] = {}
        self._send_gate = SendGateObserver(
            config=self.config,
            config_getter=self._cfg,
            data_dir_getter=self._data_dir_path,
            logger=logger,
            onnx=OnnxRhythm(
                config_getter=self._cfg,
                data_dir_getter=self._data_dir_path,
                logger=logger,
                user_agent=f"astrbot-plugin-attention-gate/{VERSION}",
            ),
            completeness_getter=self._send_gate_completeness,
            active_judge=self._send_gate_active_judge,
            candidate_dropped=self._restore_active_candidate_cooldown,
            mode_getter=self._gate_mode,
        )
        self._context_aware_bridge = _ContextAwareBridge()
        self._habitat_bridge = _HabitatBridge()
        logger.info(
            "%s v%s 已加载 | mode=%s | groups=%s | 判词模型=%s",
            LOG,
            VERSION,
            self._gate_mode(),
            self._groups() or "全部群聊",
            self._judge_provider_id(),
        )

    def _cleanup_daily_logs(self, *, force: bool = False) -> None:
        """按保留期清理按日 JSONL 日志，最多每小时扫一次。"""

        now = time.monotonic()
        if not force and now - _as_float(getattr(self, "_last_log_cleanup", 0.0), 0.0) < 3600:
            return
        self._last_log_cleanup = now
        retention = _as_int(self._cfg("log_retention_days", 7), 7, 0)
        if retention <= 0:
            return
        try:
            removed = cleanup_daily_logs(self._data_dir_path(), retention)
        except Exception as exc:  # noqa: BLE001
            logger.debug("%s 清理历史日志失败: %s", LOG, exc)
            return
        if removed:
            logger.info(
                "%s 已清理 %s 个超过 %s 天的日志文件", LOG, len(removed), retention
            )

    async def initialize(self) -> None:
        """插件激活时发布官方插件服务、挂载协作组件并预热 ONNX。"""
        provide_services(self.context, (SendGateControlService, _SendGateControlImpl(self)))
        attach_component(self.context, self._context_aware_bridge)
        attach_component(self.context, self._habitat_bridge)
        self._data_dir_path()
        self._cleanup_daily_logs(force=True)
        self._traces()
        install_guard(predicate=self._should_block_private_capture)
        logger.info(
            "%s Planner 判词模型: %s | 超时=%ss | gate_mode=%s",
            LOG,
            self._judge_provider_id(),
            self._cfg("judge_timeout_seconds", planner_mod.DEFAULT_JUDGE_TIMEOUT_SECONDS),
            self._gate_mode(),
        )
        try:
            stale_apis = getattr(self.context, "registered_web_apis", None)
            if isinstance(stale_apis, list):
                stale_apis[:] = [it for it in stale_apis if not (isinstance(it, tuple) and it and str(it[0]).startswith(f"/{PLUGIN_NAME}/webui"))]
            self._web_api_routes = register_web_apis(
                self.context,
                plugin_name=PLUGIN_NAME,
                version=VERSION,
                store_getter=self._traces,
                mode_getter=self._gate_mode,
                config_getter=self._cfg,
                stats_getter=lambda: self._send_gate.stats(),
                decision_getter=self._decision_ui_state,
                decision_setter=self._save_decision_ui_settings,
                data_dir_getter=self._data_dir_path,
                planner_status_getter=self._planner_ui_status,
                followup_snapshot_getter=self._followup_snapshot_for_ui,
                chat_providers_getter=self._chat_providers_for_ui,
                settings_setter=self._save_module_ui_settings,
            )
        except Exception as exc:
            logger.debug("%s 注册 WebUI API 失败: %s", LOG, exc)
        starter = getattr(self._send_gate, "start_onnx_warmup", None)
        if callable(starter):
            task = starter()
            if task is not None:
                self._onnx_warmup_task = task

    async def terminate(self) -> None:
        """插件停用/重载时取消后台预热任务。"""
        manager = getattr(self, "_followup", None)
        if manager is not None:
            try:
                await manager.shutdown()
            except Exception:  # noqa: BLE001
                pass
            self._followup = None
        store = getattr(self, "_trace_store", None)
        if store is not None:
            try:
                store.close()
            except Exception as exc:  # noqa: BLE001
                logger.debug("%s 关闭 trace 存储失败: %s", LOG, exc)
            self._trace_store = None
        for state in list(getattr(self, "_states", {}).values()):
            pool = state.get("candidate_pool") if isinstance(state, dict) else None
            task = pool.get("task") if isinstance(pool, dict) else None
            if task is not None and not task.done():
                task.cancel()
        canceller = getattr(self._send_gate, "cancel_onnx_warmup", None)
        if callable(canceller):
            canceller()
        task = getattr(self, "_onnx_warmup_task", None)
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as exc:  # noqa: BLE001
                logger.debug("%s 取消 ONNX 预热失败: %s", LOG, exc)

    def _cfg(self, key: str, default: Any = None) -> Any:
        if self.config is None:
            return default
        try:
            return self.config.get(key, default)
        except Exception:
            return default

    def _bool(self, key: str, default: bool) -> bool:
        value = self._cfg(key, default)
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on", "是", "开"}
        return default if value is None else bool(value)

    def _explicit_gate_mode(self) -> bool:
        raw = str(self._cfg("gate_mode", "") or "").strip().lower()
        return raw in {"off", "shadow", "enforce"}

    def _legacy_gate_mode(self) -> str:
        """按 v0.9.4 的 enable/dry_run/enforce 组合推导模式。"""

        if not self._bool("enable", True):
            return "off"
        if self._bool("dry_run", True):
            return "shadow"
        # 发送门控开启但自身处于 dry-run 时，整体仍视为 shadow；
        # 未启用发送门控时，旧版主动层本来就会真实发送。
        if self._bool("send_gate_enable", False) and self._bool(
            "send_gate_dry_run", True
        ):
            return "shadow"
        return "enforce"

    def _gate_mode(self) -> str:
        raw = str(self._cfg("gate_mode", "") or "").strip().lower()
        if raw in {"off", "shadow", "enforce"}:
            return raw
        # auto / 空 / 非法值：迁移旧配置，避免升级后语义突变。
        return self._legacy_gate_mode()

    def _is_shadow(self) -> bool:
        return self._gate_mode() == "shadow"

    def _is_enforce(self) -> bool:
        return self._gate_mode() == "enforce"

    def _trace_gate_mode_migration(self) -> None:
        if getattr(self, "_gate_mode_migration_logged", False):
            return
        self._gate_mode_migration_logged = True
        if self._explicit_gate_mode():
            return
        try:
            self._ledger(
                {
                    "ts": time.time(),
                    "time": _now_text(),
                    "kind": "config_migrated",
                    "gate_mode": self._gate_mode(),
                    "source": "legacy",
                    "enable": self._bool("enable", True),
                    "dry_run": self._bool("dry_run", True),
                    "send_gate_dry_run": self._bool("send_gate_dry_run", True),
                    "send_gate_enforce": self._bool("send_gate_enforce", False),
                }
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("%s 记录配置迁移失败: %s", LOG, exc)

    def _json_cfg(self, key: str, default: Any) -> Any:
        return _parse_json_value(self._cfg(key, default), default)

    def _proactive_reply_mode(self) -> str:
        """主动回复的提及方式：auto（默认）/ none / at / quote。

        ``auto`` 由模型自己按上下文决定，不强制任何形式。显式配置成
        ``quote`` / ``at`` / ``none`` 时退化为锁定单一形式。
        """

        raw = self._cfg("proactive_reply_mode", _UNSET)
        if raw is _UNSET or raw is None:
            # 没配置过就是新默认 auto，不锁任何形式。
            return "auto"
        mode = str(raw).strip().lower()
        if mode in PROACTIVE_REPLY_MODES:
            return mode
        # 填了非法值时退回旧开关：开=quote，关=none。
        return "quote" if self._bool("quote_target_enabled", True) else "none"

    def _groups(self) -> set[str]:
        raw = self._cfg("enabled_groups", [])
        if not isinstance(raw, list):
            raw = [raw]
        return {str(x).strip() for x in raw if str(x).strip()}

    def _group_allowed(self, group_id: str) -> bool:
        groups = self._groups()
        return not groups or group_id in groups

    def _persona(self) -> str:
        text = str(self._cfg("persona", "") or "").strip()
        return text or DEFAULT_PERSONA

    def _global_interests(self) -> list[dict[str, Any]]:
        groups = self._cfg("interest_groups", None)
        if isinstance(groups, list):
            items = normalize_interest_groups(groups)
        else:
            items = normalize_interests(
                self._json_cfg("global_interests", DEFAULT_GLOBAL_INTERESTS)
            )
        # passive 兴趣只用于正常聊天的人格背景，不参与主动回复门控。
        return [x for x in items if x.get("proactive", True)]

    def _group_profile(self, group_id: str) -> dict[str, Any]:
        schemes = self._cfg("group_topic_schemes", None)
        if isinstance(schemes, list):
            profiles = normalize_group_schemes(schemes)
        else:
            profiles = self._json_cfg(
                "group_profiles", normalize_group_schemes(DEFAULT_GROUP_TOPIC_SCHEMES)
            )
        if not isinstance(profiles, dict):
            return {}
        profile = profiles.get(group_id)
        if not isinstance(profile, dict):
            return {}
        topics = normalize_interests(profile.get("topics", []))
        return {"topics": [x for x in topics if x.get("proactive", True)]}

    def _data_dir_path(self) -> Path:
        if self._data_dir is None:
            self._data_dir = Path(StarTools.get_data_dir(PLUGIN_NAME))
            self._data_dir.mkdir(parents=True, exist_ok=True)
        return self._data_dir

    def _ledger(self, record: dict[str, Any]) -> None:
        self._cleanup_daily_logs()
        try:
            path = self._data_dir_path() / f"decisions_{_dt.date.today():%Y%m%d}.jsonl"
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception as exc:  # noqa: BLE001
            logger.debug("%s 写入决策日志失败: %s", LOG, exc)

    def _traces(self) -> TraceStore | None:
        """懒加载 trace 存储；未进入 initialize 的测试实例不创建。"""

        store = getattr(self, "_trace_store", None)
        if store is not None:
            return store
        if getattr(self, "_data_dir", None) is None:
            return None
        try:
            store = TraceStore(
                self._data_dir_path(),
                config_getter=self._cfg,
                logger=logger,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("%s 初始化 trace 存储失败: %s", LOG, exc)
            return None
        self._trace_store = store
        return store

    def _record_decision_trace(
        self,
        event: AstrMessageEvent,
        group_id: str,
        record: dict[str, Any],
        mode: str,
        action: str,
        ledger: dict[str, Any],
    ) -> str:
        store = self._traces()
        if store is None:
            return ""
        decision = ledger.get("decision") or {}
        judge = ledger.get("judge") or {}
        try:
            trace_id = store.record_trace(
                {
                    "mode": mode,
                    "umo": str(getattr(event, "unified_msg_origin", "") or ""),
                    "group_id": group_id,
                    "sender_id": str(record.get("sender_id") or ""),
                    "kind": "decision",
                    "target_message_id": str(record.get("message_id") or ""),
                    "action": action,
                    "score": decision.get("score", judge.get("reply_value")),
                    "hard_vetoes": decision.get("hard_vetoes") or [],
                    "soft_vetoes": decision.get("soft_vetoes") or [],
                    "extra": {
                        "policy": ledger.get("policy"),
                        "reason": ledger.get("reason"),
                        "prefilter": ledger.get("prefilter"),
                        "signals": ledger.get("signals"),
                        "content": str(record.get("content") or ""),
                        "pool": self._pool_info(event),
                        "planner": judge.get("engine")
                        if isinstance(judge, dict)
                        else None,
                    },
                }
            )
            store.record_event(
                trace_id,
                "decision",
                {
                    "reason": ledger.get("reason"),
                    "action": action,
                    "policy": ledger.get("policy"),
                    "signals": ledger.get("signals"),
                },
            )
            event.set_extra("attention_trace_id", trace_id)
            return trace_id
        except Exception as exc:  # noqa: BLE001
            logger.debug("%s 记录 trace 失败: %s", LOG, exc)
            return ""

    @staticmethod
    def _pool_info(event: Any) -> dict[str, Any] | None:
        getter = getattr(event, "get_extra", None)
        if not callable(getter):
            return None
        try:
            info = getter(POOL_EXTRA)
        except Exception:  # noqa: BLE001
            return None
        return info if isinstance(info, dict) else None

    @classmethod
    def _pool_ledger_fields(cls, event: Any) -> dict[str, Any]:
        """把候选池选择结果并进决策日志，便于和池记录按 pool_id 关联。"""

        info = cls._pool_info(event)
        if not info:
            return {}
        return {
            "pool_id": str(info.get("pool_id") or ""),
            "pool_choice_id": str(info.get("chosen") or ""),
            "pool_fallback": bool(info.get("fallback")),
        }

    def _trace_event(
        self, trace_id: str, stage: str, data: dict[str, Any] | None = None
    ) -> None:
        if not trace_id:
            return
        store = self._traces()
        if store is None:
            return
        store.record_event(trace_id, stage, data or {})

    def _state(self, group_id: str) -> dict[str, Any]:
        state = self._states.get(group_id)
        if state is None:
            state = {
                "buffer": deque(maxlen=BUFFER_MAX),
                "cooldown_until": 0.0,
                "dispatches": deque(maxlen=64),
                "last_bot_at": 0.0,
                "last_bot_sender": "",
                "last_dispatch_sender": "",
                "last_proactive_at": 0.0,
                "messages_since_proactive": 0,
                "last_proactive_got_reply": False,
                "awaiting_reply": False,
                "created_at": time.time(),
                "settle_token": 0,
                "wait_anchor_at": 0.0,
                "user_dispatches": {},
                "unanswered": deque(maxlen=30),
                "last_bot_reply": "",
                "active_candidate_pending": None,
                "sent_targets": deque(maxlen=50),
                "plan_log": deque(maxlen=24),
                "consecutive_quote": 0,
                "consecutive_quote_at": 0.0,
            }
            self._states[group_id] = state
        return state

    def _record(self, event: AstrMessageEvent, group_id: str) -> dict[str, Any] | None:
        message_obj = getattr(event, "message_obj", None)
        raw = getattr(message_obj, "raw_message", {}) or {}
        if not isinstance(raw, dict):
            raw = {}
        message_id = str(
            getattr(message_obj, "message_id", "")
            or raw.get("message_id")
            or raw.get("message_seq")
            or ""
        )
        if not message_id:
            return None
        sender_id = str(event.get_sender_id() or "")
        sender_name = event.get_sender_name() or sender_id
        text = self._flatten(event)
        if not text:
            text = "[非文本消息]"
        reply_to = ""
        image_urls: list[str] = []
        image_local_paths: list[str] = []
        for comp in event.get_messages() or []:
            if isinstance(comp, Reply):
                reply_to = str(getattr(comp, "id", "") or "")
            elif isinstance(comp, Image):
                local_file = str(getattr(comp, "file", None) or "")
                source = getattr(comp, "url", None) or local_file
                if source:
                    image_urls.append(str(source))
                local_candidate = local_file if local_file and os.path.isfile(local_file) else str(source or "")
                if local_candidate:
                    image_local_paths.append(local_candidate)
        has_forward = False
        forward_ids: list[str] = []
        for comp in event.get_messages() or []:
            kind = getattr(getattr(comp, "type", ""), "value", getattr(comp, "type", ""))
            if str(kind).lower() == "forward" or comp.__class__.__name__ == "Forward":
                has_forward = True
                fid = str(getattr(comp, "id", "") or "").strip()
                if fid and fid not in forward_ids:
                    forward_ids.append(fid)
        return {
            "has_forward": has_forward,
            "forward_ids": forward_ids,
            "ts": time.time(),
            "time": _now_text(),
            "group_id": group_id,
            "message_id": message_id,
            "message_seq": str(raw.get("message_seq") or raw.get("real_seq") or ""),
            "sender_id": sender_id,
            "sender_name": sender_name,
            "content": text,
            "reply_to": reply_to,
            "image_urls": image_urls,
            "image_local_paths": image_local_paths,
            "is_self": sender_id == str(event.get_self_id() or ""),
            "is_bot": False,
        }

    def _append_buffer(self, group_id: str, record: dict[str, Any]) -> None:
        self._state(group_id)["buffer"].append(record)

    def _note_unanswered(self, state: dict[str, Any], record: dict[str, Any]) -> None:
        if record.get("is_self"):
            return
        state["unanswered"].append(record)

    def _target_turn(
        self, state: dict[str, Any], target: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """取目标消息所属的连续发言，避免只拿半句话做判断。"""
        items = list(state["buffer"])
        if not items:
            return [target]
        sender_id = str(target.get("sender_id") or "")
        try:
            end = next(
                i
                for i in range(len(items) - 1, -1, -1)
                if str(items[i].get("message_id") or "")
                == str(target.get("message_id") or "")
            )
        except StopIteration:
            return [target]
        turn: list[dict[str, Any]] = []
        last_ts = _as_float(target.get("ts"), 0.0)
        for item in reversed(items[: end + 1]):
            if str(item.get("sender_id") or "") != sender_id:
                break
            ts = _as_float(item.get("ts"), 0.0)
            if turn and last_ts and ts and last_ts - ts > 15:
                break
            turn.append(item)
            last_ts = ts
            if len(turn) >= 6:
                break
        return list(reversed(turn))

    def _buffer_after(
        self, state: dict[str, Any], target: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """返回缓冲区里目标消息之后的记录，用于本地语义信号。"""

        items = list(state.get("buffer") or ())
        target_id = str(target.get("message_id") or "")
        if not target_id:
            return []
        for index in range(len(items) - 1, -1, -1):
            if str(items[index].get("message_id") or "") == target_id:
                return items[index + 1 :]
        return []

    def _trim_dispatches(self, state: dict[str, Any], now: float) -> None:
        dispatches = state["dispatches"]
        while dispatches and now - dispatches[0] >= HOUR_SECONDS:
            dispatches.popleft()

    def _in_cooldown(self, state: dict[str, Any], now: float) -> bool:
        return now < _as_float(state.get("cooldown_until"), 0.0)

    def _hour_limit_reached(self, state: dict[str, Any], now: float) -> bool:
        self._trim_dispatches(state, now)
        limit = _as_int(self._cfg("hourly_limit", 15), 15, 1)
        return len(state["dispatches"]) >= limit

    def _density_limit_reached(self, state: dict[str, Any], now: float) -> bool:
        """短窗口回复密度限制，避免用完整小时额度连续刷屏。"""
        window = _as_int(self._cfg("density_window_seconds", 900), 900, 0)
        if window <= 0:
            return False
        limit = _as_int(self._cfg("density_max_dispatches", 2), 2, 1)
        recent = [t for t in state.get("dispatches", ()) if now - t < window]
        return len(recent) >= limit

    async def _get_forward_reader_service(self):
        """零等待获取 forward-reader 官方插件服务句柄：优先查新宿主 better_qq_chat，未命中回退独立 forward_reader。"""
        try:
            reg = getattr(self.context, "service", None)
            req = getattr(reg, "require", None)
            if not callable(req):
                return None
            for pid in (
                "acceleratoryue/astrbot_plugin_better_qq_chat",
                "acceleratoryue/astrbot_plugin_forward_reader",
            ):
                try:
                    svc = await req(pid, "forward-reader", timeout=0)
                    if svc is not None:
                        return svc
                except Exception:  # noqa: BLE001
                    continue
        except Exception:  # noqa: BLE001
            pass
        return None

    async def _enrich_record_forward_summary(
        self, record: dict[str, Any], event: AstrMessageEvent, max_chars: int = 320
    ) -> None:
        """将合并转发摘要补入门控记录 content，使主动门控与续聊判别看懂转发内容（仅顶层含 Forward 时调用）。"""
        try:
            if not record.get("has_forward") and not any(
                comp.__class__.__name__ == "Forward" for comp in (event.get_messages() or [])
            ):
                return
            svc = await self._get_forward_reader_service()
            if svc is None:
                return
            summary = str(await svc.summarize_event(event, max_chars=max_chars) or "").strip()
            if not summary or not summary.startswith("["):
                return
            old_c = str(record.get("content") or "").strip()
            # Avoid duplicating when already present
            if summary[:40] in old_c:
                return
            if old_c in ("[非文本消息]", "[转发消息]", "") or old_c.startswith("[转发:"):
                record["content"] = summary[:max_chars]
            else:
                record["content"] = f"{old_c} {summary}"[: max_chars * 2]
            record["has_forward_summary"] = True
        except Exception as exc:  # noqa: BLE001
            logger.debug("%s 合并转发摘要补入失败（忽略）: %s", LOG, exc)

    @staticmethod
    def _flatten(event: AstrMessageEvent) -> str:
        parts: list[str] = []
        try:
            components = event.get_messages() or []
        except Exception:
            components = []
        for comp in components:
            if isinstance(comp, Plain):
                if comp.text:
                    parts.append(str(comp.text))
            elif isinstance(comp, At):
                parts.append(f"@{comp.qq}")
            elif isinstance(comp, Image):
                parts.append("[图片]")
            elif isinstance(comp, Reply):
                target = getattr(comp, "sender_id", "") or getattr(comp, "id", "")
                parts.append(f"[引用:{target}]")
        text = "".join(parts).strip()
        if not text:
            text = str(getattr(event, "message_str", "") or "").strip()
        return text[:2000]

    @staticmethod
    def _direct_to_bot(event: AstrMessageEvent, self_id: str) -> bool:
        if getattr(event, "is_at_or_wake_command", False):
            return True
        try:
            for comp in event.get_messages() or []:
                if isinstance(comp, At) and str(comp.qq) == self_id:
                    return True
                if (
                    isinstance(comp, Reply)
                    and str(getattr(comp, "sender_id", "")) == self_id
                ):
                    return True
        except Exception:
            return False
        return False

    @staticmethod
    def _presence(event: AstrMessageEvent, self_id: str) -> dict[str, Any]:
        """把「这条消息指向谁」拆成可判定的形态。

        QQ 的引用默认会附带 @，所以引用与 @ 要分开看，并进一步看引用对象
        与 @ 对象的关系：

        - ``at_one``：裸 @ 单个他人，多数是单方面交流或通知，噪声最大；
        - ``at_many``：裸 @ 多个他人，可能是发起话题或组织讨论，需判断；
        - ``quote_same``：引用某人并只 @ 同一个人，带弱指定意味；
        - ``quote_mixed``：引用某人但 @ 的对象不同、或同时 @ 了别人，
          多半是在发问或组织讨论；
        - ``quote_bare``：引用某人但没 @，通常只是引用一段消息做泛回复
          或讨论——真要指定对方，没人会特意去掉 QQ 默认附带的 @；
        - ``direct_bot``：@ 或引用当前机器人；
        - ``none``：没有指向标记。
        """

        at_others: list[str] = []
        at_bot = False
        quoted_id = ""
        quoted_bot = False
        try:
            for comp in event.get_messages() or []:
                if isinstance(comp, At):
                    qq = str(comp.qq or "")
                    if qq == self_id:
                        at_bot = True
                    elif qq:
                        at_others.append(qq)
                elif isinstance(comp, Reply) and not quoted_id:
                    sender = str(getattr(comp, "sender_id", "") or "")
                    if sender == self_id:
                        quoted_bot = True
                    elif sender:
                        quoted_id = sender
        except Exception:  # noqa: BLE001
            pass

        quoted_other = bool(quoted_id)
        weak_directed = False
        if at_bot or quoted_bot:
            kind = "direct_bot"
        elif quoted_other:
            if not at_others:
                kind = "quote_bare"
            elif len(at_others) == 1 and at_others[0] == quoted_id:
                kind = "quote_same"
                weak_directed = True
            else:
                kind = "quote_mixed"
        elif len(at_others) >= 2:
            kind = "at_many"
        elif len(at_others) == 1:
            kind = "at_one"
        else:
            kind = "none"
        return {
            "kind": kind,
            "at_others": len(at_others),
            "at_other_ids": at_others[:5],
            "at_bot": at_bot,
            "quoted_other": quoted_other,
            "quoted_id": quoted_id,
            "quoted_bot": quoted_bot,
            "weak_directed": weak_directed,
        }

    def _should_skip_presence(self, presence: dict[str, Any]) -> bool:
        """只有低意义噪声才由规则直接跳过，其余交给 Jev。

        单 @ 他人基本是单方面对话或通知，跳过；多 @ 可能是话题发起，
        引用别人是在接话，两者都要判。
        """

        if not self._bool("skip_directed_messages", True):
            return False
        kind = str(presence.get("kind") or "")
        if kind == "at_one":
            return self._bool("skip_single_at_messages", True)
        return False

    @staticmethod
    def _directed_elsewhere(event: AstrMessageEvent, self_id: str) -> bool:
        """兼容旧调用：任何指向别人的标记都返回 True。"""

        presence = AttentionGatePlugin._presence(event, self_id)
        return presence["kind"] in (
            "at_one",
            "at_many",
            "quote_same",
            "quote_mixed",
            "quote_bare",
        )

    @staticmethod
    def _presence_view(target: dict[str, Any], group_id: str) -> dict[str, Any]:
        """把 presence 变成给 Jev 看的事实 + 一句定性提示。"""

        presence = target.get("presence") or {}
        kind = str(presence.get("kind") or "none")
        hints = {
            "at_one": "裸@单人，多半是单方面交流或通知",
            "at_many": "裸@多人，可能是发起话题或组织讨论",
            "quote_same": "引用并只@被引用的同一个人，带弱指定意味",
            "quote_mixed": "引用的对象与@的对象不同或@了多人，可能在发问或讨论",
            "quote_bare": "裸引用（没@被引用者），通常只是引用一段消息，泛回复或讨论",
            "direct_bot": "在对当前机器人说话",
            "none": "没有指向标记",
        }
        view: dict[str, Any] = {
            "kind": kind,
            "at_other_count": _as_int(presence.get("at_others"), 0, 0),
            "quoted_other": bool(presence.get("quoted_other", False)),
            "weak_directed": bool(presence.get("weak_directed", False)),
            "hint": hints.get(kind, "没有指向标记"),
        }
        quoted_id = str(presence.get("quoted_id") or "")
        if quoted_id:
            view["quoted_is_sender"] = quoted_id == str(target.get("sender_id") or "")
            view["quoted_in_group"] = bool(group_id)
        return view

    def _continuation(self, state: dict[str, Any], sender_id: str) -> bool:
        last = _as_float(state.get("last_bot_at"), 0.0)
        if not last:
            return False
        window = _as_int(self._cfg("continuation_window_seconds", 300), 300, 0)
        if window and time.time() - last > window:
            return False
        last_sender = str(state.get("last_bot_sender") or "")
        return bool(last_sender and last_sender == sender_id)

    def _judge_provider_id(self) -> str:
        raw = str(self._cfg("judge_provider_id", "") or "").strip()
        if not raw:
            # 开源默认不绑定特定 provider：优先沿用部署者已有的续聊判词模型配置
            raw = str(self._cfg("followup_judge_provider_id", "") or "").strip()
        return raw

    def _decision_ui_state(self) -> dict[str, Any]:
        provider_id = self._judge_provider_id()
        available = self._chat_providers_for_ui()
        exists = False
        try:
            exists = bool(getattr(self.context, "get_provider_by_id", lambda _x: None)(provider_id))
        except Exception:
            exists = False
        return {
            "provider_id": provider_id,
            "provider_exists": exists,
            "timeout_seconds": _as_float(self._cfg("judge_timeout_seconds", planner_mod.DEFAULT_JUDGE_TIMEOUT_SECONDS), planner_mod.DEFAULT_JUDGE_TIMEOUT_SECONDS),
            "context_items": _as_int(self._cfg("planner_context_items", 14), 14, 4),
            "providers": available,
            "available_providers": [p["id"] for p in available],
            "note": "统一判词模型（LLM Planner）：主动回复 Planner 与续聊窗口判词共用，不再使用 Jev。",
        }

    async def _save_decision_ui_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        updates = normalize_module_settings(payload, [p["id"] for p in self._chat_providers_for_ui()])
        for key, value in updates.items():
            self.config[key] = value
        save_async = getattr(self.config, "save_config_async", None)
        if callable(save_async):
            await save_async()
        else:
            save_sync = getattr(self.config, "save_config", None)
            if callable(save_sync):
                save_sync()
        return self._decision_ui_state()

    def _followup_snapshot_for_ui(self) -> dict[str, Any]:
        mgr = getattr(self, "_followup", None)
        if mgr is None:
            return {
                "stats": {
                    "windows_opened": 0,
                    "windows_closed": 0,
                    "judge_yes": 0,
                    "judge_no": 0,
                    "judge_error": 0,
                    "judge_skipped_empty": 0,
                    "followup_sent": 0,
                    "cancel_direct_bot": 0,
                    "bot_messages_filtered": 0,
                },
                "sessions": [],
                "bot_filter": {
                    "other_bot_ids_count": len({
                        str(x).strip() for x in (self._cfg("other_bot_ids", []) or [])
                        if str(x).strip()
                    })
                },
            }
        return mgr.snapshot()

    def _chat_providers_for_ui(self) -> list[dict[str, Any]]:
        """列出聊天模型 Provider（从 provider_manager.provider_insts 识别，兼容无 type 字段配置）。"""

        context = getattr(self, "context", None)
        manager = getattr(context, "provider_manager", None)
        cfg_by_id: dict[str, dict[str, Any]] = {}
        for item in getattr(manager, "providers_config", None) or []:
            if isinstance(item, dict) and str(item.get("id") or "").strip():
                cfg_by_id[str(item["id"]).strip()] = item

        providers: list[dict[str, Any]] = []
        seen: set[str] = set()
        non_chat_types = {
            "embedding", "rerank", "decision", "text_to_speech", "speech_to_text",
            "openai_embedding", "dashscope_embedding", "tei_rerank", "bailian_rerank",
            "vllm_rerank", "system_one_decision", "openai_decision",
        }
        insts = getattr(manager, "provider_insts", None) or []
        for inst in insts:
            cfg = getattr(inst, "provider_config", None) or {}
            pid = str(cfg.get("id") or "").strip()
            if not pid or pid in seen:
                continue
            saved = cfg_by_id.get(pid, cfg)
            providers.append(
                {
                    "id": pid,
                    "model": str(cfg.get("model") or saved.get("model") or ""),
                    "type": str(saved.get("type") or "chat"),
                    "enabled": saved.get("enable", True) is not False,
                }
            )
            seen.add(pid)
        if not providers:
            for pid, item in cfg_by_id.items():
                ptype = str(item.get("provider_type") or item.get("type") or "")
                if ptype in non_chat_types:
                    continue
                providers.append(
                    {
                        "id": pid,
                        "model": str(item.get("model") or ""),
                        "type": ptype or "chat",
                        "enabled": item.get("enable", True) is not False,
                    }
                )
        return providers

    def _planner_ui_status(self) -> dict[str, Any]:
        st = self._decision_ui_state()
        st["recent_stats"] = self._recent_planner_stats()
        return st

    def _recent_planner_stats(self) -> dict[str, int]:
        counts = {"judged": 0, "yes": 0, "no": 0}
        try:
            p = self._data_dir_path() / f"decisions_{_dt.date.today():%Y%m%d}.jsonl"
            if p.is_file():
                tail = p.read_text(encoding="utf-8", errors="ignore").splitlines()[-2000:]
                for line in tail:
                    try:
                        r = json.loads(line)
                    except Exception:
                        continue
                    if (r.get("judge") or {}).get("engine") == "llm_planner":
                        counts["judged"] += 1
                        if r.get("act"):
                            counts["yes"] += 1
                        else:
                            counts["no"] += 1
        except Exception:
            pass
        return counts

    async def _save_module_ui_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        """保存 WebUI 白名单模块配置（候选池 / 续聊窗口 / 统一判词模型）。"""
        chat_ids = [
            p["id"]
            for p in self._chat_providers_for_ui()
            if p.get("enabled") is not False and p.get("id")
        ]
        updates = normalize_module_settings(payload, chat_ids)
        for key, value in updates.items():
            self.config[key] = value
        save_async = getattr(self.config, "save_config_async", None)
        if callable(save_async):
            await save_async()
        else:
            save = getattr(self.config, "save_config", None)
            if callable(save):
                save()
        return {"ok": True, "saved": sorted(updates.keys())}

    def _keyword_hit(self, group_id: str, text: str) -> bool:
        lowered = (text or "").lower()
        if not lowered:
            return False
        interests = self._global_interests() + self._group_profile(group_id).get(
            "topics", []
        )
        for item in interests:
            for word in item.get("keywords", []):
                word = str(word).strip()
                if word and word.lower() in lowered:
                    return True
        return False

    def _keyword_hit(self, group_id: str, text: str) -> bool:
        """候选池本地兴趣关键词粗评（纯字符串匹配零成本）。"""
        lowered = (text or "").lower()
        if not lowered:
            return False
        for item in self._global_interests() + self._group_profile(group_id).get("topics", []):
            for word in item.get("keywords", []):
                w = str(word).strip()
                if w and w.lower() in lowered:
                    return True
        return False

    async def _prefilter(
        self, group_id: str, record: dict[str, Any]
    ) -> tuple[bool, str]:
        """轻量本地预过滤（不调任何模型）；语义与场合交给 Planner。"""
        text = str(record.get("content") or "").strip()
        if not text and not record.get("image_urls"):
            return False, "empty_text"
        if self._bool("decision_explicit_stop_hard", True):
            for cue in ("别插话", "闭嘴", "别说话", "安静点", "别回了"):
                if cue in text:
                    return False, "explicit_stop_cue"
        return True, "candidate_pass"

    def _followup_manager(self) -> Any:
        mgr = getattr(self, "_followup", None)
        if mgr is None:
            mgr = followup_mod.FollowUpManager(
                cfg=self._cfg,
                judge_fn=self._followup_judge,
                reply_fn=self._followup_reply,
                quiet_fn=self._followup_is_quiet,
                log_fn=self._followup_log,
            )
            self._followup = mgr
        return mgr

    def _lookup_followup_trigger_info(
        self, state: dict[str, Any], bot_text: str, target_message_id: str = ""
    ) -> dict[str, Any]:
        """精确定位触发本条回复的源消息（优先目标 ID），并附上源消息前后的群聊上下文。"""

        try:
            buf = [b for b in list(state.get("buffer") or []) if isinstance(b, dict) and str(b.get("content") or "").strip()]
            non_self = [b for b in buf if not b.get("is_self") and str(b.get("content") or "") != bot_text]
            if not non_self:
                return {}
            chosen: dict[str, Any] | None = None
            if target_message_id:
                for b in reversed(non_self):
                    if str(b.get("message_id") or "") == str(target_message_id):
                        chosen = b
                        break
            if chosen is None:
                chosen = non_self[-1]
            chosen_idx = next((i for i, b in enumerate(buf) if b is chosen), -1)
            ctx_slice = buf[max(0, chosen_idx - 4) : chosen_idx + 1] if chosen_idx >= 0 else [chosen]
            self_qq = str(getattr(self, "_last_self_id", "") or "")
            ctx_lines = planner_mod.format_planner_lines(ctx_slice, self_qq=self_qq, max_items=6)
            ts = _as_float(chosen.get("ts"), 0.0)
            t_str = time.strftime("%H:%M:%S", time.localtime(ts)) if ts else ""
            return {
                "sender": str(chosen.get("sender_name") or chosen.get("sender_id") or "群友"),
                "content": str(chosen.get("content") or "")[:400],
                "time_str": t_str,
                "context_lines": ctx_lines,
            }
        except Exception:  # noqa: BLE001
            return {}

    def _followup_session_active(self, group_id: str) -> bool:
        mgr = getattr(self, "_followup", None)
        if mgr is None or not mgr.enabled():
            return False
        return mgr.is_active(group_id)

    def _followup_is_quiet(self, group_id: str) -> bool:
        """尽力查询 quiet_hours；查不到时交由 pipeline 自身的 quiet_hours 把关。"""

        ctx = getattr(self, "context", None)
        getter = getattr(ctx, "get_registered_star", None) if ctx is not None else None
        if not callable(getter):
            return False
        try:
            meta = getter("astrbot_plugin_quiet_hours")
            inst = getattr(meta, "star_cls", None) if meta is not None else None
            if inst is None and meta is not None and callable(getattr(meta, "_quiet_now", None)):
                inst = meta
            q_now = getattr(inst, "_quiet_now", None) if inst is not None else None
            if callable(q_now):
                state = q_now()
                return bool(getattr(state, "active", False))
        except Exception:  # noqa: BLE001
            return False
        return False

    def _touch_unified_cooldown(self, group_id: str, *, reset: bool = False) -> None:
        """主动门控与续聊共用 cooldown_until：滚动续聊期间顺延，窗口收尾时重置为完整周期。"""

        if not group_id:
            return
        try:
            sec = max(0, _as_int(self._cfg("cooldown_seconds", 120), 120, 0))
            now = time.time()
            state = self._state(group_id)
            cur = _as_float(state.get("cooldown_until"), 0.0)
            target = (now + sec) if reset else max(cur, now + sec)
            state["cooldown_until"] = target
            if reset:
                logger.info(
                    "%s 续聊窗口结束，重置主动/续聊统一冷却: group=%s cooldown_s=%s",
                    LOG,
                    group_id,
                    sec,
                )
        except Exception:  # noqa: BLE001
            pass

    def _followup_log(self, group_id: str, payload: dict[str, Any]) -> None:
        event_name = str(payload.get("event") or "")
        if event_name in ("open_window", "followup_sent", "followup_late_recovered", "chain_limit"):
            self._touch_unified_cooldown(group_id, reset=False)
        elif event_name == "close_window":
            if str(payload.get("reason") or "") != "shutdown":
                self._touch_unified_cooldown(group_id, reset=True)
        fields = " ".join(f"{k}={v}" for k, v in payload.items() if k != "event")
        if event_name in ("judge", "chain_limit", "followup_sent", "followup_late_recovered", "close_window"):
            logger.info("%s 续聊窗口 %s: group=%s %s", LOG, event_name, group_id, fields)
        else:
            logger.debug("%s 续聊窗口 %s: group=%s %s", LOG, event_name, group_id, fields)

    async def _followup_judge(
        self, group_id: str, bot_text: str, batch: list[dict[str, Any]],
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """续聊窗口判词：与主动 Planner 共用同一个统一 Planner 核心与三动作（reply / no_reply / wait）。"""
        extra = extra or {}
        bot_ts = _as_float(extra.get("bot_ts"), 0.0)
        state = self._state(group_id)
        buf = [x for x in list(state.get("buffer") or []) if isinstance(x, dict)]
        bg = [x for x in (extra.get("bg_msgs") or []) if isinstance(x, dict)]

        seen_ids: set[str] = set()
        merged_ctx: list[dict[str, Any]] = []
        for it in bg + buf + list(batch):
            mid = str(it.get("message_id") or "")
            if mid and mid in seen_ids:
                continue
            if mid:
                seen_ids.add(mid)
            merged_ctx.append(it)
        bot_rec = {
            "message_id": f"bot_{int(bot_ts)}",
            "sender_name": self._bot_names()[0] if self._bot_names() else "机器人",
            "sender_id": str(getattr(self, "_last_self_id", "") or ""),
            "is_self": True, "content": bot_text, "ts": bot_ts, "time": "",
        }
        full_ctx = [bot_rec] + merged_ctx[-24:]

        umo = f"napcat:GroupMessage:{group_id}"
        try:
            mgr = getattr(self, "_followup", None)
            sess = mgr.session(group_id) if mgr is not None else None
            if sess and sess.get("umo"):
                umo = str(sess.get("umo"))
        except Exception:
            pass

        timeout = max(2.0, _as_float(self._cfg("judge_timeout_seconds", 20.0), 20.0))
        res = await self._run_planner_decision(
            group_id=group_id,
            context_records=full_ctx,
            target_records=list(batch),
            scene_kind="followup",
            bot_last_text=bot_text,
            umo=umo,
            timeout=timeout,
        )
        act = str(res.get("action") or "no_reply")
        chosen = str(res.get("chosen_message_id") or "")
        should = act == "reply" and bool(chosen)
        out = {
            "should_reply": should,
            "action": act,
            "target_message_id": chosen if should else "",
            "thought": str(res.get("thought") or ""),
            "reply_intent": str(res.get("reply_intent") or ""),
            "reply_style": str(res.get("reply_style") or "简短表达"),
            "reason": "followup_judge_yes" if should else ("followup_judge_wait" if act == "wait" else f"followup_{act}"),
        }
        self._ledger({
            "ts": time.time(), "time": _now_text(), "group": group_id,
            "sender": "followup", "sender_id": "", "message_id": chosen or "",
            "content": f"[followup batch x{len(batch)}]",
            "dry_run": self._gate_mode() != "enforce", "mode": self._gate_mode(),
            "action": "followup_judge",
            "act": bool(should),
            "reason": out["reason"],
            "followup": {
                "stage": "planner_unified", "action": act, "batch_count": len(batch),
                "provider_id": str(res.get("provider_id") or ""), "judge_reason": str(res.get("thought") or ""),
                "reply_intent": out["reply_intent"], "judge_target_message_id": chosen if should else "",
                "latency_ms": res.get("latency_ms"), "raw_preview": res.get("raw_preview"),
            },
        })
        return out

    async def _followup_reply(
        self,
        group_id: str,
        umo: str,
        prompt: str,
        token: str,
        source_event: Any = None,
        stop_signal: Any = None,
        target_record: dict[str, Any] | None = None,
    ) -> None:
        """第 2 段：AgentWakeupEvent(source="plugin") 走原生 pipeline 生成并发送续聊。"""
        _tr = target_record or {}
        _sid = str(_tr.get("sender_id") or "")
        _obs = {str(x).strip() for x in (self._cfg("other_bot_ids", []) or [])}
        if _tr.get("is_other_bot") or (_sid and _sid in _obs):
            logger.info("%s 续聊投递硬拦截：目标属于名单 Bot（sender=%s），取消投递", LOG, _sid)
            return

        from astrbot.core.platform.agent_wakeup_event import AgentWakeupEvent
        from astrbot.core.platform.message_session import MessageSession

        umo = (
            str(umo or "").strip()
            or str(getattr(source_event, "unified_msg_origin", "") or "")
            or f"napcat:GroupMessage:{group_id}"
        )
        session = MessageSession.from_str(umo)
        platform = self.context.get_platform_inst(session.platform_id)
        if platform is None:
            raise RuntimeError(f"找不到平台适配器: {session.platform_id}")

        target_record = target_record or {}
        try:
            buf = list(self._state(group_id).get("buffer") or [])
            self_qq = str(getattr(self, "_last_self_id", "") or "")
            live_ctx = planner_mod.format_planner_lines(buf, self_qq=self_qq, max_items=12, max_chars=2600)
            if live_ctx:
                prompt = (
                    "（下面附当前最新群聊现场供核对说话对象；其中 (我) 是你刚说的话）\n"
                    + live_ctx
                    + "\n\n" + str(prompt or "")
                )
        except Exception:  # noqa: BLE001
            pass
        event = AgentWakeupEvent(
            context=self.context,
            session=session,
            platform_meta=platform.meta(),
            prompt=prompt,
            source="plugin",
            source_id=followup_mod.FOLLOWUP_SOURCE_ID,
            role="member",
            source_event=source_event,
        )
        if stop_signal is not None:
            event.set_extra("_background_stop_signal", stop_signal)
        event.message_obj.group_id = str(group_id)
        event.set_extra("_send_gate_internal", True)
        event.set_extra(followup_mod.FOLLOWUP_WAKEUP_EXTRA, token)

        target_message_id = str(target_record.get("message_id") or "")
        sender_of_target = str(target_record.get("sender_id") or "")
        other_bots_set = {str(x).strip() for x in (self._cfg("other_bot_ids", []) or [])}
        if target_record.get("is_other_bot") or (sender_of_target and sender_of_target in other_bots_set):
            logger.info("%s 续聊投递硬拦截：目标发送者属于 other_bot_ids 名单 Bot（sender=%s），取消投递", LOG, sender_of_target)
            return
        trigger_payload = {
            "plugin": PLUGIN_NAME,
            "reason": "followup_reply",
            "path": "followup",
            "target_message_id": target_message_id,
        }
        event.set_extra(TRIGGER_MARK_EXTRA, trigger_payload)
        event.set_extra("active_reply_triggered", trigger_payload)
        event.set_extra("reply_turn_mode", "followup_allowed")
        event.set_extra("reply_target_id", target_message_id)
        event.set_extra("reply_context_injected", True)
        event.set_extra("reply_turn_mode", "proactive_allowed")
        event.set_extra("reply_turn_intent", str(prompt or ""))
        event.set_extra("reply_target_id", target_message_id)
        event.set_extra("reply_context_injected", True)
        if target_message_id:
            event.set_extra(TRIGGER_TARGET_EXTRA, target_message_id)
        mode = self._proactive_reply_mode()
        if mode == "quote" and target_message_id:
            event.set_extra(TRIGGER_QUOTE_EXTRA, target_message_id)
        if mode in ("quote", "at") and target_record:
            event.set_extra(
                TRIGGER_MENTION_EXTRA,
                {
                    "mode": mode,
                    "message_id": target_message_id,
                    "sender_id": str(target_record.get("sender_id") or ""),
                },
            )
        if mode == "auto" and target_record:
            who = str(target_record.get("sender_name") or target_record.get("sender_id") or "对方")
            hint = (
                f"（形式提示：若确认要接「{who}」的话且隔了几句插话，可在正文最前面写 [quote] 引用那条；"
                "离得近、没插话就直接自然说，不必强行 [at]；不确定对方是不是在跟你说话就调用 keep_silent。）"
            )
            full_text = str(event.message_str or "") + "\n" + hint
            event.message_str = full_text
            event.message_obj.message_str = full_text
            if event.message_obj.message and isinstance(
                event.message_obj.message[0], Plain
            ):
                event.message_obj.message[0].text = full_text

        await self.context.get_event_queue().put(event)
        logger.info(
            "%s 续聊跟进已投递原生管线: group=%s target=%s sender=%s(%s) mode=%s",
            LOG,
            group_id,
            target_message_id,
            str(target_record.get("sender_name") or ""),
            str(target_record.get("sender_id") or ""),
            mode,
        )

    def _bot_names(self) -> list[str]:
        raw = self._cfg("bot_names", None)
        names: list[str] = []
        if isinstance(raw, list):
            names = [str(x).strip() for x in raw if str(x).strip()]
        if not names:
            match = re.search(r"我是([^\s，,。；;：:]{1,8})", self._persona())
            if match:
                names = [match.group(1)]
        return names

    def _addressed_to_bot_by_name(self, text: str) -> bool:
        lowered = (text or "").lower()
        return any(
            len(name) >= 2 and name.lower() in lowered for name in self._bot_names()
        )

    def _planner_interest_profile(self, group_id: str = "") -> str:
        """兴趣引力文本（自然语言口味，不向模型展示机械权重分数）。"""
        try:
            parts: list[str] = []
            raw_int = self._cfg("interest_groups", [])
            groups = normalize_interest_groups(raw_int) if isinstance(raw_int, list) else normalize_interests(
                self._json_cfg("global_interests", DEFAULT_GLOBAL_INTERESTS)
            )
            fav = [g for g in groups if g.get("proactive", True) and _as_float(g.get("weight"), 50) >= 60]
            normal = [g for g in groups if g.get("proactive", True) and _as_float(g.get("weight"), 50) < 60]
            passive = [g for g in groups if not g.get("proactive", True)]
            def _names(lst):
                return "、".join(g["name"] for g in lst if g.get("name"))
            if fav:
                parts.append(f"平时比较喜欢、聊到会有兴致的：{_names(fav)}")
            if normal:
                parts.append(f"一般般、随缘看看的：{_names(normal)}（不排斥，但不会专门为了这些话题硬凑话）")
            if passive:
                parts.append(f"别人聊到也能跟着聊两句、但不会主动挑头的：{_names(passive)}")
            if group_id:
                schemes = self._cfg("group_topic_schemes", None)
                if isinstance(schemes, list):
                    profiles = normalize_group_schemes(schemes)
                else:
                    profiles = self._json_cfg("group_profiles", normalize_group_schemes(DEFAULT_GROUP_TOPIC_SCHEMES))
                prof = profiles.get(str(group_id)) if isinstance(profiles, dict) else None
                raw_topics = prof.get("topics") if isinstance(prof, dict) else None
                t_list = []
                if isinstance(raw_topics, list):
                    t_list = [x for x in raw_topics if isinstance(x, dict) and x.get("name")] if (raw_topics and isinstance(raw_topics[0], dict)) else parse_topic_lines(raw_topics)
                ga = [t["name"] for t in t_list if t.get("proactive", True) and t.get("name")]
                gp = [t["name"] for t in t_list if not t.get("proactive", True) and t.get("name")]
                if ga:
                    parts.append(f"在这个群里比较愿意聊的：{'、'.join(ga)}")
                if gp:
                    parts.append(f"在这个群里随缘看、不刻意凑的：{'、'.join(gp)}")
            return "\n".join(parts)
        except Exception:
            return ""

    async def _habitat_mood_snapshot(self) -> str:
        """只读查询 inner_habitat 内生状态服务，返回当前心情与精力摘要（纯内存查询，不调用模型）。"""
        if not callable(globals().get("require_service")):
            return ""
        try:
            svc = await require_service(
                self.context, "acceleratoryue/astrbot_plugin_inner_habitat", "habitat-state", timeout=0
            )
            if svc is None:
                return ""
            st = await svc.status()
            if not isinstance(st, dict):
                return ""
            mood = str(st.get("mood") or "").strip()
            phase = str(st.get("bio_phase") or "").strip()
            desire = float(st.get("reply_desire", 1.0) or 1.0)
            parts = []
            if mood:
                parts.append(mood[:200])
            if phase:
                parts.append(f"精力状态 {phase}")
            if desire < 0.6:
                parts.append("当前说话欲望偏低，容易犯困或不想凑热闹")
            elif desire > 1.15:
                parts.append("当前精神状态比较活跃")
            return "；".join(parts)[:300]
        except Exception:
            return ""


    def _record_plan_action(self, group_id: str, thought: str, action: str, outcome: str) -> None:
        try:
            st = self._state(group_id)
            pl = st.get("plan_log")
            if pl is None:
                pl = deque(maxlen=24)
                st["plan_log"] = pl
            pl.append({"ts": time.time(), "thought": str(thought or "")[:120], "action": action, "outcome": str(outcome or "")[:80]})
        except Exception:
            pass


    async def _run_planner_decision(
        self,
        *,
        group_id: str,
        context_records: list[dict[str, Any]],
        target_records: list[dict[str, Any]],
        scene_kind: str = "proactive",
        bot_last_text: str = "",
        umo: str = "",
        timeout: float | None = None,
        extra_image_urls: list[str] | None = None,
    ) -> dict[str, Any]:
        """统一 Planner 决策核心（主动判词与续聊窗口共用同一模型、同一 Prompt、同一解析器）。"""
        self_qq = str(getattr(self, "_last_self_id", "") or "")
        provider_id = self._judge_provider_id()
        if callable(getattr(self.context, "get_provider_by_id", None)) and provider_id:
            try:
                if self.context.get_provider_by_id(provider_id) is None:
                    provider_id = ""
            except Exception:
                provider_id = ""
        if not provider_id and umo:
            try:
                provider_id = str(await self.context.get_current_chat_provider_id(umo) or "")
            except Exception:
                provider_id = ""
        if not provider_id:
            return {"action": "no_reply", "should_reply": False, "thought": "无可用判词模型", "reason": "planner_no_provider", "engine": "llm_planner", "provider_id": ""}

        budget = timeout if timeout is not None else _as_float(
            self._cfg("judge_timeout_seconds", 20.0), 20.0
        )
        budget = max(2.0, float(budget or 20.0))

        other_bots_set = {str(x).strip() for x in (self._cfg("other_bot_ids", []) or [])}
        clean_targets = [
            tr for tr in target_records
            if not tr.get("is_other_bot")
            and not tr.get("is_bot")
            and str(tr.get("sender_id") or "").strip() not in other_bots_set
        ]
        if not clean_targets and target_records:
            # 所有目标候选都是名单 Bot：直接判 no_reply 不调用模型，节省开销
            self._record_plan_action(group_id, "候选全是其它 Bot 的消息，不接", "no_reply", "Bot 防护拦截")
            return {"action": "no_reply", "should_reply": False, "thought": "候选全是其它 Bot 的消息", "reason": "planner:no_reply(bot_target_blocked)", "engine": "llm_planner", "provider_id": "", "latency_ms": 0, "chosen_message_id": "", "reply_intent": "", "reply_style": "简短表达", "decision": {"action": ACTION_SILENCE, "reason": "planner:no_reply(bot_target_blocked)", "score": 0.0}}
        target_records = clean_targets or target_records

        bot_names = self._bot_names()
        t_ids = {str(r.get("message_id") or "") for r in target_records if r.get("message_id")}
        ctx_text, alias_map, _ = planner_mod.format_planner_numbered_lines(
            context_records, bot_names=bot_names, self_qq=self_qq, target_ids=t_ids,
            max_items=max(6, _as_int(self._cfg("planner_context_items", 14), 14, 4)),
        )
        extra_lines: list[str] = []
        idx_base = len(alias_map)
        covered_mids = {str(v.get("message_id") or "") for v in alias_map.values()}
        for tr in target_records:
            mid = str(tr.get("message_id") or "")
            if not mid or mid in covered_mids:
                continue
            idx_base += 1
            al = f"m{idx_base}"
            alias_map[al] = tr
            covered_mids.add(mid)
            sn = str(tr.get("sender_name") or "群友")
            btag = "[Bot]" if (tr.get("is_bot") or tr.get("is_other_bot")) else ""
            extra_lines.append(f"{al} [当前] {btag}{sn}: {str(tr.get('content') or '')[:240]}")
        if extra_lines:
            ctx_text = (ctx_text + "\n" + "\n".join(extra_lines)).strip()

        tsumm_lines: list[str] = []
        for tr in target_records[:8]:
            mid = str(tr.get("message_id") or "")
            al = next((k for k, v in alias_map.items() if mid and str(v.get("message_id") or "") == mid), None)
            tag_id = al or mid or "?"
            sn = str(tr.get("sender_name") or "群友")
            tsumm_lines.append(f"- {tag_id} 「{sn}」说：{str(tr.get('content') or '')[:240]}")
        target_summary = "\n".join(tsumm_lines)

        raw_imgs: list[str] = []
        for tr in target_records:
            for u in (tr.get("image_urls") or []):
                su = str(u or "").strip()
                if su and su not in raw_imgs:
                    raw_imgs.append(su)
        for u in (extra_image_urls or []):
            if u and u not in raw_imgs:
                raw_imgs.append(u)
        image_urls: list[str] = []
        target_text_preview = target_summary
        if raw_imgs:
            try:
                prep, image_urls = await asyncio.to_thread(
                    followup_mod.prepare_judge_images,
                    [{"content": target_summary, "image_urls": raw_imgs[:planner_mod.MAX_PLANNER_IMAGES]}],
                    max_images=planner_mod.MAX_PLANNER_IMAGES, max_side=1024,
                )
                if prep:
                    target_text_preview = str(prep[0].get("content") or target_summary)
            except Exception:
                image_urls = [u for u in raw_imgs if u.startswith(("http://", "https://", "data:image/"))][:planner_mod.MAX_PLANNER_IMAGES]

        hab_mood = await self._habitat_mood_snapshot()
        st = self._state(group_id)
        plog_block = planner_mod.build_plan_log_block(list(st.get("plan_log") or []), limit=6)

        sys_prompt = planner_mod.build_planner_system_prompt(
            bot_names=bot_names,
            persona=self._persona(),
            behavior_style=str(self._cfg("behavior_style", "") or ""),
            group_chat_prompt=str(self._cfg("group_chat_prompt", planner_mod.DEFAULT_GROUP_CHAT_PROMPT) or planner_mod.DEFAULT_GROUP_CHAT_PROMPT),
            interest_block=self._planner_interest_profile(group_id),
            self_qq=self_qq,
            scene_kind=scene_kind,
        )
        user_parts = [planner_mod.build_planner_user_prompt(
            numbered_context=ctx_text,
            target_summary=target_text_preview,
            plan_log_block=plog_block,
            scene_kind=scene_kind,
            bot_last_text=bot_last_text,
        )]
        if hab_mood:
            user_parts.append(f"【你此刻的内生身心状态】\n{hab_mood}")
        extra_notes: list[str] = []
        if other_bots_set or any(r.get("is_bot") or r.get("is_other_bot") for r in context_records):
            extra_notes.append("上下文标 [Bot] 的是其它 AI 机器人。你可以参考它们带来的话题气氛，但**不要把 [Bot] 当成聊天对象去接**——只有真人（未标 [Bot]）说的话才值得主动 reply；如果这批窗口新消息主要是 [Bot] 在接你的话或起哄，直接选 no_reply。")
        # detect repeated chorus
        texts_seen = [str(r.get("content") or "").strip() for r in target_records if str(r.get("content") or "").strip()]
        recent_texts = [str(r.get("content") or "").strip() for r in context_records[-10:]]
        for t_txt in set(texts_seen):
            if len(t_txt) >= 6 and recent_texts.count(t_txt) >= 3:
                extra_notes.append("这批新消息里有多人在排队复读同一句话（接龙刷屏），不要去替大家做总结或接梗凑数，选 no_reply。")
                break
        if extra_notes:
            user_parts.append("【现场注意】\n" + "\n".join(extra_notes))

        t0 = time.monotonic()
        try:
            resp = await asyncio.wait_for(
                self.context.llm_generate(
                    chat_provider_id=provider_id,
                    prompt="\n\n".join(user_parts),
                    system_prompt=sys_prompt,
                    image_urls=image_urls or None,
                    tools=None,
                    fallback_provider_ids=[],
                ),
                timeout=budget,
            )
        except Exception as exc:
            logger.debug("%s Planner 调用异常（fail-silent no_reply）: %s", LOG, exc)
            self._record_plan_action(group_id, f"（判词异常 {type(exc).__name__}）", "no_reply", "未发言")
            return {"action": "no_reply", "should_reply": False, "thought": "", "reason": f"planner_error:{type(exc).__name__}", "engine": "llm_planner", "provider_id": provider_id, "latency_ms": int((time.monotonic() - t0) * 1000)}

        raw_out = str(getattr(resp, "completion_text", "") or "")
        parsed = planner_mod.parse_planner_action(raw_out)
        latency_ms = int((time.monotonic() - t0) * 1000)

        chosen_raw = str(parsed.get("target_message_id") or "").strip()
        chosen_mid = ""
        if parsed["action"] == "reply":
            if chosen_raw in alias_map and not alias_map[chosen_raw].get("is_self"):
                chosen_mid = str(alias_map[chosen_raw].get("message_id") or "")
            elif chosen_raw:
                for r in context_records + target_records:
                    if str(r.get("message_id") or "") == chosen_raw and not r.get("is_self"):
                        chosen_mid = chosen_raw
                        break
            if not chosen_mid and target_records:
                for tr in target_records:
                    if not tr.get("is_self"):
                        chosen_mid = str(tr.get("message_id") or "")
                        break

        parsed["chosen_message_id"] = chosen_mid
        parsed["engine"] = "llm_planner"
        parsed["provider_id"] = provider_id
        parsed["latency_ms"] = latency_ms
        parsed["raw_preview"] = raw_out[:240]
        parsed["reason"] = f"planner:{parsed['action']}({parsed.get('thought') or ''})"
        parsed["decision"] = {
            "action": ACTION_REPLY if parsed["action"] == "reply" else (ACTION_WAIT if parsed["action"] == "wait" else ACTION_SILENCE),
            "reason": parsed["reason"],
            "score": 1.0 if parsed["action"] == "reply" else 0.0,
            "decision_policy": "llm_planner_mai",
            "details": {"thought": parsed.get("thought"), "reply_intent": parsed.get("reply_intent"), "latency_ms": latency_ms},
        }
        self._record_plan_action(
            group_id,
            parsed.get("thought") or "",
            parsed["action"],
            f"选定目标 {chosen_mid}" if parsed["action"] == "reply" and chosen_mid else ("主动决定保持沉默" if parsed["action"] == "no_reply" else "选择再等等看"),
        )
        return parsed


    async def _judge(
        self,
        event: AstrMessageEvent,
        group_id: str,
        state: dict[str, Any],
        target: dict[str, Any],
        *,
        timeout: float | None = None,
        prefilter_reason: str = "",
    ) -> tuple[bool, str, dict[str, Any]]:
        """统一 Planner 主动判词入口（保持旧三元组签名供现有调度代码调用）。"""
        res = await self._run_planner_decision(
            group_id=group_id,
            context_records=list(state.get("buffer") or []),
            target_records=[target],
            scene_kind="proactive",
            umo=str(getattr(event, "unified_msg_origin", "") or ""),
            timeout=timeout,
        )
        act = bool(res.get("action") == "reply" and res.get("chosen_message_id"))
        if act:
            ob_ids = {str(x).strip() for x in (self._cfg("other_bot_ids", []) or [])}
            # 若 Planner 选择的 target 是名单 Bot，或传入的目标本身是名单 Bot，硬否决
            target_sid = str(target.get("sender_id") or "").strip()
            chosen_rec = self._find_buffer_record(group_id, str(res.get("chosen_message_id") or ""))
            chosen_sid = str((chosen_rec or {}).get("sender_id") or "")
            if target_sid in ob_ids or (chosen_sid and chosen_sid in ob_ids):
                self._record_plan_action(group_id, "目标是名单 Bot，硬拦截不接", "no_reply", "Bot 防护拦截")
                return False, "planner:bot_target_blocked", {**res, "action": "no_reply", "chosen_message_id": ""}
        return act, str(res.get("reason") or "planner:no"), res

    async def _current_conversation(self, event: AstrMessageEvent):
        manager = getattr(self.context, "conversation_manager", None)
        if manager is None:
            return None, ""
        try:
            cid = await manager.get_curr_conversation_id(event.unified_msg_origin)
            if not cid:
                cid = await manager.new_conversation(
                    event.unified_msg_origin, event.get_platform_id()
                )
            if not cid:
                return None, ""
            conversation = await manager.get_conversation(event.unified_msg_origin, cid)
            return conversation, str(cid)
        except Exception as exc:  # noqa: BLE001
            logger.warning("%s 获取对话失败: %s", LOG, exc)
            return None, ""

    def _use_target_only_prompt(self) -> bool:
        mode = str(self._cfg("prompt_context_mode", "auto") or "auto").strip()
        if mode == "target_only":
            return True
        if mode == "full":
            return False
        # auto: 优先通过官方插件服务或注册表检查 context_aware 是否启用；旧环境回退目录检查。
        ctx = getattr(self, "context", None)
        bridge = getattr(self, "_context_aware_bridge", None)
        if (bridge is not None and bridge.ready) or probe_service(
            ctx, "木有知/astrbot_plugin_context_aware", "context-cleanup"
        ):
            return True
        try:
            getter = getattr(ctx, "get_registered_star", None)
            if callable(getter):
                meta = getter("astrbot_plugin_context_aware")
                if meta is not None and getattr(meta, "activated", False):
                    return True
        except Exception:
            pass
        try:
            return (
                Path(__file__).resolve().parent.parent / "astrbot_plugin_context_aware"
            ).is_dir()
        except Exception:
            return False

    async def _force_main_chat_provider(self, event: AstrMessageEvent) -> str:
        """把主动回复固定到当前会话的聊天模型，避免落到 functional_provider。

        AstrBot 会把插件构造的 ProviderRequest 视为功能性请求，默认优先使用
        provider_settings.functional_provider_id。主动回复仍应使用主聊天模型，
        因此显式设置 selected_provider。
        """
        if not self._bool("use_main_chat_provider", True):
            return ""
        try:
            provider_id = await self.context.get_current_chat_provider_id(
                event.unified_msg_origin
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("%s 获取主聊天模型失败，沿用 AstrBot 默认选择: %s", LOG, exc)
            return ""
        if provider_id:
            event.set_extra("selected_provider", str(provider_id))
            logger.info("%s 主动回复使用主聊天模型: %s", LOG, provider_id)
        return str(provider_id or "")

    def _dispatch_prompt(
        self, group_id: str, state: dict[str, Any], target: dict[str, Any], reason: str
    ) -> str:
        """MaiBot reply_group 式触发提示（方向与意图交接给 Replyer）。"""
        bot_names = self._bot_names()
        bot_name = bot_names[0] if bot_names else "机器人"
        window = _as_int(self._cfg("context_window", 20), 20, 1)
        buf = list(state.get("buffer") or [])[-max(6, window):]
        dlines: list[str] = []
        for item in buf:
            sn = str(item.get("sender_name") or item.get("sender_id") or "?")
            is_me = bool(item.get("is_self"))
            name = f"{bot_name}(你)" if is_me else sn
            tags = ""
            if not is_me and (item.get("is_other_bot") or item.get("is_bot")):
                tags = "[Bot] "
            elif not is_me:
                pres = item.get("presence") if isinstance(item.get("presence"), dict) else {}
                if pres.get("at_bot") or pres.get("quoted_bot"):
                    tags = "[回你] "
            t = str(item.get("time") or "")
            if len(t) >= 8 and t[-8:].count(":") == 2:
                t = t[-8:][:5]
            content = str(item.get("content") or "")[:260]
            dlines.append(f"[{t}] {tags}{name}：{content}（ID:{item.get('message_id')}）")
        dialogue_block = "\n".join(dlines)

        thought = ""
        pstyle = str(target.get("__planner_style") or "简短表达").strip() or "简短表达"
        r_clean = str(reason or "")
        m_th = re.search(r"planner:reply\((.*)\)$", r_clean)
        if m_th:
            thought = m_th.group(1).strip()

        t_name = str(target.get("sender_name") or "群友")
        t_content = str(target.get("content") or "")
        target_block = f"现在{t_name}说的：「{t_content}」。引起了你的注意。"

        extra_blocks: list[str] = []
        q_info = target.get("_quoted_info") if isinstance(target.get("_quoted_info"), dict) else None
        if q_info and q_info.get("content"):
            extra_blocks.append(
                f"【目标消息引用的原消息（本次要接的话头在这）】{q_info.get('sender_name') or '对方'} 说的：「{q_info.get('content')}」\n"
                "锚定提醒：对方用「引用」特意指回了这条原话，你要接的话头就是它；后续插进来的表情包或图片仅供感受气氛，不要把评论对象搞混。"
            )
        turn = target.get("turn") if isinstance(target.get("turn"), list) else []
        if len(turn) > 1:
            extra_blocks.append(
                "【对方连着发的几句话（合起来看）】\n" + "\n".join(f"- {x.get('content')}" for x in turn if isinstance(x, dict))
            )

        intent_text = str(target.get("__planner_intent") or "").strip() or thought or "顺着当前正在聊的话题，自然接一句自己想说的话"
        pstyle_cfg = str(self._cfg("reply_style", "") or "").strip()
        pstyle_block = (
            "本轮篇幅：简短口语一两句就好，不要写成小作文。" if pstyle != "正常回复"
            else "本轮篇幅：正常自然回复，说清楚即可不必冗长。"
        )

        parts = [
            "你正在群里聊天，下面是群里最近正在聊的内容，其中标注(你)的发言是你自己说的，请注意区分:",
            dialogue_block,
            target_block,
        ]
        parts.extend(extra_blocks)
        parts.append(f"你的想法是：{thought or '觉得有点意思，想顺着接一句'}")
        parts.append(f"本轮回复意图与方向（紧扣想法，用自己的口吻自然说）：\n{intent_text}")
        if pstyle_cfg:
            parts.append(f"说话风格参考：{pstyle_cfg[:200]}")
        parts.append(pstyle_block)
        parts.append("看清群里每句话是谁在说、在回谁（注意 [Bot]、[回你] 和引用关系）；只输出要发的话本身，不要解释过程。")
        if str(target.get("sender_id") or "").strip() in {str(x) for x in (self._cfg("other_bot_ids", []) or [])}:
            parts.append("（这条目标来自其他 Bot：只有当你真有特别想接的兴致时才回一句短的，客套捧场话就别回，可用 keep_silent。）")
        mode = self._proactive_reply_mode()
        form_hint = ""
        if mode == "auto":
            form_hint = self._auto_mention_hint(state, target, group_id)
            # append intervening reminder lines from original auto_mention_hint (it already computes them)
        elif mode == "quote":
            form_hint = (
                "引用说明：本轮是主动回复，系统会自动引用目标消息。"
                "不要输出 [quote]、[引用]、[reply] 或 [quote:消息ID] 等引用标签，"
                "只输出正文。"
            )
        elif mode == "at":
            form_hint = (
                "提及说明：本轮是主动回复，系统会自动 @ 目标发言者。"
                "不要自己输出 [at]、[@] 或 [mention] 等标签，只输出正文。"
            )
        else:
            form_hint = (
                "提及说明：本轮是主动回复，不引用也不 @，直接发一条普通消息。"
                "不要输出 [quote]、[引用]、[at]、[@] 等标签，只输出正文。"
            )
        return "\n\n".join(parts) + "\n\n" + form_hint + "\n不要长篇解释；日常闲聊不用面面俱到，没表达欲或觉得事不关己就调用 keep_silent。"

    def _auto_mention_hint(
        self,
        state: dict[str, Any],
        target: dict[str, Any],
        group_id: str,
    ) -> str:
        """auto 模式：只陈述事实和判断顺序，形式由模型自己选。"""

        sender_name = str(target.get("sender_name") or "").strip()
        sender_id = str(target.get("sender_id") or "").strip()
        who = sender_name or sender_id or "对方"
        parts = [
            "形式说明：本轮是主动回复候选（接不接由你结合心情与对方态度判断）。候选目标是 ",
            f"「{who}」",
        ]
        if sender_id and sender_id != sender_name:
            parts.append(f"（QQ {sender_id}）")
        parts.append(" 的那条消息。\n")
        parts.append(
            "自己判断用哪种形式，按顺序过一遍：\n"
            f"1. 目标后面已经插进了别人的话、或隔了一会儿才回 → 用 [quote] 引用{who}那条；\n"
            f"2. 要把{who}叫过来、催一句、点名确认，或回应的人不是当前发言人 "
            "→ 用 [at] 或 [at:" + who + "]；\n"
            "3. 对方刚说完、你紧接着在聊，什么都没加就直接发。\n"
            "引用和 @ 可以叠加，但同一个对象不必两个都写。"
            "标签写在这条消息最前面，发出去会被系统吃掉，正文里不要解释。\n"
        )
        try:
            unread = [
                item
                for item in self._buffer_after(state, target)
                if not item.get("is_self") and not item.get("is_bot")
            ]
        except Exception:  # noqa: BLE001
            unread = []
        if unread:
            parts.append(
                f"（目标之后已经有 {len(unread)} 条别人插话，引用几乎必要。）\n"
            )
        streak = _as_int(state.get("consecutive_quote"), 0, 0)
        last_at = _as_float(state.get("consecutive_quote_at"), 0.0)
        if last_at and time.time() - last_at > 1800:
            # 隔了半小时以上的旧计数不再用来提醒。
            streak = 0
        if streak >= AUTO_QUOTE_REMINDER_AFTER and not unread:
            parts.append(
                f"（连续 {streak} 条主动回复都用了引用，中间没人插话；"
                "这条可以不加引用。）\n"
            )
        return "".join(parts)

    def _local_agent_runner(self) -> bool:
        """只有 local agent runner 会触发 OnWaitingLLMRequest。"""
        try:
            config = self.context.get_config()
            runner = config.get("agent_runner", {}) or {}
            return str(runner.get("runner_type", "local") or "local") == "local"
        except Exception:
            return True

    def _defer_active_decision(self) -> bool:
        """send_gate 真实窗口启用时，主动决策推迟到窗口合并之后。"""
        if not self._local_agent_runner():
            if not getattr(self, "_warned_nonlocal_agent", False):
                self._warned_nonlocal_agent = True
                logger.warning(
                    "%s 当前 agent_runner 不是 local，send_gate waiting hook 不会触发；"
                    "主动回复退回非延迟判断，发送门控窗口不生效",
                    LOG,
                )
            return False
        if not self._bool("send_gate_enable", False):
            return False
        return self._is_enforce()

    def _send_gate_group_in_scope(self, group_id: str) -> bool:
        if not self._bool("send_gate_enable", False):
            return False
        mode = self._gate_mode()
        if mode == "off":
            return False
        key = (
            "send_gate_enforce_groups"
            if mode == "enforce"
            else "send_gate_enabled_groups"
        )
        groups = self._cfg(key, [])
        if not isinstance(groups, list):
            groups = [groups]
        groups = {str(x).strip() for x in groups if str(x).strip()}
        return not groups or str(group_id) in groups

    def _find_buffer_record(
        self, group_id: str, message_id: str
    ) -> dict[str, Any] | None:
        target = str(message_id or "")
        if not target:
            return None
        try:
            for item in reversed(self._state(group_id).get("buffer", [])):
                if str(item.get("message_id") or "") == target:
                    return item
        except Exception:
            return None
        return None

    async def _resolve_quoted_record(self, group_id: str, record: dict[str, Any]) -> dict[str, Any] | None:
        """解析触发消息所引用（Reply）的原消息，返回其作者、文本与图片源列表。"""

        reply_to = str(record.get("reply_to") or "").strip()
        if not reply_to:
            m = re.search(r"\[(?:引用|quote)[:：](\d{4,})\]", str(record.get("content") or ""))
            if m:
                reply_to = m.group(1)
        if not reply_to:
            return None

        def _from_dict(r: dict[str, Any]) -> dict[str, Any]:
            imgs = r.get("image_local_paths") or r.get("image_urls") or []
            content = str(r.get("content") or "").strip()
            return {
                "has_forward": bool(r.get("has_forward")),
                "message_id": str(r.get("message_id") or reply_to),
                "sender_name": str(r.get("sender_name") or ""),
                "sender_id": str(r.get("sender_id") or ""),
                "content": content[:600],
                "image_sources": [str(x) for x in imgs if str(x)][:4],
            }

        try:
            for item in reversed(list(self._state(group_id).get("buffer") or [])):
                if str(item.get("message_id") or "") == reply_to and isinstance(item, dict):
                    return _from_dict(item)
        except Exception:  # noqa: BLE001
            pass

        # 本地缓冲未命中时用平台只读接口限时拉取原消息（非模型调用）
        try:
            bot = None
            try:
                platforms = self.context.platform_manager.get_insts()
                for p in platforms or []:
                    if str(getattr(p, "name", "")) != "webchat":
                        bot = p
                        break
            except Exception:  # noqa: BLE001
                bot = None
            if bot is None or not hasattr(bot, "call_action"):
                return None
            mid_val: Any = int(reply_to) if reply_to.isdigit() else reply_to
            raw = await asyncio.wait_for(bot.call_action("get_msg", message_id=mid_val), timeout=3.0)
            data = raw.get("data") if isinstance(raw, dict) and isinstance(raw.get("data"), dict) else raw
            if not isinstance(data, dict):
                return None
            sender = data.get("sender") or {}
            sname = str(sender.get("card") or sender.get("nickname") or data.get("sender_id") or "")
            sid = str(data.get("user_id") or data.get("sender_id") or sender.get("user_id") or "")
            texts: list[str] = []
            imgs: list[str] = []
            msg_parts = data.get("message") if isinstance(data.get("message"), list) else []
            for seg in msg_parts:
                if not isinstance(seg, dict):
                    continue
                tp = str(seg.get("type") or "")
                dat = seg.get("data") or {}
                if tp == "text":
                    texts.append(str(dat.get("text") or ""))
                elif tp == "image":
                    src = str(dat.get("path") or dat.get("file") or dat.get("url") or "")
                    if src and Path(src).is_file():
                        imgs.append(src)
                    elif dat.get("url"):
                        imgs.append(str(dat.get("url")))
                    elif src:
                        imgs.append(src)
            content = ("".join(texts).strip() or (f"[图片x{len(imgs)}]" if imgs else ""))
            if not content and not imgs:
                return None
            return {"message_id": reply_to, "sender_name": sname, "sender_id": sid, "content": content, "image_sources": imgs[:4]}
        except Exception:  # noqa: BLE001
            return None

    async def _commit_active_dispatch(
        self,
        event: AstrMessageEvent,
        state: dict[str, Any],
        group_id: str,
        record: dict[str, Any],
        reason: str,
        prefilter_reason: str,
    ) -> tuple[str, str]:
        cooldown_seconds = max(0, _as_int(self._cfg("cooldown_seconds", 120), 120, 0))
        sender_id = str(record.get("sender_id") or "")
        # 先完成可能失败的 provider/prompt 步骤，再一次性写入节奏状态。
        # 这样 provider 失败时不需要回滚 dispatches/cooldown，避免额度泄漏。
        try:
            record["_quoted_info"] = await self._resolve_quoted_record(group_id, record)
            if record["_quoted_info"]:
                q_c = str(record["_quoted_info"].get("content") or "")
                if record["_quoted_info"].get("has_forward") or any(k in q_c for k in ("转发", "非文本")) or q_c.startswith("[图片"):
                    try:
                        svc = await self._get_forward_reader_service()
                        if svc is not None:
                            exp = str(await svc.expand_event(event, max_chars=1600) or "").strip()
                            if exp:
                                record["_quoted_info"]["forward_expanded"] = exp
                    except Exception:  # noqa: BLE001
                        pass
                event.set_extra("attention_quoted_info", record["_quoted_info"])
        except Exception:  # noqa: BLE001
            record["_quoted_info"] = None
        provider_id = await self._force_main_chat_provider(event)
        prompt = self._dispatch_prompt(group_id, state, record, reason)
        dispatch_now = time.time()
        state["cooldown_until"] = dispatch_now + cooldown_seconds
        state["dispatches"].append(dispatch_now)
        state["user_dispatches"].setdefault(sender_id, deque(maxlen=20)).append(
            dispatch_now
        )
        state["last_dispatch_sender"] = sender_id
        state["last_proactive_at"] = dispatch_now
        state["messages_since_proactive"] = 0
        state["last_proactive_got_reply"] = False
        state["awaiting_reply"] = True
        state["last_target_sender"] = sender_id
        state["active_candidate_pending"] = None
        path = reason.split("(", 1)[0]
        trigger_payload = {
            "plugin": PLUGIN_NAME,
            "reason": reason,
            "path": path,
            "target_message_id": str(record.get("message_id") or ""),
            "prefilter": prefilter_reason,
        }
        target_message_id = str(record.get("message_id") or "")
        event.set_extra(TRIGGER_MARK_EXTRA, trigger_payload)
        event.set_extra("active_reply_triggered", trigger_payload)
        event.set_extra("reply_turn_mode", "proactive_allowed")
        event.set_extra("reply_turn_intent", str(record.get("__planner_intent") or reason or ""))
        event.set_extra("reply_target_id", target_message_id)
        event.set_extra("reply_context_injected", True)
        mode = self._proactive_reply_mode()
        # 目标 ID 始终记账：发送后写入 sent_targets，发送前复核按它取快照。
        event.set_extra(TRIGGER_TARGET_EXTRA, target_message_id)
        if mode == "quote":
            # smart_reply_tag 识别该 extra 并强制引用；auto 不能设，否则会被强制。
            event.set_extra(TRIGGER_QUOTE_EXTRA, target_message_id)
        if mode in ("quote", "at"):
            # 只有锁定形式时才由本插件插入消息段；auto 交给模型输出的标签。
            event.set_extra(
                TRIGGER_MENTION_EXTRA,
                {
                    "mode": mode,
                    "message_id": target_message_id,
                    "sender_id": str(record.get("sender_id") or ""),
                },
            )
        logger.info(
            "%s 触发主动回复: %s | %s | target=%s",
            LOG,
            record.get("sender_name", ""),
            reason,
            record.get("message_id", ""),
        )
        return prompt, provider_id

    def _candidate_pool_mode(self) -> str:
        raw = str(self._cfg("candidate_pool_mode", "off") or "off").strip().lower()
        return raw if raw in CANDIDATE_POOL_MODES else "off"

    def _pool_score(
        self, record: dict[str, Any], group_id: str
    ) -> tuple[float, list[str]]:
        """候选池的本地粗评：只用零成本信号，不调模型。

        灰测阶段只看「谁更值得被回复」，不做任何派发决定。
        """

        text = str(record.get("content") or "")
        score = 0.0
        signals: list[str] = []
        if self._keyword_hit(group_id, text):
            score += 3.0
            signals.append("keyword")
        if impulse_cue(text):
            score += 2.0
            signals.append("impulse")
        presence = record.get("presence") or {}
        kind = str(presence.get("kind") or "")
        if kind == "quote_same":
            score += 1.0
            signals.append("quote_same")
        elif kind in ("quote_bare", "quote_mixed"):
            score += 0.8
            signals.append(kind)
        elif kind == "at_many":
            score += 0.6
            signals.append("at_many")
        if self._addressed_to_bot_by_name(text):
            score += 4.0
            signals.append("bot_name")
        length = len(text.strip())
        if length:
            score += min(1.0, length / 80.0)
            signals.append(f"len{length}")
        if record.get("image_urls"):
            # 图片只是加分项：纯表情/图片不该压过一句有内容的文字。
            score += 0.1
            signals.append("media")
        return round(score, 3), signals

    def _candidate_pool_enforce(self, group_id: str) -> bool:
        if self._candidate_pool_mode() != "enforce":
            return False
        groups = self._cfg("candidate_pool_groups", [])
        if not isinstance(groups, list):
            groups = [groups]
        names = {str(x).strip() for x in groups if str(x).strip()}
        return not names or str(group_id) in names

    def _candidate_pool_observe(
        self,
        state: dict[str, Any],
        record: dict[str, Any],
        group_id: str,
    ) -> Any:
        """收集候选；enforce 模式返回该消息的等待句柄，其余模式返回 None。

        同一发送者短时间内连续发送的消息会合并成一个候选后再评分：否则
        「前半句」「后半句」会互相竞争，注定丢掉一半，评分也只看半句话。
        """

        if self._candidate_pool_mode() == "off":
            return None
        now = time.time()
        window = max(
            2.0, _as_float(self._cfg("candidate_pool_window_seconds", 8.0), 8.0)
        )
        merge_seconds = max(
            0.0,
            _as_float(self._cfg("candidate_pool_merge_seconds", 6.0), 6.0),
        )
        cap = _as_int(self._cfg("candidate_pool_max", 8), 8, 2)
        pool = state.get("candidate_pool")
        if not isinstance(pool, dict):
            pool = {
                "opened_at": now,
                "items": [],
                "task": None,
                "winner": None,
                "pool_id": uuid.uuid4().hex[:12],
            }
            state["candidate_pool"] = pool
        if (
            now - _as_float(pool.get("opened_at"), now) > window
            or len(pool["items"]) >= cap
        ):
            return None
        sender_id = str(record.get("sender_id") or "")
        text = str(record.get("content") or "")[:500]
        wait_event = None
        if self._candidate_pool_enforce(group_id):
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                wait_event = None
            else:
                wait_event = asyncio.Event()
        item = {
            "pool_id": str(pool.get("pool_id") or ""),
            "first_arrival": not pool["items"],
            "message_id": str(record.get("message_id") or ""),
            "sender_id": sender_id,
            "sender_name": str(record.get("sender_name") or ""),
            "content": text[:80],
            "text": text,
            "merged_count": 1,
            "score": 0.0,
            "signals": [],
            "ts": now,
            "event": wait_event,
        }
        previous = self._pool_merge_target(pool, sender_id, now, merge_seconds)
        if previous is not None:
            # 合并进前一条：保留它的「先到」身份，但改用最新消息作为目标。
            merged_text = f"{previous.get('text') or ''}\n{text}".strip()[:500]
            item["text"] = merged_text
            item["content"] = merged_text[:80]
            item["first_arrival"] = bool(previous.get("first_arrival"))
            item["merged_count"] = _as_int(previous.get("merged_count"), 1, 1) + 1
            previous["superseded"] = True
            previous["chosen"] = False
            prev_event = previous.get("event")
            if prev_event is not None:
                prev_event.set()
            index = pool["items"].index(previous)
            pool["items"][index] = item
        else:
            pool["items"].append(item)
        score, signals = self._pool_score({"content": item["text"]}, group_id)
        item["score"] = score
        item["signals"] = signals
        task = pool.get("task")
        if task is None or getattr(task, "done", lambda: True)():
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                # 没有事件循环（同步测试或插件未启动）时只收集不结算。
                pool["task"] = None
                return item
            pool["task"] = loop.create_task(
                self._candidate_pool_finalize(group_id, state, window)
            )
        return item

    @staticmethod
    def _pool_merge_target(
        pool: dict[str, Any],
        sender_id: str,
        now: float,
        merge_seconds: float,
    ) -> dict[str, Any] | None:
        """找同发送者、未被替代、且在合并时间内的最后一条候选。"""

        if not sender_id or merge_seconds <= 0:
            return None
        for item in reversed(pool.get("items") or []):
            if item.get("superseded"):
                continue
            if str(item.get("sender_id") or "") != sender_id:
                return None
            if now - _as_float(item.get("ts"), 0.0) > merge_seconds:
                return None
            return item
        return None

    async def _candidate_pool_wait(self, item: Any, window: float) -> bool:
        """等待池结算，返回本条是否被选中。

        异常路径只放行先到的那条：宁可按旧行为走一条，也不要多条同时冲进
        预筛与模型调用。
        """

        if not isinstance(item, dict) or item.get("event") is None:
            return True
        try:
            await asyncio.wait_for(item["event"].wait(), timeout=window + 5.0)
        except asyncio.TimeoutError:
            item["fallback"] = True
            if item.get("first_arrival"):
                logger.warning("%s 候选池结算超时，放行先到消息", LOG)
                return True
            logger.warning("%s 候选池结算超时，未选中的消息按丢弃处理", LOG)
            return False
        return bool(item.get("chosen"))

    @classmethod
    def _pool_strong(cls, item: dict[str, Any]) -> bool:
        signals = item.get("signals") or []
        return any(str(sig) in cls.POOL_STRONG_SIGNALS for sig in signals)

    def _pool_override(
        self, first: dict[str, Any], top: dict[str, Any]
    ) -> tuple[bool, str]:
        """是否用池选覆盖先到先得；返回 (是否覆盖, 原因)。

        边际分差大多只是噪声，所以默认保留先到的那条，只有明显更优才换：
        分差达到阈值，或池选带强信号而先到没有。
        """

        if top is first:
            return False, "same"
        margin = _as_float(self._cfg("candidate_pool_override_margin", 0.5), 0.5)
        delta = float(top.get("score") or 0.0) - float(first.get("score") or 0.0)
        if margin > 0 and delta >= margin:
            return True, f"margin({delta:.2f}>={margin:.2f})"
        if self._pool_strong(top) and not self._pool_strong(first):
            return True, "strong_signal"
        return False, f"marginal({delta:.2f})"

    async def _candidate_pool_finalize(
        self,
        group_id: str,
        state: dict[str, Any],
        window: float,
    ) -> None:
        try:
            await asyncio.sleep(window)
        except asyncio.CancelledError:
            raise
        pool = state.get("candidate_pool")
        if not isinstance(pool, dict):
            return
        items = list(pool.get("items") or [])
        state["candidate_pool"] = None
        if not items:
            return
        enforce = self._candidate_pool_enforce(group_id)
        pool_id = str(pool.get("pool_id") or "")
        first = items[0]
        top = first
        chosen = first
        override = False
        override_reason = "same"
        try:
            active = [item for item in items if not item.get("superseded")]
            if not active:
                active = items
            ranked = sorted(
                active, key=lambda item: float(item.get("score") or 0.0), reverse=True
            )
            top = ranked[0]
            override, override_reason = self._pool_override(first, top)
            chosen = top if override else first
        except Exception as exc:  # noqa: BLE001
            # 结算异常只放行先到消息，绝不让多条一起进入后续链路。
            logger.warning("%s 候选池结算异常，回退为先到消息: %s", LOG, exc)
            ranked = [first]
            top = first
            chosen = first
            override = False
            override_reason = "fallback_error"
        finally:
            for item in items:
                item["chosen"] = item is chosen
            # 先写入 winner 再唤醒，避免等待方读到空的池。
            pool["winner"] = chosen.get("message_id")
            for item in items:
                event = item.get("event")
                if event is not None:
                    event.set()
        chosen_id = str(chosen.get("message_id") or "")
        payload = {
            "ts": time.time(),
            "pool_id": pool_id,
            "group": group_id,
            "mode": "enforce" if enforce else "shadow",
            "candidate_count": len(items),
            "ranked": [
                {
                    "message_id": item.get("message_id"),
                    "sender": item.get("sender_name"),
                    "score": item.get("score"),
                    "signals": item.get("signals"),
                    "merged_count": _as_int(item.get("merged_count"), 1, 1),
                }
                for item in ranked[:5]
            ],
            "first_arrival": {
                "message_id": first.get("message_id"),
                "sender": first.get("sender_name"),
                "score": first.get("score"),
                "signals": first.get("signals"),
            },
            "pool_choice": {
                "message_id": top.get("message_id"),
                "sender": top.get("sender_name"),
                "score": top.get("score"),
                "signals": top.get("signals"),
            },
            "raw_choice_same": str(top.get("message_id"))
            == str(first.get("message_id")),
            "guarded_choice": {
                "message_id": chosen.get("message_id"),
                "sender": chosen.get("sender_name"),
                "score": chosen.get("score"),
                "signals": chosen.get("signals"),
            },
            "override": override,
            "override_reason": override_reason,
            "same_choice": chosen_id == str(first.get("message_id")),
        }
        try:
            path = (
                self._data_dir_path()
                / f"candidate_pool_{_dt.date.today():%Y%m%d}.jsonl"
            )
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
        except Exception as exc:  # noqa: BLE001
            logger.debug("%s 写入候选池日志失败: %s", LOG, exc)
        logger.info(
            "%s 候选池%s: %s 条候选 | 先到=%s | 排序首=%s | 实际=%s | 覆盖=%s",
            LOG,
            "执行" if enforce else "灰测",
            len(items),
            first.get("sender_name"),
            top.get("sender_name"),
            chosen.get("sender_name"),
            override_reason,
        )

    @filter.platform_adapter_type(filter.PlatformAdapterType.ALL)
    @filter.event_message_type(filter.EventMessageType.ALL, priority=2147483600)
    async def guard_other_bot_inbound(self, event: AstrMessageEvent) -> None:
        """最高优先级机器人消息拦截：阻止 other_bot_ids 名单内的 Bot 发言唤醒本机主线 LLM。"""
        try:
            if not self._bool("enable", True) or self._gate_mode() == "off":
                return
            if event.is_private_chat():
                return
            group_id = str(event.get_group_id() or "")
            if group_id and not self._group_allowed(group_id):
                return
            sender_id = str(event.get_sender_id() or "")
            other_bots = {str(x).strip() for x in (self._cfg("other_bot_ids", []) or [])}
            if sender_id and sender_id in other_bots:
                # 把名单 Bot 的话写进上下文缓冲供理解现场，然后 stop_event 阻断原生唤醒
                content = str(event.message_str or "").strip()
                if content:
                    rec = {
                        "ts": time.time(), "time": _now_text(), "group_id": group_id,
                        "message_id": str(getattr(event.message_obj, "message_id", "") or ""),
                        "sender_id": sender_id, "sender_name": str(event.get_sender_name() or ""),
                        "content": content[:2000], "reply_to": "", "is_self": False, "is_bot": True,
                        "presence": self._presence(event, str(event.get_self_id() or "")),
                    }
                    self._append_buffer(group_id, rec)
                event.stop_event()
        except Exception:
            pass


    async def on_group_message(
        self, event: AstrMessageEvent
    ) -> AsyncGenerator[Any, None]:
        if not self._bool("enable", True):
            return
        self._trace_gate_mode_migration()
        if self._gate_mode() == "off":
            return
        if getattr(event, "event_kind", "") == "agent_wakeup" or event.get_extra(
            followup_mod.FOLLOWUP_WAKEUP_EXTRA
        ):
            # AgentWakeupEvent（含本插件续聊唤醒）不是群友发言，不进主动判定
            return
        if event.is_stopped():
            # quiet_hours / 黑名单 / 其他前置插件已经拦停，不再判断。
            return
        if event.is_private_chat():
            return
        group_id = str(event.get_group_id() or "")
        if not group_id or not self._group_allowed(group_id):
            return
        self_id = str(event.get_self_id() or "")
        sender_id = str(event.get_sender_id() or "")
        if not self_id or sender_id == self_id:
            return

        record = self._record(event, group_id)
        if record is None:
            return
        await self._enrich_record_forward_summary(record, event, max_chars=320)
        state = self._state(group_id)
        self._note_unanswered(state, record)
        state["messages_since_proactive"] = (
            _as_int(state.get("messages_since_proactive"), 0, 0) + 1
        )
        if state.get("awaiting_reply") and sender_id != self_id:
            state["last_proactive_got_reply"] = True
            state["awaiting_reply"] = False
        if self_id:
            self._last_self_id = self_id
        presence = self._presence(event, self_id)
        record["presence"] = presence
        direct = self._direct_to_bot(event, self_id)
        other_bots = {str(x) for x in (self._cfg("other_bot_ids", []) or [])}
        if sender_id in other_bots:
            # Bot 防护最高优先级：名单内 Bot 发言只写上下文缓冲供理解现场，
            # 绝不触发主动回复、不进续聊待判目标、不触发 AstrBot 原生主线 LLM。
            record["is_bot"] = True
            self._append_buffer(group_id, record)
            try:
                event.stop_event()
            except Exception:
                pass
            return

        if self._bool("followup_enabled", True):
            mgr = self._followup_manager()
            excluded = sender_id == self_id or sender_id in mgr.ignore_uids()
            mgr.on_user_message(
                group_id,
                record,
                is_direct=direct,
                excluded=excluded,
                at_other=(presence.get("kind") == "at_one"),
                other_bot=False,
                umo=str(getattr(event, "unified_msg_origin", "") or ""),
                event=event,
            )
        if direct:
            # 明确对 Bot 说话：进缓冲并交给 AstrBot 原生主线（含 send_gate 防抖与 precheck）。
            self._append_buffer(group_id, record)
            return
        if self._should_skip_presence(presence):
            self._append_buffer(group_id, record)
            return

        self._append_buffer(group_id, record)
        if self._followup_session_active(group_id):
            # 续聊退避窗口接管期间暂停旧 Jev 主动插话判定（消息已进入缓冲与续聊缓存）
            return
        pool_handle = self._candidate_pool_observe(state, record, group_id)
        if pool_handle is not None:
            # enforce：只有池选中的那条继续走判定，其余静默退出。
            pool_window = max(
                2.0,
                _as_float(self._cfg("candidate_pool_window_seconds", 8.0), 8.0),
            )
            chosen = await self._candidate_pool_wait(pool_handle, pool_window)
            pool_score = 0.0
            pool_signals: list[str] = []
            pool_merged = 1
            if isinstance(pool_handle, dict):
                pool_score = _as_float(pool_handle.get("score"), 0.0)
                pool_signals = [
                    str(item) for item in (pool_handle.get("signals") or [])
                ]
                pool_merged = _as_int(pool_handle.get("merged_count"), 1, 1)
            pool_info = {
                "pool_id": str(pool_handle.get("pool_id") or ""),
                "chosen": str(pool_handle.get("message_id") or "") if chosen else "",
                "fallback": bool(pool_handle.get("fallback")),
                "score": pool_score,
                "signals": pool_signals,
                "merged_count": pool_merged,
            }
            if not chosen:
                ledger = {
                    "ts": time.time(),
                    "time": _now_text(),
                    "group": group_id,
                    "sender": record["sender_name"],
                    "sender_id": record["sender_id"],
                    "message_id": record["message_id"],
                    "content": record["content"],
                    "reason": "pool_fallback_not_chosen"
                    if pool_info["fallback"]
                    else "pool_not_chosen",
                    "act": False,
                    "dry_run": self._gate_mode() != "enforce",
                    "mode": self._gate_mode(),
                    "pool_id": pool_info["pool_id"],
                }
                self._ledger(ledger)
                return
            event.set_extra(POOL_EXTRA, pool_info)

        # 等一小会儿，让同一轮连续发言先落进缓冲区，避免只拿半句话判断。
        settle = _as_float(self._cfg("active_reply_settle_seconds", 10.0), 10.0)
        if settle > 0 and not self._defer_active_decision():
            token = _as_int(state.get("settle_token"), 0) + 1
            state["settle_token"] = token
            if not _as_float(state.get("wait_anchor_at"), 0.0):
                state["wait_anchor_at"] = time.time()
            await asyncio.sleep(settle)
            if _as_int(state.get("settle_token"), 0) != token:
                return
            anchor_at = _as_float(state.pop("wait_anchor_at", 0.0), 0.0)
            if anchor_at:
                batch_max = _as_int(
                    self._cfg("active_reply_wait_max_messages", 20), 20, 1
                )
                record["batch"] = [
                    item
                    for item in list(state["buffer"])
                    if _as_float(item.get("ts"), 0.0) >= anchor_at
                ][-batch_max:]

        now = time.time()
        self._expire_candidate_pending(state, now)
        if self._in_cooldown(state, now):
            return
        if self._hour_limit_reached(state, now):
            return
        if self._density_limit_reached(state, now):
            return

        # 并发消息可能在 Jev 判断期间同时通过上面的检查；先原子占住冷却，
        # 判断为 pass/未发送时再恢复原值，避免同一秒生成多条主动回复。
        cooldown_prev = _as_float(state.get("cooldown_until"), 0.0)
        cooldown_seconds = max(0, _as_int(self._cfg("cooldown_seconds", 120), 120, 0))
        pending_id = uuid.uuid4().hex
        pending_until = now + cooldown_seconds
        state["cooldown_until"] = pending_until

        target = record
        try:
            prefilter_ok, prefilter_reason = await self._prefilter(group_id, record)
        except Exception:
            state["cooldown_until"] = cooldown_prev
            raise
        if not prefilter_ok:
            state["cooldown_until"] = cooldown_prev
            ledger = {
                "ts": time.time(),
                "time": _now_text(),
                "group": group_id,
                "sender": record["sender_name"],
                "sender_id": record["sender_id"],
                "message_id": record["message_id"],
                "content": record["content"],
                "reason": prefilter_reason,
                "act": False,
                "dry_run": self._gate_mode() != "enforce",
                "mode": self._gate_mode(),
                "prefilter": prefilter_reason,
                **self._pool_ledger_fields(event),
            }
            ledger["trace_id"] = self._record_decision_trace(
                event,
                group_id,
                record,
                self._gate_mode(),
                ACTION_SILENCE,
                ledger,
            )
            self._ledger(ledger)
            return

        if self._defer_active_decision() and self._send_gate_group_in_scope(group_id):
            conversation, _cid = await self._current_conversation(event)
            if conversation is None:
                state["cooldown_until"] = cooldown_prev
                return
            state["active_candidate_pending"] = {
                "id": pending_id,
                "at": now,
                "prev": cooldown_prev,
                "reserved_until": pending_until,
            }
            candidate_prompt = self._dispatch_prompt(
                group_id, state, target, "candidate"
            )
            trace_id = self._record_decision_trace(
                event,
                group_id,
                record,
                self._gate_mode(),
                ACTION_WAIT,
                {
                    "reason": "candidate_waiting",
                    "mode": self._gate_mode(),
                    "prefilter": prefilter_reason,
                },
            )
            event.set_extra(
                ACTIVE_CANDIDATE_EXTRA,
                {
                    "group_id": group_id,
                    "message_id": str(record.get("message_id") or ""),
                    "sender_id": str(record.get("sender_id") or ""),
                    "root_text": str(record.get("content") or ""),
                    "created_at": time.time(),
                    "prefilter": prefilter_reason,
                    "cooldown_prev": cooldown_prev,
                    "cooldown_reserved_until": pending_until,
                    "pending_id": pending_id,
                    "trace_id": trace_id,
                },
            )
            # 必须在 request_llm 之前确定主聊天模型；AstrBot 会在
            # on_llm_request 之前完成 provider 选择。
            await self._force_main_chat_provider(event)
            yield event.request_llm(
                prompt=candidate_prompt,
                session_id=event.session_id,
                conversation=conversation,
            )
            return

        try:
            act, reason, detail = await self._judge(
                event, group_id, state, target, prefilter_reason=prefilter_reason
            )
        except Exception:
            state["cooldown_until"] = cooldown_prev
            raise
        mode = self._gate_mode()
        dry_run = mode != "enforce"
        decision_info = detail.get("decision") or {}
        ledger = {
            "ts": time.time(),
            "time": _now_text(),
            "group": group_id,
            "sender": record["sender_name"],
            "sender_id": record["sender_id"],
            "message_id": record["message_id"],
            "content": record["content"],
            "reason": reason,
            "act": act,
            "dry_run": dry_run,
            "mode": mode,
            "policy": "llm_planner",
            "decision": decision_info,
            "signals": detail.get("signals", {}),
            "prefilter": prefilter_reason,
            "judge": detail,
            **self._pool_ledger_fields(event),
        }
        trace_id = self._record_decision_trace(
            event,
            group_id,
            record,
            mode,
            str(decision_info.get("action") or ACTION_SILENCE),
            ledger,
        )
        ledger["trace_id"] = trace_id
        if not act:
            state["cooldown_until"] = cooldown_prev
            ledger["action"] = (
                ACTION_WAIT
                if decision_info.get("action") == ACTION_WAIT
                else ACTION_SILENCE
            )
            self._ledger(ledger)
            return
        if dry_run:
            state["cooldown_until"] = cooldown_prev
            ledger["action"] = "shadow" if mode == "shadow" else "dry_run"
            ledger["would_action"] = ACTION_REPLY
            self._trace_event(
                trace_id,
                "shadow",
                {
                    "would_action": ACTION_REPLY,
                    "reason": reason,
                    "score": decision_info.get("score"),
                },
            )
            self._ledger(ledger)
            logger.info(
                "%s %s would act: %s | %s",
                LOG,
                mode,
                record["content"][:50],
                reason,
            )
            return

        conversation, _cid = await self._current_conversation(event)
        if conversation is None:
            state["cooldown_until"] = cooldown_prev
            ledger["action"] = "skip_no_conversation"
            self._ledger(ledger)
            return

        target['__planner_intent'] = str(detail.get('reply_intent') or '')
        target['__planner_style'] = str(detail.get('reply_style') or '简短表达')
        prompt, provider_id = await self._commit_active_dispatch(
            event, state, group_id, target, reason, prefilter_reason
        )
        ledger["provider_id"] = provider_id
        ledger["action"] = "dispatch"
        ledger["cooldown_until"] = state["cooldown_until"]
        try:
            event.set_extra(
                PRECHECK_SNAPSHOT_EXTRA,
                {
                    "trace_id": trace_id,
                    "target_message_id": str(target.get("message_id") or ""),
                    "quote_target_id": str(target.get("message_id") or ""),
                    "root_text": str(target.get("content") or "")[:500],
                    "root_kind": "proactive",
                    "released_at": time.time(),
                    "group_id": group_id,
                    "umo": str(getattr(event, "unified_msg_origin", "") or ""),
                    "candidate": False,
                },
            )
        except Exception:
            pass
        store = self._traces()
        if store is not None and trace_id:
            store.update_trace(trace_id, released_at=time.time())
        self._trace_event(
            trace_id,
            "release",
            {"provider_id": provider_id, "reason": reason},
        )
        self._ledger(ledger)
        yield event.request_llm(
            prompt=prompt,
            session_id=event.session_id,
            conversation=conversation,
        )

    def _track_mention_streak(self, event: AstrMessageEvent) -> None:
        """记录本插件发出的回复是否带引用，供 auto 模式提醒使用。"""

        try:
            group_id = str(event.get_group_id() or "")
        except Exception:  # noqa: BLE001
            return
        state = self._states.get(group_id) if group_id else None
        if state is None:
            return
        result = event.get_result()
        chain = getattr(result, "chain", None) if result else None
        if not chain:
            return
        if any(isinstance(comp, Reply) for comp in chain):
            state["consecutive_quote"] = (
                _as_int(state.get("consecutive_quote"), 0, 0) + 1
            )
            state["consecutive_quote_at"] = time.time()
        else:
            state["consecutive_quote"] = 0
            state["consecutive_quote_at"] = 0.0

    @filter.on_decorating_result(priority=95000)
    async def apply_proactive_mention(self, event: AstrMessageEvent) -> None:
        """按配置给主动回复加引用 / @，或保持纯文本；不依赖第三方插件。

        该 hook 排在 smart_reply_tag(100000) 之后、precheck(90000) 之前，
        所以 auto 模式下也能看到模型通过标签写入 Reply/At 后的最终消息链，
        用来统计连续引用次数并在锁定模式下兜底插入。
        """

        if not self._bool("enable", True):
            return
        self._track_mention_streak(event)
        payload = event.get_extra(TRIGGER_MENTION_EXTRA)
        if not isinstance(payload, dict):
            return
        mode = str(payload.get("mode") or "")
        if mode not in PROACTIVE_REPLY_MODES or mode == "none" or mode == "auto":
            return
        result = event.get_result()
        chain = getattr(result, "chain", None) if result else None
        if not chain:
            return
        target = str(payload.get("message_id") or "").strip()
        if mode == "quote":
            if not target:
                return
            if any(isinstance(comp, Reply) for comp in chain):
                return
            chain.insert(0, Reply(id=target, chain=[]))
            return
        # @ 模式：只 @ 目标发言者，不引用消息。
        sender = str(payload.get("sender_id") or "").strip()
        if not sender:
            return
        if any(isinstance(comp, At) and str(comp.qq) == sender for comp in chain):
            return
        chain.insert(0, At(qq=sender))

    @filter.on_decorating_result(priority=90000)
    async def precheck_outgoing_result(self, event: AstrMessageEvent) -> None:
        """发送前复核：撤回、他人已答、话题结束、重复目标。

        与旧版“只要撤回/已答就终止”不同：默认只去掉错误引用，
        允许对撤回这件事做反应，也允许补充/附和已有回答。
        """

        if self._gate_mode() == "off":
            return
        if not self._bool("precheck_enable", True):
            return
        snapshot = event.get_extra(PRECHECK_SNAPSHOT_EXTRA)
        if not isinstance(snapshot, dict):
            return
        result = event.get_result()
        chain = getattr(result, "chain", None) if result else None
        if not chain:
            return

        target_id = str(snapshot.get("target_message_id") or "").strip()
        group_id = str(snapshot.get("group_id") or event.get_group_id() or "")
        released_at = _as_float(snapshot.get("released_at"), 0.0)
        state = self._states.get(group_id) if group_id else None
        after = self._buffer_after(state, {"message_id": target_id}) if state else []
        new_after = [
            item for item in after if _as_float(item.get("ts"), 0.0) >= released_at
        ]
        answer_texts = [
            str(item.get("content") or "")
            for item in new_after
            if not item.get("is_self")
            and not item.get("is_bot")
            and answer_like(str(item.get("content") or ""))
        ]
        latest = new_after[-1] if new_after else None
        closed = bool(latest and explicit_stop(str(latest.get("content") or "")))
        completion_text = "".join(
            str(getattr(comp, "text", ""))
            for comp in chain
            if isinstance(comp, Plain) and getattr(comp, "text", None)
        )
        outcome = evaluate_precheck(
            target_message_id=target_id,
            completion_text=completion_text,
            quote_target_id=str(snapshot.get("quote_target_id") or target_id),
            recalled=self._send_gate.was_recalled(target_id),
            closed=closed,
            answer_texts=answer_texts,
            new_message_count=len(new_after),
            new_messages_text=" | ".join(str(it.get("content") or "") for it in new_after if not it.get("is_self"))[-1200:],
            duplicate_target=bool(state and target_id in state.get("sent_targets", ())),
            policies={
                "recall": str(
                    self._cfg("precheck_recall_policy", "reaction_allowed")
                    or "reaction_allowed"
                ),
                "answered": str(
                    self._cfg("precheck_answered_policy", "allow_if_value")
                    or "allow_if_value"
                ),
                "closed": str(self._cfg("precheck_closed_policy", "drop") or "drop"),
                "new_message": str(
                    self._cfg("precheck_new_message_policy", "guard_on_new")
                    or "revalidate"
                ),
            },
            revalidate_threshold=_as_float(
                self._cfg("precheck_duplicate_threshold", 0.62), 0.62
            ),
        )
        trace_id = str(
            snapshot.get("trace_id") or event.get_extra("attention_trace_id") or ""
        )
        self._trace_event(
            trace_id,
            "precheck",
            {
                "action": outcome["action"],
                "reasons": outcome["reasons"],
                "details": outcome["details"],
                "target_message_id": target_id,
            },
        )
        action = outcome["action"]
        if action == ACTION_DROP:
            self._trace_event(
                trace_id,
                "cancel",
                {"stage": "precheck", "reasons": outcome["reasons"]},
            )
            try:
                event.stop_event()
            except Exception:
                pass
            return
        if action == "strip_quote":
            quote_id = str(snapshot.get("quote_target_id") or target_id)
            kept = [
                comp
                for comp in chain
                if not (
                    isinstance(comp, Reply) and str(getattr(comp, "id", "")) == quote_id
                )
            ]
            if not kept:
                self._trace_event(
                    trace_id,
                    "cancel",
                    {"stage": "precheck", "reasons": ["empty_after_strip_quote"]},
                )
                try:
                    event.stop_event()
                except Exception:
                    pass
                return
            result.chain = kept

    @filter.after_message_sent()
    async def on_after_message_sent(self, event: AstrMessageEvent) -> None:
        if not self._bool("enable", True) or event.is_private_chat():
            return
        fu_token = str(event.get_extra(followup_mod.FOLLOWUP_WAKEUP_EXTRA) or "")
        is_proactive = bool(event.get_extra(TRIGGER_MARK_EXTRA))
        result = event.get_result()
        is_llm = False
        if result is not None:
            checker = getattr(result, "is_llm_result", None)
            try:
                is_llm = bool(checker()) if callable(checker) else False
            except Exception:  # noqa: BLE001
                is_llm = False
        if not (is_proactive or is_llm or fu_token or getattr(event, "__is_llm_reply", False)):
            return
        group_id = str(event.get_group_id() or "")
        if not group_id or not self._group_allowed(group_id):
            return
        result = event.get_result()
        chain = getattr(result, "chain", None) if result else None
        if not chain:
            return
        text_parts = [
            str(comp.text)
            for comp in chain
            if isinstance(comp, Plain) and getattr(comp, "text", "")
        ]
        text = "".join(text_parts).strip()
        if not text:
            return
        state = self._state(group_id)
        if fu_token:
            self._touch_unified_cooldown(group_id, reset=False)
        target = str(event.get_extra(TRIGGER_TARGET_EXTRA) or "").strip()
        if target:
            state["sent_targets"].append(target)
        trace_id = str(event.get_extra("attention_trace_id") or "")
        if trace_id:
            store = self._traces()
            if store is not None:
                store.update_trace(trace_id, sent_at=time.time(), send_ok=True)
            self._trace_event(
                trace_id,
                "send",
                {"chars": len(text), "target_message_id": target},
            )
        bot_names = self._bot_names()
        record = {
            "ts": time.time(),
            "time": _now_text(),
            "group_id": group_id,
            "message_id": "",
            "sender_id": str(event.get_self_id() or ""),
            "sender_name": bot_names[0] if bot_names else DEFAULT_BOT_NAME,
            "content": text[:2000],
            "reply_to": "",
            "is_self": True,
            "is_bot": False,
        }
        state["buffer"].append(record)
        state["unanswered"].clear()
        state["last_bot_reply"] = text[:500]
        state["last_bot_at"] = time.time()
        state["last_bot_sender"] = str(
            event.get_sender_id() or state.get("last_dispatch_sender") or ""
        )
        trig_info = None
        if not fu_token:
            trig_info = self._lookup_followup_trigger_info(
                state, text, target_message_id=str(event.get_extra(TRIGGER_TARGET_EXTRA) or "")
            )
        self._followup_manager().on_bot_sent(
            group_id,
            text,
            ts=time.time(),
            is_proactive=is_proactive,
            umo=str(getattr(event, "unified_msg_origin", "") or f"napcat:GroupMessage:{group_id}"),
            event=event,
            fu_token=fu_token,
            trigger_info=trig_info,
        )

    def _expire_candidate_pending(self, state: dict[str, Any], now: float) -> None:
        """候选请求若从未到达 on_llm_request，超时后释放预占冷却。"""
        pending = state.get("active_candidate_pending")
        if not isinstance(pending, dict):
            return
        ttl = max(
            10,
            _as_int(
                self._cfg("send_gate_candidate_pending_timeout_seconds", 60),
                60,
                10,
            ),
        )
        if now - _as_float(pending.get("at"), now) < ttl:
            return
        current = _as_float(state.get("cooldown_until"), 0.0)
        reserved = _as_float(pending.get("reserved_until"), -1.0)
        if reserved >= 0 and abs(current - reserved) <= 1e-6:
            state["cooldown_until"] = _as_float(pending.get("prev"), 0.0)
            logger.warning("%s 主动候选请求超时未进入发送门控，已恢复冷却", LOG)
        state["active_candidate_pending"] = None

    def _restore_active_candidate_cooldown(self, event: Any) -> None:
        """主动候选被拒绝/取消时，把预占的冷却恢复到进入候选前的值。

        该回调可能被 send_gate 重复调用，因此用 payload 标记保证幂等；
        已成功 dispatch 的候选不会回滚。
        """
        try:
            payload = event.get_extra(ACTIVE_CANDIDATE_EXTRA)
            if not isinstance(payload, dict) or "cooldown_prev" not in payload:
                return
            if payload.get("cooldown_restored") or payload.get("candidate_committed"):
                return
            group_id = str(payload.get("group_id") or event.get_group_id() or "")
            if not group_id:
                return
            state = self._states.get(group_id)
            if state is None:
                return
            reserved = _as_float(payload.get("cooldown_reserved_until"), -1.0)
            current = _as_float(state.get("cooldown_until"), 0.0)
            if reserved >= 0 and abs(current - reserved) > 1e-6:
                # 冷却已被另一条成功 dispatch 改写，不能用旧候选的
                # cooldown_prev 把它回滚掉。
                payload["cooldown_restored"] = True
                event.set_extra(ACTIVE_CANDIDATE_EXTRA, payload)
                return
            state["cooldown_until"] = _as_float(payload.get("cooldown_prev"), 0.0)
            pending = state.get("active_candidate_pending")
            if (
                not isinstance(pending, dict)
                or not payload.get("pending_id")
                or (pending.get("id") == payload.get("pending_id"))
            ):
                state["active_candidate_pending"] = None
            payload["cooldown_restored"] = True
            event.set_extra(ACTIVE_CANDIDATE_EXTRA, payload)
        except Exception as exc:  # noqa: BLE001
            logger.debug("%s 恢复主动候选冷却失败: %s", LOG, exc)

    def _mark_candidate_trace_finished(
        self, trace_id: str, reason: str, action: str
    ) -> None:
        """判定被取消/异常时也回填 trace 终态 reason，避免永远停在 candidate_waiting。"""

        if not trace_id:
            return
        try:
            store = self._traces()
            if store is not None:
                store.update_trace(trace_id, action=action, reason=reason)
        except Exception:  # noqa: BLE001
            pass
        try:
            self._trace_event(
                trace_id,
                "decision",
                {"action": action, "reason": reason, "deferred": True},
            )
        except Exception:  # noqa: BLE001
            pass

    async def _send_gate_active_judge(self, event: Any, req: Any, lane: Any) -> bool:
        """共享决策窗口：窗口合并完成后，再执行主动回复 Jev 决策。"""
        payload = event.get_extra(ACTIVE_CANDIDATE_EXTRA) or {}
        if not isinstance(payload, dict):
            payload = {}
        group_id = str(payload.get("group_id") or event.get_group_id() or "")
        target_id = str(payload.get("message_id") or "")
        prefilter_reason = str(payload.get("prefilter") or "")
        state = self._state(group_id)
        target = self._find_buffer_record(group_id, target_id)
        if target is None:
            self._restore_active_candidate_cooldown(event)
            return False
        budget = _as_float(event.get_extra("send_gate_decision_budget"), 0.0)
        trace_id = str(
            payload.get("trace_id") or event.get_extra("attention_trace_id") or ""
        )
        try:
            act, reason, detail = await self._judge(
                event,
                group_id,
                state,
                target,
                timeout=budget or None,
                prefilter_reason=prefilter_reason,
            )
        except asyncio.CancelledError:
            self._restore_active_candidate_cooldown(event)
            self._mark_candidate_trace_finished(
                trace_id, "candidate_cancelled", ACTION_SILENCE
            )
            raise
        except Exception as exc:  # noqa: BLE001
            self._restore_active_candidate_cooldown(event)
            self._mark_candidate_trace_finished(
                trace_id, f"candidate_error:{type(exc).__name__}", ACTION_SILENCE
            )
            return False
        decision_info = detail.get("decision") or {}
        ledger = {
            "ts": time.time(),
            "time": _now_text(),
            "group": group_id,
            "sender": target.get("sender_name", ""),
            "sender_id": target.get("sender_id", ""),
            "message_id": target_id,
            "content": target.get("content", ""),
            "reason": reason,
            "act": act,
            "dry_run": False,
            "prefilter": prefilter_reason,
            "policy": "llm_planner",
            "decision": decision_info,
            "signals": detail.get("signals", {}),
            "judge": detail,
            "deferred": True,
            "trace_id": trace_id,
            **self._pool_ledger_fields(event),
        }
        # 区分「本候选自己在送 Jev 前预占的冷却」与「外部续聊/窗口推后的统一冷却」：
        # 只有 cooldown_until 与本候选预留值不同（被外部改写）且仍未过期时，才算外部冷却生效。
        reserved_cool = _as_float(payload.get("cooldown_reserved_until"), -1.0)
        cur_cool = _as_float(state.get("cooldown_until"), 0.0)
        external_cooldown_blocked = (
            cur_cool > time.time()
            and (reserved_cool < 0 or abs(cur_cool - reserved_cool) > 1e-6)
        )
        if not act or external_cooldown_blocked:
            if external_cooldown_blocked:
                reason = f"unified_cooldown({reason})"
                ledger["reason"] = reason
                ledger["act"] = False
            # _restore 内部已有保护：若 current != reserved 会自动保留外部冷却只标记 restored，
            # 若 current == reserved（自己预占）则正常回滚到 prev 并清理 pending。
            self._restore_active_candidate_cooldown(event)
            ledger["action"] = "candidate_reject"
            store = self._traces()
            if store is not None and trace_id:
                store.update_trace(
                    trace_id,
                    action=str(decision_info.get("action") or ACTION_SILENCE),
                    score=decision_info.get("score"),
                    reason=reason,
                )
            self._trace_event(
                trace_id,
                "decision",
                {"action": "silence", "reason": reason, "deferred": True},
            )
            self._ledger(ledger)
            return False
        chosen_mid = str(detail.get("chosen_message_id") or "").strip()
        if act and chosen_mid and chosen_mid != target_id:
            alt_target = self._find_buffer_record(group_id, chosen_mid)
            if alt_target is not None and not alt_target.get("is_self"):
                target = alt_target
                target_id = chosen_mid
                ledger["message_id"] = target_id
                ledger["content"] = target.get("content", "")
                ledger["sender"] = target.get("sender_name", "")
                payload["message_id"] = target_id
                payload["planner_rebound_target"] = True
        target['__planner_intent'] = str(detail.get('reply_intent') or '')
        target['__planner_style'] = str(detail.get('reply_style') or '简短表达')
        try:
            prompt, provider_id = await self._commit_active_dispatch(
                event, state, group_id, target, reason, prefilter_reason
            )
        except asyncio.CancelledError:
            self._restore_active_candidate_cooldown(event)
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("%s 主动候选取材失败: %s", LOG, exc)
            self._restore_active_candidate_cooldown(event)
            return False
        payload["candidate_committed"] = True
        event.set_extra(ACTIVE_CANDIDATE_EXTRA, payload)
        try:
            req.prompt = prompt
        except Exception:
            pass
        ledger["provider_id"] = provider_id
        ledger["action"] = "candidate_dispatch"
        ledger["cooldown_until"] = state.get("cooldown_until")
        store = self._traces()
        if store is not None and trace_id:
            store.update_trace(
                trace_id,
                action=str(decision_info.get("action") or ACTION_REPLY),
                score=decision_info.get("score"),
                released_at=time.time(),
                reason=reason,
            )
        self._trace_event(
            trace_id,
            "release",
            {
                "provider_id": provider_id,
                "reason": reason,
                "deferred": True,
            },
        )
        self._ledger(ledger)
        return True

    async def _send_gate_completeness(
        self, text: str, timeout: float | None = None
    ) -> float | None:
        """发送窗口完整性改由本地 ONNX 节奏模型判断（零模型 API 消耗）；Jev 已移除。"""
        return None

    def drop_buffered_message(self, session_id: str, message_id: str) -> bool:
        """供 recall_cancel 等插件移除发送门控缓冲中的已撤回消息。"""
        removed = False
        try:
            removed = self._send_gate.drop_buffered_message(session_id, message_id)
        except Exception:
            removed = False
        target = str(message_id or "")
        if target:
            for state in self._states.values():
                kept = [
                    item
                    for item in state.get("buffer", ())
                    if str(item.get("message_id") or "") != target
                ]
                if len(kept) != len(state.get("buffer", ())):
                    state["buffer"] = deque(kept, maxlen=BUFFER_MAX)
                    removed = True
                unanswered = [
                    item
                    for item in state.get("unanswered", ())
                    if str(item.get("message_id") or "") != target
                ]
                if len(unanswered) != len(state.get("unanswered", ())):
                    state["unanswered"] = deque(unanswered, maxlen=30)
                    removed = True
        return removed

    def _send_gate_accept_group(self, event: AstrMessageEvent) -> bool:
        if event.is_private_chat() or event.is_stopped():
            return False
        group_id = str(event.get_group_id() or "")
        if not group_id or not self._group_allowed(group_id):
            return False
        self_id = str(event.get_self_id() or "")
        sender_id = str(event.get_sender_id() or "")
        if not self_id or not sender_id or sender_id == self_id:
            return False
        other_bots = {str(x) for x in (self._cfg("other_bot_ids", []) or [])}
        if sender_id in other_bots:
            return False
        dryrun = self._gate_mode() == "shadow"
        key = "send_gate_enabled_groups" if dryrun else "send_gate_enforce_groups"
        groups = self._cfg(key, [])
        if not isinstance(groups, list):
            groups = [groups]
        groups = {str(x).strip() for x in groups if str(x).strip()}
        if groups and group_id not in groups:
            return False
        return True

    def _should_block_private_capture(self, event: AstrMessageEvent) -> bool:
        """门控窗口内阻止 follow-up 抢走私聊消息；窗口外放行。

        AstrBot 4.30 起 follow-up 改为 steering：门控还在等 root 释放时，
        新消息必须交回门控合并；root 已释放进入生成后，放行 steering 让
        追加消息合并进当前轮次（只回一条），而不是排成下一轮。
        """

        try:
            if not event.is_private_chat():
                return False
        except Exception:
            return False
        pending = False
        try:
            pending = self._send_gate.has_pending_window(
                str(getattr(event, "unified_msg_origin", "") or ""),
                str(event.get_sender_id() or ""),
            )
        except Exception:
            pending = False
        return should_mark_private_followup(
            enabled=self._bool("enable", True),
            gate_mode=self._gate_mode(),
            send_gate_enable=self._bool("send_gate_enable", False),
            enforce_private=self._bool("send_gate_enforce_private", False),
            block_enabled=self._bool("send_gate_block_native_followup_private", True),
            window_pending=pending,
        )

    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE, priority=900000)
    async def mark_private_followup_guard(self, event: AstrMessageEvent) -> None:
        """私聊进入 follow-up 前按门控窗口决定是否阻止 steering。"""

        if not self._should_block_private_capture(event):
            return
        event.set_extra(BLOCK_FOLLOWUP_EXTRA, True)

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE, priority=-1)
    async def on_send_gate_group_message(self, event: AstrMessageEvent) -> None:
        if event.get_extra(followup_mod.FOLLOWUP_WAKEUP_EXTRA):
            return
        await self._send_gate.observe_group_message(
            event, accept=self._send_gate_accept_group
        )

    @filter.on_llm_request(priority=999999)
    async def on_proactive_quoted_images(
        self, event: AstrMessageEvent, req: ProviderRequest
    ) -> None:
        """主动回复时把目标消息「引用的原消息图片」放到图片列表最前面并写入编号说明。"""

        try:
            mark = event.get_extra(TRIGGER_MARK_EXTRA)
            if not isinstance(mark, dict) or not mark:
                return
            group_id = str(event.get_group_id() or "")
            target_id = str(event.get_extra(TRIGGER_TARGET_EXTRA) or mark.get("target_message_id") or "")
            state = self._state(group_id)
            target = None
            for item in reversed(list(state.get("buffer") or [])):
                if str(item.get("message_id") or "") == target_id:
                    target = item
                    break
            q_info = event.get_extra("attention_quoted_info")
            if not isinstance(q_info, dict) or not q_info:
                q_info = target.get("_quoted_info") if target and isinstance(target.get("_quoted_info"), dict) else None
            if not q_info and target is not None:
                try:
                    q_info = await self._resolve_quoted_record(group_id, target)
                except Exception:  # noqa: BLE001
                    q_info = None
            srcs = (q_info or {}).get("image_sources") or []
            if not srcs:
                return
            from followup import _local_image_data_uri

            quoted_uris: list[str] = []
            for s in srcs[:3]:
                s_str = str(s or "").strip()
                if not s_str:
                    continue
                try:
                    if s_str.startswith("data:image/") or s_str.startswith("http://") or s_str.startswith("https://"):
                        quoted_uris.append(s_str)
                    else:
                        uri = await asyncio.to_thread(_local_image_data_uri, s_str, 1024)
                        if uri:
                            quoted_uris.append(uri)
                except Exception:  # noqa: BLE001
                    continue
            if not quoted_uris:
                return
            existing = [str(u) for u in (getattr(req, "image_urls", None) or []) if str(u)]
            merged = list(quoted_uris)
            for u in existing:
                if u not in merged:
                    merged.append(u)
            req.image_urls = merged[:8]
            prompt_txt = str(getattr(req, "prompt", "") or "")
            if "【引用图1】" not in prompt_txt:
                try:
                    req.prompt = (
                        f"【图片顺序说明】本次消息图片列表最前面的 {len(quoted_uris)} 张是你被引用原消息里的原图"
                        f"（【引用图1】至【引用图{len(quoted_uris)}】），优先针对它们回应；后面的图片才是群里的其它配图或表情。\n"
                        + prompt_txt
                    )
                except Exception:  # noqa: BLE001
                    pass
            logger.info("%s 主动回复已挂载被引用原图 %s 张至图片列表首位", LOG, len(quoted_uris))
        except Exception as exc:  # noqa: BLE001
            logger.debug("%s 挂载被引用图片失败: %s", LOG, exc)

    @filter.on_waiting_llm_request(priority=900000)
    async def on_send_gate_waiting(self, event: AstrMessageEvent) -> None:
        # 防抖折中：明确 @/引用本机器人的直接对话缩短安静窗口上限（普通消息仍走原安静窗口）
        try:
            if not event.is_private_chat():
                self_qq = str(event.get_self_id() or "")
                for comp in (event.get_messages() or []):
                    if (isinstance(comp, At) and str(comp.qq or "") == self_qq) or (
                        isinstance(comp, Reply) and str(getattr(comp, "sender_id", "") or "") == self_qq
                    ):
                        event.set_extra("_attention_direct_reply_cap", True)
                        break
        except Exception:
            pass
        await self._send_gate.observe_waiting(event)

    @filter.on_llm_request(priority=900000)
    async def on_send_gate_llm_request(
        self, event: AstrMessageEvent, req: ProviderRequest
    ) -> None:
        await self._send_gate.observe_llm(event, req)

    @filter.on_llm_request(priority=-2000000)
    async def on_send_gate_handoff(
        self, event: AstrMessageEvent, req: ProviderRequest
    ) -> None:
        """最后一道 on_llm_request：记录是否真正交给模型。"""
        if not self._is_enforce():
            return
        if not event.get_extra("send_gate_released", False):
            return
        logger.info(
            "%s send_gate handoff | stopped=%s | prompt_chars=%s | image_count=%s",
            LOG,
            event.is_stopped(),
            len(str(getattr(req, "prompt", "") or "")),
            len(getattr(req, "image_urls", None) or ()),
        )

    @filter.on_llm_response(priority=-2000000)
    async def on_send_gate_response(self, event: AstrMessageEvent, resp: Any) -> None:
        if not event.get_extra("send_gate_released", False):
            return
        text = str(getattr(resp, "completion_text", "") or "")
        logger.info(
            "%s send_gate model response | text_chars=%s | empty=%s",
            LOG,
            len(text),
            not bool(text.strip()),
        )

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE, priority=-2)
    async def on_group_message_entry(
        self, event: AstrMessageEvent
    ) -> AsyncGenerator[Any, None]:
        async for request in self.on_group_message(event):
            yield request


