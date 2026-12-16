"""本地二筛（local gate）：在调用决策模型前，用轻量逻辑回归先预测「这条值不值得送 Jev」。

设计目标：
- 零额外网络/模型调用：特征全部来自调用 Jev 前已经存在的本地信息（预筛通道与分数、
  文本特征、本地语义信号、候选池分数、空闲状态）；
- 可解释、可离线训练：模型是一个带标准化的逻辑回归权重 JSON（见 ``tools/train_local_gate.py``）；
- 失败放行：模型缺失/损坏/特征不匹配时一律视为不启用，绝不因为闸门本身阻断判定。

模式（插件配置 ``local_gate_mode``）：
- ``off``     不启用（默认）；
- ``shadow``  只打分并记录，不跳过 Jev 调用（用于校准阈值）；
- ``enforce`` 分数低于 ``local_gate_threshold`` 时直接跳过 Jev 调用并记为
              ``local_gate_low`` 静默。
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any, Iterable

LOCAL_GATE_MODES = ("off", "shadow", "enforce")
DEFAULT_THRESHOLD = 0.04
DEFAULT_MODEL_FILE = "local_gate_model.json"
MODEL_SCHEMA = 1

CHANNELS = (
    "rerank_high",
    "embedding_high",
    "media_pass",
    "keyword_hit",
    "impulse_cue_bypass",
    "embedding_borderline_no_rerank",
)
POOL_SIGNALS = (
    "keyword",
    "impulse",
    "bot_name",
    "quote_same",
    "quote_mixed",
    "quote_bare",
    "at_many",
)
MEDIA_TEXT = {"[图片]", "[非文本消息]", "[图片消息]"}
_AT_RE = re.compile(r"@\d{5,}")

# 特征顺序即模型权重顺序，训练与推理共用。
FEATURE_NAMES: tuple[str, ...] = (
    tuple(f"pf_{c}" for c in CHANNELS)
    + (
        "pf_score",
        "has_pf_score",
        "len",
        "is_media",
        "is_img",
        "is_nontext",
        "quote",
        "at",
        "qmark",
        "botname",
        "is_question",
        "already_answered",
        "others_talking",
        "closed",
        "repetition",
        "new_value",
        "explicit_stop",
        "pool_score",
        "has_pool",
        "pool_merged",
    )
    + tuple(f"pool_{k}" for k in POOL_SIGNALS)
    + ("idle_sec", "idle_msg", "idle_got_reply")
)


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if number != number:  # NaN
        return default
    return number


def parse_prefilter(reason: Any) -> tuple[str, float]:
    """把 ``prefilter`` 文本解析成 (通道, 分数)。与历史日志格式保持一致。"""

    text = str(reason or "")
    match = re.match(r"([a-z_]+)\(([-\d.]+)\)", text)
    if match:
        return match.group(1), float(match.group(2))
    match = re.match(r"impulse_cue_bypass\(rerank=([-\d.]+)\)", text)
    if match:
        return "impulse_cue_bypass", float(match.group(1))
    return text.split("(")[0] or "none", 0.0


def build_features(
    *,
    content: Any,
    prefilter_reason: Any = "",
    signals: dict[str, Any] | None = None,
    pool: dict[str, Any] | None = None,
    idle: dict[str, Any] | None = None,
    bot_names: Iterable[str] = (),
) -> list[float]:
    """按固定顺序生成特征向量。输入都是调用 Jev 前已有的本地信息。"""

    text = str(content or "")
    sig = signals if isinstance(signals, dict) else {}
    pool_info = pool if isinstance(pool, dict) else None
    idle_info = idle if isinstance(idle, dict) else {}
    channel, pf_score = parse_prefilter(prefilter_reason)
    bot_list = [str(name) for name in bot_names if str(name)]

    pool_signals: set[str] = set()
    if pool_info:
        raw_signals = pool_info.get("signals")
        if isinstance(raw_signals, (list, tuple, set)):
            pool_signals = {str(item) for item in raw_signals}

    feats: list[float] = [1.0 if channel == name else 0.0 for name in CHANNELS]
    feats += [pf_score, 1.0 if pf_score else 0.0]
    feats += [
        min(len(text), 200) / 100.0,
        1.0 if text in MEDIA_TEXT else 0.0,
        1.0 if text == "[图片]" else 0.0,
        1.0 if text == "[非文本消息]" else 0.0,
        1.0 if "[引用" in text else 0.0,
        1.0 if _AT_RE.search(text) else 0.0,
        1.0 if text.rstrip().endswith(("?", "？")) else 0.0,
        1.0 if any(name in text for name in bot_list) else 0.0,
        1.0 if sig.get("is_question") else 0.0,
        _as_float(sig.get("already_answered")),
        _as_float(sig.get("others_talking")),
        _as_float(sig.get("conversation_closed")),
        _as_float(sig.get("repetition")),
        _as_float(sig.get("new_value_hint")),
        1.0 if sig.get("explicit_stop") else 0.0,
    ]
    pool_score = _as_float(pool_info.get("score")) if pool_info else 0.0
    pool_merged = _as_float(pool_info.get("merged_count"), 1.0) if pool_info else 1.0
    feats += [
        min(pool_score, 4.0) / 2.0,
        1.0 if pool_info else 0.0,
        min(pool_merged, 5.0) / 5.0,
    ]
    feats += [1.0 if key in pool_signals else 0.0 for key in POOL_SIGNALS]
    feats += [
        min(_as_float(idle_info.get("seconds_since_last_proactive")), 7200.0) / 3600.0,
        min(_as_float(idle_info.get("messages_since_last_proactive")), 300.0) / 100.0,
        1.0 if idle_info.get("last_proactive_got_reply") else 0.0,
    ]
    return feats


def load_model(path: Path) -> dict[str, Any] | None:
    """读取并校验模型 JSON；任何异常/结构不符返回 None（调用方按未启用处理）。"""

    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(data, dict) or data.get("schema") != MODEL_SCHEMA:
        return None
    if tuple(data.get("features") or ()) != FEATURE_NAMES:
        return None
    size = len(FEATURE_NAMES)
    try:
        w = [float(x) for x in data["w"]]
        mu = [float(x) for x in data["mu"]]
        sd = [float(x) for x in data["sd"]]
        b = float(data["b"])
    except (KeyError, TypeError, ValueError):
        return None
    if len(w) != size or len(mu) != size or len(sd) != size:
        return None
    if any(not math.isfinite(v) for v in (*w, *mu, *sd, b)):
        return None
    if any(abs(v) < 1e-9 for v in sd):
        return None
    return {"w": w, "b": b, "mu": mu, "sd": sd, **{k: data.get(k) for k in ("trained_on", "n", "act", "threshold_hint", "metrics")}}


def predict_proba(model: dict[str, Any], features: list[float]) -> float:
    """标准化后的逻辑回归概率；特征维度不符时抛 ValueError。"""

    w = model["w"]
    mu = model["mu"]
    sd = model["sd"]
    if len(features) != len(w):
        raise ValueError(f"feature length {len(features)} != model {len(w)}")
    z = float(model["b"])
    for value, weight, mean, scale in zip(features, w, mu, sd):
        z += ((float(value) - mean) / scale) * weight
    if z >= 0:
        return 1.0 / (1.0 + math.exp(-z))
    exp_z = math.exp(z)
    return exp_z / (1.0 + exp_z)
