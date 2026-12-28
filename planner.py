"""统一 LLM Planner（对齐 MaiBot Planner / Replyer 机制的 AstrBot 适配实现）。

核心设计对齐 MaiBot：
- 第一人称代入：Planner 是「这个角色本人」在决定下一步动作，而不是第三人称打分裁判；
- 输入 = 人格 personality + 行动准则 behavior_style + 群聊注意力准则 + 兴趣倾向（自然语言引力）+
  历史行动与思考记录 plan_log（actions_before_now_block，治失忆接梗）+ 带编号的真实上下文；
- 动作空间（在 AstrBot 插件管线里映射）：
  - `reply`：主动说话/接话，附 `reply_intent`（想表达的方向，不写台词）与 `reply_style`（篇幅风格）；
  - `no_reply`：现在不想说/不该说，保持沉默直到新消息（控制频率）；
  - `wait`：再看看，稍后再看（续聊窗口中对应「进入下一档退避」，主动候选中视作本轮不接）；
- 失败一律 fail-silent 按 `no_reply` 处理。
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterable

# 开源默认无个人服务商绑定
DEFAULT_JUDGE_PROVIDER_ID = ""
DEFAULT_JUDGE_TIMEOUT_SECONDS = 20.0
MAX_PLANNER_IMAGES = 2

# 源自 MaiBot 官方 group_chat_prompt 的群聊注意力准则（通用、无个人信息）
DEFAULT_GROUP_CHAT_PROMPT = (
    "下面是聊天中的内容，包含文字、图片和表情包等消息。\n"
    "回复尽量简短一些，最好一次对一个话题进行回复，但要考虑不同群友发言之间的交互，免得啰嗦或者回复内容太乱。\n"
    "根据聊天内容自由发挥，日常不浮夸，不要刻意找话题。\n"
    "不用刻意回复其他人发送的表情包。如果有人不理你，就不要强行回复，回复前读空气。\n"
    "不要每个人的消息都回复，适当保持沉默看戏，也可以自然顺着正在进行的聊天内容接一句或提出一个问题。"
)


def build_planner_system_prompt(
    *,
    bot_names: Iterable[str] = (),
    persona: str,
    behavior_style: str = "",
    group_chat_prompt: str = DEFAULT_GROUP_CHAT_PROMPT,
    interest_block: str = "",
    self_qq: str = "",
    scene_kind: str = "proactive",  # "proactive" 主动候选 | "followup" 续聊窗口
) -> str:
    names = "、".join(str(n) for n in bot_names if str(n)) or "机器人"
    alias_notice = f"（大家也叫你{'、'.join(str(n) for n in bot_names if str(n))}）" if names != "机器人" else ""
    bstyle = str(behavior_style or "").strip() or (
        "会在群里自然地看大家聊天；别人明确在跟我说话、或是聊到我感兴趣且有真实表达欲的话题时自然会想接；"
        "如果没有想参与的话题，就安静沉默，不会没话题硬找话题，有自己的节奏。"
    )
    gcp = str(group_chat_prompt or "").strip() or DEFAULT_GROUP_CHAT_PROMPT
    int_part = f"\n\n【你的兴趣偏好（口味引力参考，不是话题禁区）】\n{str(interest_block).strip()}" if str(interest_block or "").strip() else ""
    self_line = f"\n你的 QQ 号是 {self_qq}。只有 @ 或引用 QQ {self_qq}（标 [回我]）的消息才是直接对「你」说的。" if str(self_qq or "").strip() else ""
    self_id_q = str(self_qq or "").strip()

    lines = [
        f"你的名字是{names.split('、')[0]}{alias_notice}。你的性格：{str(persona or '').strip()[:1200]}。你的行为风格是：{bstyle}{self_line}",
        "",
        "你正在 QQ 群里参与聊天。在当前时刻，你需要结合自己的行为风格、当前群聊局面和下方的可选动作，决定下一步做什么。",
        "一般来说，你可以：",
        "- 针对正在聊的内容自然接话、回应别人的调侃或疑问，或者顺着自己的兴趣开启话题（选择 reply）；",
        "- 也可以单纯保持沉默（选择 no_reply）：当没有适合参与的话题、与你无关、或你刚说过话不想刷屏时，安静看戏完全正常；",
    ]
    if scene_kind == "followup":
        lines.append(
            "- 你在前几句刚说过话，正在观察群里的后续回应。如果新消息确实在跟你互动、接你的话头，可以选 reply 继续聊；"
            "如果新消息是在回应别人、跑偏到无关话题或只是捧场客套，可以选 no_reply（结束这条话头）或 wait（再看一会儿下一档再说）。"
        )
    else:
        lines.append("- 候选目标只是群里刚出现的一段可能值得接的话头，并不是别人点名找你，你完全可以判断它不值得接而选 no_reply。")
    lines.extend([
        "",
        "【群聊注意力准则】",
        gcp,
        int_part,
        "",
        "【行内标记说明】",
        "• 标记为「名字(你)」的行是你自己之前说过的话，请注意区分；",
        "• [Bot]：发言者是其它 AI 机器人账号（不代表它在跟你说话）；",
        "• [回我]：明确 @ 或引用了你本人；[回别人]：明确 @ 或引用了别的 QQ 号（群友或其它 Bot）；",
        "• 行首 m1、m2… 是消息短编号（对应方括号里的真实消息ID），你选择动作时在 target_message_id 填编号（如 m3）。",
        "",
        f"【可选的 action】（scene={'续聊观察' if scene_kind == 'followup' else '群聊插话判断'}）",
        "reply",
        "动作描述：",
        "1.你可以选择回复明确叫你、@ 或引用你的消息；",
        "2.你可以自然的顺着正在进行的、你有兴趣且有话想说的聊天内容进行回复，或自然提出一个轻松的问题；",
        "3.最好一次对一个话题进行回复，免得啰嗦或者回复内容太乱；",
        "4.不要选择回复你自己发送的消息（行内标「(你)」的）；",
        "5.不要仅因为别人单独发了一张表情包或很普通的日常图就硬凑一句客套，除非这张图真的戳中你想说的话。",
        '输出格式：{"thought": "你此刻心里的简短想法（自然口语，30字左右，第一人称）", "action": "reply", "target_message_id": "m3", "reply_intent": "一句话说清你这次想接哪句、想表达什么方向（不写台词）", "reply_style": "简短表达"}',
        "",
        "no_reply",
        "动作描述：",
        "保持沉默，不回复直到有新消息。控制聊天频率，不要太过频繁的发言。",
        '{"thought": "你此刻心里的简短想法", "action": "no_reply", "target_message_id": ""}',
        "",
        "wait",
        "动作描述：",
        "（主要用于续聊观察）暂停一下看看，当前不发言但也不急于关掉话题，等后面新消息再看看。",
        '{"thought": "你此刻心里的简短想法", "action": "wait", "target_message_id": ""}',
        "",
        "**动作选择要求**",
        "请你根据聊天内容、用户的最新消息和以下行为标准选择合适的动作：",
        f"{bstyle}",
        f"{gcp}",
        "先读一遍聊天上下文和你的兴趣偏好，像真实的你一样判断该不该开口：是有一条话头真的勾起了你的兴趣或跟你有直接关系，还是只是可接可不接的跟风？如果没有特别想说的，大胆选 no_reply。",
        "只输出简短思考 + 一个 JSON 对象（可放在 ```json 代码块内，也可直接输出 JSON），不要写多条回复台词，不要解释额外内容：",
        '```json\n{"thought":"简短想法","action":"reply|no_reply|wait","target_message_id":"m几（仅 reply 填）","reply_intent":"回复意图方向（仅 reply 填）","reply_style":"简短表达或正常回复（仅 reply 填）"}\n```',
    ])
    _ = self_id_q
    return "\n".join(lines)


def _extract_first_json(text: str) -> dict[str, Any] | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    fenced = re.findall(r"```(?:json)?\s*([\s\S]*?)```", raw, re.I)
    candidates = list(fenced) + [raw]
    # non-greedy brace matching per candidate
    for cand in candidates:
        cand = cand.strip()
        # find all balanced braces or first {...}
        matches = re.findall(r"\{[^{}]*\}", cand, re.S)
        tries = matches + ([cand[cand.find("{") : cand.rfind("}") + 1]] if cand.find("{") != -1 and cand.rfind("}") > cand.find("{") else [])
        for t in tries:
            try:
                d = json.loads(t)
            except Exception:  # noqa: BLE001
                continue
            if isinstance(d, dict) and ("action" in d or "should_reply" in d):
                return d
    # 模型先输出了思考文字再输出纯 JSON 裸对象：抓最后一个含 action 的片段
    idx = raw.rfind('"action"')
    if idx != -1:
        bs = raw.rfind("{", 0, idx)
        be = raw.find("}", idx)
        if bs != -1 and be > bs:
            try:
                d = json.loads(raw[bs : be + 1])
                if isinstance(d, dict):
                    return d
            except Exception:  # noqa: BLE001
                pass
    return None


def parse_planner_action(text: Any) -> dict[str, Any]:
    """解析统一 Planner 输出为标准化动作字典。解析失败 fail-silent 返回 no_reply。"""
    d = _extract_first_json(text)
    if not isinstance(d, dict):
        # 兼容纯文本 old should_reply 或完全无 JSON 的情况：无 JSON 一律 fail-silent no_reply
        return {"action": "no_reply", "should_reply": False, "thought": "", "reason": "unparseable_fail_silent", "target_message_id": "", "reply_intent": "", "reply_style": "简短表达"}

    thought = str(d.get("thought") or d.get("reason") or "").strip()[:240]
    act_raw = str(d.get("action") or "").strip().lower()
    if not act_raw and "should_reply" in d:
        sr = d.get("should_reply")
        if isinstance(sr, str):
            sr = sr.strip().lower() in ("true", "yes", "1")
        act_raw = "reply" if sr else "no_reply"
    if act_raw not in ("reply", "no_reply", "wait"):
        act_raw = "no_reply"

    style = str(d.get("reply_style") or "简短表达").strip()
    if style not in ("简短表达", "正常回复", "长回复"):
        style = "简短表达"
    tmid = str(d.get("target_message_id") or "").strip()
    intent = str(d.get("reply_intent") or "").strip()[:200]
    if act_raw != "reply":
        tmid = ""
        intent = ""
        style = "简短表达"
    return {
        "action": act_raw,
        "should_reply": act_raw == "reply",
        "thought": thought,
        "reason": thought,
        "target_message_id": tmid,
        "reply_intent": intent,
        "reply_style": style,
    }


def format_planner_numbered_lines(
    records: Iterable[dict[str, Any]],
    *,
    bot_names: Iterable[str] = (),
    self_qq: str = "",
    target_ids: set[str] | None = None,
    max_items: int = 16,
    max_chars: int = 3800,
) -> tuple[str, dict[str, dict[str, Any]], dict[str, str]]:
    """把消息格式化为带 m1/m2 短编号、名字(你) 和 [Bot]/[回我]/[回别人] 标签的上下文。

    返回 (文本, alias->record 映射, message_id->alias 映射)。
    """
    names = list(bot_names or [])
    bot_self_name = names[0] if names else "我"
    sq = str(self_qq or "").strip()
    tids = set(target_ids or ())
    items = [x for x in records if isinstance(x, dict) and str(x.get("content") or "").strip()][-max_items:]
    out: list[str] = []
    alias_map: dict[str, dict[str, Any]] = {}
    mid_alias: dict[str, str] = {}
    total = 0
    for idx, item in enumerate(items, 1):
        mid = str(item.get("message_id") or f"local{idx}")
        alias = f"m{idx}"
        alias_map[alias] = item
        if mid:
            mid_alias[mid] = alias
        is_me = bool(item.get("is_self")) or (bool(sq) and str(item.get("sender_id") or "") == sq)
        raw_sender = str(item.get("sender_name") or item.get("sender_id") or "?")
        sender = f"{raw_sender}(你)" if is_me else raw_sender
        if is_me:
            sender = f"{bot_self_name}(你)" if bot_self_name not in sender else sender
        pres = item.get("presence") if isinstance(item.get("presence"), dict) else {}
        tags = ""
        if not is_me and (item.get("is_other_bot") or item.get("is_bot")):
            tags += "[Bot]"
        at_me = bool(pres.get("at_bot")) or bool(pres.get("quoted_bot")) or (bool(sq) and f"[At:{sq}]" in str(item.get("content") or ""))
        at_other = not at_me and (
            str(pres.get("kind") or "") in ("at_one", "at_many", "quote_same", "quote_mixed")
            or bool(item.get("at_other"))
            or bool(pres.get("quoted_other"))
        )
        if not is_me and at_me:
            tags += "[回我]"
        elif not is_me and at_other:
            tags += "[回别人]"
        tag_str = f" {tags}" if tags else ""
        mark = " ★候选" if mid and mid in tids else ""
        content = str(item.get("content") or "").strip().replace("\n", " ")[:260]
        t = str(item.get("time") or "")
        if len(t) >= 8 and t[-8:].count(":") == 2:
            t = t[-8:][:5]
        line = f"{alias} [{t or '??:??'}]{tag_str}{mark} {sender}: {content}"
        if out and total + len(line) > max_chars:
            break
        out.append(line)
        total += len(line)
    return "\n".join(out), alias_map, mid_alias


# 兼容旧测试直接调用 planner.format_planner_lines（简洁版行格式化）
def format_planner_lines(records: Iterable[dict[str, Any]], *, self_qq: str = "", target_ids: set[str] | None = None, max_items: int = 14, max_chars: int = 3600) -> str:
    txt, _, _ = format_planner_numbered_lines(records, self_qq=self_qq, target_ids=target_ids, max_items=max_items, max_chars=max_chars)
    # legacy tests check "(我)" presence when is_self; convert "(你)" for compatibility in this thin wrapper
    return txt.replace("(你)", "(我)")


def build_plan_log_block(plan_log: Iterable[dict[str, Any]], limit: int = 6) -> str:
    """把近期 Planner 行动与执行结果拼成 MaiBot 式 actions_before_now_block。"""
    items = [x for x in (plan_log or []) if isinstance(x, dict)][-max(1, limit):]
    lines: list[str] = []
    for rec in items:
        ts = rec.get("ts")
        t_str = ""
        if ts:
            import datetime as _dt
            t_str = _dt.datetime.fromtimestamp(float(ts)).strftime("%H:%M:%S")
        th = str(rec.get("thought") or "").strip()
        act = str(rec.get("action") or "").strip()
        outcome = str(rec.get("outcome") or "").strip()
        line = f"{t_str} {th}".strip()
        if act:
            line += f"（当时选了 {act}）"
        if outcome:
            line += f" → {outcome}"
        if line:
            lines.append(line)
    return "\n".join(lines)


def build_planner_user_prompt(
    *,
    numbered_context: str,
    target_summary: str,
    plan_log_block: str = "",
    scene_kind: str = "proactive",
    bot_last_text: str = "",
) -> str:
    parts: list[str] = []
    if plan_log_block:
        parts.append(f"**你之前的行动与思考记录**\n{plan_log_block}")
    if scene_kind == "followup" and bot_last_text:
        parts.append(f"**你刚才在群里说的话**\n「{str(bot_last_text)[:500]}」")
    if numbered_context.strip():
        parts.append(f"**当前群聊记录**（标 ★候选 的是当前重点候选，但后面插进来的话也能帮你判断氛围）\n{numbered_context}")
    if target_summary:
        label = "**本轮观察到的主要候选**" if scene_kind == "proactive" else "**本次窗口新消息重点**"
        parts.append(f"{label}\n{target_summary}")
    parts.append("请结合你的行为风格、兴趣偏好、之前的行动记录和当前聊天局面，选择动作并输出 JSON。")
    return "\n\n".join(parts)


# 兼容旧解析函数签名（返回带 should_reply / reason 字典）
def parse_planner_output(text: Any) -> dict[str, Any]:
    r = parse_planner_action(text)
    return {"should_reply": bool(r.get("should_reply")), "reason": r.get("thought") or r.get("reason") or ""}
