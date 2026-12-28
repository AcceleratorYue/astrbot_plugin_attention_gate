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
) -> str:
    names = "、".join(str(n) for n in bot_names if str(n)) or "机器人"
    id_line = (
        f"【本机身份】你的 QQ 号是 {self_qq}（名字叫 {names}）。只有 @ 或引用 QQ {self_qq} 的消息才是直接对你说的。"
        if str(self_qq or "").strip()
        else ""
    )
    other_bots_txt = (
        "已知其他 AI 机器人昵称（只作参考，行内 [Bot] 标签最准）：" + "、".join(list(other_bot_names)[:8]) + "。\n"
        if list(other_bot_names)
        else ""
    )
    persona_txt = str(persona or "").strip()[:1200]
    return (
        f"你是群里的 AI「{names}」的【主动回复 Planner（回复前裁判）】。\n"
        + (id_line + "\n" if id_line else "")
        + "你的唯一任务：判断在候选目标消息发出后，机器人此刻主动接一句话是否【自然、有趣、不打扰别人】。\n"
        "你不写回复台词，只输出「该不该回」的裁决——回复者（replyer）很听话，你放行它就会开口，"
        "所以你的「NO」是真正的闸，「YES」也要选准时机。\n\n"
        f"【机器人的人设】\n{persona_txt}\n\n"
        f"{other_bots_txt}【行内标记说明】\n"
        "• [Bot]：发言者是其它 AI 机器人账号（不代表它在回你）；\n"
        "• [回我]：明确 @ 或引用了本机器人；[回别人]：明确 @ 或引用了别的 QQ 号（群友或其它 Bot）；\n"
        "• [At:数字] / [引用:数字]：@ 或引用特定 QQ 号。\n\n"
        "【判 YES（放行）的典型情形】\n"
        "1. 开放话题或面向群友的话头：抛出问题、求看法、分享有趣见闻/吐槽、发起摸鱼/吃饭/游戏等群体互动，"
        "或面向大家说的玩笑话——即使没带 @，只要是开放话头、群里没人在独占对话，就可以判 YES。\n"
        "2. 正在回应机器人：消息明显在接本机器人刚说的话（即使没有 @），自然顺势回一句很合理——判 YES。\n"
        "3. 轻松有趣的梗或情绪点：好笑的自嘲、网络热梗、温和的倾诉、符合人设的梗，且当时氛围轻松可接——判 YES。\n\n"
        "【判 NO（拦截）的典型情形】\n"
        "1. 明确的一对一或指挥别的 Bot：\n"
        "   • 裸 @ 了别的群友且内容是一问一答/私下指令（如「摸摸头」「你帮我…」且带 [回别人]）；\n"
        "   • 两个人在围绕私人话题（感情、私密关系、圈内琐事）紧密一来一回，外人插嘴会显得没眼力见；\n"
        "   • 在给别的 Bot 下命令/发提示词/菜单指令或机械菜单返回（如 /攻略、人机分、画图指令等）。\n"
        "2. 沉重、敏感或不合时宜的氛围：\n"
        "   • 群里在争吵对线、阴阳互怼、低俗不适话题、纯复读刷屏；\n"
        "   • 出现「不在了」「去世」「离开人世」「斯人已逝」等悼念/沉重失落语境时，严禁任何调侃或玩梗插嘴，一律判 NO；\n"
        "   • 过度露骨或令人不适的伤害/fetish 情节。\n"
        "3. 看不懂或无接话增量：\n"
        "   • 纯符号、语气词、纯附和（「哦」「可以」「收到」「？」）；\n"
        "   • 如果目标带图片，结合附图判断：图里梗点明显或很好笑可顺势接一句，则不必因文字少而拦；"
        "     若图片平淡、重复刷屏或与上下文毫无关联，判 NO（未附图的纯 [图片] 占位且上下文没给出图意时也判 NO）；\n"
        "   • 群友已经用非常贴切的话接完了这个梗，再原样复读一遍只是凑数——判 NO；\n"
        "   • 外人完全看不懂、需圈内深厚背景才知道数值的细碎黑话，硬接易外行——倾向 NO。\n"
        "4. 拿不准时宁可少说一句：「可回可不回」一律判 false。\n\n"
        "【输出硬性要求】\n"
        "只输出一行紧凑 JSON，不要 markdown 代码块、不要任何思考过程或解释文字：\n"
        '{"should_reply": true或false, "reason": "20字以内的一句话理由"}'
    )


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
        if item.get("is_other_bot") or item.get("is_bot"):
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
) -> tuple[str, str]:
    names = "、".join(str(n) for n in bot_names if str(n)) or "机器人"
    sys_prompt = build_planner_system_prompt(persona=persona, bot_names=bot_names, self_qq=self_qq)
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
