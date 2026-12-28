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
- ``other_bot_ids`` 名单内账号在续聊判别中以 ``[Bot]`` 标签完整入流（避免物理过滤造成互刷现场信息失真），``followup_ignore_uids`` 仍过滤。
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import inspect
import json
import re
import time
import uuid
import weakref
from pathlib import Path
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
    bot_ts: float = 0.0,
    self_qq: str = "",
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
        rel_str = ""
        if bot_ts > 0 and ts > 0:
            gap = ts - bot_ts
            rel_str = f" 上句后{gap:+.1f}s" if abs(gap) < 10000 else ""
        sender = str(item.get("sender_name") or item.get("sender_id") or "群友").strip()
        mid = str(item.get("message_id") or "")
        pres = item.get("presence") if isinstance(item.get("presence"), dict) else {}
        sq = str(self_qq or "").strip()
        at_nums = re.findall(r"\[At:(\d+)\]|@(\d{5,})", content)
        flat_at = [a or b for a, b in at_nums]
        q_match = re.search(r"\[(?:引用|quote)[:：](\d{5,})\]", content)
        quoted_num = q_match.group(1) if q_match else ""
        # 判断本行是否明确指向本机器人
        at_me_flag = bool(pres.get("at_bot")) or (bool(sq) and sq in flat_at)
        quote_me_flag = bool(pres.get("quoted_bot"))
        is_mine = bool(at_me_flag or quote_me_flag)
        # 判断本行是否指向别人（引用他人、@他人、裸@别人）且没有指向本机器人
        other_qqs: set[str] = set()
        # 线上 _presence 中 at_others 是【数量 int】，列表键为 at_other_ids（兼容 at_others 为列表的旧测试输入）
        raw_at_ids = pres.get("at_other_ids")
        if not isinstance(raw_at_ids, (list, tuple, set)):
            cand = pres.get("at_others")
            raw_at_ids = cand if isinstance(cand, (list, tuple, set)) else []
        for x in raw_at_ids:
            s = str(x or "").strip()
            if s and s != sq:
                other_qqs.add(s)
        qid = str(pres.get("quoted_id") or "").strip()
        if qid and qid != sq:
            other_qqs.add(qid)
        for n in flat_at:
            if n and n != sq:
                other_qqs.add(n)
        if quoted_num and quoted_num != sq:
            other_qqs.add(quoted_num)
        other_kind = str(pres.get("kind") or "") in (
            "at_one", "at_many", "quote_same", "quote_mixed", "quote_bare"
        )
        reply_to_other = (not is_mine) and (
            bool(item.get("at_other")) or bool(other_qqs) or other_kind
        )
        tags = ""
        if item.get("is_other_bot"):
            tags += "[Bot]"
        if is_mine:
            tags += "[回我]"
        elif reply_to_other:
            tags += "[回别人]"
        tag = (tags + " ") if tags else ""
        line = f"[{time_str or '??:??:??'}{rel_str} #{mid} {sender}] {tag}{content}"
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
        return {"should_reply": False, "reason": "empty_response", "target_message_id": ""}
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
            raw_target = data.get("target_message_id", data.get("target_id", data.get("message_id", "")))
            target_id = re.sub(r"[^0-9A-Za-z_-]", "", str(raw_target or "").strip().lstrip("#"))[:64]
            return {
                "should_reply": value,
                "reason": reason or ("yes" if value else "no"),
                "target_message_id": target_id,
            }

    upper = raw.upper().strip(" .。!！\n\r\t\"'`")
    if upper in ("SKIP", "NO", "FALSE", "不回复", "不回", "不接"):
        return {"should_reply": False, "reason": "skip_token", "target_message_id": ""}
    if re.match(r"^(不回复|不回|不接|不插话|保持沉默)[。，,\s]", raw):
        return {"should_reply": False, "reason": "skip_natural_decline", "target_message_id": ""}
    # fail-silent：无法解析的输出一律不触发回复
    return {"should_reply": False, "reason": "unparseable_fail_silent", "target_message_id": ""}


def _local_image_data_uri(path_str: str, max_side: int = 1024) -> str:
    """读取本地图片并压缩为 JPEG data URI（避免大图撑爆视觉 token）。"""

    import base64
    import io

    from PIL import Image as _PILImage

    s = str(path_str or "").strip()
    if s.startswith("file://"):
        s = s[7:]
    p = Path(s)
    if not p.is_file():
        return ""
    with _PILImage.open(p) as im:
        im = im.convert("RGB")
        w, h = im.size
        if max(w, h) > max_side:
            scale = max_side / max(w, h)
            im = im.resize((max(1, int(w * scale)), max(1, int(h * scale))), _PILImage.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=80)
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        return f"data:image/jpeg;base64,{b64}"


def prepare_judge_images(
    batch: Iterable[dict[str, Any]],
    *,
    max_images: int = 4,
    max_side: int = 1024,
) -> tuple[list[dict[str, Any]], list[str]]:
    """把批次中图片替换为【图片N】编号并返回对应的 image_urls 列表（本地转 base64，URL 直传）。"""

    items = [dict(it) for it in batch if isinstance(it, dict)]
    image_urls: list[str] = []
    for it in items:
        srcs = [str(x) for x in (it.get("image_urls") or []) if str(x).strip()][:3]
        if not srcs:
            continue
        content = str(it.get("content") or "")
        out: list[str] = []
        pos = 0
        for src in srcs:
            p = content.find("[图片]", pos)
            if p < 0:
                break
            out.append(content[pos:p])
            uri = ""
            try:
                if src.startswith("data:image/") or src.startswith("http://") or src.startswith("https://"):
                    uri = src
                else:
                    uri = _local_image_data_uri(src, max_side=max_side)
            except Exception:  # noqa: BLE001
                uri = ""
            if uri and len(image_urls) < max_images:
                image_urls.append(uri)
                out.append(f"【图片{len(image_urls)}】")
            else:
                out.append("[图片(未附图)]")
            pos = p + len("[图片]")
        out.append(content[pos:])
        it["content"] = "".join(out)
    return items, image_urls


def clean_quote_tags(text: Any) -> str:
    """去掉回复标签外壳（如 [quote:123] / [quote] / [引用消息]），保留正文可读文本。"""

    s = str(text or "")
    s = re.sub(r"\[(?:quote(?::\d+)?|引用消息)\]", "", s)
    return s.strip()


def build_judge_prompts(
    *,
    bot_names: Iterable[str],
    bot_text: str,
    batch_text: str,
    bot_time_str: str = "",
    trigger_sender: str = "",
    trigger_time_str: str = "",
    trigger_content: str = "",
    trigger_context: str = "",
    background_text: str = "",
    self_qq: str = "",
    persona: str = "",
    interest_summary: str = "",
) -> tuple[str, str]:
    """第 1 段粗筛守门 prompt：拦明确不该接的，灰度放行给第 2 段主模型决定。"""

    names = "、".join(str(n) for n in bot_names if str(n)) or "机器人"
    clean_bt = clean_quote_tags(bot_text)
    id_line = (
        f"【本机身份】你的 QQ 号就是 {self_qq}。只有 @ 或引用 QQ {self_qq}（标 [回我]）的消息才是直接对「你」说的；"
        f"其它 QQ 号（如 [At:别人的QQ] 或 [引用:别人的QQ]）都是群里的其它人或其它 Bot。\n"
        if str(self_qq or "").strip()
        else ""
    )
    persona_line = (
        f"【机器人的人设】\n{str(persona or '').strip()[:900]}\n"
        if str(persona or "").strip() else ""
    )
    int_line = (
        f"【她的兴趣偏好（引力参考）】\n{str(interest_summary or '').strip()}\n"
        "续聊源自她刚才说的话：别人明确接她的话头时口味可以宽松些；但如果只是搭一句万能客套（笑死/确实/哈哈），"
        "或明显在跟别的 Bot 互相起哄，就不用硬凑，判 false。\n\n"
        if str(interest_summary or "").strip() else ""
    )
    system_prompt = (
        f"你是群里的机器人「{names}」的续聊【第 1 段粗筛守门员】。\n"
        + id_line
        + persona_line
        + int_line
        + (
            "流程是两段式：你判 true 只是【放行给第 2 段主模型】去生成回复——第 2 段能看上下文图片、读完整语境，"
        "觉得没必要时会自己调用 keep_silent 保持沉默；你判 false 则是直接拦截、不打扰大家。\n"
        "因此你的职责是【拦掉明确不该接的】，核心先审『说话对象归属』：宁可在守门处拦下归属不明的消息，也不要放给主模型去猜。\n"
        "\n"
        "【判 false（满足任一即拦截）】\n"
        "1. 别人正在互相聊 / 发话者未讲完自己的话：新消息主要在互相引用、互相 @ 别人或彼此接梗；"
        "或是某人在连续补充叙述他自己刚才那段故事/对局（连续独白，不是在接本机器人的话，别打断他）；"
        "或只是无钩子语气词、「6」式刷屏；若一段里主要是多个标注 [Bot] 的账号在互相评论、接梗或刷屏，"
        "即便中间夹杂个别未标 [Bot] 的孤图或短句，也属于 Bot 互刷现场，判 false。\n"
        "2. 附和、复读与元评论：换词附和/同意并复述（如“你说得对，…”照搬上句）、换词序复读；"
        "对上一句措辞口气、画风反差、潜台词的点评赏析（元评论，如“这话说得…”“X约等于Y”）；"
        "虚构规章/协议/委员会/认证头衔/盖章罚款的设定接龙与互捧；一字多义或术语排比接龙；"
        "面向群体的喊口号/全局性呼吁（容易引来其他 Bot 合唱刷屏）；运行状态、报错文本。\n"
        "3. 话题无关：话题已明显偏转到与本机器人无关的新话题，或只是在问别人某个封闭的事务状态（不涉及本机器人本身）。\n"
        "4. 图片相关性不符（直接看附带原图内容判断，不要靠延时盲猜）：\n"
        "   - 看图内容判相关性：消息里标了【图片N】的图就是随请求附给你的第 N 张图片，"
        "请直接看图片内容判断它是否回应上句或承接话题——若图片明显无关、是在给别人配图、或只是群友间互刷图，判 false；\n"
        "   - 图文绑定别人：图片紧跟着【同一个发话人的一条无关文字】发出，图配的是那段话而不是本机器人时，判 false；\n"
        "   - 时序辅助参考：距上句不足约 2 秒（如“上句后+0.5s”）发出的未附原图消息，若与上句内容也无关联，属碰巧同时发出判 false；\n"
        "   - [Bot] 的图与捧场从严：标了 [Bot] 的其它 Bot 发来的图片、捧场感叹、同义翻梗，不适用真人的宽松看图放行——"
        "除非图片或内容有明确针对本机器人的新观点/真问题，否则判 false。\n"
        "\n"
        "5. 悬空短句质疑与归属混淆（重点拦截）：\n"
        "   - 对没有 [At] 也没有 [引用] 的超短质疑/反问/感叹（如「假的吧」「真的假的」「不会吧」「扯吧」「吹吧」「大师」等），"
        "如果在你上句之前不远就有其它 Bot 或群友抛出过更劲爆的原始论断/话题（见【前情】或上下文），说话人更可能是在回应那条更早的原话，"
        "而不是专门来质疑你顺口接的梗——此时归属不明确，判 false。不要因为『可能也在质疑你的说法』就放 true。\n"
        "【判 true（放行给第 2 段主模型自行决定发话或 keep_silent）】\n"
        "不强制要求 @ 或引用本机器人：即使没有 @ 或引用，只要内容、语气或【图片N】明显是在接机器人的话或话题就可以判 true。\n"
        "1. 明确回应机器人的真实观点/调侃：必须能确认对方针对的是【机器人刚才说的话】本身给出不同意见或调侃反驳（归属模糊的不算）——"
        "（注意区分：对机器人观点本身的反驳/调侃可接；只对措辞口气/道理做赏析点评、换词附和的才叫元评论）。\n"
        "2. 顺机器人的梗开玩笑或互动（不是附和复述）：真人调侃本机器人、引用本机器人的话接着打趣、跟机器人玩互动动作——"
        "必须有明确接机器人的依据才判 true；仅凭时间紧随、内容沾边但归属模糊的不算。\n"
        "3. 看图确认相关的真人图片/表情包：你已能看到附带的【图片N】原图——若图片内容本身确实在回应上句、接梗、"
        "提供上句问题的答案或图里有新信息，且不是绑定别人的无关内容，判 true 放行让第 2 段结合图判断。\n"
        "4. 涉及本机器人的问题或开放有趣的问题：问题直接涉及本机器人（如问“这是新猫吗”），或是开放有趣、能让人想答的问题（如开放选择题）。\n"
        "\n"
        "输入标记说明：行内“上句后+Xs”是该消息距【你刚才说的话】发出的秒数（若出现负数表示该消息早于你上句发出，是别人先前说的，绝不能当成回应你上句的话）；"
        "[回我] 表示明确 @ 或引用了本机器人，[回别人] 表示明确引用或 @ 的是别的 QQ 号（别的群友或别的 Bot），"
        "看到 [回别人] 就不要把它当成对本机器人的回应！"
        "[Bot] 标签只表示『说话者本人是其它 AI 机器人账号』，不代表它在回复你！"
        "例如群友对某个标 [Bot] 的账号说谢谢、贴图或道谢，随后该 [Bot] 回复『不客气』——这是群友和那个 Bot 在双向互动，"
        "跟本机器人无关（不要因为内容里提到尾巴/摸头等动作词就误认成在接你），此类情况判 false。"
        "【此前背景】是本窗口前几档已出现但未触发回复的旧消息，仅供理解上下文指代，重点判断【本次新消息】。\n"
        "输出硬性要求：你是守门员不是回复者——严禁直接替机器人编写回复台词，严禁输出任何解释文字；"
        "只输出 JSON 对象，不要 markdown 代码块：\n"
        '{"should_reply": true或false, "target_message_id": "要接的那条消息ID（行内 # 后的数字，判 false 留空）", "reason": "一句话原因"}\n'
        "target_message_id 填写规则：当 should_reply 为 true 时，必须填【本次新消息】中真正值得让机器人接的那一句的行首 # 后面的消息ID（不要把【此前背景】里的旧消息ID填进来）；"
        "如果放行的原因是某群友接了梗/反驳了你，就填那个群友那条的 ID，不要顺手填同批里另一条无关的 [Bot] 附和或别人互相聊天的话。"
        )

    )

    parts = []
    if trigger_content.strip():
        t_line = f"（{trigger_time_str}）" if trigger_time_str else ""
        trig_block = (
            f"【前情：哪句话触发了你那句回复】\n「{trigger_sender}」{t_line}说：\n{str(trigger_content)[:400]}"
        )
        if str(trigger_context or "").strip():
            trig_block += f"\n\n（这句话前后的群聊现场）\n{str(trigger_context)[:1500]}"
        parts.append(trig_block)
    _id_tail = f"，本机 QQ：{self_qq}" if str(self_qq or "").strip() else ""
    if bot_time_str:
        bt_head = f"【你刚才说的话（{bot_time_str}{_id_tail}）】"
    else:
        bt_head = f"【你刚才说的话（{_id_tail.lstrip('，')}）】" if _id_tail else "【你刚才说的话】"
    parts.append(f"{bt_head}\n{clean_bt[:800]}")
    if background_text.strip():
        parts.append(f"【此前背景（前几档旧消息，仅供理解指代，不要专门回旧话）】\n{background_text}")
    parts.append(f"【本次新消息（重点判断这段）】\n{batch_text}")
    return system_prompt, "\n\n".join(parts)


_TARGET_STOP_BIGRAMS = frozenset({
    "的话", "一个", "什么", "这个", "就是", "不是", "没有", "可以", "我们", "你们", "你们", "自己",
    "还有", "还是", "真的", "怎么", "这么", "那样", "如果", "因为", "所以", "但是", "只是", "现在",
})


def _extract_terms(text: str, limit: int = 16) -> list[str]:
    raw = str(text or "")
    terms: list[str] = []
    # Explicitly quoted phrases in judge reason carry the highest signal (e.g. “没关”, “开了”)
    quoted = re.findall(r"[“「『\"『]([^”」』\"』]{1,8})[”」』\"』]", raw)
    clean_raw = re.sub(r"[“「『][^”」』]{1,12}[”」』]", " ", raw)
    han = re.findall(r"[\u4e00-\u9fff]+", clean_raw)
    bigrams: list[str] = []
    for seg in han:
        if len(seg) < 2:
            continue
        for i in range(len(seg) - 1):
            bg = seg[i : i + 2]
            if bg not in _TARGET_STOP_BIGRAMS and bg not in bigrams:
                bigrams.append(bg)
    for q in quoted:
        q = q.strip()
        if q and q not in terms:
            terms.insert(0, q)
    ordered = terms[: limit // 2] + bigrams[:limit]
    return ordered


def select_followup_target(
    kept: list[dict[str, Any]],
    decision: dict[str, Any] | None = None,
    *,
    bot_text: str = "",
    self_qq: str = "",
) -> dict[str, Any]:
    """根据判别结果与消息内容选出续聊真正要接的目标记录，杜绝「判 A 回 B」。

    1. 优先采纳判别模型给出的 target_message_id，但必须在 kept 中存在（拒绝幻觉 ID）；
    2. 模型未给出或给出无效 ID 时，用确定性启发式打分：惩罚明确 @/引用别人的话与 [Bot] 杂音，
       奖励命中判别理由关键词/引用短语、机器人上句核心词、明确指向本机器人的内容；同分取较新一条。
    """
    items = [it for it in (kept or []) if isinstance(it, dict)]
    if not items:
        return {}

    decision = decision if isinstance(decision, dict) else {}
    want_id = str(decision.get("target_message_id") or "").strip().lstrip("#")
    if want_id:
        for it in items:
            if str(it.get("message_id") or "").strip() == want_id:
                return it

    reason = str(decision.get("reason") or "")
    # Extract quoted phrases from reason separately (weight 5) vs general 2-grams (weight 1.5)
    quoted = [q.strip() for q in re.findall(r"[“「『\"]([^”」』\"]{1,10})[”」』\"]", reason) if q.strip()]
    reason_terms = [w for w in _extract_terms(reason, limit=20) if w not in quoted][:10]
    bot_terms = _extract_terms(bot_text, limit=14)
    sq = str(self_qq or "").strip()

    best_it: dict[str, Any] = items[-1]
    best_score = float("-inf")
    for idx, it in enumerate(items):
        pres = it.get("presence") if isinstance(it.get("presence"), dict) else {}
        kind = str(pres.get("kind") or "")
        content = str(it.get("content") or "")
        score = 0.0

        if kind in ("at_one", "at_many"):
            score -= 8.0
        if it.get("is_other_bot"):
            score -= 6.0

        is_at_me = bool(pres.get("at_bot")) or bool(pres.get("quoted_bot")) or kind == "at_bot"
        if sq and (f"[At:{sq}]" in content or re.search(rf"\[引用[:：]\s*{re.escape(sq)}", content)):
            is_at_me = True
        if is_at_me and not it.get("is_other_bot"):
            score += 4.0

        content_flat = content.replace(" ", "")
        for q in quoted:
            if q and q.replace(" ", "") in content_flat:
                score += 5.0
        for w in reason_terms:
            if w and w in content_flat:
                score += 1.5
        for w in bot_terms:
            if w and w in content_flat:
                score += 1.5

        # Mild preference for real humans over bots when scores are tied
        if not it.get("is_other_bot"):
            score += 0.5
        # Tiny recency tiebreak
        score += idx * 0.01
        if score > best_score:
            best_score = score
            best_it = it
    return best_it


def build_followup_reply_prompt(
    bot_text: str,
    batch_text: str,
    reason: str = "",
    *,
    trigger_sender: str = "",
    trigger_content: str = "",
    live_context_text: str = "",
) -> str:
    """第 2 段（Replyer 主模型）触发 prompt：中性陈述事实并附实时上下文，绝不预设『群友在接你』。"""

    parts = ["【群聊近况观察：判断是否有必要接话】"]
    if live_context_text.strip():
        parts.append(
            "近期真实群聊记录（旧→新，标 (我) 的是你自己说的，标 [Bot] 的是其它机器人，[回我] 表示明确 @ 或引用了你）：\n"
            + live_context_text.strip()
        )
    parts.append(f"你刚才在群里说：「{str(bot_text or '')[:600]}」")
    if reason:
        parts.append(f"本轮回复意图与方向（Planner 给你的想法方向，用自己的话自然说，不要复述意图本身）：\n{reason[:200]}")
    if trigger_sender or trigger_content:
        parts.append(
            f"（补充说明：你上面那句话当时是在接「{trigger_sender or '群友'}」说的「{str(trigger_content or '')[:200]}」，"
            "但后续新消息未必还在聊这个话题。）"
        )
    parts.append(
        "在你上句话之后，群里陆续出现了以下新消息（它们未必是在接你，也可能是在接别人更早之前说的原话）：\n"
        f"{batch_text}"
    )
    parts.append(
        "请先对照上面的前后语境判断这些话到底在回应谁："
        "如果里面有话确实是在接着你刚才的话往下聊、且你有自然想说的内容，可以顺着自然接一句"
        "（不用把每个人的话头都回一遍，也不要把刚说过的意思换几个词再总结一遍）。\n"
        "特别注意：如果某句其实是在回应前面别的群友或别的 Bot（比如 Bot 刚才插了一句别人的话题，随后有人接了原来的话题），"
        "或者只是捧场客套、没有新内容，请直接调用 keep_silent 保持沉默，不要为了续聊硬插进去。"
    )
    if "[Bot]" in batch_text:
        parts.append(
            "（新消息里带 [Bot] 标签的是其它机器人。跟 Bot 互相客套捧场容易来回刷个没完，除非确有兴致，否则调用 keep_silent。）"
        )
    return "\n\n".join(parts)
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
            "bot_messages_tagged": 0,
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
        return max(1, min(20, _as_int(self._cfg("followup_max_chain_rounds", 3), 3)))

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
            "bot_filter": {"other_bot_ids_count": len(self.other_bot_ids()), "tagged_count": int(self.stats.get("bot_messages_tagged", 0))},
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
        at_other: bool = False,
        other_bot: bool = False,
        umo: str = "",
        event: Any = None,
    ) -> None:
        """收集群消息：@/引用/唤醒词让位；名单 Bot 标注 [Bot] 入流而非剔除；激活窗口收进当前批次。"""

        group_id = str(group_id or "")
        if not group_id:
            return
        s = self._sessions.get(group_id)
        # other_bot_ids 名单内账号不再物理剔除（防互刷现场信息失真），以 [Bot] 标签完整入流，
        # 但仍不触发窗口让位取消；名单内容与主门控拦截完全不变。
        in_other_bots = bool(other_bot) or (
            bool(self.other_bot_ids())
            and str(record.get("sender_id") or "").strip() in self.other_bot_ids()
        )
        # 机器人防护硬规则：名单内 Bot 的发言即使 @ 或引用本机器人，也绝不触发主线让位、不进待判目标池，
        # 仅作为上下文背景（bg_msgs）供 Planner 理解现场。
        if is_direct and not in_other_bots:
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
            "at_other": bool(at_other),
            "is_other_bot": bool(in_other_bots),
            "image_urls": [
                str(u) for u in (record.get("image_local_paths") or record.get("image_urls") or []) if str(u)
            ][:4],
        }
        if in_other_bots:
            self.stats["bot_messages_tagged"] = int(self.stats.get("bot_messages_tagged", 0)) + 1
            bg = s.setdefault("bg_msgs", [])
            bg.append(item)
            if len(bg) > 24:
                del bg[: len(bg) - 24]
            self._emit(group_id, {"event": "bot_message_to_bg_only", "gen": s.get("gen")})
        else:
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
        trigger_info: dict[str, Any] | None = None,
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
        self._start_session(group_id, text, ts, umo, event, trigger_info=trigger_info)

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
            cur["bot_ts"] = ts or now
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
        trigger_info: dict[str, Any] | None = None,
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
            "trigger_info": trigger_info or {},
            "bg_msgs": [],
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
        self, group_id: str, bot_text: str, batch: list[dict[str, Any]],
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            fn = self._judge_fn
            use_extra = True
            try:
                params = inspect.signature(fn).parameters.values()
                if not any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params) and len(
                    [p for p in params if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)]
                ) < 4:
                    use_extra = False
            except (TypeError, ValueError):
                pass
            decision = await (fn(group_id, bot_text, batch, extra or {}) if use_extra else fn(group_id, bot_text, batch))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            return {"should_reply": False, "reason": f"judge_error:{type(exc).__name__}"}
        if not isinstance(decision, dict):
            return {"should_reply": False, "reason": "bad_decision_type"}
        return {
            "should_reply": bool(decision.get("should_reply")),
            "reason": str(decision.get("reason") or "")[:120],
            "target_message_id": str(decision.get("target_message_id") or "")[:64],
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
                    extra_j = {
                        "bot_ts": s.get("bot_ts"),
                        "trigger_info": s.get("trigger_info") or {},
                        "bg_msgs": list(s.get("bg_msgs") or []),
                    }
                    decision = await self._safe_judge(group_id, bot_text, batch, extra_j)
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
                        act_kind = str(decision.get("action") or ("wait" if not str(decision.get("reason") or "").startswith("followup_no_reply") else "no_reply"))
                        # 兼容旧测试直接返回 {"should_reply": False}（不带 action 字段）：视为 wait 继续走退避梯度
                        if "action" not in decision:
                            act_kind = "wait"
                        if act_kind == "no_reply":
                            self._emit(group_id, {"event": "planner_no_reply_end", "gen": gen})
                            self._close_if_current(group_id, gen)
                            return
                        bg = s.setdefault("bg_msgs", [])
                        bg.extend(batch[-20:])
                        if len(bg) > 24:
                            del bg[: len(bg) - 24]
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
                        bot_text,
                        batch_text,
                        str(decision.get("reply_intent") or decision.get("thought") or decision.get("reason") or ""),
                        trigger_sender=str((s.get("trigger_info") or {}).get("sender") or ""),
                        trigger_content=str((s.get("trigger_info") or {}).get("content") or ""),
                    )
                    target_record = select_followup_target(
                        kept,
                        decision,
                        bot_text=bot_text,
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
                        s["bot_ts"] = _as_float(s.get("last_fu_ts"), 0.0) or self._now()
                        s["last_fu_text"] = ""
                        # 关键时序修正：Bot 生成并发出这句话期间已经到场的消息（早于或同时于 Bot 发声），
                        # 不可能是在回应 Bot 刚说的这句话——全部转入 bg_msgs 供理解指代，清空待判 buffer，
                        # 让下一轮待判 batch 只包含 Bot 说完这句话之后新到的消息。
                        carried = list(s.get("buffer") or [])
                        s["buffer"] = []
                        s["bg_msgs"] = (list(s.get("bg_msgs") or []) + carried[-20:])[-24:]
                        # 记录这句续聊是在接谁的话（保留归属链，下一轮判词不会把这句当成悬空发言）
                        ti_sender = str((target_record or {}).get("sender_name") or "")
                        ti_content = str((target_record or {}).get("content") or "")
                        s["trigger_info"] = {
                            "sender": ti_sender,
                            "content": ti_content[:400],
                            "time_str": time.strftime("%H:%M:%S", time.localtime(s["bot_ts"])),
                            "context_lines": "",
                        }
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
