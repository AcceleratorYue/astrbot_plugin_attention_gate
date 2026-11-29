"""本地语义信号：不调用模型，从最近消息推断已答/结束/别人在聊。"""

from __future__ import annotations

import re
from typing import Any

# 明确的“终止”表达：命中后只允许极强信号（点名）继续。
_EXPLICIT_STOP_PATTERNS = (
    r"别说了",
    r"别回(?:了|复)?",
    r"不用回(?:了|复)?",
    r"不要回(?:了|复)?",
    r"到此为止",
    r"打住",
    r"闭嘴",
    r"不聊了",
    r"别接(?:了|话)?",
    r"stop(?:\s+it)?",
)
_EXPLICIT_STOP_RE = re.compile("|".join(_EXPLICIT_STOP_PATTERNS), re.IGNORECASE)

# 话题自然收尾：只降低接话意愿，不算强制终止。
_CLOSING_PATTERNS = (
    r"晚安",
    r"拜拜",
    r"先这样",
    r"先撤了",
    r"我去睡",
    r"睡了",
    r"散了",
    r"结束(?:了|吧)?",
    r"回头聊",
    r"下次聊",
)
_CLOSING_RE = re.compile("|".join(_CLOSING_PATTERNS))

_QUESTION_RE = re.compile(
    r"[?？]|什么|怎么|为什么|为啥|哪[个里儿]|谁|多少|几点|"
    r"是不是|有没有|能不能|会不会|可不可以|求(?:助|问)?|请问|答案|"
    r"吗(?:[？?]|$)|呢(?:[？?]|$)"
)
_EMPTY_RE = re.compile(r"^[\s\W_]+$")
_MEDIA_TEXTS = {"[图片]", "[图片消息]", "[表情]", "[非文本消息]", "[语音]"}


def is_question(text: str) -> bool:
    text = str(text or "").strip()
    if not text:
        return False
    return bool(_QUESTION_RE.search(text))


def explicit_stop(text: str) -> bool:
    """目标或最新消息是否在明确要求停止/别回。"""

    return bool(_EXPLICIT_STOP_RE.search(str(text or "")))


def closing_marker(text: str) -> bool:
    return bool(_CLOSING_RE.search(str(text or "")))


def _is_human(record: dict[str, Any]) -> bool:
    return not record.get("is_self") and not record.get("is_bot")


def _substantive(text: str) -> bool:
    text = str(text or "").strip()
    if not text or text in _MEDIA_TEXTS:
        return False
    if _EMPTY_RE.match(text):
        return False
    return len(text) >= 2


def answer_like(text: str) -> bool:
    text = str(text or "").strip()
    if not _substantive(text):
        return False
    if is_question(text):
        return False
    # 纯情绪反应不算回答问题；带数字、解释、较长陈述更可能是答案。
    if len(text) >= 6:
        return True
    return bool(re.search(r"\d|[=＝:：]|因为|所以|应该|可以|就是|其实", text))


def text_similarity(left: str, right: str) -> float:
    """字符二元组 Jaccard，够用且不依赖分词。"""

    a = re.sub(r"\s+", "", str(left or ""))
    b = re.sub(r"\s+", "", str(right or ""))
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0

    def grams(text: str) -> set[str]:
        if len(text) < 2:
            return {text}
        return {text[i : i + 2] for i in range(len(text) - 1)}

    ga, gb = grams(a), grams(b)
    if not ga or not gb:
        return 0.0
    return len(ga & gb) / len(ga | gb)


def _latest_human(after: list[dict[str, Any]]) -> dict[str, Any] | None:
    for record in reversed(after):
        if _is_human(record) and _substantive(str(record.get("content") or "")):
            return record
    return None


def _already_answered(
    target: dict[str, Any], after: list[dict[str, Any]]
) -> tuple[float, str]:
    target_id = str(target.get("message_id") or "")
    target_sender = str(target.get("sender_id") or "")
    target_text = str(target.get("content") or "")
    question = is_question(target_text)
    humans = [
        record
        for record in after
        if _is_human(record)
        and str(record.get("sender_id") or "") != target_sender
        and _substantive(str(record.get("content") or ""))
    ]
    if not humans:
        # 机器人自己已经回到过目标，也算“已答”，避免同一话题重复刷。
        for record in reversed(after):
            if record.get("is_self") and _substantive(
                str(record.get("content") or "")
            ):
                return 0.55, "bot_replied"
        return 0.0, ""

    direct = [
        record
        for record in humans
        if target_id and str(record.get("reply_to") or "") == target_id
    ]
    answer_like_records = [
        record for record in humans if answer_like(str(record.get("content") or ""))
    ]
    if question and direct and any(
        answer_like(str(record.get("content") or "")) for record in direct
    ):
        return 1.0, "direct_reply_answer"
    if question and answer_like_records:
        if len(answer_like_records) >= 2:
            return 0.85, "multiple_answers"
        return 0.65, "answer_like"
    if question and direct:
        return 0.55, "direct_reply"
    if direct:
        return 0.45, "direct_reply_non_question"
    return 0.0, ""


def _others_talking(after: list[dict[str, Any]]) -> tuple[float, str]:
    humans = [
        record
        for record in after
        if _is_human(record) and _substantive(str(record.get("content") or ""))
    ]
    if len(humans) < 2:
        return 0.0, ""
    last, prev = humans[-1], humans[-2]
    if str(last.get("sender_id") or "") == str(prev.get("sender_id") or ""):
        return 0.0, ""
    reply_to = str(last.get("reply_to") or "")
    if reply_to and reply_to == str(prev.get("message_id") or ""):
        return 0.9, "mutual_reply"
    last_ts = float(last.get("ts") or 0.0)
    prev_ts = float(prev.get("ts") or 0.0)
    if last_ts and prev_ts and 0 <= last_ts - prev_ts <= 20:
        return 0.6, "rapid_alternating"
    return 0.35, "two_senders"


def _repetition(
    target: dict[str, Any], after: list[dict[str, Any]], last_bot_reply: str
) -> tuple[float, str]:
    target_text = str(target.get("content") or "")
    if last_bot_reply and not is_question(target_text):
        similarity = text_similarity(target_text, last_bot_reply)
        if similarity >= 0.72:
            return 0.8, f"similar_to_bot_reply({similarity:.2f})"
    target_sender = str(target.get("sender_id") or "")
    for record in reversed(after):
        if (
            _is_human(record)
            and str(record.get("sender_id") or "") == target_sender
            and text_similarity(target_text, str(record.get("content") or "")) >= 0.9
        ):
            return 0.7, "same_sender_repeat"
    return 0.0, ""


def local_semantic_signals(
    target: dict[str, Any],
    after: list[dict[str, Any]],
    *,
    last_bot_reply: str = "",
) -> dict[str, Any]:
    """计算判定所需的本地语义信号。

    ``after`` 是目标消息之后、仍在缓冲区里的消息（按时间正序）。
    """

    latest = _latest_human(after)
    latest_text = str((latest or {}).get("content") or "")
    target_text = str(target.get("content") or "")

    explicit = explicit_stop(target_text)
    if not explicit and latest_text:
        explicit = explicit_stop(latest_text)

    closed = 0.0
    closed_reason = ""
    if explicit:
        closed, closed_reason = 1.0, "explicit_stop"
    elif closing_marker(latest_text or target_text):
        closed, closed_reason = 0.5, "closing_marker"

    answered, answered_reason = _already_answered(target, after)
    talking, talking_reason = _others_talking(after)
    repeated, repeat_reason = _repetition(target, after, last_bot_reply)
    question = is_question(target_text)

    new_value = 0.0
    new_value_reason = ""
    if question and answered < 0.5:
        new_value, new_value_reason = 0.7, "question_unanswered"
    elif question and answered >= 0.5:
        if latest_text and len(latest_text.strip()) <= 8:
            new_value, new_value_reason = 0.5, "answer_is_short"
        elif len(target_text.strip()) >= 12:
            new_value, new_value_reason = 0.4, "target_has_context"

    return {
        "explicit_stop": explicit,
        "conversation_closed": closed,
        "conversation_closed_reason": closed_reason,
        "already_answered": answered,
        "already_answered_reason": answered_reason,
        "others_talking": talking,
        "others_talking_reason": talking_reason,
        "repetition": repeated,
        "repetition_reason": repeat_reason,
        "new_value_hint": new_value,
        "new_value_reason": new_value_reason,
        "is_question": question,
    }
