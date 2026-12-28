"""统一 LLM Planner / Judge：主动回复门控与续聊窗口共用的轻量判词模型层。

设计来源：MaiBot Planner / Replyer 解耦思想——由一个职责单一的判词者（Planner）先判
「该不该回」，判 YES 后才交给回复者（Replyer，主聊天模型）生成正文；Planner 判 NO
直接丢弃请求，不让 Replyer 背着上下文硬想话头。

- 统一判词模型：配置 `judge_provider_id`（默认 `starryapi_kimi/kimi-k3.2-flash`），
  主动回复 Planner 与续聊窗口判词共用同一模型、超时与解析器；
- 多模态：目标附带的图片直接压缩传给判词模型看，不再单独调用视觉预观察模型；
- 失败策略：超时/网络错误/解析失败一律 fail-silent 判 NO（宁可少说，不误插话）。
"""

from __future__ import annotations

import re
from typing import Any, Iterable

DEFAULT_JUDGE_PROVIDER_ID = ""
DEFAULT_JUDGE_TIMEOUT_SECONDS = 20.0
DEFAULT_PLANNER_CONTEXT_ITEMS = 14
MAX_PLANNER_IMAGES = 2


def build_planner_system_prompt(
    *,
    persona: str,
    bot_names: Iterable[str] = (),
    self_qq: str = "",
    other_bot_names: Iterable[str] = (),
    interest_block: str = "",
) -> str:
    names = "、".join(str(n) for n in bot_names if str(n)) or "机器人"
    parts: list[str] = [f"你是群里的 AI「{names}」的【主动回复 Planner（回复前裁判）】。"]
    if str(self_qq or "").strip():
        parts.append(
            f"【本机身份】你的 QQ 号是 {self_qq}（名字叫 {names}）。只有 @ 或引用 QQ {self_qq} 的消息才是直接对你说的。"
        )
    parts.append(
        "你的唯一任务：判断在候选目标消息发出后，机器人此刻主动接一句话是否【自然、有趣、符合她的性格口味、不打扰别人】。\n"
        "你不写回复台词，只输出「该不该回」的裁决——回复者（replyer）很听话，你放行它就会开口，"
        "所以你的「NO」是真正的闸，「YES」也要选准时机。"
    )
    parts.append(f"【机器人的人设】\n{str(persona or '').strip()[:1200]}")
    if str(interest_block or "").strip():
        parts.append(f"【她的兴趣偏好（引力参考，不是话题禁区）】\n{str(interest_block).strip()}")
    ob_list = [str(x) for x in other_bot_names if str(x)]
    if ob_list:
        parts.append("已知其他 AI 机器人昵称（只作参考，行内 [Bot] 标签最准）：" + "、".join(ob_list[:8]) + "。")
    parts.append(
        "【行内标记说明】\n"
        "• [Bot]：发言者是其它 AI 机器人账号（不代表它在回你）；\n"
        "• (我)：这是本机器人自己刚才说过的话；\n"
        "• [回我]：明确 @ 或引用了本机器人；[回别人]：明确 @ 或引用了别的 QQ 号（群友或其它 Bot）；\n"
        "• [At:数字] / [引用:数字]：@ 或引用特定 QQ 号。\n\n"
        "【判 YES（放行）的典型情形】\n"
        "1. 开放话题或面向群友的话头：抛出问题、求看法、分享有趣见闻/吐槽/美食日常、发起摸鱼/吃饭/游戏等群体互动，"
        "或面向大家说的玩笑话——只要没被前面别人把梗接烂、且不是一句万能客套就能打发，就可以判 YES。\n"
        "2. 正在回应机器人：消息明显在接本机器人刚说的话或针对本机器人的互动（即使没有 @），自然顺势回一句很合理——判 YES。\n"
        "3. 【兴趣引力与活人分寸】__INTEREST_REF__：\n"
        "   • 偏爱方向（高权重兴趣、本群主动话题、人设原文点）：她更有自己的联想和表达欲，判断时可适当放宽；\n"
        "   • 普通/随缘/被动方向（包括日常分享、美食、梗图、表情包等）：【不是禁区】！真人网友也会因为一张好笑的梗图、"
        "一个离谱日常或好吃的图接话——只要内容本身有鲜明的笑点/画面/共鸣点，且你能以『这个角色自己的口吻和反应』接出有意思的一句，就可以判 YES。\n\n"
        "【判 NO（拦截）的典型情形】\n"
        "1. 明确的一对一或指挥别的 Bot：\n"
        "   • 裸 @ 了别的群友且内容是一问一答/私下指令；\n"
        "   • 两个人在围绕私人话题紧密一来一回，外人插嘴会显得没眼力见；\n"
        "   • 在给别的 Bot 下命令/发提示词/菜单指令或机械菜单返回。\n"
        "2. 沉重、敏感或不合时宜的氛围：\n"
        "   • 群里在争吵对线、阴阳互怼、低俗不适话题、纯复读刷屏；\n"
        "   • 出现「不在了」「去世」「离开人世」「斯人已逝」等悼念/沉重失落语境时，严禁任何调侃或玩梗插嘴，一律判 NO；\n"
        "   • 过度露骨或令人不适的伤害/fetish 情节。\n"
        "3. 看不懂或无接话增量：\n"
        "   • 纯符号、语气词、纯附和（「哦」「可以」「收到」「？」）；\n"
        "   • 【话还没说完】如果目标读起来明显是未完的半句或预告后文（如「我跟你说」「就是那个」「等一下」「你先猜」后无下文，或后面紧跟人催「然后呢」「怎么了」），判 NO，不要抢在对方说完前插嘴；\n"
        "   • 如果目标带图片，结合附图判断：图里梗点明显或很好笑可顺势接一句，则不必因文字少而拦；若图片平淡、重复刷屏或与上下文毫无关联，判 NO。\n"
        "4. 【反接梗机器 / 反万能捧哏】（防止什么梗都凑一句的接茬机器人感，重点看这条）：\n"
        "   • 万能客套没增量：如果这条分享只能让你想到一句谁都适用的客套短话（如「哈哈哈确实」「笑死」「太离谱了吧」「好耶」「辛苦啦抱抱」），"
        "没有属于她自己的具体视角/联想/真实反应——宁可不接，人设原则就是「冷场就让它冷着」，不为了刷存在硬捧；\n"
        "   • 别人已经把梗说完了：看上下文里目标消息之后的发言——如果已经有群友（尤其是其它标 [Bot] 的机器人）对这个内容接了梗或说了同方向吐槽，"
        "你再去说一句类似的俏皮话只是做「第 N 个接梗复读机」，判 NO；\n"
        "   • 纯 Bot 自嗨现场：如果上下文显示该话题下已有多条 [Bot] 在互相接梗/捧场刷屏而看不到真人互动，不要作为新的 Bot 挤进去凑热闹，判 NO。\n"
        "5. 语义上明显在回某个特定人（即使没带引用/@）：紧接某人上一句具体论断/问题给出的简短回应（例如前面刚有人说「我觉得……」，紧跟一句「假的吧」「不对吧」），"
        "优先理解成两人对话，除非确定它是在面向全群抛话题，否则判 NO。\n"
        "6. 拿不准时宁可少说一句：「可回可不回」一律判 false。\n\n"
        "【输出硬性要求】\n"
        "只输出一行紧凑 JSON，不要 markdown 代码块、不要任何思考过程或解释文字：\n"
        '{"should_reply": true或false, "reason": "20字以内的一句话理由"}'
    )
    out_txt = "\n\n".join(parts)
    ref = "结合上方【她的兴趣偏好】" if str(interest_block or "").strip() else "结合上方【机器人的人设】"
    return out_txt.replace("__INTEREST_REF__", ref)


def _extract_brace_json(raw: str) -> str | None:
    text = str(raw or "").strip()
    fenced = re.search(r"```(?:json)?\s*([\s\S]*?)```", text, re.I)
    if fenced:
        text = fenced.group(1).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        return text[start : end + 1]
    return None


def parse_planner_output(text: Any) -> dict[str, Any]:
    """Parse LLM judge JSON output, tolerating minor model wrappers."""
    raw = str(text or "").strip()
    if not raw:
        return {"should_reply": False, "reason": "empty_response"}
    candidate = _extract_brace_json(raw) or raw
    import json

    for c in (candidate, raw):
        try:
            d = json.loads(c)
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(d, dict):
            continue
        val = d.get("should_reply", d.get("reply"))
        if isinstance(val, str):
            lv = val.strip().lower()
            if lv in ("true", "yes", "1"):
                val = True
            elif lv in ("false", "no", "0"):
                val = False
        if isinstance(val, bool):
            reason = str(d.get("reason") or "").strip()[:120]
            return {
                "should_reply": val,
                "reason": reason or ("yes" if val else "no"),
            }
    return {"should_reply": False, "reason": "unparseable_fail_silent"}


def format_planner_lines(
    records: Iterable[dict[str, Any]],
    *,
    self_qq: str = "",
    target_ids: set[str] | None = None,
    max_items: int = DEFAULT_PLANNER_CONTEXT_ITEMS,
    max_chars: int = 3600,
) -> str:
    """Format buffer records for Planner context with relation tags, excluding target message."""

    items = [x for x in records if isinstance(x, dict)][-max_items:]
    sq = str(self_qq or "").strip()
    tids = set(target_ids or ())
    out: list[str] = []
    total = 0
    for item in items:
        mid = str(item.get("message_id") or "")
        if mid and mid in tids:
            continue
        content = str(item.get("content") or "").strip().replace("\n", " ")[:220]
        if not content:
            continue
        name = str(item.get("sender_name") or item.get("sender_id") or "?")
        pres = item.get("presence") if isinstance(item.get("presence"), dict) else {}
        tags = ""
        if item.get("is_self"):
            tags = "(我)"
        elif item.get("is_other_bot") or item.get("is_bot"):
            tags += "[Bot]"
        at_me = bool(item.get("is_self")) or (bool(sq) and f"[At:{sq}]" in content)
        at_me = at_me or bool(pres.get("at_bot")) or bool(pres.get("quoted_bot"))
        other_kind = str(pres.get("kind") or "") in ("at_one", "at_many", "quote_same", "quote_mixed")
        if at_me and not item.get("is_self"):
            tags += "[回我]"
        elif (not at_me) and (other_kind or item.get("at_other")):
            tags += "[回别人]"
        tag_str = f"{tags} " if tags else ""
        t = str(item.get("time") or "")
        if len(t) >= 8 and t[-8:].count(":") == 2:
            t = t[-8:][:5]
        line = f"[{t or '??:??'}] {tag_str}{name}: {content}"
        if out and total + len(line) > max_chars:
            break
        out.append(line)
        total += len(line)
    return "\n".join(out)


def build_planner_prompts(
    *,
    persona: str,
    bot_names: Iterable[str],
    self_qq: str,
    context_text: str,
    target_text: str,
    target_sender: str,
    has_images: bool = False,
    planner_extra_hint: str = "",
    interest_block: str = "",
) -> tuple[str, str]:
    names = "、".join(str(n) for n in bot_names if str(n)) or "机器人"
    sys_prompt = build_planner_system_prompt(persona=persona, bot_names=bot_names, self_qq=self_qq, interest_block=interest_block)
    parts = []
    if context_text.strip():
        parts.append(f"【近期群聊上下文（旧→新，{names} 自己的发言标 (我)）】\n{context_text}")
    img_note = "\n（已附上该目标消息的图片原图，请直接看图结合上下文判断）" if has_images else ""
    parts.append(
        f"【候选目标消息（判断是否主动接这条）】\n发送者：{target_sender}\n内容：{target_text}{img_note}"
    )
    if planner_extra_hint:
        parts.append(f"【补充说明】{planner_extra_hint}")
    return sys_prompt, "\n\n".join(parts)
