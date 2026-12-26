"""主动回复后的「退避缓存窗口」续聊机制。

模型（主动机制或主线对话）在群里实际发出回复后，为该群开启一个退避窗口：

1. 按配置梯度（默认 30 秒 → 60 秒 → 90 秒，互不重叠）收集窗口内的新消息；
2. 每个梯度结束时，把这一个小段内的新消息整合成一块 ``follow up`` 内容，连同
   机器人上一句话交给轻量聊天模型（``llm_generate``）判别是否有续聊价值；
3. 判别「无回复意义」或空窗口 → 进入下一档退避；3 档都没有接上 → 关闭窗口；
4. 判别「值得接」→ 通过 AstrBot 原生 pipeline（``AgentWakeupEvent(source="plugin")``）
   生成并发送回复；真正发出后（``after_message_sent`` 回调确认）开启新一轮退避链。
   未经 @/引用触发的连续自动跟进受最大轮数与总时长上限约束，防止无限接话。

安全约束：
- 判别失败、超时、输出无法解析一律 **fail-silent（不接）**；
- 窗口期间有人 @/引用/喊唤醒词找机器人 → 立即取消窗口，让位给主线；
- 窗口激活期间由主插件暂停旧的 Jev 主动插话判定，避免两套逻辑双头抢话；
- 默认严格过滤现有 ``other_bot_ids`` 与 ``followup_ignore_uids``（由使用者配置决定）。
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import json
import re
import time
import uuid
import weakref
from typing import Any, Awaitable, Callable, Iterable

FOLLOWUP_WAKEUP_EXTRA = "attention_followup_wakeup"
FOLLOWUP_SOURCE_ID = "attention_gate_followup"
DEFAULT_BACKOFF = (30.0, 60.0, 90.0)
DEFAULT_PROVIDER_ID = ""  # 默认空：跟随当前会话主聊模型，不绑定特定部署的 provider

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.IGNORECASE | re.DOTALL)


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if number != number:  # NaN
        return default
    return number


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def parse_backoff(value: Any, default: tuple[float, ...] = DEFAULT_BACKOFF) -> list[float]:
    """把配置（列表或逗号分隔字符串）解析为退避秒数列表，非法时回退默认。"""

    raw: list[Any]
    if isinstance(value, str):
        raw = re.split(r"[,，\s]+", value.strip())
    elif isinstance(value, (list, tuple)):
        raw = list(value)
    else:
        raw = []
    out: list[float] = []
    for item in raw:
        num = _as_float(item, -1.0)
        if num <= 0:
            continue
        out.append(max(1.0, min(3600.0, num)))
    return out[:6] if out else list(default)


def format_batch_lines(
    batch: Iterable[dict[str, Any]],
    *,
    max_items: int = 40,
    max_chars: int = 5000,
) -> tuple[str, list[dict[str, Any]]]:
    """把缓存批次整合成带时间、昵称和引用/@ 关系标记的文本块。"""

    items = [item for item in batch if isinstance(item, dict)][-max_items:]
    lines: list[str] = []
    kept: list[dict[str, Any]] = []
    total = 0
    for item in items:
        content = str(item.get("content") or "").strip().replace("\n", " ")
        if not content:
            continue
        content = content[:300]
        ts = _as_float(item.get("ts"), 0.0)
        time_str = str(item.get("time") or "").strip()
        if ts > 0:
            time_str = _dt.datetime.fromtimestamp(ts).strftime("%H:%M:%S")
        elif len(time_str) > 5 and time_str[-5] == ":":
            time_str = time_str[-5:]
        sender = str(item.get("sender_name") or item.get("sender_id") or "群友").strip()
        mid = str(item.get("message_id") or "")
        pres = item.get("presence") if isinstance(item.get("presence"), dict) else {}
        tag = "[回我] " if (pres.get("at_bot") or pres.get("quoted_bot")) else ""
        line = f"[{time_str or '??:??:??'} #{mid} {sender}] {tag}{content}"
        if lines and total + len(line) > max_chars:
            break
        lines.append(line)
        kept.append(item)
        total += len(line)
    return "\n".join(lines), kept


def parse_judge_decision(text: Any) -> dict[str, Any]:
    """解析续聊判别输出；任何异常或无法明确解析都 fail-silent 为不接。"""

    raw = str(text or "").strip()
    if not raw:
        return {"should_reply": False, "reason": "empty_response"}
    candidates = [raw]
    fenced = _FENCE_RE.search(raw)
    if fenced:
        candidates.insert(0, fenced.group(1).strip())
    brace_match = re.search(r"\{.*\}", raw, re.DOTALL)
    if brace_match:
        candidates.insert(0, brace_match.group(0))

    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(data, dict):
            continue
        value = data.get("should_reply", data.get("reply"))
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered in ("true", "yes", "1"):
                value = True
            elif lowered in ("false", "no", "0"):
                value = False
        if isinstance(value, bool):
            reason = str(data.get("reason") or "").strip()[:120]
            return {"should_reply": value, "reason": reason or ("yes" if value else "no")}

    upper = raw.upper().strip(" .。!！\n\r\t\"'`")
    if upper in ("SKIP", "NO", "FALSE", "不回复", "不回", "不接"):
        return {"should_reply": False, "reason": "skip_token"}
    # fail-silent：无法解析的输出一律不触发回复
    return {"should_reply": False, "reason": "unparseable_fail_silent"}


def build_judge_prompts(
    *,
    bot_names: Iterable[str],
    bot_text: str,
    batch_text: str,
) -> tuple[str, str]:
    """构造续聊判别的 system / user prompt（紧凑、只输出结论）。"""

    names = "、".join(str(n) for n in bot_names if str(n)) or "机器人"
    system_prompt = (
        f"你是一个群聊续聊判别器。群里的机器人叫「{names}」。\n"
        "机器人刚刚在群里说了话，现在给你看随后这一小段时间内群里的新消息。\n"
        "请判断：这些新消息里是否有在接机器人刚才的话、回应/追问它、对它的话发表看法或接梗，"
        "并且机器人现在自然接一句是合适的。\n"
        "判别要点：\n"
        "1. 即使没有 @ 或引用，只要语气、内容明显是在回应机器人刚说的话，就判 true；\n"
        "2. 注意每条消息前面的时间与内容里的 [引用...]、[At:...] 标记："
        "如果群友明显在回别人、在互相私聊、或在聊一个完全不相干的新话题，判 false，不要硬插话；\n"
        "3. 纯表情、纯刷屏、无意义重复或与上文无关的内容判 false；\n"
        "4. 拿不准、可回可不回时，默认判 false，保持克制。\n"
        "【防 Bot 互刷、车轱辘话与元评论（重点拦截，优先级最高）】\n"
        "群里常有多个 AI 账号。请特别避开以下「Bot 互刷/车轱辘话/元评论」特征，命中任一即判 false：\n"
        "a) 互相接话链：新消息里有多人在互相引用、互相 @ 或彼此回话接梗（不是对「我」说的），"
        "即使其中夹了一两句像回应机器人的话，整体仍是群友/其它账号在互相聊，不要横插进去；\n"
        "b) 换主语复读/翻花样：新消息只是在复述、照搬句式、换个称呼改写刚才的话，"
        "或对同一个比喻/梗重复加一层夸张说法，没有新事实、真问题或新方向；\n"
        "c) 设定接龙与互捧：围绕虚构的规章/协议/合同/委员会/认证头衔/盖章罚款不断加设定、"
        "互相立规矩、互相夸梗捧场，或用括号写「（安静听着）」「（没接话）」之类的舞台旁白；\n"
        "d) 排比解释或术语接龙：对同一个字/标点/术语逐个写含义接龙、轮流堆专业名词炫技造句等已经表演完一轮的内容；\n"
        "e) 非对话噪音：运行状态/运行中、[onebot]、模型名自报、429/500 或 Error code 报错与切换提示、纯图片/表情/转发刷屏。\n"
        "f) 元评论（对上一句话的旁观点评而非回应事情本身）：新消息不回答具体事情或问题，"
        "而是对刚才那句话、那个措辞或语气发表赏析与解读——如摘出半句加引号点评「这话说得…」、"
        "解释「潜台词是/翻译一下就是/说白了就是」、用「X约等于/相当于Y」换喻总结、"
        "感慨「画风/反差/画面感/太真实了/有点东西」、打分评级（「综合评级」「XX值拉满」），"
        "或只针对梗本身作元话题点评（像相声/双簧）。这类话只评价上句、没有推进对话，"
        "不要顺着它再去评论上一句话，判 false。\n"
        "反之，只有当你能看到真正推进对话的回应——如带 [回我] 标记对事情本身的回答、"
        "真实的提问/追问、具体的新生活经历或事实信息、非点评非复读的新观点——且此刻接一句自然时，才判 true。\n"
        '只输出 JSON，不要输出任何解释或 markdown 代码块：{"should_reply": true或false, "reason": "一句话原因"}'
    )
    user_prompt = (
        f"【机器人刚才在群里说的话】\n{str(bot_text or '')[:800]}\n\n"
        f"【这段时间内群里的新消息（按时间顺序）】\n{batch_text}"
    )
    return system_prompt, user_prompt


def build_followup_reply_prompt(
    bot_text: str,
    batch_text: str,
    reason: str = "",
) -> str:
    """第 2 段（原生 pipeline 回复）的触发 prompt。"""

    prompt = (
        "【群聊续聊：群友在接你刚才的话】\n"
        f"你刚才在群里说：「{str(bot_text or '')[:600]}」\n\n"
        "随后一段时间里，群里出现了这些新消息：\n"
        f"{batch_text}\n\n"
        "这些消息里有接着你刚才的话往下聊的内容，请像平时聊天一样自然顺着接一句："
        "回应他们的回应、疑问或话题本身，可以一并回应多人，但不要像初次插话那样生硬，"
        "也不要重复你刚说过的观点。"
    )
    reason = reason.strip()
    if reason:
        prompt += f"\n（接话线索：{reason[:120]}）"
    prompt += (
        "\n看清每句话是谁在说、在回谁（注意 [引用...] 和 [At:...] 标记）；"
        "不要输出解释过程；如果你看完原文觉得确实接不上，可以调用 keep_silent。"
    )
    return prompt


class FollowUpManager:
    """按群管理退避窗口会话；与宿主解耦，便于离线单测。"""

    def __init__(
        self,
        *,
        cfg: Callable[[str, Any], Any],
        judge_fn: Callable[[str, str, list[dict[str, Any]]], Awaitable[dict[str, Any]]],
        reply_fn: Callable[..., Awaitable[None]],
        quiet_fn: Callable[[str], bool] | None = None,
        log_fn: Callable[[str, dict[str, Any]], None] | None = None,
        sleep_func: Callable[[float], Awaitable[None]] | None = None,
        now_func: Callable[[], float] | None = None,
    ) -> None:
        self._cfg = cfg
        self._judge_fn = judge_fn
        self._reply_fn = reply_fn
        self._quiet_fn = quiet_fn
        self._log_fn = log_fn
        self._sleep = sleep_func or asyncio.sleep
        self._now = now_func or time.time
        self._sessions: dict[str, dict[str, Any]] = {}
        self._gen_counter = 0
        # 等待发出超时后尚未收到 after_message_sent 的投递 token（有界 TTL，可一次性补记）
        self._late_attempts: dict[str, dict[str, Any]] = {}
        self.stats: dict[str, int] = {
            "windows_opened": 0,
            "windows_closed": 0,
            "judge_yes": 0,
            "judge_no": 0,
            "judge_error": 0,
            "judge_skipped_empty": 0,
            "followup_sent": 0,
            "cancel_direct_bot": 0,
            "bot_messages_filtered": 0,
        }

    # ---------------- 配置读取 ----------------

    def enabled(self) -> bool:
        val = self._cfg("followup_enabled", True)
        return True if val is None else bool(val)

    def after_main_reply(self) -> bool:
        val = self._cfg("followup_after_main_reply", True)
        return True if val is None else bool(val)

    def backoffs(self) -> list[float]:
        return parse_backoff(self._cfg("followup_backoff_seconds", DEFAULT_BACKOFF))

    def max_rounds(self) -> int:
        return max(1, min(20, _as_int(self._cfg("followup_max_chain_rounds", 4), 4)))

    def max_chain_seconds(self) -> float:
        val = _as_float(self._cfg("followup_max_chain_seconds", 900), 900.0)
        return max(60.0, min(86400.0, val))

    def reply_timeout(self) -> float:
        val = _as_float(self._cfg("followup_reply_timeout_seconds", 120), 120.0)
        return max(1.0, min(600.0, val))

    def respect_quiet(self) -> bool:
        val = self._cfg("followup_respect_quiet_hours", True)
        return True if val is None else bool(val)

    def ignore_uids(self) -> set[str]:
        raw = self._cfg("followup_ignore_uids", [])
        if isinstance(raw, str):
            raw = re.split(r"[,，\s]+", raw.strip())
        if not isinstance(raw, list):
            return set()
        return {str(x).strip() for x in raw if str(x).strip()}

    def other_bot_ids(self) -> set[str]:
        """直接继承插件的 other_bot_ids（只读取，绝不修改名单内容）。"""

        raw = self._cfg("other_bot_ids", [])
        if isinstance(raw, str):
            raw = re.split(r"[,，\s]+", raw.strip())
        if isinstance(raw, (tuple, set)):
            raw = list(raw)
        if not isinstance(raw, list):
            return set()
        return {str(x).strip() for x in raw if str(x).strip()}

    def is_active(self, group_id: str) -> bool:
        s = self._sessions.get(str(group_id))
        return bool(s and s.get("active"))

    def session(self, group_id: str) -> dict[str, Any] | None:
        return self._sessions.get(str(group_id))

    def snapshot(self) -> dict[str, Any]:
        """只读快照（供 WebUI 展示实时窗口与运行计数），不含任务对象。"""

        now = self._now()
        sessions: list[dict[str, Any]] = []
        for group_id, s in self._sessions.items():
            if not s.get("active"):
                continue
            seg_s = _as_float(s.get("segment_seconds"), 0.0)
            seg_start = _as_float(s.get("segment_started_at"), 0.0)
            elapsed = max(0.0, now - seg_start) if seg_start else 0.0
            next_in = max(0.0, seg_s - elapsed) if seg_s > 0 and not s.get("pending") else None
            chain_started = _as_float(s.get("chain_started_at"), now)
            sessions.append(
                {
                    "group_id": group_id,
                    "chain_depth": int(s.get("chain_depth", 0)),
                    "chain_started_at": chain_started,
                    "chain_age_s": max(0, round(now - chain_started)),
                    "segment_index": int(s.get("segment_index", 0)),
                    "segment_total": len(self.backoffs()),
                    "segment_seconds": seg_s or None,
                    "elapsed_in_segment_s": round(elapsed, 1),
                    "next_judge_in_s": round(next_in, 1) if next_in is not None else None,
                    "buffer_count": len(s.get("buffer") or []),
                    "pending_reply": bool(s.get("pending")),
                }
            )
        return {
            "stats": dict(self.stats),
            "sessions": sessions,
            "bot_filter": {"other_bot_ids_count": len(self.other_bot_ids())},
        }

    # ---------------- 外部事件入口 ----------------

    @staticmethod
    def _ref_event(event: Any) -> Any:
        if event is None:
            return None
        try:
            return weakref.ref(event)
        except TypeError:
            return None

    def on_user_message(
        self,
        group_id: str,
        record: dict[str, Any],
        *,
        is_direct: bool = False,
        excluded: bool = False,
        umo: str = "",
        event: Any = None,
    ) -> None:
        """收集群消息：@/引用/唤醒词立即让位；屏蔽名单不进缓存；激活窗口收进当前批次。"""

        group_id = str(group_id or "")
        if not group_id:
            return
        s = self._sessions.get(group_id)
        # 严格继承 other_bot_ids：名单内账号既不进缓存，也不触发窗口让位取消；
        # 未列入 other_bot_ids 的账号一律不做任何特殊拦截。
        if self.other_bot_ids() and str(record.get("sender_id") or "").strip() in self.other_bot_ids():
            if s is not None and s.get("active"):
                self.stats["bot_messages_filtered"] += 1
            return
        if is_direct:
            if s is not None and s.get("active"):
                self.stats["cancel_direct_bot"] += 1
                self.cancel(group_id, reason="direct_bot")
            return
        if excluded or not s or not s.get("active"):
            return
        if not self.enabled():
            self.cancel(group_id, reason="disabled")
            return

        content = str(record.get("content") or "").strip()
        if not content:
            return
        item = {
            "message_id": str(record.get("message_id") or ""),
            "sender_id": str(record.get("sender_id") or ""),
            "sender_name": str(record.get("sender_name") or record.get("sender_id") or ""),
            "content": content[:600],
            "time": str(record.get("time") or ""),
            "ts": _as_float(record.get("ts"), self._now()),
            "presence": record.get("presence") if isinstance(record.get("presence"), dict) else {},
        }
        buf = s.setdefault("buffer", [])
        buf.append(item)
        if len(buf) > 80:
            del buf[: len(buf) - 80]
        if umo:
            s["umo"] = umo
        ref = self._ref_event(event)
        if ref is not None:
            s["last_event_ref"] = ref

    def on_bot_sent(
        self,
        group_id: str,
        text: str,
        *,
        ts: float,
        is_proactive: bool,
        umo: str,
        event: Any = None,
        fu_token: str = "",
    ) -> None:
        """机器人发言发出后：续聊发言交回原循环续链，普通发言开启全新退避窗口。"""

        group_id = str(group_id or "")
        text = str(text or "").strip()
        if not group_id or not text or not self.enabled():
            return
        s = self._sessions.get(group_id)
        if fu_token:
            pending = s.get("pending") if s else None
            if s is not None and s.get("active") and pending and pending.get("token") == fu_token:
                s["last_fu_text"] = text[:1000]
                s["last_fu_ts"] = ts
                pending["event"].set()
                self._late_attempts.pop(fu_token, None)
            else:
                self._handle_late_followup_token(group_id, fu_token, text, ts)
            return

        if not is_proactive and not self.after_main_reply():
            return
        self._start_session(group_id, text, ts, umo, event)

    def _handle_late_followup_token(
        self, group_id: str, fu_token: str, text: str, ts: float
    ) -> None:
        """超时后模型才慢吞吞发出回复时，一次性补记并重新开启续链。"""

        entry = self._late_attempts.pop(fu_token, None)
        if not entry or entry.get("group_id") != group_id or not text:
            return
        if not self.enabled() or self._is_quiet(group_id):
            return
        now = self._now()
        ttl = max(180.0, self.reply_timeout())
        if now - _as_float(entry.get("expired_at"), now) > ttl:
            self._emit(group_id, {"event": "late_followup_expired", "depth": entry.get("depth")})
            return
        next_depth = int(entry.get("depth") or 1)
        self.stats["followup_sent"] += 1
        # 若当前已有另一笔更新投递正在等待发出，不抢占它，仅更新最新发言基线
        cur = self._sessions.get(group_id)
        if cur is not None and cur.get("active") and cur.get("pending") is not None:
            cur["bot_text"] = text[:1000]
            cur["last_fu_text"] = text[:1000]
            self._emit(group_id, {"event": "followup_late_sent_while_busy", "depth": next_depth})
            return
        chain_started = _as_float(entry.get("chain_started_at"), now)
        if next_depth > self.max_rounds() or (now - chain_started) > self.max_chain_seconds():
            self._emit(group_id, {"event": "chain_limit", "depth": next_depth, "late": True})
            return
        umo = str(entry.get("umo") or (cur.get("umo") if cur else "") or "")
        self._emit(
            group_id,
            {"event": "followup_late_recovered", "depth": next_depth},
        )
        self._start_session(
            group_id,
            text[:1000],
            ts or now,
            umo,
            None,
            chain_depth=next_depth,
            chain_started_at=chain_started,
        )

    def _prune_late_attempts(self) -> None:
        now = self._now()
        ttl = max(300.0, self.reply_timeout() * 2)
        stale = [
            k for k, v in self._late_attempts.items()
            if now - _as_float(v.get("expired_at"), now) > ttl
        ]
        for k in stale:
            self._late_attempts.pop(k, None)
        if len(self._late_attempts) > 32:
            keys = sorted(
                self._late_attempts,
                key=lambda k: self._late_attempts[k].get("expired_at", 0),
            )
            for k in keys[: len(keys) - 32]:
                self._late_attempts.pop(k, None)

    def _start_session(
        self,
        group_id: str,
        bot_text: str,
        ts: float,
        umo: str,
        event: Any,
        *,
        chain_depth: int = 0,
        chain_started_at: float | None = None,
    ) -> None:
        if self.respect_quiet() and self._is_quiet(group_id):
            self.cancel(group_id, reason="quiet_hours")
            return
        old = self._sessions.get(group_id)
        old_ref = old.get("last_event_ref") if old else None
        old_task = old.get("task") if old else None
        self._gen_counter += 1
        gen = self._gen_counter
        if old is not None:
            old["active"] = False
            if old_task is not None and old_task is not asyncio.current_task() and not old_task.done():
                old_task.cancel()

        ref = self._ref_event(event) or old_ref
        s: dict[str, Any] = {
            "group_id": group_id,
            "umo": umo,
            "gen": gen,
            "active": True,
            "task": None,
            "chain_started_at": chain_started_at or ts or self._now(),
            "chain_depth": int(chain_depth or 0),
            "bot_text": bot_text[:1000],
            "bot_ts": ts,
            "buffer": [],
            "last_event_ref": ref,
            "last_fu_text": "",
            "pending": None,
        }
        self._sessions[group_id] = s
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            s["task"] = loop.create_task(self._run_session(group_id, gen))
        self.stats["windows_opened"] += 1
        self._emit(group_id, {"event": "open_window", "bot_text": bot_text[:120], "gen": gen})

    def cancel(self, group_id: str, reason: str = "") -> bool:
        group_id = str(group_id or "")
        s = self._sessions.pop(group_id, None)
        if s is None:
            return False
        s["active"] = False
        pending = s.get("pending")
        if isinstance(pending, dict):
            stop_signal = pending.get("stop_signal")
            if stop_signal is not None:
                stop_signal.set()
            event = pending.get("event")
            if event is not None:
                event.set()
        task = s.get("task")
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()
        for tok in [
            k for k, v in self._late_attempts.items() if v.get("group_id") == group_id
        ]:
            self._late_attempts.pop(tok, None)
        self.stats["windows_closed"] += 1
        self._emit(group_id, {"event": "close_window", "reason": reason or "cancel"})
        return True

    async def shutdown(self) -> None:
        tasks = []
        for group_id in list(self._sessions.keys()):
            s = self._sessions.get(group_id)
            task = s.get("task") if s else None
            self.cancel(group_id, reason="shutdown")
            if task is not None and not task.done() and task is not asyncio.current_task():
                tasks.append(task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    # ---------------- 状态机 ----------------

    def _is_current(self, group_id: str, gen: int) -> bool:
        s = self._sessions.get(group_id)
        return bool(s and s.get("active") and s.get("gen") == gen)

    def _close_if_current(self, group_id: str, gen: int) -> None:
        if self._is_current(group_id, gen):
            self.cancel(group_id, reason="window_finished")

    def _is_quiet(self, group_id: str) -> bool:
        if not self.respect_quiet() or self._quiet_fn is None:
            return False
        try:
            return bool(self._quiet_fn(group_id))
        except Exception:  # noqa: BLE001
            return False

    def _emit(self, group_id: str, payload: dict[str, Any]) -> None:
        if self._log_fn is None:
            return
        try:
            self._log_fn(group_id, payload)
        except Exception:  # noqa: BLE001
            pass

    async def _safe_judge(
        self, group_id: str, bot_text: str, batch: list[dict[str, Any]]
    ) -> dict[str, Any]:
        try:
            decision = await self._judge_fn(group_id, bot_text, batch)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            return {"should_reply": False, "reason": f"judge_error:{type(exc).__name__}"}
        if not isinstance(decision, dict):
            return {"should_reply": False, "reason": "bad_decision_type"}
        return {
            "should_reply": bool(decision.get("should_reply")),
            "reason": str(decision.get("reason") or "")[:120],
        }

    async def _run_session(self, group_id: str, gen: int) -> None:
        try:
            while True:
                if not self._is_current(group_id, gen) or not self.enabled():
                    self._close_if_current(group_id, gen)
                    return
                s = self._sessions[group_id]
                depth = int(s.get("chain_depth", 0))
                # 续聊重开链时受最大轮数和链总时长限制；首次链（depth==0）完整跑梯度。
                if depth > 0 and (
                    depth >= self.max_rounds()
                    or (self._now() - _as_float(s.get("chain_started_at"), self._now()))
                    > self.max_chain_seconds()
                ):
                    self._emit(
                        group_id,
                        {"event": "chain_limit", "depth": depth, "gen": gen},
                    )
                    self._close_if_current(group_id, gen)
                    return

                followup_succeeded = False
                seg_index = 0
                for wait_s in self.backoffs():
                    if not self._is_current(group_id, gen) or not self.enabled():
                        self._close_if_current(group_id, gen)
                        return
                    if self._is_quiet(group_id):
                        self._close_if_current(group_id, gen)
                        return
                    s["segment_index"] = seg_index
                    s["segment_seconds"] = wait_s
                    s["segment_started_at"] = self._now()
                    seg_index += 1
                    await self._sleep(wait_s)
                    if not self._is_current(group_id, gen) or not self.enabled():
                        self._close_if_current(group_id, gen)
                        return

                    s = self._sessions.get(group_id)
                    if s is None or not s.get("active"):
                        return
                    s["segment_index"] = seg_index
                    s["segment_seconds"] = wait_s
                    s["segment_started_at"] = self._now()
                    batch = list(s.get("buffer") or [])
                    s["buffer"] = []
                    if not batch:
                        # 空窗口不调模型，直接滑到下一档退避
                        self.stats["judge_skipped_empty"] += 1
                        self._emit(group_id, {"event": "empty_segment", "wait_s": wait_s, "gen": gen})
                        continue

                    bot_text = str(s.get("bot_text") or "")
                    decision = await self._safe_judge(group_id, bot_text, batch)
                    if not self._is_current(group_id, gen) or not self.enabled():
                        self._close_if_current(group_id, gen)
                        return

                    self._emit(
                        group_id,
                        {
                            "event": "judge",
                            "should_reply": bool(decision.get("should_reply")),
                            "reason": decision.get("reason"),
                            "batch_count": len(batch),
                            "gen": gen,
                        },
                    )
                    if not decision.get("should_reply"):
                        if str(decision.get("reason") or "").startswith("judge_error:"):
                            self.stats["judge_error"] += 1
                        else:
                            self.stats["judge_no"] += 1
                        continue
                    self.stats["judge_yes"] += 1

                    next_depth = int(s.get("chain_depth", 0)) + 1
                    if next_depth > self.max_rounds() or (
                        self._now() - _as_float(s.get("chain_started_at"), self._now())
                    ) > self.max_chain_seconds():
                        self._close_if_current(group_id, gen)
                        return

                    batch_text, kept = format_batch_lines(batch)
                    if not kept:
                        continue
                    prompt = build_followup_reply_prompt(
                        bot_text, batch_text, str(decision.get("reason") or "")
                    )
                    target_record = next(
                        (
                            item for item in kept
                            if str((item.get("presence") or {}).get("kind") or "") != "at_one"
                        ),
                        kept[0],
                    )
                    token = uuid.uuid4().hex[:12]
                    stop_signal = asyncio.Event()
                    sent_ev = asyncio.Event()
                    s["pending"] = {
                        "token": token,
                        "event": sent_ev,
                        "stop_signal": stop_signal,
                    }
                    source_event = None
                    ref = s.get("last_event_ref")
                    if ref is not None:
                        try:
                            source_event = ref()
                        except Exception:  # noqa: BLE001
                            source_event = None

                    try:
                        await self._reply_fn(
                            group_id,
                            str(s.get("umo") or ""),
                            prompt,
                            token,
                            source_event,
                            stop_signal,
                            target_record,
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        if s.get("pending", {}) and s["pending"].get("token") == token:
                            s["pending"] = None
                        self._emit(
                            group_id,
                            {"event": "reply_dispatch_error", "error": type(exc).__name__, "gen": gen},
                        )
                        continue

                    sent_ok = True
                    try:
                        await asyncio.wait_for(sent_ev.wait(), timeout=self.reply_timeout())
                    except asyncio.TimeoutError:
                        sent_ok = False
                        self._late_attempts[token] = {
                            "group_id": group_id,
                            "umo": str(s.get("umo") or ""),
                            "depth": next_depth,
                            "chain_started_at": s.get("chain_started_at"),
                            "expired_at": self._now(),
                        }
                        self._prune_late_attempts()
                    except asyncio.CancelledError:
                        raise
                    finally:
                        cur_p = s.get("pending")
                        if isinstance(cur_p, dict) and cur_p.get("token") == token:
                            s["pending"] = None

                    if not self._is_current(group_id, gen) or not self.enabled():
                        self._close_if_current(group_id, gen)
                        return
                    if sent_ok:
                        s["chain_depth"] = next_depth
                        s["bot_text"] = str(s.get("last_fu_text") or bot_text)
                        s["last_fu_text"] = ""
                        self.stats["followup_sent"] += 1
                        self._emit(
                            group_id,
                            {"event": "followup_sent", "depth": next_depth, "gen": gen},
                        )
                        followup_succeeded = True
                        break
                    # keep_silent / 超时未发出：本档视为未接上，进入下一档退避
                    self._emit(group_id, {"event": "reply_not_sent", "gen": gen})

                if not followup_succeeded:
                    self._close_if_current(group_id, gen)
                    return
                # followup_succeeded=True → 回到 while True 重开新一轮 30/60/90 退避链
        except asyncio.CancelledError:
            raise
