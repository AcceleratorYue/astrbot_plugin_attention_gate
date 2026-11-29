"""v0.10 Phase 3 图片视觉观察（不依赖 AstrBot，可单独单测）。

只做三件事：把带图消息的图片变成有界摘要、做摘要级缓存、失败时安静降级。
设计约束：

- 不 import astrbot，也不依赖 Provider 基类，仅按 duck typing 调用注入对象上的
  ``await provider.text_chat(prompt=..., image_urls=[...])``；
- 只传递 URL 字符串，不下载、不落盘，绝不修改原始请求里的图片；
- 并发上限 2（实例级 ``asyncio.Semaphore``），超时/异常/空响应只写
  ``logger.debug``，不写 trace/数据库，也绝不向调用方抛出；
- ``vision_enable=false`` 时 ``observe`` 直接返回空列表。
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import re
import time
from collections import OrderedDict
from typing import Any, Callable

__all__ = ["DEFAULT_PROMPT", "PROMPT_VERSION", "VisionObserver"]

_LOG_PREFIX = "[vision]"

# 提示词版本：提示词语义变化时递增，缓存键随之失效。
PROMPT_VERSION = "vision-prompt-v1"

DEFAULT_PROMPT = (
    "请只描述图片中真实可见的内容，不要推测、不要编造：\n"
    "1. 图片类型（普通照片/聊天截图/表情包/图表/海报/二维码等）；\n"
    "2. 图中可见文字（尽量逐字摘录，没有则写“无”）；\n"
    "3. 画面主体（人物/物体/场景/动作）；\n"
    "4. 与本轮对话的相关性（高/中/低，并给一句简短理由）。\n"
    "请用不超过 200 字的中文回答，不要输出寒暄、解释或 Markdown。"
)

_DEFAULT_ENABLE = False
_DEFAULT_PROVIDER_ID = ""
_DEFAULT_TIMEOUT_SECONDS = 8.0
_DEFAULT_MAX_IMAGES = 2
_DEFAULT_CACHE_SECONDS = 300
_DEFAULT_MIN_TEXT_CHARS = 8
_DEFAULT_MAX_SUMMARY_CHARS = 600
_DEFAULT_FAIL_POLICY = "neutral"

_CACHE_LIMIT = 256
_CONCURRENCY_LIMIT = 2
_MAX_CONFIDENCE = 0.95
_MAX_PROMPT_TEXT_CHARS = 300

_VALID_SOURCES = frozenset({"target", "quoted", "recent"})
_SOURCE_LABELS = {
    "target": "目标消息",
    "quoted": "引用消息",
    "recent": "最近消息",
}
_VALID_FAIL_POLICIES = frozenset({"neutral", "skip"})

_TRUE_STRINGS = frozenset({"1", "true", "yes", "on", "是", "开", "成功"})
_FALSE_STRINGS = frozenset({"0", "false", "no", "off", "否", "关"})

_IMAGE_TYPE_WORDS = (
    "图片",
    "照片",
    "截图",
    "表情包",
    "图表",
    "表格",
    "海报",
    "二维码",
    "漫画",
    "插画",
    "头像",
    "界面",
    "画面",
    "图标",
    "帧",
)

# 摘要里“可见文字：xxx”这类标记；在中文标点处截断，避免把整段描述当文字。
_VISIBLE_TEXT_RE = re.compile(
    r"(?:可见文字|画面文字|图中文字|文字内容|OCR)[:：]\s*"
    r"([^，。；;！!？?\n]{1,200})"
)
_QUOTED_TEXT_RE = re.compile(r"[「“\"']([^」”\"'\n]{1,160})[」”\"']")
_RELEVANCE_HIGH_RE = re.compile(
    r"(高度相关|直接相关|强相关|相关性(?:为)?高|与本轮[^。；\n]{0,16}相关)"
)
_RELEVANCE_LOW_RE = re.compile(
    r"(不相关|无关|弱相关|相关性(?:为)?低|与本轮[^。；\n]{0,16}无关)"
)
_QUOTE_CHARS = "「」『』“”\"'‘’《》【】（）()[]"
_EMPTY_VISIBLE_TEXTS = frozenset(
    {"", "无", "没有", "空", "null", "none", "na", "无法识别"}
)


def _clean_text(value: Any) -> str:
    """压平空白，保证摘要单行且长度可控。"""

    if not isinstance(value, str):
        return ""
    return " ".join(value.split()).strip()


def _extract_text(response: Any) -> str:
    """兼容 dict / 对象两种返回形态，只读字段、不调用 Provider 其它方法。"""

    if isinstance(response, str):
        return response
    values: list[Any] = []
    if isinstance(response, dict):
        values = [response.get("completion_text"), response.get("text")]
    else:
        for attr in ("completion_text", "text"):
            try:
                values.append(getattr(response, attr, None))
            except Exception:
                values.append(None)
    for value in values:
        if isinstance(value, str) and value.strip():
            return value
    return ""


def _strip_quotes(value: str) -> str:
    return value.strip().strip(_QUOTE_CHARS).strip()


def _extract_visible_text(summary: str) -> str:
    """从摘要里尽量提取图中可见文字，提不到就返回空串。"""

    match = _VISIBLE_TEXT_RE.search(summary)
    if match:
        candidate = _strip_quotes(match.group(1)).strip(" 。；;，,")
        if candidate and candidate.lower() not in _EMPTY_VISIBLE_TEXTS:
            return candidate
    quoted = [_strip_quotes(item) for item in _QUOTED_TEXT_RE.findall(summary)]
    quoted = [
        item for item in quoted if item and item.lower() not in _EMPTY_VISIBLE_TEXTS
    ]
    if quoted:
        return " / ".join(quoted)
    return ""


def _relevance_for(summary: str) -> str:
    """按摘要中的措辞给出粗粒度相关性，避免额外一次模型调用。"""

    if _RELEVANCE_LOW_RE.search(summary):
        return "low"
    if _RELEVANCE_HIGH_RE.search(summary):
        return "high"
    return "medium"


def _confidence_for(summary: str) -> float:
    """置信度启发式：摘要是否提到图片类型、信息量是否足够。"""

    if not summary:
        return 0.0
    score = 0.35
    if any(word in summary for word in _IMAGE_TYPE_WORDS):
        score += 0.25
    if any(word in summary for word in ("主体", "画面", "可见文字")):
        score += 0.1
    score += min(len(summary) / 120.0, 1.0) * 0.2
    return round(min(score, _MAX_CONFIDENCE), 2)


class VisionObserver:
    """带缓存、并发限制与失败降级的图片视觉观察器。

    ``vision_fail_policy`` 取值：

    - ``neutral``（默认）：单图失败仅降级，继续观察剩余图片；
    - ``skip``：单图失败后跳过剩余图片。

    两种取值都只返回成功观察到的条目，任何失败都不会抛异常。
    """

    def __init__(
        self,
        config_getter: Callable[[str, Any], Any],
        provider_resolver: Callable[[str], Any],
        logger: Any = None,
        now: Any = None,
    ) -> None:
        self._config_getter = config_getter
        self._provider_resolver = provider_resolver
        self._logger = logger
        self._now = now
        self._cache: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
        self._semaphore: asyncio.Semaphore | None = None
        self._semaphore_loop: Any = None

    # ------------------------------------------------------------------
    # 对外接口
    # ------------------------------------------------------------------

    @property
    def enabled(self) -> bool:
        """视觉观察开关；每次实时读配置以支持运行时热更新。"""

        return self._flag("vision_enable", _DEFAULT_ENABLE)

    async def observe(
        self,
        image_urls: list[str],
        *,
        text: str = "",
        source: str = "target",
        timeout: float | None = None,
    ) -> list[dict]:
        """观察一批图片并返回有界摘要列表；失败一律降级为空列表。

        返回项的 ``source`` 使用本次调用的来源；``cache`` 标记是否命中缓存。
        """

        try:
            source = self._normalize_source(source)
            urls = self._normalize_urls(image_urls)
            if not self.enabled or not urls:
                return []
            return await self._observe(urls, text=text, source=source, timeout=timeout)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._log_vision_error(f"observe_failed:{type(exc).__name__}")
            return []

    def clear_cache(self) -> None:
        """清空摘要缓存，下次观察会重新调用 Provider。"""

        self._cache.clear()

    # ------------------------------------------------------------------
    # 观察主流程
    # ------------------------------------------------------------------

    async def _observe(
        self,
        urls: list[str],
        *,
        text: str,
        source: str,
        timeout: float | None,
    ) -> list[dict]:
        provider_id, provider = self._resolve_provider()
        if provider is None:
            return []
        prompt = self._build_prompt(text, source)
        call_timeout = self._call_timeout(timeout)
        fail_policy = self._fail_policy()
        results: list[dict] = []
        for url in urls:
            cached = self._cache_get(url, provider_id)
            if cached is not None:
                results.append(
                    {
                        "source": source,
                        "summary": cached["summary"],
                        "visible_text": cached["visible_text"],
                        "relevance": cached["relevance"],
                        "confidence": cached["confidence"],
                        "cache": True,
                    }
                )
                continue
            item = await self._observe_url(url, provider, prompt, call_timeout)
            if item is None:
                if fail_policy == "skip":
                    break
                continue
            self._cache_put(url, provider_id, item)
            results.append(
                {
                    "source": source,
                    "summary": item["summary"],
                    "visible_text": item["visible_text"],
                    "relevance": item["relevance"],
                    "confidence": item["confidence"],
                    "cache": False,
                }
            )
        return results

    async def _observe_url(
        self,
        url: str,
        provider: Any,
        prompt: str,
        call_timeout: float,
    ) -> dict[str, Any] | None:
        """观察单张图片；超时/异常/空响应返回 None 并记 debug。"""

        semaphore = self._get_semaphore()
        try:
            async with semaphore:
                response = await asyncio.wait_for(
                    provider.text_chat(prompt=prompt, image_urls=[url]),
                    timeout=call_timeout,
                )
        except asyncio.TimeoutError:
            self._log_vision_error("timeout")
            return None
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._log_vision_error(f"{type(exc).__name__}")
            return None
        summary = _clean_text(_extract_text(response))
        if not summary:
            self._log_vision_error("empty_response")
            return None
        max_chars = self._int(
            "vision_max_summary_chars", _DEFAULT_MAX_SUMMARY_CHARS, minimum=1
        )
        summary = summary[:max_chars]
        return {
            "summary": summary,
            "visible_text": _extract_visible_text(summary)[:max_chars],
            "relevance": _relevance_for(summary),
            "confidence": _confidence_for(summary),
        }

    # ------------------------------------------------------------------
    # Provider 与提示词
    # ------------------------------------------------------------------

    def _resolve_provider(self) -> tuple[str, Any]:
        provider_id = self._str("vision_provider_id", _DEFAULT_PROVIDER_ID)
        resolver = self._provider_resolver
        if not callable(resolver):
            self._log_vision_error("provider_resolver_missing")
            return provider_id, None
        try:
            provider = resolver(provider_id)
        except Exception as exc:
            self._log_vision_error(f"provider_resolve_failed:{type(exc).__name__}")
            return provider_id, None
        if provider is None:
            self._log_vision_error("provider_unavailable")
            return provider_id, None
        return provider_id, provider

    def _build_prompt(self, text: str, source: str) -> str:
        template = self._str("vision_prompt", DEFAULT_PROMPT) or DEFAULT_PROMPT
        message_text = _clean_text(text)[:_MAX_PROMPT_TEXT_CHARS]
        parts = [template]
        if message_text:
            parts.append(f"【本轮消息文字】{message_text}")
        else:
            parts.append("【本轮消息文字】（无文字）")
        parts.append(f"【图片位置】{_SOURCE_LABELS.get(source, '目标消息')}")
        min_chars = self._int(
            "vision_min_text_chars", _DEFAULT_MIN_TEXT_CHARS, minimum=0
        )
        if len(_clean_text(text)) < min_chars:
            parts.append(
                "【特别注意】本轮文字很少，图片是主要信息，"
                "请认真描述图中可直接判断的内容。"
            )
        else:
            parts.append("【特别注意】请先判断图片是否与本轮消息相关，无关时请明确说明。")
        return "\n".join(parts)

    def _call_timeout(self, timeout: float | None) -> float:
        base = self._float("vision_timeout_seconds", _DEFAULT_TIMEOUT_SECONDS)
        if timeout is None:
            return max(base, 0.001)
        try:
            override = float(timeout)
        except (TypeError, ValueError):
            return max(base, 0.001)
        if not math.isfinite(override):
            return max(base, 0.001)
        return max(min(base, override), 0.001)

    # ------------------------------------------------------------------
    # 输入归一化
    # ------------------------------------------------------------------

    def _normalize_source(self, source: Any) -> str:
        value = str(source or "").strip().lower()
        return value if value in _VALID_SOURCES else "target"

    def _normalize_urls(self, image_urls: Any) -> list[str]:
        limit = self._int("vision_max_images", _DEFAULT_MAX_IMAGES, minimum=0)
        if limit <= 0:
            return []
        if isinstance(image_urls, str):
            raw_items: list[Any] = [image_urls]
        elif isinstance(image_urls, (list, tuple)):
            raw_items = list(image_urls)
        else:
            raw_items = []
        urls: list[str] = []
        seen: set[str] = set()
        for item in raw_items:
            if not isinstance(item, str):
                continue
            url = item.strip()
            if not url or url in seen:
                continue
            seen.add(url)
            urls.append(url)
            if len(urls) >= limit:
                break
        return urls

    # ------------------------------------------------------------------
    # 缓存（只缓存摘要，LRU 上限 256）
    # ------------------------------------------------------------------

    def _cache_key(self, url: str, provider_id: str) -> str:
        raw = f"{url}\x1f{provider_id}\x1f{PROMPT_VERSION}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _cache_get(self, url: str, provider_id: str) -> dict[str, Any] | None:
        ttl = self._int("vision_cache_seconds", _DEFAULT_CACHE_SECONDS, minimum=0)
        if ttl <= 0:
            return None
        key = self._cache_key(url, provider_id)
        entry = self._cache.get(key)
        if entry is None:
            return None
        expire_at, payload = entry
        if self._now_ts() >= expire_at:
            self._cache.pop(key, None)
            return None
        self._cache.move_to_end(key)
        return payload

    def _cache_put(self, url: str, provider_id: str, item: dict[str, Any]) -> None:
        ttl = self._int("vision_cache_seconds", _DEFAULT_CACHE_SECONDS, minimum=0)
        if ttl <= 0:
            return
        key = self._cache_key(url, provider_id)
        payload = {
            "summary": item["summary"],
            "visible_text": item["visible_text"],
            "relevance": item["relevance"],
            "confidence": item["confidence"],
        }
        self._cache[key] = (self._now_ts() + ttl, payload)
        self._cache.move_to_end(key)
        while len(self._cache) > _CACHE_LIMIT:
            self._cache.popitem(last=False)

    # ------------------------------------------------------------------
    # 并发、配置、日志
    # ------------------------------------------------------------------

    def _get_semaphore(self) -> asyncio.Semaphore:
        """按事件循环懒创建信号量，兼容测试里每个用例独立 event loop。"""

        loop = asyncio.get_running_loop()
        semaphore = self._semaphore
        if semaphore is None or self._semaphore_loop is not loop:
            semaphore = asyncio.Semaphore(_CONCURRENCY_LIMIT)
            self._semaphore = semaphore
            self._semaphore_loop = loop
        return semaphore

    def _get_config(self, key: str, default: Any) -> Any:
        try:
            value = self._config_getter(key, default)
        except Exception:
            return default
        return default if value is None else value

    def _flag(self, key: str, default: bool) -> bool:
        value = self._get_config(key, default)
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            text = value.strip().lower()
            if text in _TRUE_STRINGS:
                return True
            if text in _FALSE_STRINGS:
                return False
            return default
        return bool(value)

    def _str(self, key: str, default: str) -> str:
        value = self._get_config(key, default)
        if isinstance(value, str):
            return value.strip()
        return default

    def _int(self, key: str, default: int, minimum: int = 0) -> int:
        try:
            value = int(self._get_config(key, default))
        except (TypeError, ValueError):
            return default
        return max(minimum, value)

    def _float(self, key: str, default: float) -> float:
        try:
            value = float(self._get_config(key, default))
        except (TypeError, ValueError):
            return default
        return value if math.isfinite(value) else default

    def _fail_policy(self) -> str:
        value = self._str("vision_fail_policy", _DEFAULT_FAIL_POLICY).lower()
        return value if value in _VALID_FAIL_POLICIES else _DEFAULT_FAIL_POLICY

    def _now_ts(self) -> float:
        source = self._now
        try:
            value = source() if callable(source) else source
            if value is None:
                return time.time()
            result = float(value)
            return result if math.isfinite(result) else time.time()
        except Exception:
            return time.time()

    def _log_vision_error(self, error: str) -> None:
        """失败只记 debug，不写 trace/数据库。"""

        logger = self._logger
        if logger is None:
            return
        try:
            logger.debug('%s %s', _LOG_PREFIX, {"vision_error": error})
        except Exception:
            pass
