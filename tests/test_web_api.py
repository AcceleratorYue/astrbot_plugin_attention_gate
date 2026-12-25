"""observability.web_api 的标准库单元测试。

不启动 HTTP；除 ``astrbot.api.logger`` 外不依赖 AstrBot 运行时：

- ``FakeContext`` 捕获 ``register_web_api(route, handler, methods, desc)``；
- ``FakeStore`` 覆盖载荷构造与 query 解析；
- 真实 ``TraceStore``（tempfile 目录）覆盖列表/详情/导出脱敏。

后台写入一律先 ``flush`` 再断言，不 sleep。
"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from observability import web_api  # noqa: E402
from observability.trace_store import TraceStore  # noqa: E402

PLUGIN_NAME = "astrbot_plugin_attention_gate"
VERSION = "0.13.0"


def route_path(suffix: str) -> str:
    return f"/{PLUGIN_NAME}/{suffix}"


class FakeContext:
    """捕获注册参数的最小 Context。"""

    def __init__(self) -> None:
        self.apis: list[tuple[str, object, list[str], str]] = []

    def register_web_api(self, route, handler, methods, desc) -> None:
        self.apis.append((route, handler, list(methods), desc))

    @property
    def routes(self) -> list[str]:
        return [item[0] for item in self.apis]

    def handlers(self) -> dict[str, object]:
        return {item[0]: item[1] for item in self.apis}


class BrokenContext:
    """register_web_api 总是抛异常。"""

    def register_web_api(self, *args, **kwargs) -> None:
        raise RuntimeError("注册失败")


class FakeStore:
    """模拟 TraceStore 的只读接口，并记录调用参数。"""

    enabled = True

    def __init__(self, traces=None, stats=None, details=None) -> None:
        self.traces = list(traces or [])
        self.stats_result = dict(stats or {})
        self.details = dict(details or {})
        self.calls: list[tuple[str, object]] = []

    def stats(self, window_seconds=86400.0):
        self.calls.append(("stats", window_seconds))
        return dict(self.stats_result)

    def list_traces(self, limit=50, group_id="", action="", since=0.0):
        self.calls.append(
            (
                "list_traces",
                {
                    "limit": limit,
                    "group_id": group_id,
                    "action": action,
                    "since": since,
                },
            )
        )
        rows = []
        for row in self.traces:
            if group_id and row.get("group_id") != group_id:
                continue
            if action and row.get("action") != action:
                continue
            if float(row.get("ts") or 0.0) < float(since or 0.0):
                continue
            rows.append(row)
        return rows[: max(0, int(limit))]

    def get_trace(self, trace_id):
        self.calls.append(("get_trace", trace_id))
        return self.details.get(trace_id)

    def last_call(self, name: str):
        for call_name, payload in reversed(self.calls):
            if call_name == name:
                return payload
        return None


def payload_of(response) -> dict:
    """把 handler 返回值统一解析成 dict（兼容 JSONResponse 与降级 dict）。"""
    if isinstance(response, dict):
        return response
    body = getattr(response, "body", None)
    if isinstance(body, (bytes, bytearray)):
        return json.loads(bytes(body).decode("utf-8"))
    text = getattr(response, "text", None)
    if isinstance(text, str) and text:
        return json.loads(text)
    raise AssertionError(f"无法解析 handler 响应: {response!r}")


def _const_store_getter(store):
    """把固定 store 包装成 ``callable() -> store``。"""

    def getter():
        return store

    return getter


def register(
    *,
    store=None,
    store_getter=None,
    context=None,
    plugin_name=PLUGIN_NAME,
    mode_getter=None,
    config_getter=None,
    stats_getter=None,
    decision_getter=None,
    decision_setter=None,
    decision_tester=None,
):
    """注册路由并返回 (context, 注册数)。"""
    ctx = context if context is not None else FakeContext()
    if store_getter is None:
        store_getter = _const_store_getter(store)
    count = web_api.register_web_apis(
        ctx,
        plugin_name=plugin_name,
        version=VERSION,
        store_getter=store_getter,
        mode_getter=mode_getter,
        config_getter=config_getter,
        stats_getter=stats_getter,
        decision_getter=decision_getter,
        decision_setter=decision_setter,
        decision_tester=decision_tester,
    )
    return ctx, count


def get_handler(context, suffix: str):
    return context.handlers()[route_path(suffix)]


class RegisterWebApisTest(unittest.TestCase):
    def test_registers_read_and_decision_routes_with_plugin_prefix(self):
        context, count = register(store=None)
        self.assertEqual(count, 9)
        self.assertEqual(
            context.routes,
            [
                route_path("webui/status"),
                route_path("webui/stats"),
                route_path("webui/traces"),
                route_path("webui/trace"),
                route_path("webui/export"),
                route_path("webui/decision"),
                route_path("webui/decision-test"),
                route_path("webui/overview"),
                route_path("webui/settings"),
            ],
        )
        expected_methods = {
            route_path("webui/decision"): ["GET", "POST"],
            route_path("webui/decision-test"): ["POST"],
            route_path("webui/settings"): ["POST"],
        }
        for route, handler, methods, desc in context.apis:
            self.assertTrue(route.startswith(f"/{PLUGIN_NAME}/"), route)
            self.assertEqual(methods, expected_methods.get(route, ["GET"]))
            self.assertTrue(callable(handler))
            self.assertTrue(desc)

    def test_empty_plugin_name_registers_nothing(self):
        context, count = register(store=None, plugin_name="  ")
        self.assertEqual(count, 0)
        self.assertEqual(context.apis, [])

    def test_registration_failure_is_swallowed(self):
        context, count = register(store=None, context=BrokenContext())
        self.assertEqual(count, 0)
        self.assertIsInstance(context, BrokenContext)


class StatusPayloadTest(unittest.IsolatedAsyncioTestCase):
    def make_store(self) -> FakeStore:
        return FakeStore(
            stats={
                "total": 7,
                "by_action": {"reply": 3, "silence": 4},
                "by_mode": {"shadow": 7},
                "send_ok": 2,
                "send_failed": 1,
                "avg_score": 0.42,
            }
        )

    def test_status_payload_fields(self):
        store = self.make_store()
        config = {
            "precheck_enable": True,
            "vision_enable": False,
            "decision_policy": "legacy",
        }
        payload = web_api.build_status(
            store,
            version=VERSION,
            mode="shadow",
            config_getter=config.get,
            stats_getter=lambda: {"uptime": 12.5, "groups": 3},
            now=1_700_000_000.0,
        )
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["version"], VERSION)
        self.assertEqual(payload["mode"], "shadow")
        self.assertTrue(payload["trace_enabled"])
        self.assertTrue(payload["store_available"])
        self.assertEqual(payload["now"], 1_700_000_000.0)
        self.assertTrue(payload["now_text"])
        self.assertEqual(payload["recent_count"], 7)
        self.assertEqual(
            payload["config"],
            {
                "precheck_enable": True,
                "vision_enable": False,
                "decision_policy": "legacy",
            },
        )
        self.assertEqual(payload["runtime"], {"uptime": 12.5, "groups": 3})
        self.assertEqual(store.last_call("stats"), web_api.RECENT_WINDOW_SECONDS)

    def test_status_without_store_uses_defaults(self):
        payload = web_api.build_status(
            None,
            version=VERSION,
            mode="enforce",
            config_getter=lambda k, d: d,
            now=100.0,
        )
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["trace_enabled"])
        self.assertFalse(payload["store_available"])
        self.assertEqual(payload["recent_count"], 0)
        self.assertEqual(payload["now"], 100.0)
        self.assertEqual(
            payload["config"],
            {
                "precheck_enable": True,
                "vision_enable": False,
                "decision_policy": "balanced",
            },
        )
        self.assertNotIn("runtime", payload)

    def test_status_config_getter_failures_fall_back(self):
        def broken_getter(key, default):
            raise RuntimeError("boom")

        payload = web_api.build_status(None, config_getter=broken_getter, now=1.0)
        self.assertEqual(
            payload["config"],
            {
                "precheck_enable": True,
                "vision_enable": False,
                "decision_policy": "balanced",
            },
        )

    def test_status_accepts_single_argument_config_getter(self):
        payload = web_api.build_status(
            None,
            config_getter=lambda key: {"decision_policy": "legacy"}.get(key),
            now=1,
        )
        self.assertEqual(payload["config"]["decision_policy"], "legacy")

    def test_status_disabled_store(self):
        store = FakeStore()
        store.enabled = False
        payload = web_api.build_status(store, version=VERSION, now=2.0)
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["trace_enabled"])
        self.assertTrue(payload["store_available"])

    async def test_status_handler_returns_payload(self):
        store = self.make_store()
        context, _ = register(
            store=store,
            mode_getter=lambda: "shadow",
            config_getter={"decision_policy": "balanced"}.get,
            stats_getter=lambda: {"requests": 4},
        )
        payload = payload_of(await get_handler(context, "webui/status")())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["mode"], "shadow")
        self.assertEqual(payload["recent_count"], 7)
        self.assertEqual(payload["runtime"], {"requests": 4})

    async def test_status_handler_survives_broken_store_getter(self):
        def boom():
            raise RuntimeError("store 坏了")

        context, _ = register(store_getter=boom)
        payload = payload_of(await get_handler(context, "webui/status")())
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["trace_enabled"])
        self.assertEqual(payload["recent_count"], 0)


class StatsPayloadTest(unittest.IsolatedAsyncioTestCase):
    def test_window_mapping(self):
        cases = (("1h", 3600.0), ("24h", 86400.0), ("7d", 604800.0))
        for window, seconds in cases:
            store = FakeStore(stats={"total": 3})
            payload = web_api.build_stats(store, window=window)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["window"], window)
            self.assertEqual(payload["total"], 3)
            self.assertEqual(store.last_call("stats"), seconds)

    def test_invalid_window_falls_back_to_24h(self):
        store = FakeStore()
        payload = web_api.build_stats(store, window="30m")
        self.assertEqual(payload["window"], "24h")
        self.assertEqual(store.last_call("stats"), 86400.0)
        self.assertEqual(web_api.window_seconds("bogus"), 86400.0)
        self.assertEqual(web_api.normalize_window(" 7D "), "7d")

    def test_stats_passes_through_store_shape(self):
        stats = {
            "total": 12,
            "by_action": {"reply": 5, "silence": 7},
            "by_mode": {"shadow": 12},
            "send_ok": 4,
            "send_failed": 1,
            "avg_score": 0.5,
        }
        payload = web_api.build_stats(FakeStore(stats=stats), window="7d")
        for key, value in stats.items():
            self.assertEqual(payload[key], value)
        self.assertEqual(payload["window"], "7d")
        self.assertTrue(payload["ok"])

    def test_stats_without_store(self):
        payload = web_api.build_stats(None, window="1h")
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["window"], "1h")
        self.assertEqual(payload["total"], 0)
        self.assertTrue(payload["error"])

    async def test_stats_handler_default_window(self):
        store = FakeStore(stats={"total": 1})
        context, _ = register(store=store)
        payload = payload_of(await get_handler(context, "webui/stats")())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["window"], "24h")
        self.assertEqual(store.last_call("stats"), 86400.0)


class TracesPayloadTest(unittest.IsolatedAsyncioTestCase):
    def make_store(self) -> FakeStore:
        rows = [
            {
                "trace_id": "t1",
                "ts": 1_700_000_000.0,
                "mode": "shadow",
                "group_id": "g1",
                "kind": "decision",
                "action": "reply",
                "score": 0.8,
                "reason": "好时机",
                "content_hash": "abcdef1234567890",
                "content_len": 12,
                "send_ok": True,
            },
            {
                "trace_id": "t2",
                "ts": 1_699_999_000.0,
                "mode": "shadow",
                "group_id": "g2",
                "action": "silence",
                "score": 0.1,
                "reason": "低价值",
                "content_hash": "0011223344556677",
            },
            {
                "trace_id": "t3",
                "ts": 1_699_000_000.0,
                "mode": "shadow",
                "group_id": "g1",
                "action": "reply",
                "reason": "旧记录",
            },
        ]
        details = {
            "t1": {
                "trace_id": "t1",
                "events": [{"id": 1, "stage": "decision", "ts": 1.0, "data": {}}],
            }
        }
        return FakeStore(traces=rows, details=details)

    def test_limit_and_filters_passed_through(self):
        store = self.make_store()
        now = 1_700_000_100.0
        payload = web_api.build_traces(
            store, limit=2, group="g1", action="reply", since="1h", now=now
        )
        self.assertTrue(payload["ok"])
        self.assertEqual(
            store.last_call("list_traces"),
            {
                "limit": 2,
                "group_id": "g1",
                "action": "reply",
                "since": now - 3600.0,
            },
        )
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["traces"][0]["trace_id"], "t1")

    def test_summary_fields_and_event_fallback(self):
        store = self.make_store()
        payload = web_api.build_traces(store, limit=10)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["count"], 3)
        by_id = {item["trace_id"]: item for item in payload["traces"]}
        trace = by_id["t1"]
        required = {
            "trace_id",
            "ts",
            "time",
            "mode",
            "group_id",
            "action",
            "score",
            "reason",
            "content_preview",
            "event_count",
            "content_hash",
            "content_len",
        }
        self.assertTrue(required <= set(trace))
        self.assertNotIn("events", trace)
        self.assertEqual(trace["mode"], "shadow")
        self.assertEqual(trace["group_id"], "g1")
        self.assertEqual(trace["action"], "reply")
        self.assertAlmostEqual(trace["score"], 0.8)
        self.assertEqual(trace["reason"], "好时机")
        self.assertTrue(trace["time"])
        # 无正文时给 content_hash 前缀
        self.assertEqual(trace["content_preview"], "hash:abcdef12")
        # 行内没有 event_count 时回退 get_trace 数 events
        self.assertEqual(trace["event_count"], 1)
        get_trace_calls = [
            payload for name, payload in store.calls if name == "get_trace"
        ]
        self.assertIn("t1", get_trace_calls)

    def test_limit_clamped_and_defaults(self):
        store = self.make_store()
        web_api.build_traces(store, limit="9999")
        self.assertEqual(
            store.last_call("list_traces")["limit"], web_api.MAX_TRACES_LIMIT
        )
        web_api.build_traces(store, limit="abc")
        self.assertEqual(
            store.last_call("list_traces")["limit"], web_api.DEFAULT_TRACES_LIMIT
        )
        web_api.build_traces(store, limit="-3")
        self.assertEqual(
            store.last_call("list_traces")["limit"], web_api.DEFAULT_TRACES_LIMIT
        )

    def test_since_parsing(self):
        self.assertEqual(web_api.parse_since("", 1000.0), 0.0)
        self.assertEqual(web_api.parse_since("1700000000", 1000.0), 1_700_000_000.0)
        self.assertEqual(web_api.parse_since("1h", 10_000.0), 10_000.0 - 3600.0)
        self.assertEqual(web_api.parse_since("30m", 10_000.0), 10_000.0 - 1800.0)
        self.assertEqual(web_api.parse_since("2d", 200_000.0), 200_000.0 - 172_800.0)
        self.assertEqual(web_api.parse_since("garbage", 1.0), 0.0)
        self.assertGreaterEqual(web_api.parse_since("-100", 10.0), 0.0)

    def test_traces_without_store(self):
        payload = web_api.build_traces(None)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["traces"], [])
        self.assertEqual(payload["count"], 0)
        self.assertTrue(payload["error"])

    def test_empty_traces(self):
        payload = web_api.build_traces(FakeStore(traces=[]))
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["traces"], [])
        self.assertEqual(payload["count"], 0)

    async def test_traces_handler_uses_default_limit(self):
        store = FakeStore(traces=[])
        context, _ = register(store=store)
        payload = payload_of(await get_handler(context, "webui/traces")())
        self.assertTrue(payload["ok"])
        self.assertEqual(
            store.last_call("list_traces")["limit"], web_api.DEFAULT_TRACES_LIMIT
        )


class TraceDetailTest(unittest.IsolatedAsyncioTestCase):
    def test_existing_trace_returns_detail_plus_ok(self):
        trace = {
            "trace_id": "t1",
            "global": None,
            "events": [{"id": 1, "stage": "decision", "ts": 1.0, "data": {}}],
        }
        payload = web_api.build_trace(FakeStore(details={"t1": trace}), " t1 ")
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["trace_id"], "t1")
        self.assertEqual(len(payload["events"]), 1)
        self.assertEqual(payload["events"][0]["stage"], "decision")

    def test_missing_trace(self):
        payload = web_api.build_trace(FakeStore(), "nope")
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["trace_id"], "nope")
        self.assertTrue(payload["error"])

    def test_missing_trace_id(self):
        payload = web_api.build_trace(FakeStore(), "   ")
        self.assertFalse(payload["ok"])
        self.assertIn("trace_id", payload["error"])

    def test_without_store(self):
        payload = web_api.build_trace(None, "t1")
        self.assertFalse(payload["ok"])
        self.assertTrue(payload["error"])

    async def test_handler_without_query_returns_error_payload(self):
        context, _ = register(store=FakeStore())
        payload = payload_of(await get_handler(context, "webui/trace")())
        self.assertFalse(payload["ok"])
        self.assertTrue(payload["error"])


class ExportPayloadTest(unittest.IsolatedAsyncioTestCase):
    def test_export_limits_and_window(self):
        rows = [
            {"trace_id": f"t{index}", "ts": 1_000_000.0, "action": "reply"}
            for index in range(600)
        ]
        store = FakeStore(traces=rows)
        payload = web_api.build_export(store, days=7, now=1_000_000.0)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["days"], 7)
        self.assertTrue(payload["exported_at"])
        self.assertEqual(
            store.last_call("list_traces")["limit"], web_api.MAX_EXPORT_TRACES
        )
        self.assertEqual(
            store.last_call("list_traces")["since"], 1_000_000.0 - 7 * 86400.0
        )
        self.assertEqual(payload["count"], 500)
        self.assertEqual(len(payload["traces"]), 500)

    def test_export_days_clamped(self):
        store = FakeStore()
        self.assertEqual(
            web_api.build_export(store, days="999")["days"], web_api.MAX_EXPORT_DAYS
        )
        self.assertEqual(
            web_api.build_export(store, days="-2")["days"],
            web_api.DEFAULT_EXPORT_DAYS,
        )
        self.assertEqual(web_api.build_export(store, days="1")["days"], 1)

    def test_export_without_store(self):
        payload = web_api.build_export(None, days=3)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["traces"], [])
        self.assertEqual(payload["days"], 3)
        self.assertTrue(payload["exported_at"])
        self.assertTrue(payload["error"])

    def test_export_redacts_nested_content(self):
        secret = "不该出现在导出里的正文"
        store = FakeStore(
            traces=[
                {
                    "trace_id": "t1",
                    "ts": 10.0,
                    "action": "reply",
                    "extra": {"content": secret, "reason": "r"},
                }
            ]
        )
        payload = web_api.build_export(store, days=3, now=100.0)
        dumped = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn(secret, dumped)
        trace = payload["traces"][0]
        self.assertNotIn("content", trace)
        self.assertEqual(
            trace["extra"]["content_hash"],
            hashlib.sha256(secret.encode("utf-8")).hexdigest()[:16],
        )
        self.assertEqual(trace["extra"]["content_len"], len(secret))
        self.assertEqual(trace["extra"]["reason"], "r")


class RealTraceStoreTest(unittest.IsolatedAsyncioTestCase):
    """用 tempfile 中的真实 SQLite trace 存储验证读取与脱敏。"""

    def make_store(self, config=None) -> TraceStore:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = TraceStore(Path(tmp.name), config_getter=dict(config or {}).get)
        self.addCleanup(store.close)
        return store

    def test_list_and_detail_from_real_store(self):
        store = self.make_store()
        reply_id = store.record_trace(
            {
                "mode": "shadow",
                "group_id": "g1",
                "action": "reply",
                "score": 0.9,
                "extra": {"reason": "好时机", "content": "正文内容"},
            }
        )
        store.record_event(reply_id, "decision", {"reason": "好时机"})
        store.record_event(reply_id, "release", {"provider_id": "p1"})
        silence_id = store.record_trace(
            {
                "mode": "shadow",
                "group_id": "g2",
                "action": "silence",
                "extra": {"reason": "低价值"},
            }
        )
        store.flush()

        payload = web_api.build_traces(store, limit=10)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["count"], 2)
        by_id = {item["trace_id"]: item for item in payload["traces"]}
        self.assertIn(reply_id, by_id)
        self.assertIn(silence_id, by_id)
        self.assertEqual(by_id[reply_id]["event_count"], 2)
        self.assertEqual(by_id[reply_id]["reason"], "好时机")
        self.assertEqual(by_id[reply_id]["action"], "reply")
        self.assertEqual(by_id[silence_id]["action"], "silence")
        self.assertTrue(by_id[reply_id]["content_preview"].startswith("hash:"))
        self.assertTrue(by_id[reply_id]["time"])
        self.assertNotIn("events", by_id[reply_id])

        filtered = web_api.build_traces(store, limit=10, action="reply", group="g1")
        self.assertEqual(filtered["count"], 1)
        self.assertEqual(filtered["traces"][0]["trace_id"], reply_id)

        detail = web_api.build_trace(store, reply_id)
        self.assertTrue(detail["ok"])
        self.assertEqual(
            [event["stage"] for event in detail["events"]],
            ["decision", "release"],
        )
        self.assertEqual(detail["events"][0]["data"].get("reason"), "好时机")

        missing = web_api.build_trace(store, "not-exist")
        self.assertFalse(missing["ok"])

    async def test_handler_reads_real_store(self):
        store = self.make_store()
        store.record_trace({"action": "reply", "extra": {"reason": "x"}})
        store.flush()
        context, count = register(store=store, mode_getter=lambda: "shadow")
        self.assertEqual(count, 9)

        status = payload_of(await get_handler(context, "webui/status")())
        self.assertTrue(status["ok"])
        self.assertEqual(status["mode"], "shadow")
        self.assertTrue(status["trace_enabled"])
        self.assertEqual(status["recent_count"], 1)

        traces = payload_of(await get_handler(context, "webui/traces")())
        self.assertTrue(traces["ok"])
        self.assertEqual(traces["count"], 1)

        export = payload_of(await get_handler(context, "webui/export")())
        self.assertTrue(export["ok"])
        self.assertEqual(export["count"], 1)

    def test_export_removes_plaintext_content(self):
        secret = "这是一条不该出现在导出文件里的消息正文"
        store = self.make_store({"trace_store_content": True})
        trace_id = store.record_trace(
            {
                "mode": "shadow",
                "group_id": "g1",
                "action": "reply",
                "extra": {"reason": "测试", "content": secret},
            }
        )
        store.record_event(trace_id, "decision", {"reason": "测试", "content": secret})
        store.flush()

        payload = web_api.build_export(store, days=3)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["days"], 3)
        self.assertTrue(payload["exported_at"])
        self.assertEqual(payload["count"], 1)
        dumped = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn(secret, dumped)
        trace = payload["traces"][0]
        self.assertNotIn("content", trace)
        self.assertNotIn("content", trace.get("extra") or {})
        self.assertEqual(
            trace["content_hash"],
            hashlib.sha256(secret.encode("utf-8")).hexdigest()[:16],
        )
        self.assertEqual(trace["content_len"], len(secret))
        self.assertEqual(trace["reason"], "测试")


class FakeRequestProxy:
    """模拟 astrbot.api.web.request 的最小接口。"""

    def __init__(self, method: str = "GET", body: dict | None = None) -> None:
        self.method = method
        self._body = body or {}

    async def json(self, default=None):
        return self._body


class DecisionApiTest(unittest.IsolatedAsyncioTestCase):
    async def test_get_decision_state(self) -> None:
        context, _ = register(
            store=None,
            decision_getter=lambda: {
                "backend": "auto",
                "provider_id": "",
                "providers": [{"id": "dec_a"}],
            },
        )
        handler = context.handlers()[route_path("webui/decision")]
        with mock.patch.object(web_api, "_astrbot_request", FakeRequestProxy("GET")):
            data = payload_of(await handler())
        self.assertTrue(data["ok"])
        self.assertEqual(data["backend"], "auto")
        self.assertEqual(data["providers"], [{"id": "dec_a"}])

    async def test_get_decision_state_without_getter(self) -> None:
        context, _ = register(store=None)
        handler = context.handlers()[route_path("webui/decision")]
        with mock.patch.object(web_api, "_astrbot_request", FakeRequestProxy("GET")):
            data = payload_of(await handler())
        self.assertFalse(data["ok"])
        self.assertIn("不可用", data["error"])

    async def test_post_decision_saves_normalized_payload(self) -> None:
        saved: list[dict] = []

        async def setter(payload):
            saved.append(payload)
            return {"backend": payload["backend"]}

        context, _ = register(
            store=None,
            decision_setter=setter,
            decision_getter=lambda: {"backend": "astrbot"},
        )
        handler = context.handlers()[route_path("webui/decision")]
        proxy = FakeRequestProxy(
            "POST", {"backend": " ASTRBOT ", "provider_id": " dec_a "}
        )
        with mock.patch.object(web_api, "_astrbot_request", proxy):
            data = payload_of(await handler())
        self.assertTrue(data["ok"])
        self.assertEqual(saved, [{"backend": "astrbot", "provider_id": "dec_a"}])

    async def test_post_decision_reports_setter_error(self) -> None:
        async def setter(payload):
            raise ValueError("provider 不存在")

        context, _ = register(store=None, decision_setter=setter)
        handler = context.handlers()[route_path("webui/decision")]
        proxy = FakeRequestProxy("POST", {"backend": "auto", "provider_id": "x"})
        with mock.patch.object(web_api, "_astrbot_request", proxy):
            data = payload_of(await handler())
        self.assertFalse(data["ok"])
        self.assertIn("provider 不存在", data["error"])

    async def test_decision_test_endpoint(self) -> None:
        async def tester():
            return {"backend": "astrbot", "latency_ms": 12}

        context, _ = register(store=None, decision_tester=tester)
        handler = context.handlers()[route_path("webui/decision-test")]
        data = payload_of(await handler())
        self.assertTrue(data["ok"])
        self.assertEqual(data["latency_ms"], 12)

    async def test_decision_test_endpoint_error(self) -> None:
        async def tester():
            raise RuntimeError("连接失败")

        context, _ = register(store=None, decision_tester=tester)
        handler = context.handlers()[route_path("webui/decision-test")]
        data = payload_of(await handler())
        self.assertFalse(data["ok"])
        self.assertIn("连接失败", data["error"])

    def test_normalize_backend_and_payload(self) -> None:
        self.assertEqual(web_api.normalize_decision_backend(" ASTRBOT "), "astrbot")
        self.assertEqual(web_api.normalize_decision_backend("bad"), "auto")
        self.assertEqual(
            web_api.build_decision_payload(lambda: {"backend": "legacy"}),
            {"ok": True, "backend": "legacy"},
        )
        self.assertFalse(web_api.build_decision_payload(None)["ok"])


class LoggerPolicyTests(unittest.TestCase):
    def test_uses_astrbot_logger(self) -> None:
        from astrbot.api import logger as astrbot_logger

        self.assertIs(web_api.logger, astrbot_logger)
        self.assertFalse(hasattr(web_api, "_LOGGER"))

    def test_source_does_not_use_stdlib_logging(self) -> None:
        source = (ROOT / "observability/web_api.py").read_text(encoding="utf-8")
        self.assertNotIn("import logging", source)
        self.assertNotIn("logging.getLogger", source)
        self.assertIn("from astrbot.api import logger", source)


if __name__ == "__main__":
    unittest.main()
