"""vision.observer 的标准库单元测试（不依赖 AstrBot 运行时）。"""

from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vision import PROMPT_VERSION, VisionObserver  # noqa: E402

URL = "https://example.com/a.jpg"
URL2 = "https://example.com/b.jpg"
URL3 = "https://example.com/c.jpg"
URL4 = "https://example.com/d.jpg"
URL5 = "https://example.com/e.jpg"

GOOD_REPLY = (
    "这是一张聊天截图，图中可见文字：“生日快乐”，"
    "画面主体是蛋糕，与对话高度相关。"
)

DEFAULT_CONFIG = {
    "vision_enable": True,
    "vision_provider_id": "vision-model",
    "vision_timeout_seconds": 1.0,
    "vision_max_images": 2,
    "vision_cache_seconds": 300,
    "vision_min_text_chars": 8,
    "vision_max_summary_chars": 600,
    "vision_fail_policy": "neutral",
}


class FakeClock:
    """可手动拨动的时钟，避免测试依赖真实 sleep。"""

    def __init__(self, value: float = 1_000_000.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class FakeLogger:
    def __init__(self) -> None:
        self.messages: list[tuple[str, str]] = []

    def _record(self, level: str, message, args) -> None:
        try:
            text = message % args if args else str(message)
        except Exception:
            text = str(message)
        self.messages.append((level, text))

    def debug(self, message, *args) -> None:
        self._record("debug", message, args)

    def info(self, message, *args) -> None:
        self._record("info", message, args)

    def warning(self, message, *args) -> None:
        self._record("warning", message, args)

    def has(self, needle: str) -> bool:
        return any(needle in text for _, text in self.messages)


class FakeProvider:
    """duck typing 的假 Provider：只实现 text_chat。"""

    def __init__(
        self,
        replies=None,
        *,
        delay: float = 0.0,
        error: Exception | None = None,
    ) -> None:
        self.replies = list(replies) if replies else [GOOD_REPLY]
        self.delay = delay
        self.error = error
        self.calls: list[dict] = []

    async def text_chat(self, *, prompt: str = "", image_urls=None, **kwargs):
        self.calls.append({"prompt": prompt, "image_urls": list(image_urls or [])})
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        index = len(self.calls) - 1
        reply = self.replies[index] if index < len(self.replies) else self.replies[-1]
        if isinstance(reply, BaseException):
            raise reply
        if callable(reply):
            reply = reply(index)
        return reply


class ObserverFactory:
    """构造注入好依赖的 VisionObserver，并记录解析器收到的 provider_id。"""

    def make(self, values=None, provider=None, resolver=None):
        self.values = dict(DEFAULT_CONFIG)
        if values:
            self.values.update(values)
        self.logger = FakeLogger()
        self.clock = FakeClock()
        self.resolved_ids: list[str] = []
        self.provider = provider if provider is not None else FakeProvider()
        actual_resolver = resolver
        if actual_resolver is None:

            def resolve(provider_id: str):
                self.resolved_ids.append(provider_id)
                return self.provider

            actual_resolver = resolve
        self.observer = VisionObserver(
            config_getter=self.values.get,
            provider_resolver=actual_resolver,
            logger=self.logger,
            now=self.clock,
        )
        return self.observer


class VisionObserverAsyncTests(ObserverFactory, unittest.IsolatedAsyncioTestCase):
    async def test_disabled_returns_empty_without_provider_call(self):
        observer = self.make({"vision_enable": False})
        self.assertFalse(observer.enabled)
        self.assertEqual(await observer.observe([URL]), [])
        self.assertEqual(self.provider.calls, [])
        self.assertEqual(self.resolved_ids, [])

    async def test_enabled_follows_config_hot_reload(self):
        observer = self.make()
        self.assertTrue(observer.enabled)
        self.values["vision_enable"] = False
        self.assertFalse(observer.enabled)
        self.assertEqual(await observer.observe([URL]), [])
        self.assertEqual(self.provider.calls, [])

    async def test_no_images_returns_empty(self):
        observer = self.make()
        self.assertEqual(await observer.observe([]), [])
        self.assertEqual(await observer.observe(["", "   "]), [])
        self.assertEqual(self.provider.calls, [])

    async def test_observe_returns_summary_source_and_heuristics(self):
        observer = self.make()
        items = await observer.observe([URL], text="这只猫好可爱啊", source="quoted")
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item["source"], "quoted")
        self.assertIn("截图", item["summary"])
        self.assertIn("生日快乐", item["visible_text"])
        self.assertEqual(item["relevance"], "high")
        self.assertGreater(item["confidence"], 0.0)
        self.assertLessEqual(item["confidence"], 1.0)
        self.assertFalse(item["cache"])
        self.assertEqual(self.provider.calls[0]["image_urls"], [URL])
        self.assertIn("这只猫好可爱啊", self.provider.calls[0]["prompt"])

    async def test_low_relevance_summary_maps_to_low(self):
        provider = FakeProvider(["一张风景照片，画面主体是山，与本轮对话无关。"])
        observer = self.make(provider=provider)
        items = await observer.observe([URL], text="今晚吃什么")
        self.assertEqual(items[0]["relevance"], "low")

    async def test_provider_exception_returns_empty_and_logs(self):
        provider = FakeProvider(error=RuntimeError("boom"))
        observer = self.make(provider=provider)
        self.assertEqual(await observer.observe([URL]), [])
        self.assertTrue(self.logger.has("vision_error"))

    async def test_timeout_returns_empty_quickly(self):
        provider = FakeProvider(delay=5.0)
        observer = self.make(provider=provider, values={"vision_timeout_seconds": 0.05})
        loop = asyncio.get_running_loop()
        started = loop.time()
        items = await observer.observe([URL])
        elapsed = loop.time() - started
        self.assertEqual(items, [])
        self.assertLess(elapsed, 1.0)
        self.assertTrue(self.logger.has("vision_error"))

    async def test_observe_timeout_argument_limits_call(self):
        provider = FakeProvider(delay=5.0)
        observer = self.make(provider=provider, values={"vision_timeout_seconds": 8.0})
        loop = asyncio.get_running_loop()
        started = loop.time()
        items = await observer.observe([URL], timeout=0.05)
        elapsed = loop.time() - started
        self.assertEqual(items, [])
        self.assertLess(elapsed, 1.0)

    async def test_cache_hit_skips_second_provider_call(self):
        observer = self.make()
        first = await observer.observe([URL], text="hi", source="target")
        second = await observer.observe([URL], text="hi", source="quoted")
        self.assertEqual(len(self.provider.calls), 1)
        self.assertEqual(len(first), 1)
        self.assertEqual(len(second), 1)
        self.assertFalse(first[0]["cache"])
        self.assertTrue(second[0]["cache"])
        self.assertEqual(first[0]["summary"], second[0]["summary"])
        self.assertEqual(second[0]["source"], "quoted")

    async def test_image_count_truncated_to_max_images(self):
        observer = self.make(values={"vision_max_images": 2})
        items = await observer.observe([URL, URL2, URL3])
        self.assertEqual(len(items), 2)
        self.assertEqual(len(self.provider.calls), 2)
        sent = [call["image_urls"][0] for call in self.provider.calls]
        self.assertEqual(sent, [URL, URL2])

    async def test_duplicate_urls_deduped(self):
        observer = self.make(values={"vision_max_images": 5})
        items = await observer.observe([URL, URL, URL2, URL])
        self.assertEqual(len(items), 2)
        self.assertEqual(len(self.provider.calls), 2)
        sent = [call["image_urls"][0] for call in self.provider.calls]
        self.assertEqual(sent, [URL, URL2])

    async def test_response_forms_dict_object_and_plain_string(self):
        replies = [
            {"completion_text": "一张截图，图中可见文字：“你好”。"},
            SimpleNamespace(completion_text="一张照片，画面主体是猫。"),
            SimpleNamespace(text="一张表情包，画面主体是狗。"),
            {"text": "一张图表，图中可见文字：增长。"},
            "一张海报，画面主体是人物。",
        ]
        provider = FakeProvider(replies)
        observer = self.make(provider=provider, values={"vision_max_images": 5})
        items = await observer.observe([URL, URL2, URL3, URL4, URL5])
        self.assertEqual(len(items), 5)
        self.assertIn("截图", items[0]["summary"])
        self.assertIn("照片", items[1]["summary"])
        self.assertIn("表情包", items[2]["summary"])
        self.assertIn("图表", items[3]["summary"])
        self.assertIn("海报", items[4]["summary"])

    async def test_provider_resolver_receives_configured_id(self):
        observer = self.make(values={"vision_provider_id": "my-vision-model"})
        await observer.observe([URL])
        self.assertEqual(self.resolved_ids, ["my-vision-model"])

    async def test_empty_provider_id_passed_for_resolver_fallback(self):
        observer = self.make(values={"vision_provider_id": ""})
        items = await observer.observe([URL])
        self.assertEqual(self.resolved_ids, [""])
        self.assertEqual(len(items), 1)

    async def test_clear_cache_forces_provider_recall(self):
        observer = self.make()
        await observer.observe([URL])
        observer.clear_cache()
        items = await observer.observe([URL])
        self.assertEqual(len(self.provider.calls), 2)
        self.assertFalse(items[0]["cache"])

    async def test_summary_truncated_to_max_summary_chars(self):
        provider = FakeProvider(["这是一段很长的图片描述，" * 40])
        observer = self.make(provider=provider, values={"vision_max_summary_chars": 40})
        items = await observer.observe([URL])
        self.assertEqual(len(items), 1)
        self.assertEqual(len(items[0]["summary"]), 40)
        self.assertLessEqual(len(items[0]["visible_text"]), 40)

    async def test_short_text_still_observed_and_prompt_marks_few_text(self):
        observer = self.make(values={"vision_min_text_chars": 20})
        items = await observer.observe([URL], text="哈")
        self.assertEqual(len(items), 1)
        prompt = self.provider.calls[0]["prompt"]
        self.assertIn("文字很少", prompt)

    async def test_normal_text_prompt_asks_relevance(self):
        observer = self.make()
        await observer.observe([URL], text="这张图里是什么，帮我看看可以吗")
        prompt = self.provider.calls[0]["prompt"]
        self.assertNotIn("文字很少", prompt)
        self.assertIn("相关", prompt)

    async def test_custom_prompt_is_used(self):
        self.assertTrue(PROMPT_VERSION)
        observer = self.make(values={"vision_prompt": "自定义提示词"})
        await observer.observe([URL])
        self.assertIn("自定义提示词", self.provider.calls[0]["prompt"])

    async def test_empty_response_returns_empty_and_logs(self):
        provider = FakeProvider([SimpleNamespace(completion_text="   ")])
        observer = self.make(provider=provider)
        self.assertEqual(await observer.observe([URL]), [])
        self.assertTrue(self.logger.has("vision_error"))

    async def test_blank_urls_skipped_and_schemes_passed_through(self):
        provider = FakeProvider()
        observer = self.make(provider=provider, values={"vision_max_images": 10})
        urls = [
            "",
            "   ",
            "base64://AAA",
            "file:///C:/tmp/a.png",
            "http://example.com/x.png",
        ]
        items = await observer.observe(urls)
        self.assertEqual(len(items), 3)
        sent = [call["image_urls"][0] for call in provider.calls]
        self.assertEqual(
            sent,
            ["base64://AAA", "file:///C:/tmp/a.png", "http://example.com/x.png"],
        )

    async def test_cache_expires_after_ttl(self):
        observer = self.make(values={"vision_cache_seconds": 60})
        await observer.observe([URL])
        self.clock.advance(30)
        hit = await observer.observe([URL])
        self.assertTrue(hit[0]["cache"])
        self.clock.advance(31)
        miss = await observer.observe([URL])
        self.assertFalse(miss[0]["cache"])
        self.assertEqual(len(self.provider.calls), 2)

    async def test_resolver_returning_none_returns_empty(self):
        observer = self.make(resolver=lambda provider_id: None)
        self.assertEqual(await observer.observe([URL]), [])
        self.assertTrue(self.logger.has("vision_error"))

    async def test_skip_policy_stops_remaining_images(self):
        provider = FakeProvider([RuntimeError("boom"), GOOD_REPLY])
        observer = self.make(
            provider=provider,
            values={"vision_fail_policy": "skip", "vision_max_images": 5},
        )
        items = await observer.observe([URL, URL2])
        self.assertEqual(items, [])
        self.assertEqual(len(provider.calls), 1)

    async def test_neutral_policy_continues_after_failure(self):
        provider = FakeProvider([RuntimeError("boom"), GOOD_REPLY])
        observer = self.make(provider=provider, values={"vision_max_images": 5})
        items = await observer.observe([URL, URL2])
        self.assertEqual(len(items), 1)
        self.assertEqual(len(provider.calls), 2)
        self.assertFalse(items[0]["cache"])


if __name__ == "__main__":
    unittest.main()
