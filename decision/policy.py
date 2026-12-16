"""主动回复判定策略。

``decide_legacy`` 保持 v0.9.4 的硬门行为，供旧配置和回放使用；
``decide_semantic`` 是新策略：硬安全门 + 软语义否决 + 分值覆盖。
"""

from __future__ import annotations

from typing import Any

from .result import (
    ACTION_REPLY,
    ACTION_SILENCE,
    ACTION_WAIT,
    DecisionResult,
    make_result,
)

DEFAULT_THRESHOLDS = {
    "is_mentioned": 0.60,
    "is_persona_fit": 0.55,
    "is_group_topic_fit": 0.55,
    "is_good_moment": 0.45,
    "is_continuation": 0.50,
    "is_risky": 0.50,
    "is_directed_elsewhere": 0.65,
    "directed_elsewhere_hook_max": 0.70,
    "has_reply_hook": 0.60,
    "is_answer_seeking": 0.65,
    "is_complete_turn": 0.55,
    "reply_value": 1.65,
    "question_reply_value": 1.35,
    "continuation_reply_value": 1.20,
    "is_impulse": 0.72,
    "impulse_reply_value": 1.20,
    "impulse_risk": 0.30,
}

# 校准后的分值权重。历史 decisions_*.jsonl 回放显示：若把人格/钩子/时机
# 都当成普适加分，回复量会从约 7% 升到 20% 以上；因此这些信号只用于
# “问题救援”和软否决覆盖，不参与普适加分。
WEIGHTS: dict[str, float] = {
    "answer_seeking": 0.20,
    "continuation": 0.10,
    "impulse": 0.10,
    "mentioned": 0.10,
}

PENALTIES: dict[str, float] = {
    "directed_elsewhere": 0.40,
    "already_answered": 0.30,
    "others_talking": 0.20,
    "repetition": 0.15,
    "interest_low": 0.30,
    "moment": 0.15,
    "low_reply_hook": 0.15,
    "conversation_closed": 0.50,
}


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if number != number:  # NaN
        return default
    return number


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _prepare_thresholds(
    thresholds: dict[str, float] | None,
) -> dict[str, float]:
    th = dict(DEFAULT_THRESHOLDS)
    if thresholds:
        for key, value in thresholds.items():
            if key in th:
                th[key] = _as_float(value, th[key])
    return th


def decide_legacy(
    nouls: dict[str, float],
    score: float | None,
    continuation: bool,
    thresholds: dict[str, float] | None = None,
    *,
    addressed_to_bot: bool = False,
) -> tuple[bool, str]:
    """v0.9.4 的纯函数判定，原样保留用于回滚与旧测试。"""

    th = _prepare_thresholds(thresholds)

    risk = _as_float(nouls.get("is_risky"), 0.0)
    moment = _as_float(nouls.get("is_good_moment"), 0.0)
    # 未提问的题按中性处理：不要因为缺题把 moment 当成 0 而否决所有消息。
    moment_given = "is_good_moment" in nouls
    persona = _as_float(nouls.get("is_persona_fit"), 0.0)
    group_topic = _as_float(nouls.get("is_group_topic_fit"), 0.0)
    interest_known = "is_persona_fit" in nouls or "is_group_topic_fit" in nouls
    mentioned = _as_float(nouls.get("is_mentioned"), 0.0)
    continuation_p = _as_float(nouls.get("is_continuation"), 0.0)
    impulse = _as_float(nouls.get("is_impulse"), 0.0)
    directed_elsewhere = _as_float(nouls.get("is_directed_elsewhere"), 0.0)
    answer_seeking = _as_float(nouls.get("is_answer_seeking"), 0.0)
    complete_turn = _as_float(nouls.get("is_complete_turn"), 1.0)
    # 问题被关闭/旧配置没有该问题时，hook 默认放行，避免误杀全部消息。
    reply_hook = _as_float(nouls.get("has_reply_hook"), 1.0)
    value = _as_float(score, 0.0)

    if risk >= th["is_risky"]:
        return False, f"risk({risk:.2f})"
    if moment_given and moment < th["is_good_moment"]:
        return False, f"moment({moment:.2f})"

    # 这条消息是否已经明确属于别人：一对一互聊、指挥另一个 Bot、
    # 或明显在回应某个人。即使分值高，也不应插话。
    # 明确叫到当前 Bot 名字时不套用这两个硬门。
    if not addressed_to_bot:
        if (
            directed_elsewhere >= th["is_directed_elsewhere"]
            and reply_hook < th["directed_elsewhere_hook_max"]
        ):
            return False, f"directed_elsewhere({directed_elsewhere:.2f})"
        if reply_hook < th["has_reply_hook"]:
            return False, f"no_reply_hook({reply_hook:.2f})"
        if answer_seeking >= th["is_answer_seeking"]:
            return False, f"answer_seeking({answer_seeking:.2f})"
        if complete_turn < th["is_complete_turn"]:
            return False, f"incomplete_turn({complete_turn:.2f})"

    # 第三层：突发回复欲望。不需要兴趣匹配，但风险要求更严。
    if (
        impulse >= th["is_impulse"]
        and value >= th["impulse_reply_value"]
        and risk <= th["impulse_risk"]
    ):
        return True, f"impulse({impulse:.2f}, value={value:.2f})"

    interest_ok = (
        persona >= th["is_persona_fit"] or group_topic >= th["is_group_topic_fit"]
    )
    if interest_known and not interest_ok and mentioned < th["is_mentioned"]:
        return False, "interest_low"

    if (
        continuation
        and continuation_p >= th["is_continuation"]
        and value >= th["continuation_reply_value"]
    ):
        return True, f"continuation(value={value:.2f}, p={continuation_p:.2f})"
    if value >= th["reply_value"]:
        return True, f"value({value:.2f})"
    if mentioned >= th["is_mentioned"] and value >= 1.2:
        return True, f"mention(value={value:.2f})"
    return False, f"value_low({value:.2f})"


def _veto(
    name: str,
    severity: float,
    detail: str = "",
    *,
    overridden_by: str = "",
) -> dict[str, Any]:
    return {
        "name": name,
        "severity": round(_clamp(severity, 0.0, 1.0), 3),
        "detail": detail,
        "overridden_by": overridden_by,
    }


def _shortcut_blocked(soft_vetoes: list[dict[str, Any]]) -> str:
    """硬性正向通道也要尊重的软否决。"""

    for item in soft_vetoes:
        if item.get("overridden_by"):
            continue
        name = str(item.get("name") or "")
        severity = _as_float(item.get("severity"), 0.0)
        if name in {"directed_elsewhere", "conversation_closed"}:
            return name
        if name in {"already_answered", "others_talking"} and severity >= 0.85:
            return name
    return ""


def decide_semantic(
    nouls: dict[str, float],
    score: float | None,
    continuation: bool,
    thresholds: dict[str, float] | None = None,
    *,
    addressed_to_bot: bool = False,
    context: dict[str, Any] | None = None,
    explicit_stop_hard: bool = True,
) -> DecisionResult:
    """新策略：问题、未说完、低钩子都不再是一票否决。"""

    th = _prepare_thresholds(thresholds)
    ctx = dict(context or {})
    signals = dict(ctx.get("signals") or {})

    risk = _as_float(nouls.get("is_risky"), 0.0)
    moment = _as_float(nouls.get("is_good_moment"), 0.0)
    # 精简/自定义 judge_questions 时，缺题按中性处理：缺 moment 不否决，
    # 人格与群话题都没问时才跳过兴趣否决，避免误杀全部消息。
    moment_given = "is_good_moment" in nouls
    persona = _as_float(nouls.get("is_persona_fit"), 0.0)
    group_topic = _as_float(nouls.get("is_group_topic_fit"), 0.0)
    interest_known = "is_persona_fit" in nouls or "is_group_topic_fit" in nouls
    mentioned = _as_float(nouls.get("is_mentioned"), 0.0)
    continuation_p = _as_float(nouls.get("is_continuation"), 0.0)
    impulse = _as_float(nouls.get("is_impulse"), 0.0)
    directed_elsewhere = _as_float(nouls.get("is_directed_elsewhere"), 0.0)
    answer_seeking = _as_float(nouls.get("is_answer_seeking"), 0.0)
    complete_turn = _as_float(nouls.get("is_complete_turn"), 1.0)
    reply_hook = _as_float(nouls.get("has_reply_hook"), 1.0)
    value = _as_float(score, 0.0)

    explicit_stop = bool(signals.get("explicit_stop"))
    already_answered = _clamp(
        _as_float(signals.get("already_answered"), 0.0), 0.0, 1.0
    )
    conversation_closed = _clamp(
        _as_float(signals.get("conversation_closed"), 0.0), 0.0, 1.0
    )
    others_talking = _clamp(_as_float(signals.get("others_talking"), 0.0), 0.0, 1.0)
    repetition = _clamp(_as_float(signals.get("repetition"), 0.0), 0.0, 1.0)
    new_value = _clamp(_as_float(signals.get("new_value_hint"), 0.0), 0.0, 1.0)

    hard: list[str] = []
    positive: list[str] = []

    if risk >= th["is_risky"]:
        hard.append(f"risk({risk:.2f})")
    if explicit_stop and explicit_stop_hard:
        hard.append("explicit_stop")

    # 硬安全门：风险、明确要求停止。
    if hard:
        return make_result(
            ACTION_SILENCE,
            0.0,
            "semantic:hard(" + ",".join(hard) + ")",
            hard_vetoes=hard,
            decision_policy="balanced",
            threshold=th["reply_value"],
            details={"signals": signals, "nouls": nouls},
        )

    mention_active = mentioned >= th["is_mentioned"]
    impulse_active = (
        impulse >= th["is_impulse"]
        and value >= th["impulse_reply_value"]
        and risk <= th["impulse_risk"]
    )
    continuation_active = (
        continuation
        and continuation_p >= th["is_continuation"]
        and value >= th["continuation_reply_value"]
    )
    interest_ok = (
        persona >= th["is_persona_fit"] or group_topic >= th["is_group_topic_fit"]
    )
    new_value_active = new_value >= 0.5

    for name, active in (
        ("mention", mention_active),
        ("impulse", impulse_active),
        ("continuation", continuation_active),
        ("interest_fit", interest_ok),
        ("question_unanswered", answer_seeking >= th["is_answer_seeking"]
         and already_answered < 0.5),
        ("new_value", new_value_active),
    ):
        if active:
            positive.append(name)

    soft: list[dict[str, Any]] = []

    if moment_given and moment < th["is_good_moment"]:
        soft.append(
            _veto(
                "moment",
                1.0 - moment / max(1e-6, th["is_good_moment"]),
                f"moment={moment:.2f}",
                overridden_by=(
                    "mentioned"
                    if mention_active
                    else "impulse"
                    if impulse_active
                    else "continuation"
                    if continuation_active
                    else ""
                ),
            )
        )

    if (
        directed_elsewhere >= th["is_directed_elsewhere"]
        and reply_hook < th["directed_elsewhere_hook_max"]
    ):
        soft.append(
            _veto(
                "directed_elsewhere",
                0.80,
                f"directed={directed_elsewhere:.2f}",
                overridden_by=(
                    "mentioned"
                    if (addressed_to_bot or mention_active)
                    else ""
                ),
            )
        )

    if reply_hook < th["has_reply_hook"]:
        hook_severity = (th["has_reply_hook"] - reply_hook) / max(
            1e-6, th["has_reply_hook"]
        )
        soft.append(
            _veto(
                "low_reply_hook",
                hook_severity,
                f"hook={reply_hook:.2f}",
                overridden_by=(
                    "impulse"
                    if impulse_active
                    else "mentioned"
                    if mention_active
                    else "continuation"
                    if continuation_active
                    else ""
                ),
            )
        )

    if (
        interest_known
        and not interest_ok
        and not (mention_active or impulse_active or continuation_active)
    ):
        soft.append(
            _veto(
                "interest_low",
                0.70,
                "persona/group topic not matched",
                overridden_by=(
                    "mentioned"
                    if mention_active
                    else "impulse"
                    if impulse_active
                    else ""
                ),
            )
        )

    if already_answered >= 0.5:
        soft.append(
            _veto(
                "already_answered",
                already_answered,
                str(signals.get("already_answered_reason") or ""),
                overridden_by=(
                    "new_value"
                    if new_value_active
                    else "mentioned"
                    if mention_active
                    else ""
                ),
            )
        )

    if others_talking >= 0.5:
        soft.append(
            _veto(
                "others_talking",
                others_talking,
                str(signals.get("others_talking_reason") or ""),
                overridden_by=(
                    "mentioned"
                    if mention_active
                    else "new_value"
                    if new_value_active
                    else ""
                ),
            )
        )

    if conversation_closed > 0:
        soft.append(
            _veto(
                "conversation_closed",
                conversation_closed * 0.90,
                str(signals.get("conversation_closed_reason") or ""),
                overridden_by="mentioned" if mention_active else "",
            )
        )

    if repetition > 0:
        soft.append(
            _veto(
                "repetition",
                repetition * 0.75,
                str(signals.get("repetition_reason") or ""),
                overridden_by=(
                    "new_value"
                    if new_value_active
                    else "mentioned"
                    if mention_active
                    else ""
                ),
            )
        )

    computed = value
    computed += WEIGHTS["impulse"] * impulse if impulse_active else 0.0
    computed += WEIGHTS["mentioned"] * mentioned if mention_active else 0.0
    computed += WEIGHTS["continuation"] * continuation_p if continuation_active else 0.0
    if answer_seeking >= th["is_answer_seeking"] and already_answered < 0.5:
        computed += WEIGHTS["answer_seeking"] * answer_seeking
    for item in soft:
        if item.get("overridden_by"):
            continue
        penalty = PENALTIES.get(str(item.get("name") or ""), 0.0)
        computed -= penalty * _as_float(item.get("severity"), 0.0)
    computed = max(0.0, computed)

    threshold = th["reply_value"]
    details = {
        "nouls": dict(nouls),
        "signals": signals,
        "weights": dict(WEIGHTS),
        "raw_value": value,
    }
    confidence = _clamp(
        0.5 + (computed - threshold) / 2.0 + 0.2 * mentioned, 0.0, 1.0
    )

    if complete_turn < th["is_complete_turn"] and not (
        mention_active or continuation_active
    ):
        return make_result(
            ACTION_WAIT,
            computed,
            f"semantic:wait(incomplete_turn={complete_turn:.2f})",
            confidence=confidence,
            soft_vetoes=soft,
            positive_signals=positive,
            decision_policy="balanced",
            threshold=threshold,
            details=details,
        )

    blocked_by = _shortcut_blocked(soft)
    if impulse_active and not blocked_by:
        return make_result(
            ACTION_REPLY,
            computed,
            f"semantic:impulse({impulse:.2f}, value={value:.2f})",
            confidence=max(confidence, 0.7),
            soft_vetoes=soft,
            positive_signals=positive,
            decision_policy="balanced",
            threshold=threshold,
            details=details,
        )

    active = [item for item in soft if not item.get("overridden_by")]
    if active:
        worst = max(active, key=lambda item: _as_float(item.get("severity"), 0.0))
        if _as_float(worst.get("severity"), 0.0) >= 0.60:
            return make_result(
                ACTION_SILENCE,
                computed,
                f"semantic:veto({worst.get('name')}, score={computed:.2f})",
                confidence=confidence,
                soft_vetoes=soft,
                positive_signals=positive,
                decision_policy="balanced",
                threshold=threshold,
                details=details,
            )

    if mention_active and value >= 1.2:
        return make_result(
            ACTION_REPLY,
            computed,
            f"semantic:mention(value={value:.2f})",
            confidence=max(confidence, 0.65),
            soft_vetoes=soft,
            positive_signals=positive,
            decision_policy="balanced",
            threshold=threshold,
            details=details,
        )

    if computed >= threshold:
        return make_result(
            ACTION_REPLY,
            computed,
            f"semantic:score({computed:.2f}>={threshold:.2f})",
            confidence=confidence,
            soft_vetoes=soft,
            positive_signals=positive,
            decision_policy="balanced",
            threshold=threshold,
            details=details,
        )

    # 问题救援：未解决问题不再被 answer_seeking 一票否决。
    # 只有“问题 + 有独特价值（人格/群话题/冲动/点名）+ 价值接近阈值”才放行。
    if (
        answer_seeking >= th["is_answer_seeking"]
        and already_answered < 0.5
        and value >= th["question_reply_value"]
        and (interest_ok or impulse_active or mention_active)
        and not blocked_by
    ):
        return make_result(
            ACTION_REPLY,
            computed,
            f"semantic:question(value={value:.2f}, ask={answer_seeking:.2f})",
            confidence=max(confidence, 0.60),
            soft_vetoes=soft,
            positive_signals=positive,
            decision_policy="balanced",
            threshold=threshold,
            details=details,
        )

    return make_result(
        ACTION_SILENCE,
        computed,
        f"semantic:value_low({computed:.2f}<{threshold:.2f})",
        confidence=confidence,
        soft_vetoes=soft,
        positive_signals=positive,
        decision_policy="balanced",
        threshold=threshold,
        details=details,
    )
