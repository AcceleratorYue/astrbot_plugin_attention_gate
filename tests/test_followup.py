"""续聊退避窗口（followup）：纯函数、状态机与宿主集成测试。"""

from __future__ import annotations

import asyncio
import json
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from astrbot.core.platform.platform_metadata import PlatformMetadata  # noqa: E402

import followup as fu  # noqa: E402
from main import AttentionGatePlugin  # noqa: E402


def _rec(mid: str, content: str, sender: str = "群友A", sid: str = "111", kind: str = "none") -> dict:
    return {
        "message_id": mid,
        "sender_id": sid,
        "sender_name": sender,
        "content": content,
        "time": "12-25 19:00",
        "ts": 1700000000.0,
        "presence": {"kind": kind},
    }


class ForwardReaderIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_enrich_record_replaces_placeholder_with_summary_and_degrades_gracefully(self) -> None:
        from types import SimpleNamespace

        from main import AttentionGatePlugin

        class _Comp:
            type = SimpleNamespace(value="forward")
            id = "77230001"
        class _Plain:
            type = SimpleNamespace(value="plain")
            text = "看看"

        ev = SimpleNamespace(get_messages=lambda: [_Plain(), _Comp()])

        p = object.__new__(AttentionGatePlugin)
        # Case A: service missing -> record untouched
        p.context = SimpleNamespace(service=None)
        rec1 = {"content": "看看 [非文本消息]", "has_forward": True}
        await p._enrich_record_forward_summary(rec1, ev)
        self.assertEqual(rec1["content"], "看看 [非文本消息]")

        # Case B: service present -> summary appended / replaces pure placeholder
        class _Svc:
            async def summarize_event(self, e, max_chars=None): return "[合并转发·共3条] 张三：看这个 / 李四：[图片] 笑死"
        async def _req(pid, sid, timeout=0):
            self.assertIn(pid, ("acceleratoryue/astrbot_plugin_better_qq_chat", "acceleratoryue/astrbot_plugin_forward_reader"))
            self.assertEqual(sid, "forward-reader")
            self.assertEqual(timeout, 0)
            return _Svc()
        p.context = SimpleNamespace(service=SimpleNamespace(require=_req))
        rec2 = {"content": "[非文本消息]", "has_forward": True}
        await p._enrich_record_forward_summary(rec2, ev)
        self.assertIn("合并转发", rec2["content"])
        self.assertNotIn("[非文本消息]", rec2["content"])

        # Case C: non-forward record is not touched and service not called
        rec3 = {"content": "普通聊天", "has_forward": False}
        ev3 = SimpleNamespace(get_messages=lambda: [_Plain()])
        await p._enrich_record_forward_summary(rec3, ev3)
        self.assertEqual(rec3["content"], "普通聊天")


class QuotedContextResolveTests(unittest.IsolatedAsyncioTestCase):
    def _plugin_with_buffer(self, buf):
        from main import AttentionGatePlugin
        p = object.__new__(AttentionGatePlugin)
        p.config = {}
        p._states = {"g1": {"buffer": buf}}
        return p

    async def test_resolve_quoted_from_buffer_and_dispatch_prompt_contains_quote(self) -> None:
        import tempfile

        from PIL import Image as _PILImage

        from main import TRIGGER_MARK_EXTRA, TRIGGER_TARGET_EXTRA, ProviderRequest
        with tempfile.TemporaryDirectory() as tmp:
            fp = Path(tmp) / "mc.png"
            _PILImage.new("RGB", (300, 300), (90, 90, 90)).save(fp)
            buf = [
                {"message_id": "113502442", "sender_id": "u2", "sender_name": "白头", "content": "[图片]", "image_local_paths": [str(fp)], "image_urls": [str(fp)]},
                {"message_id": "2114338650", "sender_id": "u2", "sender_name": "白头", "content": "[引用消息] 来个肥鱼评价一下", "reply_to": "113502442", "image_urls": []},
            ]
            p = self._plugin_with_buffer(buf)
            target = dict(buf[1])
            target["_quoted_info"] = await p._resolve_quoted_record("g1", target)
            self.assertIsNotNone(target["_quoted_info"])
            self.assertEqual(target["_quoted_info"]["content"], "[图片]")
            self.assertEqual(len(target["_quoted_info"]["image_sources"]), 1)
            p._proactive_reply_mode = lambda: "auto"
            p._cfg("context_window", 20)
            prompt = p._dispatch_prompt("g1", p._state("g1"), target, "semantic:mention(value=2.19)")
            self.assertIn("【目标消息引用的原消息", prompt)
            self.assertIn("白头", prompt)
            self.assertIn("不要把评论对象搞混", prompt)

            # on_llm_request hook puts quoted image at front of req.image_urls before later emoji images
            from types import SimpleNamespace
            req = ProviderRequest()
            req.prompt = "test prompt"
            req.image_urls = ["http://later-meme-1.jpg", "http://later-meme-2.jpg"]
            extra = {TRIGGER_MARK_EXTRA: {"plugin": "attention_gate"}, TRIGGER_TARGET_EXTRA: "2114338650", "attention_quoted_info": target["_quoted_info"]}
            ev = SimpleNamespace(
                get_group_id=lambda: "g1",
                get_extra=lambda k, d=None: extra.get(k, d),
            )
            await p.on_proactive_quoted_images(ev, req)
            self.assertEqual(len(req.image_urls), 3)
            self.assertTrue(req.image_urls[0].startswith("data:image/jpeg;base64,"))
            self.assertEqual(req.image_urls[1], "http://later-meme-1.jpg")
            self.assertIn("【引用图1】", req.prompt)

    async def test_non_proactive_event_images_untouched(self) -> None:
        from types import SimpleNamespace

        from main import ProviderRequest
        p = self._plugin_with_buffer([])
        req = ProviderRequest()
        req.image_urls = ["http://keep.jpg"]
        ev = SimpleNamespace(get_group_id=lambda: "g1", get_extra=lambda k, d=None: d)
        await p.on_proactive_quoted_images(ev, req)
        self.assertEqual(req.image_urls, ["http://keep.jpg"])


class DelayedJudgeCooldownRegressionTests(unittest.IsolatedAsyncioTestCase):
    def _make(self, *, reserved_offset=360.0, external_offset=None, act=True, reason="semantic:score(2.10>=1.65)"):
        import time as _t

        from main import ACTIVE_CANDIDATE_EXTRA, AttentionGatePlugin
        now = _t.time()
        reserved = now + reserved_offset
        prev = now - 100.0  # already expired before candidate
        st = {"cooldown_until": (now + external_offset if external_offset is not None else reserved)}
        extra = {
            ACTIVE_CANDIDATE_EXTRA: {
                "group_id": "g1", "message_id": "m1",
                "cooldown_prev": prev, "cooldown_reserved_until": reserved,
                "pending_id": "p1",
            }
        }

        class FakeEvent:
            def get_extra(self, k, default=None):
                return extra.get(k, default)
            def set_extra(self, k, v):
                extra[k] = v
            def get_group_id(self):
                return "g1"
            def get_sender_id(self):
                return "u1"

        p = object.__new__(AttentionGatePlugin)
        p.config = {"cooldown_seconds": 360, "mode": "enforce"}
        p._states = {"g1": st}
        p._state("g1")["active_candidate_pending"] = {"id": "p1", "reserved_until": reserved, "prev": prev, "at": now}
        committed = []
        ledgers = []

        async def fake_judge(*a, **kw):
            return act, reason, {"decision": {"action": "reply" if act else "silence", "score": 2.1 if act else 0.2}}

        async def fake_commit(*a, **kw):
            committed.append(True)
            st["cooldown_until"] = _t.time() + 360
            return ("prompt", "pid")

        p._find_buffer_record = lambda g, mid: {"message_id": "m1", "sender_name": "甲", "sender_id": "u1", "content": "hi"}
        p._judge = fake_judge
        p._commit_active_dispatch = fake_commit
        p._ledger = lambda r: ledgers.append(r)
        p._trace_event = lambda *a, **kw: None
        p._traces = lambda: None
        p._decision_policy = lambda: {}
        p._pool_ledger_fields = lambda e: {}

        class FakeReq:
            prompt = ""

        return p, FakeEvent(), FakeReq(), committed, ledgers, st, extra

    async def test_self_reserved_cooldown_does_not_block_act_true(self) -> None:
        # 本候选自己预占的冷却（cooldown_until == reserved）必须正常放行，不能自锁！
        p, ev, req, committed, ledgers, st, extra = self._make(reserved_offset=360.0, external_offset=None, act=True)
        ok = await p._send_gate_active_judge(ev, req, None)
        self.assertTrue(ok)
        self.assertEqual(len(committed), 1)
        self.assertEqual(ledgers[-1]["action"], "candidate_dispatch")
        self.assertGreater(st["cooldown_until"], time.time())

    async def test_external_followup_cooldown_blocks_and_keeps_external_value(self) -> None:
        # 续聊在 Jev 判定期间把冷却推得更远（与 reserved 不同）：才应当拦截，且保留外部冷却值
        p, ev, req, committed, ledgers, st, extra = self._make(reserved_offset=360.0, external_offset=600.0, act=True)
        before_cool = st["cooldown_until"]
        ok = await p._send_gate_active_judge(ev, req, None)
        self.assertFalse(ok)
        self.assertEqual(len(committed), 0)
        self.assertAlmostEqual(st["cooldown_until"], before_cool, places=3)  # 没被回滚成 prev=0
        self.assertTrue(ledgers[-1]["reason"].startswith("unified_cooldown("))
        self.assertFalse(ledgers[-1]["act"])

    async def test_normal_act_false_keeps_original_reason_not_prefixed(self) -> None:
        # 在冷却期间本身 low score 拒绝的候选，reason 不能被改写成 unified_cooldown 污染台账
        p, ev, req, committed, ledgers, st, extra = self._make(reserved_offset=360.0, external_offset=None, act=False, reason="local_gate_low(0.01<0.04)")
        ok = await p._send_gate_active_judge(ev, req, None)
        self.assertFalse(ok)
        self.assertEqual(ledgers[-1]["reason"], "local_gate_low(0.01<0.04)")
        self.assertLess(st["cooldown_until"], time.time())


class UnifiedCooldownTests(unittest.TestCase):
    def _plugin(self):
        from main import AttentionGatePlugin
        p = object.__new__(AttentionGatePlugin)
        p.config = {"cooldown_seconds": 360, "followup_max_chain_rounds": 3}
        p._states = {}
        return p

    def test_unified_cooldown_extends_during_chain_and_resets_on_finish(self) -> None:
        import time as _t
        p = self._plugin()
        now = _t.time()
        # 1. open_window pushes cooldown out to full 360s
        p._followup_log("g1", {"event": "open_window", "gen": 1})
        cu = p._state("g1")["cooldown_until"]
        self.assertGreaterEqual(cu, now + 355)
        self.assertTrue(p._in_cooldown(p._state("g1"), _t.time()))

        # 2. even if old cooldown nearly expired mid-chain, followup_sent extends it again
        p._state("g1")["cooldown_until"] = _t.time() + 1
        p._followup_log("g1", {"event": "followup_sent", "depth": 1, "gen": 1})
        self.assertGreaterEqual(p._state("g1")["cooldown_until"], _t.time() + 355)

        # 3. window closes (3-round chain end OR three segments never triggered -> window_finished):
        # reset cooldown to FULL new cycle from close time, not leaving tiny leftover
        p._state("g1")["cooldown_until"] = _t.time() + 2
        p._followup_log("g1", {"event": "close_window", "reason": "window_finished"})
        self.assertGreaterEqual(p._state("g1")["cooldown_until"], _t.time() + 355)
        self.assertTrue(p._in_cooldown(p._state("g1"), _t.time()))

    def test_shutdown_close_does_not_extend_cooldown_and_max_rounds_defaults_3(self) -> None:
        p = self._plugin()
        p.config["followup_max_chain_rounds"] = None
        p._state("g2")["cooldown_until"] = 123.0
        p._followup_log("g2", {"event": "close_window", "reason": "shutdown"})
        self.assertEqual(p._state("g2")["cooldown_until"], 123.0)
        # manager fallback default 3 when config missing
        import followup as _fu
        p2 = p.config
        p2.pop("followup_max_chain_rounds", None)
        mgr = _fu.FollowUpManager(cfg=lambda k, d=None: p2.get(k, d), judge_fn=None, reply_fn=None)
        self.assertEqual(mgr.max_rounds(), 3)

    def test_schema_default_chain_rounds_is_3(self) -> None:
        from pathlib import Path as _P
        sc = json.loads((_P(__file__).resolve().parents[1] / "_conf_schema.json").read_text(encoding="utf-8"))
        self.assertEqual(sc["followup_max_chain_rounds"]["default"], 3)


class FollowUpFunctionTests(unittest.TestCase):
    def test_parse_backoff_variants(self) -> None:
        self.assertEqual(fu.parse_backoff([30, 60, 90]), [30.0, 60.0, 90.0])
        self.assertEqual(fu.parse_backoff("20,40,80"), [20.0, 40.0, 80.0])
        self.assertEqual(fu.parse_backoff("10，20 30"), [10.0, 20.0, 30.0])
        self.assertEqual(fu.parse_backoff([]), list(fu.DEFAULT_BACKOFF))
        self.assertEqual(fu.parse_backoff(["bad", -5]), list(fu.DEFAULT_BACKOFF))
        self.assertEqual(fu.parse_backoff(None), list(fu.DEFAULT_BACKOFF))

    def test_parse_judge_decision_json_and_fails_silent(self) -> None:
        self.assertTrue(
            fu.parse_judge_decision('{"should_reply": true, "reason": "接梗"}')["should_reply"]
        )
        self.assertTrue(
            fu.parse_judge_decision('```json\n{"reply": "true"}\n```')["should_reply"]
        )
        self.assertTrue(
            fu.parse_judge_decision('说明：\n{"should_reply": true, "reason": "ok"}')["should_reply"]
        )
        self.assertFalse(
            fu.parse_judge_decision('{"should_reply": false, "reason": "在聊别的"}')["should_reply"]
        )
        for bad in ("", None, "{broken json", "我觉得可以接", "YES 接吧", "[1,2]", '{"should_reply": 123}'):
            self.assertFalse(fu.parse_judge_decision(bad)["should_reply"], bad)
        self.assertFalse(fu.parse_judge_decision("SKIP")["should_reply"])

    def test_format_batch_lines_preserves_relations_and_truncates(self) -> None:
        batch = [
            _rec("m1", "[引用: 123]@123456789 你说的是这个吗", "小明", "222", "quote_same"),
            _rec("m2", "x" * 500, "小红", "333"),
        ]
        text, kept = fu.format_batch_lines(batch)
        self.assertIn("小明", text)
        self.assertIn("[引用:", text)
        self.assertIn("m1", text)
        self.assertEqual(len(kept), 2)
        self.assertLess(len(text), 600)

    def test_judge_prompt_anti_bot_loop_rules_generic_and_tag_marker(self) -> None:
        sysp, _ = fu.build_judge_prompts(bot_names=["测试机器人"], bot_text="hi", batch_text="x")
        # 保留原有人味接话 4 条规则，同时包含防互刷 5 类特征
        for kw in ("第 1 段粗筛守门员", "keep_silent", "换词附和", "委员会", "接龙", "运行状态", "元评论", "这话说得", "X约等于Y", "上句后", "0.5s", "图文", "放行给第 2 段"):
            self.assertIn(kw, sysp)
        # 通用去个人化：不含本机特定昵称
        for personal in ("星澜", "澜澜", "烧鲸", "拾一"):
            self.assertNotIn(personal, sysp)
        # [回我] 标记只对明确指向本机器人的消息添加
        batch = [
            _rec("m1", "普通聊天", "甲", "111", "none"),
            {"message_id": "m2", "sender_name": "乙", "sender_id": "222", "content": "是在说你", "ts": 1700000001, "presence": {"kind": "direct_bot", "at_bot": True, "quoted_bot": False}},
            {"message_id": "m3", "sender_name": "丙", "sender_id": "333", "content": "引用你", "ts": 1700000002, "presence": {"kind": "quote_same", "at_bot": False, "quoted_bot": True}},
        ]
        text, _ = fu.format_batch_lines(batch)
        lines = text.splitlines()
        self.assertNotIn("[回我]", lines[0])
        self.assertIn("[回我]", lines[1])
        self.assertIn("[回我]", lines[2])

    async def test_manager_accumulates_bg_msgs_across_no_segments(self) -> None:
        step = {"n": 0}
        calls: list[dict] = []
        holder: dict[str, fu.FollowUpManager] = {}

        async def fake_sleep(sec: float) -> None:
            step["n"] += 1
            mgr = holder["mgr"]
            if step["n"] == 1:
                mgr.on_user_message("g1", _rec("a1", "第一档消息", "甲", "11", "none"), at_other=True)
            elif step["n"] == 2:
                mgr.on_user_message("g1", _rec("a2", "第二档消息", "乙", "22", "none"))

        async def fake_judge(group_id, bot_text, batch, extra=None):
            calls.append({"batch": list(batch), "extra": dict(extra or {})})
            return {"should_reply": False, "reason": "no"}

        async def fake_reply(*a, **kw):
            return None

        def cfg(k, d=None):
            return {
                "followup_enabled": True,
                "followup_after_main_reply": True,
                "followup_backoff_seconds": [30, 60, 90],
                "followup_max_chain_rounds": 4,
                "followup_max_chain_seconds": 900,
                "followup_ignore_uids": [],
            }.get(k, d)
        mgr = fu.FollowUpManager(cfg=cfg, judge_fn=fake_judge, reply_fn=fake_reply, sleep_func=fake_sleep)
        holder["mgr"] = mgr
        mgr.on_bot_sent("g1", "上句", ts=1700000000.0, is_proactive=True, trigger_info={"sender": "原发话人", "content": "起因", "time_str": "19:00:00"})
        for _ in range(20):
            await asyncio.sleep(0)
            if len(calls) >= 2:
                break
        await mgr.aclose()
        self.assertGreaterEqual(len(calls), 2)
        self.assertEqual(calls[0]["extra"].get("bg_msgs"), [])
        self.assertEqual(calls[0]["batch"][0]["content"], "第一档消息")
        bg2 = calls[1]["extra"].get("bg_msgs") or []
        self.assertTrue(any(b.get("content") == "第一档消息" and b.get("at_other") for b in bg2))
        self.assertEqual(calls[1]["batch"][0]["content"], "第二档消息")
        self.assertEqual((calls[0]["extra"].get("trigger_info") or {}).get("content"), "起因")

    def test_relative_time_trigger_bg_and_at_other_tagging(self) -> None:
        bot_ts = 1700000000.0
        b = [{"ts": bot_ts + 0.53, "message_id": "1", "sender_name": "A", "content": "[图片]"}, {"ts": bot_ts + 12.3, "message_id": "2", "sender_name": "B", "content": "回别人", "at_other": True}]
        txt, _ = fu.format_batch_lines(b, bot_ts=bot_ts)
        self.assertIn("上句后+0.5s", txt)
        self.assertIn("上句后+12.3s", txt)
        self.assertIn("[回别人]", txt)
        sysp, usr = fu.build_judge_prompts(
            bot_names=["星澜"], bot_text="[quote:12] 测试正文", batch_text=txt,
            bot_time_str="19:20:43", trigger_sender="某人", trigger_time_str="19:20:10",
            trigger_content="源话", background_text="[背景行] 之前的旧话",
        )
        self.assertIn("测试正文", usr)
        self.assertNotIn("[quote:12]", usr)
        self.assertIn("19:20:43", usr)
        self.assertIn("某人", usr)
        self.assertIn("源话", usr)
        self.assertIn("此前背景", usr)

    def test_prepare_judge_images_local_to_base64_and_marker(self) -> None:
        import base64
        import tempfile

        from PIL import Image as _PILImage
        with tempfile.TemporaryDirectory() as tmp:
            fp = Path(tmp) / "t.png"
            _PILImage.new("RGB", (1600, 900), (120, 80, 160)).save(fp, format="PNG")
            batch = [
                {"message_id": "1", "ts": 100.0, "sender_name": "甲", "content": "看这个 [图片]", "image_urls": [str(fp)]},
                {"message_id": "2", "ts": 101.0, "sender_name": "乙", "content": "文字无图"},
            ]
            prepared, urls = fu.prepare_judge_images(batch, max_images=4)
            self.assertEqual(len(urls), 1)
            self.assertTrue(urls[0].startswith("data:image/jpeg;base64,"))
            self.assertIn("【图片1】", prepared[0]["content"])
            self.assertNotIn("【图片", prepared[1]["content"])
            # verify jpeg size compressed & <= max_side
            raw = base64.b64decode(urls[0].split(",", 1)[1])
            from io import BytesIO
            with _PILImage.open(BytesIO(raw)) as im:
                self.assertEqual(max(im.size), 1024)

    def test_parser_natural_decline_vs_unparseable_script_and_prompt_vision(self) -> None:
        d1 = fu.parse_judge_decision("不回复。这条标了回别人，不是我。")
        self.assertFalse(d1["should_reply"])
        self.assertEqual(d1["reason"], "skip_natural_decline")
        # 模型直接写台词未包 JSON：仍保守 fail-silent，不乱发
        d2 = fu.parse_judge_decision("坏了，文案撞衫了，还一撞撞仨😂")
        self.assertFalse(d2["should_reply"])
        self.assertEqual(d2["reason"], "unparseable_fail_silent")
        sysp, _ = fu.build_judge_prompts(bot_names=["测试Bot"], bot_text="hi", batch_text="x")
        self.assertIn("【图片N】", sysp)
        self.assertIn("[Bot] 的图与捧场从严", sysp)
        self.assertIn("不强制要求 @ 或引用本机器人", sysp)
        self.assertIn("严禁直接替机器人编写回复台词", sysp)
        for personal in ("星澜", "澜澜", "3909610392"):
            self.assertNotIn(personal, sysp)

    async def test_followup_judge_passes_image_urls_to_llm_generate(self) -> None:
        import tempfile

        from PIL import Image as _PILImage

        from main import AttentionGatePlugin
        with tempfile.TemporaryDirectory() as tmp:
            fp = Path(tmp) / "a.jpg"
            _PILImage.new("RGB", (400, 400), (10, 20, 30)).save(fp)
            captured = {}

            class _Resp:
                completion_text = '{"should_reply": false, "reason": "图无关"}'

            class _Ctx:
                def get_provider_by_id(self, pid): return object()
                async def llm_generate(self, **kw):
                    captured.update(kw)
                    return _Resp()

            p = object.__new__(AttentionGatePlugin)
            p.config = {"followup_judge_provider_id": "x/y", "followup_judge_timeout_seconds": 5}
            p.context = _Ctx()
            p._last_self_id = "12345"
            p._bot_names = lambda: ["测试Bot"]
            ledgers = []
            p._ledger = lambda r: ledgers.append(r)
            p._gate_mode = lambda: "enforce"
            batch = [{"message_id": "1", "ts": time.time(), "sender_name": "甲", "content": "[图片]", "image_urls": [str(fp)], "presence": {"kind": "none"}}]
            res = await p._followup_judge("999", "上句", batch, {"bot_ts": time.time() - 30})
            self.assertEqual(res["reason"], "图无关")
            self.assertIsNotNone(captured.get("image_urls"))
            self.assertEqual(len(captured["image_urls"]), 1)
            self.assertTrue(captured["image_urls"][0].startswith("data:image/jpeg;base64,"))
            self.assertIn("【图片1】", captured["prompt"])
            self.assertEqual(ledgers[0]["followup"]["image_count"], 1)

    def test_real_presence_dict_with_int_at_others_never_raises_and_tags_other(self) -> None:
        # 直接用线上真实 _presence 产出的 dict（其中 at_others 是 int 数量，at_other_ids 才是列表）
        # 构造 mock event 含 At(别的号) 和 Reply(别人的消息)
        import main as _m
        from main import AttentionGatePlugin
        class _Reply:
            def __init__(self, sid): self.sender_id = sid
        class _Ev:
            def get_messages(self):
                return [_Reply("3974638094"), _m.At(qq="3974638094")]
        pres = AttentionGatePlugin._presence(_Ev(), "3909610392")
        self.assertIsInstance(pres["at_others"], int)
        self.assertEqual(pres["at_others"], 1)
        item = {"ts": 1000.0, "message_id": "m1", "sender_id": "11", "sender_name": "Fenger", "content": "[引用]@3974638094 尾巴翘起来了", "presence": pres}
        txt, kept = fu.format_batch_lines([item], bot_ts=990.0, self_qq="3909610392")
        self.assertEqual(len(kept), 1)
        self.assertIn("[回别人]", txt)
        self.assertNotIn("[回我]", txt)

    def test_screenshot_case_other_bot_quote_not_marked_as_reply_to_me(self) -> None:
        # 复刻用户截图：Fenger 引用并 @ 3974638094（别的 Bot 酒酿），随后酒酿标 [Bot] 回「不客气咩」
        batch = [
            {
                "message_id": "476603294", "ts": 200.0, "sender_name": "Fenger", "sender_id": "11",
                "content": "[引用:3974638094]@3974638094尾巴一摸就翘起来了，原来被摸",
                "presence": {"kind": "quote_same", "at_bot": False, "quoted_bot": False, "quoted_other": True, "quoted_id": "3974638094", "at_others": 1, "at_other_ids": ["3974638094"]},
            },
            {
                "message_id": "53026436", "ts": 210.0, "sender_name": "酒酿", "sender_id": "3974638094",
                "content": "不客气咩，被摸尾巴是酥酥的",
                "is_other_bot": True,
                "presence": {"kind": "none", "at_bot": False, "quoted_bot": False},
            },
        ]
        txt, _ = fu.format_batch_lines(batch, bot_ts=82.4, self_qq="3909610392")
        lines = txt.splitlines()
        self.assertIn("[回别人]", lines[0])
        self.assertNotIn("[回我]", lines[0])
        self.assertTrue(lines[1].startswith("[") and "] [Bot]" in lines[1])

        # 行里直接 @ 本机 QQ（即便 presence 缺 at_bot 标记）也应标 [回我] 而非 [回别人]
        txt2, _ = fu.format_batch_lines(
            [{"message_id": "9", "ts": 205.0, "sender_name": "星野", "content": "@3909610392 谢谢你安慰我", "presence": {"kind": "none"}}],
            bot_ts=190.0, self_qq="3909610392",
        )
        self.assertIn("[回我]", txt2)
        self.assertNotIn("[回别人]", txt2)

        # prompt 明确写出本机 QQ，且通用默认不写死本机 QQ
        sysp, usr = fu.build_judge_prompts(
            bot_names=["星澜"], bot_text="尾巴尖可以，根不行", batch_text=txt,
            self_qq="3909610392", bot_time_str="16:12:10",
        )
        self.assertIn("你的 QQ 号就是 3909610392", sysp)
        self.assertIn("本机 QQ：3909610392", usr)
        self.assertIn("不客气", sysp)  # 解释了 [Bot] 回「不客气」是别的 Bot 与人互动
        d_sys, d_usr = fu.build_judge_prompts(bot_names=["测试Bot"], bot_text="hi", batch_text="x")
        self.assertNotIn("3909610392", d_sys + d_usr)

    def test_prompts_contain_bot_text_and_names(self) -> None:
        sysp, usr = fu.build_judge_prompts(
            bot_names=["星澜", "澜澜"], bot_text="这么问反倒更可疑了", batch_text="[19:00 维C] 我又不是人工智能"
        )
        self.assertIn("星澜", sysp)
        self.assertTrue("拦掉明确不该接的" in sysp and "keep_silent" in sysp)
        self.assertIn("这么问反倒更可疑了", usr)
        self.assertIn("我又不是人工智能", usr)
        rp = fu.build_followup_reply_prompt("这么问反倒更可疑了", "[19:00 维C] 我又不是人工智能", "接梗")
        self.assertIn("接着你刚才的话", rp)
        self.assertIn("keep_silent", rp)


class FakeClock:
    def __init__(self) -> None:
        self.t = 1700000000.0
        self.sleeps: list[float] = []
        self.on_sleep = None

    def now(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.t += seconds
        self.sleeps.append(seconds)
        if self.on_sleep is not None:
            await self.on_sleep(seconds, self.t)
        await asyncio.sleep(0)


class FollowUpManagerTests(unittest.IsolatedAsyncioTestCase):
    def _make_manager(
        self,
        config: dict | None = None,
        judge_results: list[dict] | None = None,
        send_immediately: bool = True,
        quiet: bool = False,
    ):
        cfg_values = {"followup_backoff_seconds": [30, 60, 90], "followup_judge_timeout_seconds": 15}
        cfg_values.update(config or {})
        clock = FakeClock()
        judge_calls: list[tuple[str, list[str]]] = []
        reply_calls: list[tuple[str, str]] = []
        results = list(judge_results if judge_results is not None else [])
        log_events: list[dict] = []

        async def judge_fn(group_id: str, bot_text: str, batch: list[dict]):
            judge_calls.append((bot_text, [str(m["content"]) for m in batch]))
            if results:
                return results.pop(0)
            return {"should_reply": False, "reason": "default_no"}

        holder: dict = {}

        async def reply_fn(group_id, umo, prompt, token, source_event, stop_signal, target_record):
            reply_calls.append((token, prompt))
            if send_immediately:
                mgr = holder["mgr"]
                # 模拟原生 pipeline 发出消息后的 after_message_sent 回调
                mgr.on_bot_sent(
                    group_id,
                    "好的，那我接着你说的聊～",
                    ts=clock.now(),
                    is_proactive=True,
                    umo=umo,
                    fu_token=token,
                )

        def cfg(key: str, default=None):
            return cfg_values.get(key, default)

        mgr = fu.FollowUpManager(
            cfg=cfg,
            judge_fn=judge_fn,
            reply_fn=reply_fn,
            quiet_fn=lambda gid: quiet,
            log_fn=lambda gid, ev: log_events.append(ev),
            sleep_func=clock.sleep,
            now_func=clock.now,
        )
        holder["mgr"] = mgr
        return mgr, clock, judge_calls, reply_calls, log_events

    async def test_full_30_60_90_backoff_exhaustion_closes_window(self) -> None:
        mgr, clock, judge_calls, reply_calls, logs = self._make_manager(
            judge_results=[
                {"should_reply": False, "reason": "第1档不接"},
                {"should_reply": False, "reason": "第2档不接"},
                {"should_reply": False, "reason": "第3档不接"},
            ]
        )
        mgr.on_bot_sent("g1", "这么问反倒更可疑了", ts=clock.now(), is_proactive=True, umo="napcat:GroupMessage:g1")
        self.assertTrue(mgr.is_active("g1"))

        seg = [0]

        async def feed(secs, t):
            seg[0] += 1
            mgr.on_user_message("g1", _rec(f"m{seg[0]}", f"接话第{seg[0]}档", "维C", "888"))

        clock.on_sleep = feed
        # 运行至任务自然结束
        task = mgr.session("g1")["task"]
        await asyncio.wait_for(task, timeout=5)
        self.assertEqual(clock.sleeps, [30.0, 60.0, 90.0])
        self.assertEqual(len(judge_calls), 3)
        self.assertEqual(judge_calls[0][1], ["接话第1档"])
        self.assertEqual(judge_calls[1][1], ["接话第2档"])
        self.assertEqual(judge_calls[2][1], ["接话第3档"])
        self.assertEqual(reply_calls, [])
        self.assertFalse(mgr.is_active("g1"))

    async def test_empty_segments_skip_judge_and_only_nonempty_judged(self) -> None:
        mgr, clock, judge_calls, reply_calls, logs = self._make_manager(
            judge_results=[{"should_reply": False, "reason": "不接"}]
        )
        mgr.on_bot_sent("g1", "机器人发言", ts=clock.now(), is_proactive=True, umo="u")
        seg = [0]

        async def feed(secs, t):
            seg[0] += 1
            # 只在第 2 档（60s）放消息；第 1 档 30s、第 3 档 90s 为空
            if seg[0] == 2:
                mgr.on_user_message("g1", _rec("m1", "60秒内的接话", "群友", "123"))

        clock.on_sleep = feed
        await asyncio.wait_for(mgr.session("g1")["task"], timeout=5)
        self.assertEqual(len(judge_calls), 1)
        self.assertEqual(judge_calls[0][1], ["60秒内的接话"])

    async def test_yes_judgment_sends_via_reply_fn_and_restarts_chain(self) -> None:
        mgr, clock, judge_calls, reply_calls, logs = self._make_manager(
            judge_results=[
                {"should_reply": True, "reason": "明显接梗"},
                {"should_reply": False, "reason": "后续不接"},
                {"should_reply": False, "reason": "后续不接"},
                {"should_reply": False, "reason": "后续不接"},
            ]
        )
        mgr.on_bot_sent("g1", "我又不是人工智能", ts=clock.now(), is_proactive=True, umo="u")
        step = [0]

        async def feed(secs, t):
            step[0] += 1
            # 第 1 次（首轮30s）和第 4 次（重开链后30s）放消息
            if step[0] in (1, 2):
                mgr.on_user_message("g1", _rec(f"m{step[0]}", f"接话{step[0]}"))

        clock.on_sleep = feed
        await asyncio.wait_for(mgr.session("g1")["task"], timeout=5)
        self.assertEqual(len(reply_calls), 1)
        self.assertIn("我又不是人工智能", reply_calls[0][1])
        self.assertIn("接话1", reply_calls[0][1])
        # 重开链后新的第一个 30 秒段落（step 2）接住了「接话2」，随后又跑 60s、90s 直至耗尽
        self.assertEqual(clock.sleeps, [30.0, 30.0, 60.0, 90.0])
        self.assertEqual(judge_calls[0][1], ["接话1"])
        self.assertEqual(judge_calls[1][1], ["接话2"])
        self.assertFalse(mgr.is_active("g1"))

    async def test_max_chain_rounds_stops_after_limit(self) -> None:
        mgr, clock, judge_calls, reply_calls, logs = self._make_manager(
            config={"followup_max_chain_rounds": 2},
            judge_results=[{"should_reply": True, "reason": "继续聊"}] * 5,
        )
        mgr.on_bot_sent("g1", "开场", ts=clock.now(), is_proactive=True, umo="u")

        async def feed(secs, t):
            mgr.on_user_message("g1", _rec("m", "继续接话"))

        clock.on_sleep = feed
        await asyncio.wait_for(mgr.session("g1")["task"], timeout=5)
        # 最多自动跟进 2 轮
        self.assertEqual(len(reply_calls), 2)
        self.assertFalse(mgr.is_active("g1"))
        self.assertTrue(any(ev.get("event") == "chain_limit" for ev in logs))

    async def test_max_chain_seconds_cap(self) -> None:
        mgr, clock, judge_calls, reply_calls, logs = self._make_manager(
            config={"followup_max_chain_seconds": 90},  # 下限被钳到 60，90 合法
        )
        # 覆盖为合法但很短的总时长上限（>=60）
        mgr.max_chain_seconds = lambda: 65.0
        mgr.max_rounds = lambda: 10
        mgr._judge_fn = lambda *a: asyncio.sleep(0, result={"should_reply": True, "reason": "yes"})

        # 每次回复模拟 20 秒生成耗时 -> 首轮 30s 回复后深度 1，下一轮回合 sleep 30s 后链已超 65s，在发送前拦截
        async def slow_reply(group_id, umo, prompt, token, source_event, stop_signal, target_record):
            clock.t += 20.0
            mgr.on_bot_sent(group_id, "跟进回复", ts=clock.now(), is_proactive=True, umo=umo, fu_token=token)

        mgr._reply_fn = slow_reply
        mgr.on_bot_sent("g1", "开场", ts=clock.now(), is_proactive=True, umo="u")
        await asyncio.wait_for(mgr.session("g1")["task"], timeout=5)
        self.assertFalse(mgr.is_active("g1"))

    async def test_direct_bot_message_cancels_window_immediately(self) -> None:
        mgr, clock, judge_calls, reply_calls, logs = self._make_manager()
        mgr.on_bot_sent("g1", "开场", ts=clock.now(), is_proactive=True, umo="u")

        async def direct_in_segment(secs, t):
            if secs == 30.0:
                mgr.on_user_message("g1", _rec("d1", "@星澜 在吗"), is_direct=True)

        clock.on_sleep = direct_in_segment
        task = mgr.session("g1")["task"]
        await asyncio.sleep(0.05)
        self.assertTrue(task.cancelled() or task.done())
        self.assertFalse(mgr.is_active("g1"))
        self.assertEqual(judge_calls, [])
        self.assertEqual(reply_calls, [])

    async def test_excluded_bot_and_at_one_messages_not_in_batch(self) -> None:
        mgr, clock, judge_calls, reply_calls, logs = self._make_manager()
        mgr.on_bot_sent("g1", "开场", ts=clock.now(), is_proactive=True, umo="u")

        async def feed(secs, t):
            mgr.on_user_message("g1", _rec("b1", "别的机器人发言", "Bot2", "999"), excluded=True)
            mgr.on_user_message("g1", _rec("a1", "@某人", "张三", "888"), excluded=True)
            mgr.on_user_message("g1", _rec("u1", "有效接话", "维C", "777"), excluded=False)

        clock.on_sleep = feed
        await asyncio.wait_for(mgr.session("g1")["task"], timeout=5)
        self.assertEqual(len(judge_calls), 3)
        self.assertTrue(all(b == ["有效接话"] for _, b in judge_calls))

    async def test_after_main_reply_switch_and_proactive(self) -> None:
        mgr, clock, judge_calls, reply_calls, logs = self._make_manager(
            config={"followup_after_main_reply": False}
        )
        mgr.on_bot_sent("g1", "主线回复", ts=clock.now(), is_proactive=False, umo="u")
        await asyncio.sleep(0)
        self.assertFalse(mgr.is_active("g1"))
        mgr.on_bot_sent("g1", "主动回复", ts=clock.now(), is_proactive=True, umo="u")
        self.assertTrue(mgr.is_active("g1"))
        await mgr.shutdown()

        mgr2, clock2, *_ = self._make_manager(config={"followup_after_main_reply": True})
        mgr2.on_bot_sent("g2", "主线回复", ts=clock2.now(), is_proactive=False, umo="u")
        self.assertTrue(mgr2.is_active("g2"))
        await mgr2.shutdown()

    async def test_keep_silent_or_no_send_advances_to_next_backoff(self) -> None:
        mgr, clock, judge_calls, reply_calls, logs = self._make_manager(send_immediately=False)
        mgr.reply_timeout = lambda: 0.02  # 模拟超时未发出
        mgr._judge_fn = lambda *a: asyncio.sleep(0, result={"should_reply": True, "reason": "yes"})

        async def feed(secs, t):
            mgr.on_user_message("g1", _rec("m", "接话"))

        clock.on_sleep = feed
        mgr.on_bot_sent("g1", "开场", ts=clock.now(), is_proactive=True, umo="u")
        await asyncio.wait_for(mgr.session("g1")["task"], timeout=5)
        # 3 档每次都判 yes，但每次都没发出来 -> 3 次 reply 尝试后关闭窗口
        self.assertEqual(len(reply_calls), 3)
        self.assertFalse(mgr.is_active("g1"))

    async def test_quiet_hours_prevents_opening_and_closes_active(self) -> None:
        mgr, clock, judge_calls, reply_calls, logs = self._make_manager(quiet=True)
        mgr.on_bot_sent("g1", "开场", ts=clock.now(), is_proactive=True, umo="u")
        self.assertFalse(mgr.is_active("g1"))
        await mgr.shutdown()

    async def test_late_reply_after_timeout_recovers_chain_and_no_double_count(self) -> None:
        captured_tokens: list[str] = []
        yes_budget = [1]

        async def judge_fn(group_id, bot_text, batch):
            if yes_budget[0] <= 0:
                return {"should_reply": False, "reason": "暂不判YES"}
            yes_budget[0] -= 1
            return {"should_reply": True, "reason": "yes"}

        dispatched_q: asyncio.Queue = asyncio.Queue()
        segment_sleep_q: asyncio.Queue = asyncio.Queue()
        holder: dict = {}

        async def reply_fn(group_id, umo, prompt, token, *args):
            captured_tokens.append(token)
            await dispatched_q.put(token)

        async def fake_sleep(secs):
            # 每次进入新一段退避 sleep 都投递信号，测试严格按事件等待
            await segment_sleep_q.put("segment")
            await asyncio.sleep(0.001)
            m = holder.get("mgr")
            if m is not None and m.is_active("g1"):
                m.on_user_message("g1", _rec("u", "接话内容"))

        mgr = fu.FollowUpManager(
            cfg=lambda k, d=None: {"followup_backoff_seconds": [1, 2, 3]}.get(k, d),
            judge_fn=judge_fn,
            reply_fn=reply_fn,
            sleep_func=fake_sleep,
        )
        holder["mgr"] = mgr
        mgr.reply_timeout = lambda: 0.02

        async def wait_after_timeout_registered(tok: str) -> None:
            # 事件驱动等待：直到该 token 已被登记为超时（_late_attempts 中出现）且 pending 已清空
            for _ in range(500):
                entry = mgr._late_attempts.get(tok)
                cur = mgr.session("g1")
                pending_tok = cur.get("pending", {}).get("token") if cur and cur.get("pending") else None
                if entry is not None and pending_tok != tok:
                    return
                # 等待循环至少进入一次 sleep/让出调度
                try:
                    await asyncio.wait_for(segment_sleep_q.get(), timeout=0.2)
                except asyncio.TimeoutError:
                    await asyncio.sleep(0.005)

        mgr.on_bot_sent("g1", "开场", ts=time.time(), is_proactive=True, umo="u")
        first_token = await asyncio.wait_for(dispatched_q.get(), timeout=2)
        await wait_after_timeout_registered(first_token)

        # 晚到的 after_message_sent 到达：补记并重开链
        mgr.on_bot_sent("g1", "迟到的续聊A", ts=time.time(), is_proactive=True, umo="u", fu_token=first_token)
        self.assertEqual(mgr.stats["followup_sent"], 1)
        mgr.on_bot_sent("g1", "迟到的续聊A", ts=time.time(), is_proactive=True, umo="u", fu_token=first_token)
        self.assertEqual(mgr.stats["followup_sent"], 1)
        self.assertEqual(mgr.session("g1")["chain_depth"], 1)
        self.assertEqual(mgr.session("g1")["bot_text"], "迟到的续聊A")

        # 新链里放行下一笔判 YES 再测一次晚到恢复，验证 chain_depth 递增到 2
        yes_budget[0] = 1
        second_token = None
        while True:
            t_next = await asyncio.wait_for(dispatched_q.get(), timeout=2)
            if t_next != first_token:
                second_token = t_next
                break
        await wait_after_timeout_registered(second_token)
        mgr.on_bot_sent("g1", "迟到的续聊B", ts=time.time(), is_proactive=True, umo="u", fu_token=second_token)
        self.assertEqual(mgr.stats["followup_sent"], 2)
        self.assertEqual(mgr.session("g1")["chain_depth"], 2)
        await mgr.shutdown()

    async def test_late_token_not_resurrected_after_direct_bot_cancel(self) -> None:
        captured_q: asyncio.Queue = asyncio.Queue()
        late_sleep_q: asyncio.Queue = asyncio.Queue()

        async def judge_fn(*args):
            return {"should_reply": True, "reason": "yes"}

        async def reply_fn(group_id, umo, prompt, token, *args):
            await captured_q.put(token)

        async def fake_sleep(secs):
            await late_sleep_q.put(1)
            await asyncio.sleep(0.001)
            mgr.on_user_message("g1", _rec("u", "接话内容"))

        mgr = fu.FollowUpManager(
            cfg=lambda k, d=None: {"followup_backoff_seconds": [1, 2, 3]}.get(k, d),
            judge_fn=judge_fn,
            reply_fn=reply_fn,
            sleep_func=fake_sleep,
        )
        mgr.reply_timeout = lambda: 0.02
        mgr.on_bot_sent("g1", "开场", ts=time.time(), is_proactive=True, umo="u")
        tok = await asyncio.wait_for(captured_q.get(), timeout=2)
        for _ in range(500):
            if tok in mgr._late_attempts and (not mgr.session("g1").get("pending")):
                break
            try:
                await asyncio.wait_for(late_sleep_q.get(), timeout=0.2)
            except asyncio.TimeoutError:
                await asyncio.sleep(0.005)

        # 用户 @机器人 触发让位取消窗口
        mgr.on_user_message("g1", _rec("d", "@星澜"), is_direct=True)
        self.assertFalse(mgr.is_active("g1"))
        # 随后旧投递才晚到发出——不应重新拉起窗口打断用户对话
        mgr.on_bot_sent("g1", "晚到的旧续聊", ts=time.time(), is_proactive=True, umo="u", fu_token=tok)
        await asyncio.sleep(0.02)
        self.assertFalse(mgr.is_active("g1"))
        self.assertEqual(mgr.stats["followup_sent"], 0)

    async def test_other_bot_ids_tagged_not_dropped_and_never_cancels(self) -> None:
        cfg_dict = {"followup_backoff_seconds": [30, 60, 90], "other_bot_ids": ["900001"]}
        clock = FakeClock()
        mgr = fu.FollowUpManager(
            cfg=lambda k, d=None: cfg_dict.get(k, d),
            judge_fn=lambda *a: asyncio.sleep(0, result={"should_reply": False}),
            reply_fn=lambda *a: asyncio.sleep(0),
            sleep_func=lambda s: asyncio.sleep(0),
            now_func=clock.now,
        )
        mgr.on_bot_sent("g1", "开场", ts=clock.now(), is_proactive=True, umo="u")
        mgr.on_user_message("g1", _rec("b1", "名单内bot发言", "BotA", "900001"), excluded=False)
        buf = mgr.session("g1")["buffer"]
        self.assertEqual(len(buf), 1)
        self.assertTrue(buf[0]["is_other_bot"])
        self.assertEqual(mgr.stats["bot_messages_tagged"], 1)
        # 名单内 Bot 即便 is_direct=True 也不让位关窗，且消息仍标注进流
        mgr.on_user_message("g1", _rec("b2", "BotA的消息", "BotA", "900001"), is_direct=True)
        self.assertTrue(mgr.is_active("g1"))
        self.assertEqual(len(mgr.session("g1")["buffer"]), 2)
        # 名单内容未被修改
        self.assertEqual(cfg_dict["other_bot_ids"], ["900001"])
        await mgr.shutdown()

    async def test_unlisted_accounts_not_specially_filtered_and_live_list_update(self) -> None:
        cfg_dict = {"followup_backoff_seconds": [30, 60, 90], "other_bot_ids": ["900001"]}
        clock = FakeClock()
        judged_batches: list[list[str]] = []

        async def judge_fn(group_id, bot_text, batch):
            judged_batches.append([str(x["content"]) for x in batch])
            return {"should_reply": False, "reason": "stop"}

        mgr = fu.FollowUpManager(
            cfg=lambda k, d=None: cfg_dict.get(k, d),
            judge_fn=judge_fn,
            reply_fn=lambda *a: asyncio.sleep(0),
            sleep_func=clock.sleep,
            now_func=clock.now,
        )
        mgr.on_bot_sent("g1", "开场", ts=clock.now(), is_proactive=True, umo="u")
        mgr.on_user_message("g1", _rec("ok1", "质检通过账号的发言", "某Bot昵称", "777777"), excluded=False)
        self.assertEqual(len(mgr.session("g1")["buffer"]), 1)
        self.assertFalse(mgr.session("g1")["buffer"][0]["is_other_bot"])
        await asyncio.sleep(0.02)
        self.assertEqual(judged_batches[0], ["质检通过账号的发言"])
        cfg_dict["other_bot_ids"] = ["900001", "777777"]
        self.assertEqual(mgr.other_bot_ids(), {"900001", "777777"})
        self.assertEqual(cfg_dict["other_bot_ids"], ["900001", "777777"])
        await mgr.shutdown()

    def test_bot_tag_in_format_and_prompt(self) -> None:
        txt, _ = fu.format_batch_lines([
            {"ts": 1000, "message_id": "1", "sender_name": "B", "content": "刷屏", "is_other_bot": True},
            {"ts": 1001, "message_id": "2", "sender_name": "C", "content": "回人", "is_other_bot": True, "at_other": True},
        ], bot_ts=990)
        lines = txt.splitlines()
        self.assertIn("[Bot] 刷屏", lines[0])
        self.assertIn("[Bot][回别人]", lines[1])
        sysp, _ = fu.build_judge_prompts(bot_names=["测试机器人"], bot_text="hi", batch_text="x")
        self.assertIn("[Bot]", sysp)
        self.assertIn("Bot 互刷现场", sysp)
        for personal in ("星澜", "澜澜", "烧鲸"):
            self.assertNotIn(personal, sysp)

    async def test_judge_exception_is_fail_silent(self) -> None:
        mgr, clock, judge_calls, reply_calls, logs = self._make_manager()

        async def boom(*args):
            raise RuntimeError("boom")

        mgr._judge_fn = boom

        async def feed(secs, t):
            mgr.on_user_message("g1", _rec("m", "接话"))

        clock.on_sleep = feed
        mgr.on_bot_sent("g1", "开场", ts=clock.now(), is_proactive=True, umo="u")
        await asyncio.wait_for(mgr.session("g1")["task"], timeout=5)
        self.assertEqual(reply_calls, [])
        self.assertFalse(mgr.is_active("g1"))


class FollowUpPluginIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def _plugin(self, cfg_values: dict | None = None) -> AttentionGatePlugin:
        p = object.__new__(AttentionGatePlugin)
        values = {
            "bot_names": ["星澜", "澜澜"],
            "followup_judge_provider_id": "starryapi_glm/glm-5.3-flash",
            "followup_judge_timeout_seconds": 5.0,
            "gate_mode": "enforce",
            "proactive_reply_mode": "auto",
        }
        values.update(cfg_values or {})
        p.config = SimpleNamespace(get=lambda k, d=None: values.get(k, d))
        p._ledger_records: list[dict] = []
        p._ledger = lambda rec: p._ledger_records.append(rec)  # type: ignore[assignment]
        p._states = {}
        p._data_dir = None

        class FakeQueue:
            def __init__(self):
                self.items = []

            async def put(self, item):
                self.items.append(item)

        queue = FakeQueue()
        meta = PlatformMetadata(name="napcat", description="napcat", id="napcat", default_config_tmpl="")

        class FakeContext:
            def __init__(self):
                self.queue = queue
                self.llm_calls = []

            def get_provider_by_id(self, pid):
                if pid == "missing_provider":
                    return None
                return SimpleNamespace(id=pid)

            async def get_current_chat_provider_id(self, umo):
                return "current_main_chat_model"

            def get_platform_inst(self, pid):
                return SimpleNamespace(meta=lambda: meta)

            def get_event_queue(self):
                return queue

            async def llm_generate(self, **kwargs):
                self.llm_calls.append(kwargs)
                return SimpleNamespace(completion_text='{"should_reply": true, "reason": "接梗"}')

        p.context = FakeContext()
        return p

    async def test_plugin_followup_judge_success_and_ledger(self) -> None:
        p = self._plugin()
        decision = await p._followup_judge("123", "刚才说的话", [_rec("m1", "接话内容")])
        self.assertTrue(decision["should_reply"])
        self.assertEqual(decision["reason"], "接梗")
        call = p.context.llm_calls[0]
        self.assertEqual(call["chat_provider_id"], "starryapi_glm/glm-5.3-flash")
        self.assertEqual(call["fallback_provider_ids"], [])
        self.assertIsNone(call["tools"])
        self.assertEqual(len(p._ledger_records), 1)
        rec = p._ledger_records[0]
        self.assertEqual(rec["reason"], "followup_judge_yes")
        self.assertFalse(rec["reason"].startswith("semantic:"))
        self.assertEqual(rec["action"], "followup_judge")
        self.assertIsInstance(rec.get("time"), str) and self.assertTrue(rec["time"])
        self.assertIn("接话内容", rec["followup"].get("batch_preview", ""))
        self.assertIn("刚才说的话", rec["followup"].get("bot_text_preview", ""))

    async def test_plugin_followup_judge_default_falls_back_to_main_chat(self) -> None:
        p = self._plugin({"followup_judge_provider_id": ""})
        d = await p._followup_judge("123", "话", [_rec("m", "接话")])
        self.assertTrue(d["should_reply"])
        self.assertEqual(
            p.context.llm_calls[0]["chat_provider_id"], "current_main_chat_model"
        )

    async def test_plugin_followup_judge_missing_provider_falls_back(self) -> None:
        p = self._plugin({"followup_judge_provider_id": "missing_provider"})
        d = await p._followup_judge("123", "话", [_rec("m", "接话")])
        self.assertTrue(d["should_reply"])
        self.assertEqual(
            p.context.llm_calls[0]["chat_provider_id"], "current_main_chat_model"
        )

    async def test_plugin_followup_judge_fail_silent_on_error_and_bad_json(self) -> None:
        p = self._plugin()

        async def bad_json(**kwargs):
            return SimpleNamespace(completion_text="我觉得还是回复一下吧哈哈哈")

        p.context.llm_generate = bad_json  # type: ignore[assignment]
        d = await p._followup_judge("123", "话", [_rec("m", "嗯")])
        self.assertFalse(d["should_reply"])

        async def boom(**kwargs):
            raise TimeoutError("slow")

        p.context.llm_generate = boom  # type: ignore[assignment]
        d2 = await p._followup_judge("123", "话", [_rec("m", "嗯")])
        self.assertFalse(d2["should_reply"])
        self.assertEqual(p._ledger_records[-1]["reason"], "followup_judge_error")

    async def test_plugin_followup_reply_builds_plugin_wakeup_event(self) -> None:
        p = self._plugin({"proactive_reply_mode": "quote"})
        target = _rec("m9", "接话", "维C", "777")
        await p._followup_reply("123", "napcat:GroupMessage:123", "跟进 prompt", "tok123", None, None, target)
        self.assertEqual(len(p.context.queue.items), 1)
        ev = p.context.queue.items[0]
        self.assertEqual(getattr(ev, "event_kind", ""), "agent_wakeup")
        self.assertEqual(getattr(ev, "source", ""), "plugin")
        self.assertEqual(ev.get_group_id(), "123")
        self.assertEqual(ev.get_extra(fu.FOLLOWUP_WAKEUP_EXTRA), "tok123")
        self.assertTrue(ev.get_extra("_send_gate_internal"))
        self.assertTrue(ev.get_extra("attention_gate_triggered"))
        # quote 模式下带强制引用目标与提及 extra
        self.assertEqual(ev.get_extra("attention_quote_target"), "m9")
        self.assertIsNotNone(ev.get_extra("attention_proactive_mention"))

    async def test_on_group_message_skips_wakeup_events_and_pauses_judge_in_window(self) -> None:
        p = self._plugin({"enabled_groups": [], "cooldown_seconds": 360})
        p._group_allowed = lambda gid: True  # type: ignore[assignment]
        p._trace_gate_mode_migration = lambda: None  # type: ignore[assignment]
        p._warned_no_key = False

        called_prefilter = []

        async def fake_prefilter(gid, rec):
            called_prefilter.append(1)
            return False, "should_not_reach"

        p._prefilter = fake_prefilter  # type: ignore[assignment]

        # 1) wakeup 事件直接跳过
        w_ev = SimpleNamespace(
            event_kind="agent_wakeup",
            get_extra=lambda k, d=None: None,
            is_stopped=lambda: False,
            is_private_chat=lambda: False,
            get_group_id=lambda: "123",
        )
        [x async for x in p.on_group_message(w_ev)]  # type: ignore[arg-type]

        # 2) 开启续聊窗口后普通群消息只进缓存、不走旧预筛/Jev
        mgr = p._followup_manager()
        mgr.on_bot_sent("123", "机器人刚说的", ts=time.time(), is_proactive=True, umo="napcat:GroupMessage:123")

        class Ev:
            message_str = "不至于吧"
            message_obj = SimpleNamespace(message_id="u10", raw_message={"message_id": "u10"})
            extras: dict = {}

            def get_extra(self, k, d=None):
                return self.extras.get(k, d)

            def set_extra(self, k, v):
                self.extras[k] = v

            def is_stopped(self):
                return False

            def is_private_chat(self):
                return False

            def get_group_id(self):
                return "123"

            def get_self_id(self):
                return "3909610392"

            def get_sender_id(self):
                return "555"

            def get_sender_name(self):
                return "群友"

            def get_messages(self):
                return []

        out = [x async for x in p.on_group_message(Ev())]  # type: ignore[arg-type]
        self.assertEqual(out, [])
        self.assertEqual(called_prefilter, [])
        sess = mgr.session("123")
        self.assertTrue(sess is not None and len(sess["buffer"]) == 1)
        self.assertEqual(sess["buffer"][0]["content"], "不至于吧")
        await mgr.shutdown()


class DefaultConfigHygieneTests(unittest.TestCase):
    """仓库默认配置去个人化与兼容性声明回归测试。"""

    def test_defaults_have_no_local_provider_or_personal_hardcodes(self) -> None:
        schema = json.loads(
            (ROOT / "_conf_schema.json").read_text(encoding="utf-8")
        )
        self.assertEqual(schema["followup_judge_provider_id"]["default"], "")
        self.assertEqual(
            schema["followup_judge_provider_id"].get("_special"), "select_provider"
        )
        self.assertEqual(fu.DEFAULT_PROVIDER_ID, "")
        for key in ("bot_names", "other_bot_ids", "interest_groups", "group_topic_schemes"):
            self.assertEqual(schema[key]["default"], [], key)

        forbidden = ("starryapi", "xiaoyiapi", "bailian_", "moark_", "tokenrhythm.studio", "星澜", "澜澜", "910170207", "751966140")
        for key, item in schema.items():
            default = item.get("default") if isinstance(item, dict) else None
            text = json.dumps(default, ensure_ascii=False)
            for bad in forbidden:
                self.assertNotIn(bad, text, f"{key} default contains local value {bad}")

    def test_metadata_declares_430_plus_only(self) -> None:
        meta = (ROOT / "metadata.yaml").read_text(encoding="utf-8")
        self.assertIn('astrbot_version: ">=4.30,<5"', meta)
        self.assertNotIn('astrbot_version: ">=4.29', meta)


if __name__ == "__main__":

    unittest.main()
