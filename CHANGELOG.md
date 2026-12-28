## 0.16.1 (2026-12-28) — 修复对其它 Bot 发起主动回复/续聊的防护缺口（四层硬拦截）

针对线上反馈「Bot 会对其它 Bot 的消息发起回复」（实证：名单内 Bot `星糖与芙芙(597985915)` 调侃本机后，续聊 Planner 选它为目标回复了「行，那句算我自投罗网」），本次彻底按代码硬规则加固 Bot 防护（**`other_bot_ids` 名单内容一字不改**）：

1. **入站最高优先级拦截名单 Bot（防 AstrBot 原生主线被 Bot 唤醒）**：新增 `guard_other_bot_inbound`（`priority=2147483600`），当 `sender_id` 属于 `other_bot_ids`（门控开启且在生效群范围内）时，仅将内容写入上下文缓冲供理解现场，随后立即 `event.stop_event()`，杜绝名单 Bot 通过 `@`/引用唤醒本机原生 LLM（此前 `if direct:` 排在 `other_bots` 检查之前导致绕过，且本机 `ignore_bot_self_message=False` 不拦其它 Bot）。
2. **续聊窗口待判目标池物理剔除 Bot**：`followup.py` 的 `on_user_message` 将名单 Bot 消息一律只写入 `bg_msgs` 背景区（供模型理解语境与气氛），**不再进入 `buffer` 待判目标池**；名单 Bot 即便 `is_direct=True`（@ 或引用我们）也不会取消现有续聊窗口，只会被当成背景。
3. **零 LLM 调用直接判 `no_reply`**：`_run_planner_decision` 对 `target_records` 预先剔除名单 Bot / `is_bot` 标记记录；若窗口批次中**全是名单 Bot** 则**不调 LLM 直接判 `no_reply`**，省开销、不泄密。续聊输出附带现场注意提示（`[Bot]` 只作气氛参考不当聊天对象；同一句话多人复读接龙刷屏判 `no_reply`）。
4. **投递与回复双保险硬否决**：`_followup_reply` 入口检测到目标属于名单 Bot（或带 `is_other_bot`）直接 `return` 不投递；`_judge` 对 Planner 选中的目标若命中 `other_bot_ids` 强制 `act=False`（reason `planner:bot_target_blocked`）。

测试：新增 `tests/test_bot_protection.py` 5 项专项测试；全量 **301 个测试通过**（退出码 0），ruff 通过。全程离线测试，未调用付费模型 API，未往 QQ 群发送测试消息。

## 0.16.0 (2026-12-28) — 对标 MaiBot 重构 Planner 决策机制 + 接入跨插件统一回复契约

### 1. 对标 MaiBot 重构 Planner（不再做第三人称打分裁判）
- **第一人称人格代入**：`你的名字是 X。你的性格 {persona}。你的行为风格是 {behavior_style}` + 对齐 MaiBot 官方 `group_chat_prompt` 的群聊注意力准则 + 自然语言兴趣引力（不再给模型展示机械权重数值）。
- **三动作空间 `reply` / `no_reply` / `wait`**：模型先输出自然口语的简短心声 `thought`（不再强压成 20 字模板理由），再输出 JSON 动作、`target_message_id`（行内短编号 `m1`…）、`reply_intent`（意图方向不写台词）、`reply_style`（篇幅档位）。
- **行动记忆 `plan_log`**（对齐 MaiBot `actions_before_now_block`）：每群保留最近 24 条 Planner 思考与执行结果，每次判词回放最近 6 条，避免「失忆式见梗就接」。
- **目标自主选择**：Planner 可在上下文中选择真正想接的那条消息（而非只能接受候选池塞来的第一条）；`_send_gate_active_judge` 自动把投递目标重绑定到 Planner 选中的消息。
- **续聊并入统一 Planner 核心**：`_followup_judge` 不再使用独立的「第 1 段粗筛守门员」Prompt，改为直接调 `_run_planner_decision`（`scene_kind="followup"`）；续聊窗口收到 `reply` 投递、`wait` 进入下一档退避、`no_reply` 直接安静结束本轮退避链，消除两套判词标准不一致。
- **Planner → Replyer 交接官方化**：`_dispatch_prompt` 改为官方 `reply_group` 结构（带 `名字(你)` 的对话流 +「引起了你的注意」+「你的想法」+「本轮回复意图与方向」+ `reply_style` 篇幅风格），保留引用锚定提醒与形式提示，不再塞「接话线索」。

### 2. 与 `inner_habitat` 联动归位
- 读取 `inner_habitat` 的 `habitat-state` 官方服务（`status()` 只读查询当前 `mood` 心情、`bio_phase` 精力阶段、`reply_desire` 回复欲望），作为「你此刻的内生身心状态」注入 Planner。
- 配合 `inner_habitat v0.29.0-alpha` 移除其绕开 Planner 的「自主刷群发言」灰测链（该插件现只保留情感/生理状态注入、节律世界维护与做梦整理），星澜在群里的主动发言收归唯一 Planner 闸门管理。

### 3. 统一回复契约（解决 Planner 放行后下游劝沉默、上下文重复叠加）
- Planner 放行投递时写入 `reply_turn_mode`（`proactive_allowed` / `followup_allowed`）、`reply_target_id`、`reply_turn_intent`、`reply_context_injected=True`。
- 联动 5 个下游插件按契约协同（详见 `D:\QQbot\docs\回复管线契约与插件联动架构_20261228.md`）。

### 4. 防抖分层（8 秒普通 + 3.5 秒被 @）
- 普通开放消息保持 `send_gate_min_wait_seconds`（本机 8 秒）安静防抖；
- 明确 `@` 或引用本机器人的直接对话由 `on_send_gate_waiting` 标记 `_attention_direct_reply_cap`，`send_gate` 对该 lane 采用 `send_gate_direct_reply_min_wait_seconds`（默认 3.5 秒）上限且不触发 ONNX 延长，对齐 MaiBot 被叫时的快速响应。

### 5. 配置、文档与验证
- 配置新增 4 项（`behavior_style`、`reply_style`、`group_chat_prompt`、`send_gate_direct_reply_min_wait_seconds`），总数 **76 个**；`README.md` 重写为 v0.16.0 架构说明并由 schema 自动生成配置表。
- 验证：自身全量 296 个离线测试通过、跨插件离线契约集成测试 5 项通过（覆盖契约盖章、Planner 目标重选、3.5s 被 @ 上限、`suanle_bushuo`/`reply_budget` 不劝沉默、`smart_reply_tag` 不追加旧 ID 列表）；经用户授权用真实 `kimi-k3.2-flash` 跑 10 个真实场景回放（结果存于本地 `reports/planner_v0160_真实API回放_10场景.json`）。

## 0.15.3 (2026-12-28) — 人格兴趣层对齐（引力而非禁区）+ 配置与文档全面整理

### 1. 人格与兴趣层对齐（解决换 LLM 判词后「逢梗必接的接梗机器」倾向）
- **根因修复**：此前 `planner.py` 未把 `interest_groups` 和 `group_topic_schemes` 传给判词模型，续聊判词甚至连 `persona` 都未传入，导致判词只按「这个梗好不好笑」放行。
- **主动 Planner**：新增 `_planner_interest_profile` 把 `persona`、高权重偏爱兴趣（≥60）、低权重随缘兴趣与分群主动/被动话题完整注入判词 Prompt，并明确「兴趣引力而非话题禁区」。
- **续聊判词**：`build_judge_prompts` 新增 `persona` 与 `interest_summary` 入参，续聊守门同步参考角色口味（别人接她的话头可宽松，万能客套或跟 Bot 起哄不接）。
- **分寸调校（基于真实群聊回放统计，非一刀切）**：回放真实记录发现真人对梗图/日常/美食分享本身就有 78%~91% 的接话率，因此不对低权重或「|被动」方向硬判 NO（避免异常沉默），而是引入「反万能捧哏（没有自身视角的客套话不接，冷场就让它冷着）」「反同质化补刀（目标后已有别人/其它 Bot 接过同梗不再复读）」「避让纯 Bot 起哄互刷现场」「语义上明显在回特定人的无标签短句识别」四条社交质量规则。

### 2. 配置项整理（75 → 72 个，全部真实生效）
- 删除 3 个已失效/误导的死配置键：
  - `followup_judge_timeout_seconds`（v0.15.0 起续聊已改用统一 `judge_timeout_seconds`，此键只剩 WebUI 旧读取点，现已同步修正）；
  - `send_gate_revalidate_proactive` 与 `send_gate_revalidate_failure_policy`（对应 getter 早已废弃恒返回 None，属摆设开关；`dryrun.py` 中对应死调用分支一并清理）。
- 修正全部残留 Jev 文案（如 `persona` 旧 hint「发给 Jev」、`skip_directed_messages` 旧 hint「交给 Jev 判断」）。
- 重新按 8 个清晰分组排序 schema：【基础】【判词模型】【人格与兴趣】【回复护栏】【候选池】【续聊】【发送前复核】【发送门控】【观测】。
- 清理源码中已废弃的 `_send_gate_revalidate_proactive` 空方法与参数传递。

### 3. 文档全面重写
- **重写 `README.md`**：移除旧 Jev 时代遗留的长篇历史配置与阈值文档，重写为清晰的 LLM Planner / Replyer 架构说明、人格兴趣对齐原理、上手配置指引、判词成本说明与 WebUI 使用指南；**配置项总表直接从 `_conf_schema.json` 自动生成**，确保文档与配置键数及说明完全一致。

### 4. 测试
全量离线 pytest 全部通过（新增 `tests/test_interest_alignment.py` 覆盖兴趣分层、被动非禁区、空兴趣降级、续词注入与配置文案清理），ruff 通过；开源默认配置无个人 QQ/群号/特定服务商信息。

## 0.15.2 (2026-12-28) — 修复续聊说话对象归属失真（前情错位、跨时序混话、提示词误导）

针对线上真实事故（另一 Bot 说「2027 年世界大战？补药啊」，星澜插话「显卡涨价」后，群友接前一句说的「假的吧」被续聊误判为质疑星澜，进而回复「不信拉倒」），一次性根治 4 个根源：

1. **精准定位触发源消息（`trigger_info`）**：
   - 旧逻辑从最近 180 秒里找「最后一条 @/引用过本机器人的消息」或「上句前最后一条任何人消息」，经常拿错源消息；
   - 新逻辑直接按投递时记录的 `TRIGGER_TARGET_EXTRA`（触发本次回复的精确消息 ID）在缓冲中定位源消息，并附上源消息前后带 `[Bot]`/`[回我]` 标签的上下文片段，把真实语境一并传给判词模型。
2. **去除 Replyer 续聊提示词的误导断言与错误线索复读**：
   - 原 `build_followup_reply_prompt` 固定以「【群聊续聊：群友在接你刚才的话】」开头预设结论，并把第 1 段判词模型的猜测理由当作「接话线索」拼进去，导致主模型被错误前提推着走；
   - 新版改为中性的「【群聊近况观察：判断是否有必要接话】」，**由主插件实时附上最近 12 行真实群聊上下文**（明确标 `(我)` / `[Bot]` / `[回我]`，主模型能直接看到 Bot 发言前是谁说了什么），明确告知「后续新消息也可能是在接别人更早的原话」；**不再把判词 `reason` 作为接话线索塞入主模型 prompt**。
3. **续聊判词收紧说话对象归属规则**：
   - 把原来「可接可沉默也判 true 放行」改为「必须有明确接机器人的依据才判 true，仅凭时间紧随或内容沾边不算」；
   - 新增「悬空短句质疑与归属混淆」拦截规则：对没有 @ 也没有引用的超短质疑/反问（「假的吧」「真的假的」「不会吧」「扯吧」等），若之前已有其它 Bot 或群友抛出更劲爆的原话题论断，更可能是回应那条原话，归属不明确一律判 false。
4. **修复续聊链 `bot_ts` 不更新及跨时序混话 Bug**：
   - 修复续聊回复发出后 `s["bot_ts"]` 未同步更新、导致下一轮用旧时间戳算出错误「上句后+Xs」的问题（现在同步取 `last_fu_ts`）；
   - 新增关键时序清理：**Bot 每次成功发出新话的瞬间，把生成期间已经到达并堆积在 `buffer` 里的旧消息全部转入前情背景 `bg_msgs` 并清空待判 `buffer`**，使下一轮待判批次严格只包含 Bot 说完这句话之后新到的消息；
   - 续聊发出后 `trigger_info` 同步更新为本次续聊所接的那条目标消息（保留「我这句话是回谁说的」归属链）。

全量 **292 个离线测试全部通过**（退出码 0），ruff 通过；配置项总数保持 **75 个**不变。

## 0.15.1 (2026-12-28) — 防抖与发送前语境护栏微调（零额外模型成本）

在保留「候选池合并 + send_gate 安静窗口 + ONNX 本地节奏延长」现有防抖架构不变的前提下，补齐「说一半插嘴」与「正要发时话题已转向」两个缝隙，不新增任何 LLM 调用次数：

1. **Planner 判词补充「未说完」拦截规则**（免费，0 额外调用）：目标读起来像未完的半句或预告后文（「我跟你说」「等一下」「你先猜」后无下文，或紧跟着人催「然后呢」「怎么了」）时判 NO，不抢在对方说完前插嘴。
2. **precheck 新增并默认启用 `guard_on_new` 策略**（替换原先「只记录不阻塞」的 `revalidate` 默认行为）：
   - 模型生成期间若后续新消息出现明确收尾/转向信号（如「算了」「没事了」「不问了」「换个话题」「不聊了」「晚安」），**直接 `drop` 取消这条迟到的主动插话**；
   - 若生成期间后续已涌入 **3 条及以上新消息**导致原目标已翻篇，自动 **`strip_quote` 去掉旧引用**（避免挂着一个过时引用的回复砸向当前新对话）；仅少量普通补充时保留自然引用 `keep`。
3. **防抖安静窗口默认值由 5 秒调为 8 秒**：`send_gate_min_wait_seconds` 默认 8（最后一条消息后安静 8 秒再释放，ONNX 低分延长逻辑照常）。

配置项总数仍为 **75 个**；全量 287 个离线测试全部通过（退出码 0），ruff 通过。

## 0.15.0 (2026-12-28) — 架构升级：彻底移除 Jev，全面切换 LLM Planner / Replyer 解耦架构

这是一次破坏性大版本重构：**彻底砍掉 NeoHorse-Jev-4B 概率题判别与整套概率加权策略**，统一使用一个轻量多模态大模型（LLM Planner）同时承担「主动回复门控」和「续聊窗口守门」。

### 1. 架构：Planner / Replyer 解耦（类似 MaiBot 的 planner/replyer 思路）
- **旧链路问题**：Jev 只给单条目标消息打 11 个孤立概率题，再通过阈值/软否决/冲动直通做加权投票。实测中「悼亡场合插嘴」风险分仅 0.08、价值分高达 2.05；低价值冲动直通（`impulse>=0.72, value>=1.2`）与弱点名直通（`value>=1.2`）放进了大量擦线凑数消息；主模型被迫在高误导性放行信号下频繁调 `keep_silent` 纠错。
- **新链路（Planner → Replyer）**：
  - **候选池合并**（保留，纯本地零成本）：8 秒窗口内突发消息合并排序，只让池内最优候选进入 Planner；
  - **LLM Planner（新增 `planner.py`）**：把精简上下文（默认最近 14 条，带 `[Bot]`/`[回我]`/`[回别人]` 关系标签）+ 候选目标消息（含同一人紧接补充）+ **目标图片原图压缩直传**（多模态判词）交给统一判词模型，直接输出一行 JSON `{"should_reply": true/false, "reason": "..."}`。判词专门聚焦「说话对象、场合氛围（哀悼/争吵/敏感话题）、信息充分度、接话增量」，拿不准一律 NO；
  - **Replyer（主聊天模型）**：仅在 Planner 判 YES 后接收干净的触发提示与 Planner 接话线索生成正文；原有 `precheck` 发送前复核、发送门控合并窗口与节奏控制继续兜底。

### 2. 统一判词模型
- 新增配置 `judge_provider_id`（默认空字符串以保持开源去个人化；留空时自动继承已有的 `followup_judge_provider_id`，仍为空则回退当前会话模型）、`judge_timeout_seconds`（默认 20 秒）、`planner_context_items`（默认 14 条）；
- **主动回复 Planner 与续聊窗口判词共用同一个模型和超时配置**，共享官方 `ctx.llm_generate` 调用路径；调用失败/超时/解析失败一律 fail-silent 判 NO。

### 3. 砍掉的东西（配置从 129 个精简到 **75 个**，`main.py` 从 5009 行减至 ~3540 行）
- **删除文件/目录**：`local_gate.py`（本地小模型二筛）、`vision/`（独立视觉预观察模块）、`decision/policy.py`（概率加权策略引擎），以及对应的 Jev 测试文件；
- **删除的配置项（54 个）**：`model`、`jev_provider_url`、`jev_max_state_chars`、`jev_max_total_chars`、`state_as_text`、`api_key`、`decision_backend`、`decision_provider_id`、`decision_policy`；11 个问题模板 `judge_questions` 及全部概率阈值（`mentioned_threshold`、`reply_value_threshold`、`risk_threshold`、`directed_elsewhere_threshold`、`has_reply_hook` 阈值等）；冲动/弱点名/重复惩罚参数；向量与重排预筛（`embedding_*`、`rerank_*`、`prefilter_enabled`）；`local_gate_*`；`vision_*` 独立预观察参数；`send_gate_jev_*`（发送窗口完整性改由本地 ONNX 节奏模型判断，零模型消耗）；
- **WebUI 面板同步精简**：删除「本地二筛（local_gate）」面板；判断模型面板改为「**统一判词模型（LLM Planner / 续聊判词共用）**」（可选模型、超时与上下文条数，实时显示今日 Planner 判词统计）；漏斗改为「候选池筛除 → 本地预过滤拦截 → 进入 LLM Planner 判词 → Planner 放行」。**移除了 `decision-test` 付费测试按钮与接口**。

### 4. 验证
- 真实样本离线/在线对比测试：在 93 条过去 7 天真实群聊样本（含多模态图片）上，Kimi K3.2 Flash Planner 成功拦下了 Jev 放行的悼亡插嘴、退群刷屏、跨人摸头、命令机器人刷屏等失礼案例，同时捞回了 Jev 误拦的开放问题与好梗图（单样本评测成本仅约 ¥0.058）；
- 全量 pytest 281 项测试全部通过（退出码 0），ruff 通过。改造前完整代码与配置已备份至本地 `archive` 目录。

## 0.14.13

- 提示词分寸调整：主动回复目标说明从命令式的“你要回的是…”改为“主动回复候选（接不接由你结合心情与对方态度判断）”；移除“对方明确要求解释/办事就照常完整回应”的无条件服务表述，尊重模型对无理或越界请求的拒绝权（温和日常互动逻辑不变）。

## 0.14.12 (2026-12-28)

修复 `v0.14.11` 续聊目标对齐字段在 `FollowUpManager._safe_judge` 被过滤掉的遗漏：`_safe_judge` 原先只透传 `should_reply` 和 `reason`，导致判别模型指定的 `target_message_id` 未到达 `select_followup_target`（退化为纯兜底启发式；文字梗大多能对上，但纯图片目标可能偏离）。本版在 `_safe_judge` 返回字典中补齐 `target_message_id` 透传，并补充「模型指定目标与启发式兜底故意不同」的端到端防回归测试确保不被兜底掩盖。

## 0.14.11 (2026-12-27)

修复续聊跟进「判 A 回 B」目标错位 bug：此前第 1 段判别（Kimi）只输出 `should_reply` 与 `reason`，而续聊投递代码 `FollowUpManager` 直接把批次 `kept` 中**第一条非 `at_one` 的消息**硬设为 `target_record`——经常出现判别理由在接某位真人的梗、提示词「形式说明」却写「你要回的是（同批第一条或某 [Bot] 账号）的那条消息」的自相矛盾，全靠第 2 段主模型自行纠偏才偶尔回对。

### 改动
1. **第 1 段判词直接指定目标消息 ID**：`build_judge_prompts` 要求判 `true` 时同时返回 `target_message_id`（即【本次新消息】行内 `#` 后的消息 ID，明确禁止填【此前背景】旧消息 ID 或无关的 `[Bot]` 附和）；`parse_judge_decision` 解析并清洗该字段（兼容 `#前缀` 与空值缺省）。
2. **目标选择与校验 `select_followup_target`**：
   - 优先采纳判别给出的 `target_message_id`，但**必须在本次批次 `kept` 中真实存在**（拒绝幻觉 ID / 旧背景 ID）；
   - 模型未给出或 ID 无效时走确定性兜底打分：显著扣分明确 `at_one`/`at_many` 给别人发言的内容和 `[Bot]` 账号杂音，奖励命中判别理由中的引用短语（如“没关”“开了”）、机器人上句核心词以及明确指向本机器人的消息；同分取较新一条。
3. **可观测性对齐**：续聊投递日志改为 `target=<mid> sender=<昵称>(<QQ>)` 一并输出；账本 `followup` 记录新增 `judge_target_message_id` 字段，便于复盘目标来源。

## 0.14.10 (2026-12-27)

合并转发阅读服务迁移兼容：`forward_reader` 已整合进 `astrbot_plugin_better_qq_chat` v0.5.0 套件。`_get_forward_reader_service` 改为**先查新宿主 `acceleratoryue/astrbot_plugin_better_qq_chat` 的 `forward-reader` 服务，未命中再回退查独立旧插件 `forward_reader`**（均 `timeout=0` 零等待）——因此旧插件下线、切换先后顺序均不会导致服务调用断档，独立 `forward_reader` 未合并前也完全向后兼容。

# Changelog

## 0.14.9 (2026-12-27)
打通官方插件 `astrbot_plugin_forward_reader`（合并转发阅读器，通过 AstrBot 官方 `context.service` 调用），让主动门控、续聊判别与主动回复看懂合并转发。

### 改动
- `_record` 新增零网络开销的本地元数据 `has_forward` / `forward_ids`；
- 新增 `_get_forward_reader_service`（使用官方 `context.service.require("acceleratoryue/astrbot_plugin_forward_reader", "forward-reader", timeout=0)` 零等待获取，未安装或重载窗口期安静返回 `None` 回退原逻辑，无跨版本兜底）；
- `on_group_message` 记录消息后：若消息顶层含 `Forward` 组件，调用 `summarize_event` 将 `[非文本消息]` 等占位替换/补入合并转发摘要——**主动门控本地粗筛、Jev 判别、候选池合并与续聊判别 Kimi 立即能读到转发包内话题**（不会再去自动忽略合并转发）；
- `_commit_active_dispatch` / `_dispatch_prompt`：当主动回复目标引用的原消息含合并转发（或非纯文本块）时，通过 `expand_event` 获取完整展开文本附加到【目标消息引用的原消息】区块中，配合 0.14.8 的引用锚定让星澜准确回应被引用的转发包。

### 兼容与测试
- 完全可选依赖：未安装 `forward_reader` 时零报错、行为与 0.14.8 一致；不修改 `other_bot_ids`、退避或冷却参数。
- 新增 mock 官方服务注册/缺失/非转发跳过三类单元测试，全量测试通过（确认退出码为 0），ruff 通过。

## 0.14.8 (2026-12-27)
修复主动回复触发消息带「引用」时，模型看不到被引用原文和图片、转而评论后面刚插入的表情包的问题。

### 线上案例与根因
案例：群友先发送一张 MC 皮肤图（09:40:10），随后引用该图发「来个肥鱼评价一下」（09:40:16），插件因「肥鱼」触发主动回复（09:40:26），最终模型生成期间群里又插入了两张墨镜表情包（09:40:24/26），模型回复成评论墨镜表情（「墨镜一戴挺拽，摘下来舌头就露馅了」）而非评价 MC 皮肤。日志显示该轮 `image_count=2`（只有后合并进来的图）。
根因有三：
1. `_flatten` 把引用压成 `[引用消息]` 文本，`_dispatch_prompt` 只写 `目标内容`，未展开被引用原消息的作者与原文；
2. `record["image_urls"]` 与 `send_gate` 的图片收集只取触发消息**自身携带**的 `Image` 组件——QQ「引用+文字」消息自身不带图片段，被引用图根本没进 `req.image_urls`；
3. 模型生成期间新插入的表情包进入上下文/合并队列，模型只看到新图就去评论了新图。

### 修复
- 新增 `_resolve_quoted_record`：通过 `record["reply_to"]`（或文本里的引用 ID）优先在会话缓冲 `buffer` 中解析被引用原消息（作者、原文、`image_local_paths`/`image_urls`），未命中时用平台只读 `get_msg` 限时 3 秒拉取兜底（非模型调用、无计费）；
- `_commit_active_dispatch` 派发前预解析存到 `record["_quoted_info"]`，`_dispatch_prompt` 拼出显式区块【目标消息引用的原消息——本次要求你回应/评价的核心对象】（作者、原消息内容、附图提示）并加锚定提醒（核心对象是被引用的原消息及其原图，不是之后插入的表情包/新图）；
- 新增高优先级 `on_llm_request` 钩子 `on_proactive_quoted_images`（priority=999999，先于 `send_gate` 的图片合并）：仅对主动回复请求，把被引用原消息里的本地图片经 Pillow 压缩转 base64 放到 `req.image_urls` **最前面**（HTTP/URL 直传），并在 prompt 顶部注明最前面 N 张为【引用图1】…【引用图K】；非主动请求不受影响。

### 测试
新增缓冲引用解析与 `_dispatch_prompt` 引用区块测试、钩子挂载验证（本地被引用图排首位转为 data URI、后来的表情图保留在后且顺序不乱、非主动事件图片不变）。全量测试通过（确认退出码为 0），ruff 通过。

## 0.14.7 (2026-12-27)
第 1 段续聊判别接入**多模态看图**（不再靠时间间隔盲猜图片是否相关），并落地复验总结的三处规则与解析微调。

### 1. 判别模型直接读图（核心改动）
- **背景**：纯文本阶段模型看不到图片内容，只能靠「距上句间隔多久、是不是同人发的」猜图——复验发现导致多人刷图被当成「单人延时图」误放，或真正接梗的表情包被保守判 NO。作者决定把读图放在轻量的第 1 段做（不带第 2 段的群人设、20 条历史、10 条记忆与工具 schema，单判输入小），比盲目放行第 2 段带全量上下文更省更准。
- **实现**：
  - 消息记录新增 `image_local_paths`（优先取本地图片缓存文件路径），窗口缓存 `item` 携带 `image_urls`；
  - `followup.py` 新增 `prepare_judge_images`：本地图片用 Pillow 压缩（最长边 1024、JPEG quality 80）转 **`data:image/jpeg;base64,...`**（不依赖 provider 服务器访问本机路径，也避免大图撑 token）；远程 `http(s)` 图片直接以 URL 传入；
  - 文本中对应的 `[图片]` 原位替换为 **`【图片N】`** 编号，与传给 `ctx.llm_generate(..., image_urls=...)` 的第 N 张图严格一一对应；单批最多附 **4 张图**（每条消息最多看前 3 张），未附上的显示 `[图片(未附图)]` 防止模型误以为看到了；
  - 图片编码用 `asyncio.to_thread` 在线程执行不阻塞事件循环；台账 `followup` 新增 `image_count` 记录本批附了几张图；
  - 无图片批次 `image_urls=None` 走纯文本，**不产生任何图片视觉 token 开销**。

### 2. 复验得出的三处规则与解析微调
- **`[Bot]` 与真人待遇分开**：明确 `[Bot]` 的图、捧场感叹、同义翻梗从严（不套用真人宽松放行，除非有明确新观点/真问题否则判 false），直接压住复验中把 Bot 的秒发图/捧场感叹误放的案例；
- **补回「不强制 @/引用」正向锚点 + 元评论边界**：明确「即使没有 @ 或引用，只要内容、语气或图片明显在接机器人的话/话题就可判 true」，并区分「对机器人观点的反驳/调侃（可接）」与「对措辞口气的赏析点评（元评论）」；
- **输出格式约束与解析兼容**：system 末尾加硬性约束「严禁替机器人编写回复台词、严禁输出任何解释文字，只输出 JSON 对象」；`parse_judge_decision` 对以「不回复/不回/不接/不插话/保持沉默」开头的中文自然拒绝（如「不回复。这条标了回别人…」）识别为明确判 NO（`skip_natural_decline`，不再记成 `unparseable_fail_silent` 混淆统计）；而对未包 JSON 的回复台词仍坚持 fail-silent 不执行（保守防乱发），台账记 `unparseable` 便于区分。

### 测试
新增本地图压缩 base64 与 `【图片1】` 编号替换测试、自然拒绝与台词区分测试、prompt 新规则与去个人化断言、以及 mock `llm_generate` 验证 `image_urls` 正确传入且 `image_count` 落台账测试；全量测试通过（确认退出码为 0），ruff 通过。未改动名单、退避或冷却配置。

## 0.14.6 (2026-12-27)
紧急修复 `at_others` 字段类型误读（int 被当列表迭代）导致含 @ 他人的窗口批次抛 `TypeError` 并静默漏判的问题。

### 线上证据（作者要求复验续聊窗口时发现）
昨晚至今 `astrbot.log` 中出现 **87 次** `续聊窗口 judge ... reason=judge_error:TypeError`（16 时起至今），但 JSONL 台账中 `followup_judge_error` 记录为 **0 条**。根因：
- 线上 `_presence` 字典里 `at_others` 是 **int 计数**（`len(at_others)`），QQ 列表键名是 `at_other_ids`；
- `0.14.3` 在 `format_batch_lines` 写入了 `for x in pres.get('at_others') or []:`——当窗口内任一消息 `@` 别人使 `at_others >= 1` 时直接抛 `TypeError: 'int' object is not iterable`；
- 该异常发生在 `_followup_judge` 的台账 `try` 块**之前**，冒泡到外层 `_safe_judge` 被吞为 `judge_error:TypeError` 当 NO 返回——**这批窗口根本没调用模型、没写台账就被误判为不接话**，而 `at_others=0` 的批次才正常。旧测试因 mock 的 `at_others` 误写成列表而未能暴露。

### 修复
- `format_batch_lines` 优先读取列表键 `at_other_ids`（`at_others` 仅在它是列表/元组/集合时才兼容读取，绝不迭代 int）；对象判断同时保留 `kind` 兜底；
- `_followup_judge` 把批次/背景格式化与 `build_judge_prompts` 一并纳入写错误台账的 `try` 保护：以后任何输入构造异常都会写 `followup_judge_error`（`stage: format`）并打 WARNING 日志，不再出现「日志报错但台账失明」。

### 测试
修正原 mock 的 `at_others` 类型，并新增使用 AstrBot 真 `At` 组件调用真实 `_presence` 的集成测试（断言 `at_others` 为 int 时不抛错且正确标 `[回别人]`）。全量测试通过（确认退出码为 0），ruff 通过。

## 0.14.5 (2026-12-26)
紧急修复 0.14.4 引入的「自预占冷却自锁」导致主动回复全部无法触发的问题。

### 问题根因（线上证据：0.14.4 上线后 18:02–19:00 主动回复 0 次）
- 主动候选在送 Jev 判定**之前**会先把 `cooldown_until` 预占为 `now + cooldown_seconds`（判否再回滚）；
- 0.14.4 在 `_send_gate_active_judge`（延迟 Jev 返回后）直接判断 `cooldown_until > now`，**把本候选自己预占的冷却误判成了外部续聊刷新的冷却**，导致所有走延迟判定的 `act=True` 主动回复 100% 被拦下；
- 同时 0.14.4 在命中该判断时特意跳过了 `_restore_active_candidate_cooldown`（不回滚预占），于是每次候选的预占冷却永不释放，下一次候选又把截止时间推到新的 `now + cooldown_seconds`，形成**自我无限续杯的永久冷却锁**；
- 附带问题：冷却期间本就被 `act=False` 拒绝的低分候选理由也被加前缀改写成 `unified_cooldown(local_gate_low(...))`，污染了台账原因。

### 修复
- 通过对比 `cooldown_until` 与本候选预留标记 `payload["cooldown_reserved_until"]` 区分内外：只有 `cur > now` 且 `abs(cur - reserved) > 1e-6`（或预留标记缺失）时才认定是**外部续聊/窗口推后的冷却**并拦截；
- 本候选自己预占的冷却（`cur == reserved`）**正常放行 `act=True` 派发**；
- 拦截分支统一调用宿主原有 `_restore_active_candidate_cooldown(event)`——其内部原生保护逻辑（`current != reserved` 时不回滚、只标记 restored）会自动保留外部推后的冷却，而自己预占被拒时会正常回滚释放预占并清理 pending，不会再自锁；
- 正常 `act=False` 拒绝理由保持原文，不再加 `unified_cooldown` 前缀。

### 测试
新增延迟判定分支级回归测试三件套：自己预占冷却下 `act=True` 必须正常进入 `_commit_active_dispatch` 并成功派发；外部冷却推后（与 reserved 不同）下拦截且保留外部冷却值不回滚；`act=False` 理由不被改写且预占正常回滚。全量测试通过（确认退出码为 0），ruff 通过。

## 0.14.4 (2026-12-26)
续聊与主动回复统一冷却（防滚雪球），最大续聊链轮数默认收敛为 3。

### 背景（频率复盘与作者反馈）
逐日频率统计显示：续聊上线叠加后，Bot「主动门控 + 续聊」自发频率由约 4.15 次/小时升至 10.83 次/小时。根因在于：
1. 主动门控的 `cooldown_seconds`（默认/本机 360 秒）只在主动候选派发时写入，续聊发出既不刷新冷却也不占冷却，导致续聊和主动判定各走各的节奏；
2. 一轮 3 层退避加模型耗时往往超过 6 分钟，原冷却在窗口还没关时就已经到期——窗口一结束主动判定立刻接着触发，形成「主动回复 → 续聊 3 轮 → 再主动回复 → 再续 3 轮」的无限滚雪球；
3. 延迟判定路径（`_send_gate_active_judge`）在 Jev 返回后直接提交主动派发，未二次检查已被续聊推后的冷却。

### 改动
- **最大连续续聊轮数默认改为 3**：`_conf_schema.json` 默认值由 4 改为 3，`FollowUpManager.max_rounds()` 兜底默认同步为 3（本机配置由用户指定改为 3）；
- **主动/续聊共用统一冷却 `state["cooldown_until"]`**（与主动门控 `on_group_message` 入口检查的同一个字段）：
  - 滚动续聊期间（`open_window`、`followup_sent`、`followup_late_recovered`、宿主 `on_after_message_sent` 收到 `fu_token` 及 `chain_limit` 事件）持续把冷却截止顺延到 `now + cooldown_seconds`——续链全程主动门控不再半路插入；
  - **窗口收尾关闭时**（`close_window` 且非 `shutdown`，涵盖**达到 3 轮上限结束**与**三档窗口均未触发续聊结束**的 `window_finished`）**把 `cooldown_until` 重置为 `now + cooldown_seconds`**，即从结束时刻重新起算一个完整冷却周期，并写 INFO 日志 `续聊窗口结束，重置主动/续聊统一冷却`，杜绝窗口刚关就触发主动判定；
- **延迟判定防穿透**：`_send_gate_active_judge` 在 Jev 判定返回后、提交主动派发前重新检查 `_in_cooldown`——若续聊已刷新冷却，记 `reason="unified_cooldown(...)"` 拒绝主动派发，且**不回退覆盖续聊已推后的冷却**。

### 测试
新增统一冷却单测：覆盖开窗顺延、续聊中途旧冷却将到期时继续顺延、窗口收尾重置为完整周期（而非残留少量秒数）、`shutdown` 不额外刷冷却、管理器默认最大轮数为 3 及 schema 默认值断言。全量测试通过（确认退出码为 0），ruff 通过。

## 0.14.3 (2026-12-26)
修复判别模型把「群友引用/回复其它 Bot」误当成回应本机器人的问题：显式给出本机 QQ 号并扩大 `[回别人]` 精确标注范围。

### 线上案例（作者截图反馈）
某窗口中，群友 Fenger 发 `[引用:3974638094]@3974638094尾巴一摸就翘起来了`（QQ `3974638094` 是另一只 Bot 的号，本机器人是 `3909610392`，两者同为 `39` 开头的十位号），紧接着该 Bot 标 `[Bot]` 回复「不客气咩，被摸尾巴是酥酥的」。由于：
1. prompt 只写了机器人昵称、没给本机 QQ 号，模型无从核对长数字；
2. `[回别人]` 标签此前只标在裸 `at_one` 上，「引用别人 + @ 同一人」（`quote_same`）的行首没有任何指向标签；
导致判别模型误判为「Fenger 引用本机器人回应并道谢」而放行。

### 修复
- **明确本机身份**：`_last_self_id` 随群消息实时记录本机 QQ，传给 `build_judge_prompts`：system 开头新增【本机身份】明确写出本机 QQ 号、强调只有 `@/引用` 该号码才是对本机器人说话，`user_prompt` 上句标题也带 `本机 QQ：...`（默认参数为空时不写死任何 QQ，保持仓库去个人化）；
- **扩大 `[回别人]` 精确识别**：`format_batch_lines` 新增 `self_qq` 参数，优先用 `presence` 中的 `at_others`、`quoted_id`、`quoted_other`、`kind`（`quote_same`/`quote_bare`/`quote_mixed`/`at_many` 等）并结合内容里的 `At:`/`@QQ`/`引用:QQ` 识别指向对象——凡未指向本机（`[回我]`）而明确指向他人/其它 Bot QQ 的消息，行首都标 **`[回别人]`**；内容里 @ 或引用本机 QQ 的即使 `presence` 缺标也会标 `[回我]`；
- **澄清 `[Bot]` 语义防误读**：prompt 输入说明明确写清 `[Bot]` 只表示「说话者本人是其它 AI 机器人」，不代表它在回复本机器人，并举通用情形（群友对某 `[Bot]` 道谢、该 `[Bot]` 回「不客气」是群友与那个 Bot 的双向互动，不能因动作词相同就误当接自己的话）判 false。

### 测试
新增复刻该截图场景的回归测试（断言 Fenger 行带 `[回别人]` 不带 `[回我]`、`[Bot]` 行标记正确、本机 QQ 入 prompt、默认无本机 QQ 硬编码）及 `@本机QQ` 识别测试；全量测试通过（确认退出码为 0），ruff 通过。未改动任何配置与名单。

## 0.14.2 (2026-12-26)
WebUI 重新排版为「运行状态吸顶常驻 + 选项卡分界面 + 长日志默认折叠」，避免翻过长日志才能找到其它功能。

### 改动
- **运行状态吸顶常驻栏**（新增 `#live-strip`）：滚动或切换任何选项卡时都固定在顶部，显示门控模式、续聊开关徽章、当前活跃窗口数、续聊判别模型、主动判断后端与最近刷新时间；
- **选项卡分界面导航**（`switchTab` 切换，互不混排）：
  1. `链路总览`（`tab-panel-overview`）：6 张核心指标卡与链路漏斗；
  2. `续聊窗口`（`tab-panel-followup`）：续聊实时窗口列表、统计与续聊参数设置；
  3. `门控与模型`（`tab-panel-gate`）：本地二筛、候选池与主动判断模型（Jev）；
  4. `日志与导出`（`tab-panel-logs`）：最近 Trace 记录、Trace 详情与导出 JSON。
- **长日志默认折叠**：「历史续聊判定记录」（`#fu-hist-fold`）和「最近 Trace 记录」（`#traces-fold`）默认 `<details>` 折叠收起，summary 上实时显示符合筛选的总条数；点击展开时自动加载一次最新数据；
- **按需自动刷新**：10 秒自动刷新只刷总览概览，以及「当前所在选项卡且对应 `<details>` 处于展开状态」的日志；切走选项卡或折叠日志时后台不再请求或重排表格；手动「刷新」仍会刷新全部；
- 初始化时显式调用一次 `switchTab` 同步 `hidden` 与按钮高亮状态，兼容 bfcache 恢复。所有原有元素 ID、后端路由、参数设置表单和本地配置均未改变。

### 测试
新增选项卡与默认折叠结构断言及选项卡切换冒烟断言；全量测试通过（显式确认退出码为 0），ruff 通过。

## 0.14.1 (2026-12-26)
取消续聊判别对 `other_bot_ids` 的物理过滤改为完整信息流 + `[Bot]` 标签，消除「互刷现场只剩孤图」的信息失真。

### 原因（复测误放分析发现）
v0.14.0 复测中，部分「名单内 Bot 互刷现场夹杂一张孤图」的场景被模型一致误放：因为名单内 Bot 的发言被物理剔除，模型只看到一张孤立的「合理延时图」，看不到背后全是其它 Bot 在评论刷屏，因此一刀切物理过滤反而导致判断信息失真。

### 改动
- 续聊窗口缓存与第 1 段判别输入**不再剔除 `other_bot_ids` 名单内的账号消息**（`FollowUpManager` 内部过滤与宿主传参同步取消），改给这类消息打上 `is_other_bot` 标记，在行首渲染为 **`[Bot]`**（若同时回复别人则叠加 `[Bot][回别人]`）；
- **不变项**：`other_bot_ids` 名单内容完全只读不改；名单内 Bot 的消息仍**不触发窗口让位关窗**；主门控（`other_bot_ids` 决定是否屏蔽其它 Bot 参与门控决策等原有逻辑）完全不受影响；本 Bot 自身消息与 `followup_ignore_uids` 仍物理剔除；
- 第 1 段 `system_prompt` 标记说明加入 `[Bot]` 含义，并在判 `false` 第 1 条补充：一段里若主要是多个标注 `[Bot]` 的账号在互相评论、接梗或刷屏，即便夹杂个别未标 `[Bot]` 的孤图或短句也属 Bot 互刷现场判 false；
- WebUI「续聊退避窗口」面板的名单提示文案同步更新为「完整信息流 `[Bot]` 标注」并显示累计标注入流条数（`bot_messages_tagged`）；
- 仓库默认配置不变（`followup_judge_provider_id` schema 默认仍为 `""` 跟随当前主聊模型，保持去个人化）。

### 测试
更新名单内 Bot 入流与让位行为测试、非名单账号不受限与动态名单测试；新增 `[Bot]` / `[Bot][回别人]` 渲染与 prompt 去个人化断言。全量测试通过（显式确认退出码为 0），ruff 通过。

## 0.14.0 (2026-12-26)
基于人工盲测校准（精确触发源前情 + 完整消息流对照）重构第 1 段续聊判别语义与输入事实：「粗筛守门、放行给第 2 段决定」。

### 背景（人工盲测发现的三个结构性问题）
作者独立填写 32 道经 `trace_id`/`target_id` 精确溯源触发的校准题后，与模型输出对比发现：
1. **两段式定位偏差**：现行 prompt 要求「拿不准、可回可不回时默认判 false」，把第 1 段当成了终审判官；而人工判断里大量「可接可沉默」的玩笑互动与需看图再定的图是希望放行给第 2 段主模型（有 `keep_silent` 兜底）自行决断的；
2. **时序与图文配对事实缺失**：模型能看到每行绝对时间但看不到机器人上句的时间戳，算不出「+0.5s 秒发图物理上不可能在回应我」，也判断不了「图与某人文字时间接近故图配那条文字」；
3. **上下文断链**：跨档判 NO 后清空 `buffer` 丢掉前档上下文；裸 @ 别人（`at_one`）被物理剔除导致后续孤图/接话失去指代源头（如孤图前 4 秒同一人在问别人「大蛇什么时候出」，删掉后图就看起来像回应机器人）。

### 改动
- **新 `system_prompt`（第 1 段粗筛守门员）**：明确 `should_reply=true` 语义为「放行给第 2 段决定（第 2 段能看图、可 `keep_silent`）」，`false` 为明确拦截；规则按人工对照归纳的闸门：
  - 判 false：别人互引/互 @ 链、发话者连续独白补充自己的话；换词附和（“你说得对+复述”）、元评论赏析、设定接龙、群体喊话互刷、状态报错；话题偏转或只问别人的封闭事务；图片距上句不足约 2 秒（如 `+0.5s`）或图文配对绑定他人无关文字；
  - 判 true（放行）：针对机器人的真实反驳/新观点；顺机器人的梗开玩笑互动（非附和）；同人合理延时单独发来的图（放行第 2 段看图）；涉及机器人自身的提问或开放有趣的问题；
- **输入事实**：`format_batch_lines(..., bot_ts=...)` 每行加 `上句后+X.Xs` 相对秒数；新增 `clean_quote_tags` 清理 `[quote]` 外壳；`build_judge_prompts` 新增上句时间、`trigger_*` 前情触发源、`background_text` 跨档背景区；
- **跨档不断档**：判 NO 的批次保留进 `session["bg_msgs"]`（上限 24 条）作为下一档背景区（续聊成功后清空重置），管理器通过签名检查兼容旧 3 参 `judge_fn`；
- **裸 @ 别人改软标注**：`at_one` 不再物理剔除出 `buffer`，改为以 `at_other` 标记保留并在行首标 `[回别人]`，帮助模型看清指代链（名单 `other_bot_ids`、`followup_ignore_uids` 仍严格物理剔除）；
- 宿主 `on_after_message_sent` 为普通回复填充 `_lookup_followup_trigger_info`（优先找近期 @/引用本机器人的源消息）传入窗口 `trigger_info`；`other_bot_ids`、退避参数与第 2 段回复规则未改动。

### 测试
新增相对秒数/触发源/背景拼参测试、管理器跨档 `bg_msgs` 累积与 `at_other` 保留测试；更新旧 prompt 关键词断言。全量测试通过（显式确认退出码为 0），ruff 通过。

## 0.13.8 (2026-12-26)
WebUI 新增「历史续聊判定记录」表，并补存批次内容摘要便于回看。

### 原因
续聊第 1 段判别结果写入 JSONL 台账（`decisions_*.jsonl` 中 `reason` 为 `followup_judge_yes/no/error`），不写 SQLite `trace.db`；此前 WebUI 的「最近 Trace 记录」只读 SQLite，续聊面板也只显示计数和实时在途窗口，导致在 WebUI 上看不到任何历史续聊判别记录。

### 改动
- 新增只读路由 `webui/followup-history`（GET，第 10 个 WebUI 路由）与纯函数 `build_followup_history`：直接读取 `decisions_*.jsonl` 的 `followup_judge` 记录（子串预筛 `must_contain`，只解析匹配行，毫秒级返回），支持 `window`（默认 `7d`，另支持 `1h`/`24h`）、`verdict`（`yes`/`no`/`error`）、`group`、`limit` 筛选，按时间倒序；老记录缺失 `time` 文本字段时自动用 `ts` 格式化兜底；
- 续聊面板新增「历史续聊判定记录」表（位于实时窗口下方、参数设置上方）：显示时间、群、结论徽章（判 YES / 判 NO / 异常）、批次条数、机器人上句与批次新消息摘要、模型判别理由及判别模型简称；支持筛选与「查询历史」按钮，纳入页面手动刷新和 10 秒自动刷新；
- `_followup_judge` 今后写入台账时新增 `bot_text_preview`（机器人上一句话截断 120 字）与 `batch_preview`（批次前 3 行摘要截断 240 字，与台账原有记录群消息正文的口径一致）；早期未存摘要的记录显示「（早期记录未存批次摘要）」但仍展示模型判别理由与时间；
- 在最近 Trace 面板提示中注明续聊历史记录所在位置。

### 测试与兼容
- 新增 `build_followup_history` 过滤/窗口/时间兜底测试、批次摘要落盘断言与前端 mock 渲染冒烟断言；路由数断言更新为 10；全量测试通过（确认退出码为 0），ruff 通过；
- 只读接口，不触发模型调用，不改任何配置或名单。

## 0.13.7 (2026-12-26)
续聊判别「防互刷」规则新增对「元评论」的重点拦截。

### 背景与特征
Bot 还有一种显著的回话风格叫**元评论**：不对事情或问题本身作答，而是站在旁边对刚才那句话、措辞或语气发表带一点理解但完全没有推进对话效果的分析与评论。只读分析本地群聊记录后，提炼出其中典型的几类句式：
- 措辞口气点评循环：摘出半句加引号点评「这话说得挺硬气 / 挺有自知之明 / 太轻巧了」，对方再回一句评价措辞（实测这种两句来回会让对话原地打转）；
- 解释翻译腔：「潜台词是…」「翻译一下就是…」「说白了就是…」把上一句换个说法重讲一遍；
- 换喻总结腔：「X 约等于 / 相当于 Y」把普通描述抽象换算成一句俏皮总结；
- 抽象赏析与打分评级腔：「画风分裂 / 反差就出来了 / 太有画面感 / 太真实了 / 综合评级… / XX 值拉满」，以及对梗本身的元话题点评（像相声/双簧）。

### 改动
- 第 1 段 `system_prompt` 的拦截区标题更新为「防 Bot 互刷、车轱辘话与元评论」，新增第 `f)` 条元评论规则（明确列出上述句式信号，判 `false`，不顺着它继续评论上一句）；
- 正向放行锚点同步微调为「真正推进对话的回应」（对事情本身的回答、真实提问、具体新经历/事实、非点评非复读的新观点），保持原有人味接话 4 条规则不变；
- 不改动 `other_bot_ids`、退避参数、第 2 段回复 prompt 或任何本地配置。

### 测试
补充元评论关键词存在性与去个人化断言；全量测试通过（确认退出码为 0），ruff 通过。

## 0.13.6 (2026-12-26)
在续聊判别层面收紧「防 Bot 互刷/车轱辘话」要点，应对 Bot 名单更新不及时的问题（不改 `other_bot_ids`、不硬编码昵称）。

### 特征依据（只读本地记录分析，零模型调用）
分析本机群聊记录 `journal.jsonl` 中 **1,296 段「≥2 个不同 Bot 交替互答 ≥6 轮且无真人插话」的片段**（其中 12,757 条互刷消息 vs 回真人回复对照）：互刷相邻两轮的字面 2 字 gram 重合度均值达 **0.211**（回真人为 0.130，高出约 62%），并高频出现以下五类可观察特征：
1. **换主语复读/翻花样**：照搬上一句只换称呼、或对同一比喻反复加一层夸张说法，没有新信息；
2. **设定接龙与互捧**：围绕虚构的规章/协议/合同/委员会/认证头衔/盖章罚款不断加设定、立规矩，或写括号舞台旁白（如「（没接话，安安静静坐着）」）；
3. **互相引用/@ 的接力对话流**：多人在互相引用互相回话，即使夹了一句看似对本机器人说的，整体仍是别人在互相聊；
4. **排比解释/术语接龙**：对同一个字/标点写一串含义排比、轮流堆专业术语造句等已完成一轮的表演；
5. **非对话噪音**：`运行状态`/`运行中`、`[onebot]`、模型名自报、`429/500`/`Error code` 报错切换文本、纯图片表情刷屏。

### 改动
- 第 1 段判别的 `system_prompt` **原封不动保留原 4 条人味接话规则**，追加「防 Bot 互刷与车轱辘话（重点拦截）」5 条规则，并明确给出可判 true 的正向锚点（`[回我]` 标记回应、真实提问追问、具体生活/事实信息、非复读的新观点）。全部通用表述，不含任何具体昵称或 QQ 号；
- `format_batch_lines` 对 `presence` 中 `at_bot` 或 `quoted_bot` 为真的消息在内容前加 **`[回我]`** 标记，帮助判别模型区分「明确回本机器人」与「群友互相接话」（第 2 段回复 prompt、退避参数、名单配置均未改动）。

### 测试
新增判别规则存在性/去个人化测试与 `[回我]` 标记条件测试；全量测试通过（确认退出码为 0），ruff 通过。

## 0.13.5 (2026-12-26)
修复测试套件中一处基于墙钟 sleep 猜测的时序竞态（功能代码与 v0.13.4 一致）。

- `test_late_reply_after_timeout_recovers_chain_and_no_double_count` 与 `test_late_token_not_resurrected_after_direct_bot_cancel` 原先使用固定 `sleep(0.06)` 猜测超时任务完成时点，在全量测试高负载下偶发提前读取状态失败；现改为基于 `asyncio.Queue`/`wait_for` 的事件驱动同步，严格等到 `_late_attempts` 已登记且 `pending` 清空后再断言，零墙钟猜测。
- 补齐 WebUI 在插件刚重载、懒加载管理器尚未实例化时的兜底 `bot_filter` 显示（直接读取当前 `other_bot_ids` 数量，不再短暂显示 0），并让名单读取兼容 `tuple`/`set` 可迭代类型；
- 运行时核心功能与 `v0.13.4`（续聊窗口严格继承 `other_bot_ids`）一致；直接发布 `0.13.5` 取代 `v0.13.4` 的版本标识，不改写已推送的历史 tag。

## 0.13.4 (2026-12-26)
续聊退避窗口内部强制继承 `other_bot_ids` 过滤，严格不动用户名单。

### 说明与修复
- **继承 `other_bot_ids`**：`FollowUpManager` 内部直接读取插件现有 `other_bot_ids`（每次实时读取，名单更新立即生效，**只读不写回，绝不修改 `other_bot_ids` 内容**）。名单内账号的消息既不进入续聊缓存参与判别，也不会因为 bot 发送了 @/唤醒消息而触发 `direct_bot` 关窗（修复了原先 `is_direct` 判断先于过滤执行导致名单内 bot 也会取消窗口的问题）；
- **未列入名单的账号零特殊处理**：没有加进 `other_bot_ids` 的账号（包括质检通过允许互动的 Bot）一律按普通群友处理，正常进入续聊缓存参与判别，不新增任何外部名单或昵称黑名单；
- **可见性**：WebUI 续聊面板新增一行状态说明，显示当前继承的 `other_bot_ids` 数量与本进程窗口内拦截的 Bot 消息条数。

### 测试
新增「未传 excluded 也内部过滤 other_bot_ids」「名单内账号 @ 不取消窗口」「未列名单账号照常进缓存与判别」「名单热更新生效且不写回配置」测试；全量测试通过，ruff 通过。

## 0.13.3 (2026-12-26)
修复续聊退避窗口「超时后回复才慢吞吞发出」导致的漏记与断链。

### 背景
实测一笔判 YES 的续聊因看图工具调用 + 主聊模型报错走 fallback 链，用时 103 秒才实际发出（超过本地配置的 `followup_reply_timeout_seconds=60`）。超时后状态机清空了 `pending` 等待句柄并推进下一档，导致这条后来真实发出去的消息既不记入 `followup_sent`，也不触发新退避链。

### 改动
- `FollowUpManager` 新增超时投递的短期登记 `_late_attempts`（带 TTL 与 32 条上限的有界字典）：当 `wait_for` 超时但对应 `fu_token` 的 `after_message_sent` 随后到达时，一次性补记 `followup_sent`（重复回调同一 token 不会重复计数），并保留该轮应有的 `chain_depth` 与原链起点重开新退避链；
- **防打断保护**：若超时后用户已经 @/引用/唤醒机器人让位（或静默时段/插件停用/关窗取消），会清理该群的待补记 token，晚到的旧回复不会重新拉起窗口插话；若期间已有更新的投递正在等待发出，不抢占新投递，仅更新最新发言基线并计数；
- 新增 `followup_late_recovered` 事件并以 INFO 写入日志，便于观察超时补记；建议将 `followup_reply_timeout_seconds` 保持在默认 **120 秒** 以覆盖看图工具/模型回退链场景（本机运行配置已同步恢复为 120）；
- 判别 prompt 与接话规则未做任何收紧改动。

### 测试
新增超时后晚到恢复重开链、重复 token 去重、让位后禁止晚到复活两组测试；全量测试通过，ruff 通过。

## 0.13.2 (2026-12-26)
页面标题统一为「消息门控」。

- 更新 `metadata.yaml` `views` 标题、`.astrbot-plugin/i18n` 页面标题与 `webui.title` 词条，以及页面 `<title>` 和顶部 `<h1>` 标题为「消息门控」。

## 0.13.1 (2026-12-26)
WebUI 对齐 AstrBot 4.30+ 插件页面新规范，并修复原因栏几乎全是 `candidate_waiting` 的问题。

### 原因栏修复（bug）
- **原因**：deferred 主动候选进入 send_gate 时先写了一条 `reason=candidate_waiting` 的占位 trace；后续 Jev 判完或判不回时，`_send_gate_active_judge` 只 `update_trace` 更新了 `action`/`score` 两列并追加时间线事件，**漏更新了存放在 `extra_json` 里的 `reason`**。详情时间线里有真实原因，但列表读 `traces.reason` 就全是 `candidate_waiting`（属实现漏写，非设计如此）；
- **写入端修复**：判回/判不回的 `update_trace` 均带上 `reason`；被取消（外层预算超时取消）或异常的候选在重新抛出/返回前也会写入终态 `reason`（`candidate_cancelled` / `candidate_error:*`）并记录 `decision` 事件，不再永久挂在 `candidate_waiting`；
- **历史数据读取端兼容**：`TraceStore.list_traces` 对仍为占位的行批量从 `events` 表最后一次终态事件回填真实 `reason`/`action`（纯只读、不改库），所以升级后历史已存在的 `candidate_waiting` 行也会立刻显示真实原因；超过 180 秒仍无终态的历史行归为 `candidate_aborted`（前端显示「判定中断（未回写结果）」），仅 3 分钟内的真实在途候选保留 `candidate_waiting`（显示「候选等待判定中…」）。顺带修复了按 `local_gate` 等关键字筛选列表筛不到 deferred 判定的问题。

### 4.30+ 页面规范对齐
- `metadata.yaml` 新增官方 `views:` 声明（`ViewSpec` 严格模型校验通过：`name: attention-gate`、`target: plugin_page`、`title`、`description`、`icon: views/attention-gate/icon.svg`、`version: 1`、`actions: []`），宿主列表现在能显示中文标题「关注门控」、说明与 SVG 图标（之前没有声明，显示原始目录名 `attention-gate`）；
- 新增 `.astrbot-plugin/i18n/zh-CN.json` 与 `en-US.json`（包含 `metadata.display_name`、`views.attention-gate.title` 与 `webui.*` 文案），符合 4.30 `_load_plugin_i18n` 目录与文件规范；
- 前端对齐 4.30 bridge SDK：优先使用 `window.AstrBotPluginView`（官方首选名，`AstrBotPluginPage` 为兼容别名）；使用官方 `onContext` 订阅实时响应宿主 `isDark` 主题与 `locale` 变化，配合 `data-i18n` + `api.t` 实现中英文界面文案切换；导出改用官方 `api.download` 桥接（由宿主顶层窗口带鉴权下载，绕开沙箱 iframe 下载限制，失败自动回退 Blob）；保留 `<script src="/api/plugin/page/bridge-sdk.js">` 标准标签（由宿主 `process_plugin_page_html` 自动改写并注入 `asset_token`）。

### 测试与兼容
- 新增真实 SQLite 回填测试（含历史占位回填、超时不回填归 aborted、在途保留、写入端终态回填）与 `ViewSpec`/i18n 文件规范测试；全量测试通过，ruff 通过；
- 兼容 AstrBot `>=4.30,<5`；无默认配置个人化新增。

## 0.13.0 (2026-12-25)
WebUI 面板升级到当前完整判定链路（候选池 → 预筛 → 本地二筛 → 判断模型 + 续聊退避窗口），告别只看旧 trace 的面板逻辑。

### 背景
原 WebUI（v0.10/v0.11）只展示 SQLite trace 的 reply/silence 与判断模型/导出面板：候选池 `pool_not_chosen`、多数预筛拦截不在 trace 里导致总览失真，也没有本地二筛、候选池和续聊退避窗口的实时状态与配置入口。

### 新增与改动
- **后端**（`observability/web_api.py`）：新增 `webui/overview`（GET）与 `webui/settings`（POST）两个路由（共 9 个路由）；`overview` 汇总 `decisions_*.jsonl` 真实漏斗（池筛除 / 预筛拦截 / local_gate enforce 跳过与 would_skip / Jev 判定与回复率 / 续聊 yes-no-error）、`candidate_pool_*.jsonl` 窗口与多候选/覆盖统计、本地二筛模型文件状态与训练元信息、续聊窗口实时会话与运行计数、聊天模型 Provider 列表与题数；`traces` 新增 `keyword` 原因关键字过滤；`decision-test` 响应附带费用提示字段；
- **白名单安全写入**：`settings` 只接受续聊、本地二筛、候选池的白名单参数；遇到任何未知字段、越界数值或无效聊天模型 Provider ID 整批拒绝、不写部分配置；保存调用 `save_config_async` / `save_config` 落盘；
- **续聊状态快照**：`FollowUpManager` 新增只读 `snapshot()` 与运行计数（开窗/判 YES/NO/失败/空段跳过/实际续聊发出/@ 让位关闭）及当前段起止时间，不改变任何调度逻辑；
- **Trace 详情增强**：`_record_decision_trace` 的 `extra` 新增 `local_gate` 字段，详情时间线可直接看到本地二筛打分；
- **前端重写**（`views/attention-gate/index.html`）：改为「漏斗卡片与比例条 + 续聊退避窗口（实时活跃会话倒计时/状态 + 参数编辑）+ 本地二筛 / 候选池双面板 + 判断模型面板 + 最近 Trace（支持关键字筛选）+ 详情与导出」；保留 AstrBot bridge SDK 与深浅色主题，全部用 `textContent` 渲染防 XSS，不引入外部 CDN；10 秒自动刷新可选且不会覆盖正在编辑的未保存输入；**「测试连接」标注「1 次调用，可能计费」并加确认弹窗，取消时绝不发起调用**；
- **测试**：新增后端 `test_web_api_overview.py` 与前端 `test_webui_page.py`（DOM ID 一致性、Node 语法检查、Node 模拟 DOM 下用真实结构的假数据完整跑一遍初始化与渲染，无网络无模型调用）。

### 兼容与隐私
- 兼容 AstrBot `>=4.30,<5`（页面依赖 AstrBot bridge SDK 与 `register_web_api`）；默认配置不含本机模型或人格硬编码；全程离线测试，未消耗任何模型 API 额度。

## 0.12.5 (2026-12-25)
默认配置去个人化（不写死任何本地部署的 Provider ID），并明确 AstrBot 4.30+ 各子版本的兼容性声明。

### 改动
- **默认配置去个人化**：`followup_judge_provider_id` 默认值由本机示例模型改为空字符串 ``（留空时自动跟随当前会话的主聊模型 `context.get_current_chat_provider_id`），并加入通用聊天模型选择器 `_special: "select_provider"`；清理 README 与 schema hint 中写死本机模型名的示例；仓库其它默认项（`bot_names`、`persona`、`interest_groups`、`other_bot_ids`、`group_topic_schemes` 等）核对为通用值，不含人格或群号硬编码。本机已自定义的 Provider 配置不受升级影响；
- **兼容性声明完善**：明确当前 0.12.x 面向 **AstrBot `>=4.30,<5`**、不支持 `<=4.29`（需用 `v0.10.1`）；细分 `4.30.0–4.30.3`（基础门控可用，`context.service` 插件间服务降级跳过，续聊原生唤醒不支持时 fail-silent）、`4.30.4`（支持插件间服务）与 `>=4.30.5`（支持 `_special` 选择器，推荐完整环境）的行为边界；
- **文档修正**：更新 README 兼容性表、`metadata.yaml` 说明，修正文档里过时的「插件配置不支持判断模型下拉选择」与旧版本范围表述。

### 测试
新增默认去个人化与空 provider 回退测试，全量测试通过，ruff 通过。

## 0.12.4 (2026-12-25)
续聊判别超时默认放宽至 30 秒，并补齐续聊台账的 `time` 字段。

### 线上实测与修复
- v0.12.3 上线后真实流量验证：glm-5.3-flash 能准确区分「群友互相聊天」与「接机器人的话」（首次判别正确判 `false`）；窗口期间有人直接找机器人时 `direct_bot` 让位立即生效；
- 实测发现部分 glm-5.3-flash 请求 15 秒内未返回导致 `TimeoutError`（已按预期 fail-silent 未接话），将 `followup_judge_timeout_seconds` 默认从 `15` 调整为 `30` 秒；
- 修复 `_followup_judge` 写入 `decisions_*.jsonl` 的台账记录缺少 `time` 文本时间字段的问题；补充对应断言。

## 0.12.3 (2026-12-25)
新增续聊退避窗口（follow-up window）：主动回复后整合后续非@非引用消息，交给轻量聊天模型判别续聊价值并经原生 pipeline 回复。

### 背景
此前主动回复发出后有 360 秒冷却与密度上限，群友不带 @/引用 顺着接话时 97% 以上在到达 Jev 前被冷却或候选池吞掉；同时 Jev 不擅长判断「是否在接机器人的话」（continuation 通道受本地布尔条件限制近乎失效，非目标用户时 `is_continuation` 完全不被读取）。

### 改动
- 新增 `followup.py`：按群独立的退避缓存窗口状态机。机器人在群里实际发出回复后开启窗口，按 `followup_backoff_seconds`（默认 30/60/90 秒，互不重叠）逐段收集新消息并整合（保留时间与引用/@ 标记，附机器人上一句话）；空段跳过不调模型，判不接滑入下一档，全部不接关闭窗口；
- **两段式**：第 1 段用 `context.llm_generate` 调 `followup_judge_provider_id`（默认 `starryapi_glm/glm-5.3-flash`，关闭 fallback 链）做轻量判别（fail-silent：超时/异常/无法解析一律不接）；判值得接才进入第 2 段——用官方 `AgentWakeupEvent(source="plugin")` 走原生 AstrBot pipeline 生成并发送回复（人格、记忆、`keep_silent`、标签处理等原生生效），并在 `after_message_sent` 确认实际发出后重开新一轮退避链；
- **防循环与让位**：连续自动跟进受 `followup_max_chain_rounds`（默认 4）与 `followup_max_chain_seconds`（默认 900）封顶；窗口期间有人 @/引用/喊唤醒词立即取消窗口让位主线；窗口激活期间暂停旧 Jev 主动插话判定与候选池，`on_group_message` / `on_send_gate_group_message` 忽略 wakeup 事件；
- **开关与过滤**：`followup_after_main_reply`（默认 `true` 覆盖主线回复后的接话，可关掉仅限主动回复）；过滤现有 `other_bot_ids` 与可选 `followup_ignore_uids`（默认空，不改动 `other_bot_ids`），遵守 `followup_respect_quiet_hours`；`after_message_sent` 现也同步主线 LLM 回复到缓冲与 `last_bot_reply`；
- 判别过程记入 `_ledger`（`reason` 为 `followup_judge_yes/no/error`），不影响原有 `semantic:` 统计；
- 新增 19 个测试：退避解析、判别输出严格解析与 fail-silent、批次格式化、30/60/90 全退避关闭、空段跳过、判 YES 重开链、最大轮数与总时长封顶、@ 让位取消、屏蔽过滤、keep_silent/未发出续接下一档、静默时段、异常 fail-silent、宿主 LLM 调用与台账、原生唤醒事件构造、旧主动判定让位与 wakeup 忽略。

### 测试
377 个单元测试通过（新增 19 项），ruff 通过。

## 0.12.2 (2026-12-17)
新增调用判断模型前的本地二筛（local gate）：用本地逻辑回归先预测「值不值得送判断模型」，减少无效判定调用。

### 背景
判断模型按 token 或按次计费后，每天约 1,100 次判定里约 88% 最终都是静默。这些调用可以用调用前已有的本地信息先筛掉一部分；离线回测（12-10~12-16 数据，时间切分）保留约 85% 调用时可保住约 96–97% 的回复，即省约 15% 判定调用。

### 改动
- 新增 `local_gate.py`：特征提取、模型校验与纯 Python 逻辑回归推理；特征全部来自调用判断模型前已有的本地信息（预筛通道/分数、文本特征、本地语义信号、候选池分数/信号、空闲状态）；
- `_judge` 接入闸门，新增配置 `local_gate_mode`（`off` 默认 / `shadow` / `enforce`）、`local_gate_threshold`（默认 `0.04`）、`local_gate_model_path`（默认 `local_gate_model.json`，相对插件数据目录）：`shadow` 只打分并写入 `judge.local_gate`、不改变行为；`enforce` 预测分低于阈值时跳过判断模型调用并直接 `local_gate_low` 静默；模型缺失/损坏/特征不匹配时 fail-open，不阻断判定；
- 候选池 `pool_info` 增加 `score` / `signals` / `merged_count`，供闸门与日志使用（`judge.local_gate` 记录 `mode / score / threshold / would_skip`）；
- 新增 `tools/train_local_gate.py` 离线训练脚本（读 `decisions_*.jsonl` + `candidate_pool_*.jsonl`，输出模型 JSON 并打印 holdout 的 keep%/recall 曲线）；
- 新增 9 个测试：特征顺序与映射、预筛解析、模型校验、缺失/损坏模型 fail-open、shadow、enforce 跳过与放行。

### 测试
358 个单元测试通过（新增 9 项），ruff 通过。

## 0.12.1 (2026-12-17)
自定义或精简 `judge_questions` 时，缺失的问题按中性处理，避免把整条判定误杀成静默。

### 背景
`decide_semantic` / `decide_legacy` 在题表里没有 `is_good_moment` 时会把它当成 0 分参与「时机」软否决（severity=1.0）；用户如果把该题从 `judge_questions` 删掉（例如精简题数以降低决策模型 token 消耗），几乎所有消息都会被静默。人格与群话题两题都缺失时，也会被 `interest_low` 一刀切。

### 改动
- 未提问 `is_good_moment` 时跳过 moment 否决，不再按 0 分处理；
- `is_persona_fit` 与 `is_group_topic_fit` 都未提问时跳过 `interest_low` 否决；只缺其一仍按另一题判断，保持原语义；
- legacy 路径同步处理；默认 12 题配置下行为完全不变；
- 新增 5 个测试覆盖缺 moment、缺兴趣题、八题精简题表、legacy 等价性；顺手修正 `tests/test_decorate_order.py` 导入排序与 `tests/test_service.py` 的 E402（lint）。

### 测试
349 个单元测试通过（新增 5 项），ruff 通过。

## 0.12.0 (2026-12-17)

- 适配 AstrBot 4.30.5 官方插件间服务（`context.service`）：发布 `sendgate-control` 服务（`drop_buffered_message` / `stats`）并附带 `contract/sendgate-control/__init__.pyi` 类型存根；
- 挂载 `@requires_services` 协作组件探测 `context_aware`（`context-cleanup`）与 `inner_habitat`（`habitat-state`），`_use_target_only_prompt` 优先走官方服务并在旧环境兜底目录检查；
- `_conf_schema.json` 为 `decision_provider_id`、`embedding_provider_id`、`rerank_provider_id`、`vision_provider_id` 增加 AstrBot 4.30.5 `_special` 模型选择器。

## 0.11.9 (2026-12-15)
修正主动回复提及 hook 的执行顺序，确保连续引用统计看到 smart_reply_tag 处理后的最终消息链。

### 背景
`on_decorating_result` 按 priority 降序执行。原注释写“排在 smart_reply_tag(100000) 之后”，但 `apply_proactive_mention` 的 priority=110000 实际先于 100000 执行：`_track_mention_streak` 在 `smart_reply_tag` 把 `[quote]`/`[at]` 标签转成真实 `Reply`/`At` 之前统计，模型通过标签选择的引用不会被计入连续引用；同时本插件先插入 Reply/At 也会让 `smart_reply_tag` 的 `skip_if_reply_exists` 跳过其标签处理。

### 改动
- `apply_proactive_mention` priority 110000 → 95000，并修正 docstring；
- 新增 `tests/test_decorate_order.py` 锁定 90000 < 该 hook priority < 100000；
- 主动回复 quote/at/none 模式行为不变；auto 模式下由 smart_reply_tag 先处理标签，本插件随后统计/兜底插入。

### 测试
`python -m unittest discover -s tests -p "test_*.py"` 全量通过（原 341 项 + 排序回归 2 项）。

## 0.11.8 (2026-12-13)
新增按日日志保留期清理，避免插件数据目录无限增长。

### 背景
`decisions_*` / `candidate_pool_*` / `send_gate_dryrun_*` 三类日志按天追加写入，此前没有任何清理机制。实测两个多月累积到 143 MB、48 个文件，日均增长约 8–10 MB，长期会把插件数据目录撑大。而 SQLite trace 早就有 `trace_retention_days`，这三类文件却没有对应机制。

### 改动
- 新增 `log_retention_days`（默认 7 天，`0` 表示不清理）；
- 启动时强制清理一次，之后随决策日志写入顺带检查，每小时最多扫描一次；
- 只处理上述三类按日文件：文件名里解析不出日期的一律跳过，模型目录、SQLite、配置等其它文件完全不碰；
- 被占用或无权限删除的文件保留到下次再试，不影响主流程。

### 测试
341 个单元测试通过（新增 8 项：过期删除、当天边界、保留期 0 关闭、无关文件与非法日期跳过、目录不存在、插件层强制/自动节流），ruff 通过。

## 0.11.7 (2026-12-09)
文档更新，无功能改动。

- README 新增「实测效果」章节：整理真实部署在 2026-12-04 至 12-09 的观察数据，包括判定次数与接话率变化、引用/@ 分布演变、上游拒绝次数归零、合并图片修复效果，以及用 `candidate_pool_mode=shadow` 自行验证的方法。

## 0.11.6 (2026-12-09)
新增候选池（突发消息排序），修复 Jev 输入预算、合并图片丢失与判定时延叠加。

### 候选池
同一时间窗里多条消息同时到达时，旧逻辑是「先到先得占住冷却、其余静默丢弃」，好句子可能因为晚到 2 秒就再也没机会。候选池把它们放进同一个窗口，本地零成本打分后只放行一条：

- `candidate_pool_mode`：`off` / `shadow`（只记录）/ `enforce`（只放行 top1），默认 `off`；
- `candidate_pool_groups`：限定生效群，留空=全部群；
- 打分只用零模型调用信号：关键词、冲动钩子、被点名、引用形态、长度、图片；
- **同发送者合并**（`candidate_pool_merge_seconds`，默认 6 秒）：「前半句」「后半句」合并成一个候选再评分，避免半句话互相竞争；
- **覆盖护栏**（`candidate_pool_override_margin`，默认 0.5）：分差不到阈值且无强信号时保留先到那条，避免同分噪声来回翻；
- 结算异常与等待超时都只放行先到消息，绝不让多条一起冲进预筛与模型调用。

### Jev 输入预算
- 上游限额是 `state + questions` 的**合计**（实测合计约 7.3k 字符通过、7.6k 起被拒），而此前只按 state 计预算、且裁剪只在带图片时执行；预算改为合计口径（`jev_max_total_chars`，默认 6000）并扣除问题体积；
- 裁剪顺序按保护级别重排：先压人格/画像 → 截断单条超长 → 删最早上下文 → 最后才动目标正文；
- 仍返回 422 时压缩到 3000 再重试一次。

### 判定时延
- 单次判定的视觉、Jev、422 重试共享同一个 deadline：视觉最多占剩余预算 40%，Jev 只用剩余时间，预算耗尽直接返回 `budget_exhausted`，不再各拿一份完整超时。

### 修复
- **合并进来的图片被静默丢弃**：`_image_sources()` 用 `str(component.type) != "Image"` 判断图片，而 AstrBot 的 `type` 是 `ComponentType` 枚举，`str()` 得到 `ComponentType.Image`，导致 follower 图片全部丢失、模型只能靠文字猜。改为取枚举 `.value` 比较。
- 候选池 `pool_id` 打通池记录、决策日志与 trace，可还原「池选了谁 → 实际进 Jev 的是谁 → 最终发没发」。

### 灰测结果（12-05 → 12-09，全量群聊 enforce）
| 指标 | 12-05 | 12-09 |
| --- | --- | --- |
| 判定→回复率 | 10.0% | 14.7% |
| `directed_elsewhere` 否决占比 | 65% | 14% |
| 多候选窗口占比 | 37.6% | 26.6% |
| 每窗口平均合并条目 | 0 | 257/天 |

期间 0 次 422、0 次预算耗尽、0 次插件异常。

### 测试
333 个单元测试通过，ruff 通过。新增覆盖：候选池选择与护栏、同发送者合并、结算异常与超时回退、预算共享与耗尽、裁剪顺序、图片合并。

## 0.11.5 (2026-12-05)
引用的三种形态分开判断：引用+@同一人、引用+@他人、裸引用。

### 背景
QQ 的引用默认附带 @，所以「引用 + @」不是单一形态：
- 引用某人且只 @ 同一个人：带**弱指定**意味，指向但不强；
- 引用某人却 @ 别人、或同时 @ 了被引用者和其他人：多半是在发问或组织讨论；
- 引用某人但没 @：没人会无故去掉 QQ 默认的 @，所以这种裸引用通常只是引一段消息做泛回复或讨论，不具指定性。

三者都不该被规则跳过，但送进 Jev 的事实必须能区分，否则语义层拿到的信息是扁的。

### 变化
- `_presence()` 细分为 `quote_same`（弱指定）/ `quote_mixed`（发问或讨论）/ `quote_bare`（泛回复），并记录被引用者 ID、@ 他人数量、`weak_directed`。
- 新增 `_presence_view()`：把形态转成给 Jev 的事实（`kind`、`at_other_count`、`weak_directed`、`quoted_is_sender`）和一句定性提示。
- `is_directed_elsewhere` 默认判据补上弱指定与裸引用的说明：弱指定不算「只对某人」，裸引用不算指向。
- 仅 `at_one` 仍由规则跳过，三种引用形态全部进入判断。

### 实测分布（两天，5 个群，按 @ 数量近似）
| 形态 | 条数 | 占比 |
| --- | --- | --- |
| 引用 + @ 单人 | 1761 | 63.9% |
| 裸引用 | 991 | 36.0% |
| 引用 + @ 多人／他人 | 6 | 0.2% |

`quote_mixed` 占比很小，但它是「发问或讨论」的唯一信号，保留区分成本可以忽略。

### 测试
- 293 个单元测试通过，ruff 通过。
- 新增：三种引用形态分类、弱指定标记、混合形态不弱指定、state 提示词分支。

## 0.11.4 (2026-12-05)
不再把「指向别人」一概跳过：拆成裸 @ 单人 / 裸 @ 多人 / 引用三类，只跳过第一种。

### 背景
QQ 的引用默认会顺带 @，所以「引用 + @」和「裸 @」不是一回事，单 @ 与多 @ 也不是一回事：
- 裸 @ 单人：多数是单方面交流或通知，属噪声；
- 裸 @ 多人：可能是发起话题或组织讨论，值得判；
- 引用别人（带不带 @）：是在接某句具体的话，属对话。

旧规则对三者一律跳过，等于让死规则替 Jev 决定了「在跟别人说话」这件事；而 `directed_elsewhere` 本来就是 Jev 的内置判据，近 5 天是 Jev 否决原因第一名（1451 次）。

### 判断入口
- 新增 `_presence()`：把消息归类为 `direct_bot` / `quote` / `at_many` / `at_one` / `none`；类名带 `quote` 的优先于 @，因为引用本身已点明对象。
- 新增 `_should_skip_presence()`：只有 `at_one` 且 `skip_single_at_messages=true` 时跳过；其余进 Jev。
- `skip_directed_messages` 保留为总开关，关掉后所有带标记的消息都进判断。
- 新增配置 `skip_single_at_messages`（默认 `true`）。

### 判定输入
- state 新增 `presence`：`kind`、`at_other_count`、`quoted_other` 和一句定性提示，让 Jev 看得见「单 @ / 多 @ / 引用」的区别。
- `is_directed_elsewhere` 的默认判据改写：单 @ 无引用、一问一答或通知才算只对某人；多 @ 组讨论、引用接话都算对群聊。

### 测试
- 291 个单元测试通过，ruff 通过。
- 新增：七种形态分类、引用压过 @、@ 计数、只跳单 @、总开关与单 @ 开关、state 事实注入。

## 0.11.3 (2026-12-04)
主动回复不再强制引用：`proactive_reply_mode` 默认改为 `auto`，形式交回模型自己判断。

### 背景
实测日志里引用远多于 @：121 条回复中 41 条是被强制引用，纯 @ 一条也没有。原因是「强制引用 + 人格文案把 @ 条件写窄 + 引用不带 @ + 历史全是引用」叠加。

### 主动回复
- `proactive_reply_mode` 默认改为 `auto`：不再由插件插入消息段，也不再设置强制引用 extra。
- `auto` 只注入事实（目标发言人、目标消息 ID、目标之后有几条别人插话）和判断顺序（被刷过去 → 引用；找人/催人/点名 → @；刚说完接着聊 → 什么都不加），由模型的 `[quote]` / `[at]` 标签决定。
- 锁定模式 `quote` / `at` / `none` 保留；锁定引用时才设置 `attention_quote_target`，否则会被下游强制引用。
- 目标消息 ID 改用独立 extra `attention_proactive_target` 记账，不再与「强制引用」耦合。
- 连续多条引用且无人插话时注入一次「这条可以不加引用」，半小时后自动失效。

### 与 smart_reply_tag 的配合
- 主动回复提示词按模式分流：auto 放开标签，锁定形式时才禁用对应标签。
- 下游默认提示词改为判定顺序 + 引用/艾特分工，`[at]` 不再被劝退。
- 工具发送路径的 `[at]` 改为解析真实 mention，解析失败退回当前发言人。

## 0.11.2 (2026-12-04)
主动回复不再强制引用，改为可选 `none` / `at` / `quote`；修复 ONNX 校验在事件循环上阻塞的并发问题。

### 主动回复
- 新增 `proactive_reply_mode`（默认 `quote`）：`none` 直接发普通消息；`at` @ 目标发言者；`quote` 引用目标消息。
- 旧字段 `quote_target_enabled` 保留为回退：仅在 `proactive_reply_mode` 缺失时生效。
- 三种方式都在发送前由插件插入消息段，模型不需要输出 `[quote]` / `[at]` 标签；主动回复提示词会按当前方式给出对应说明。

### 并发
- ONNX 模型校验不再在事件循环上做阻塞网络 I/O：新增 `OnnxRhythm._model_valid_async()`，完整性检查仍走本地 stat，需要访问上游时才 `asyncio.to_thread` 调用 `_model_valid()`。
- `_ensure_ready()` 与 `score()` 全部改为 await 异步校验，与 `_download_all()` 的线程化做法一致；自定义模型目录不做上游校验，直接跳过网络。

### 测试
- 新增主动回复提及方式测试：引用 / @ / 不加 / 缺失 extra / 旧字段回退。
- 新增 ONNX 并发测试：校验必须离开事件循环线程、模型不完整时不发起网络、自定义目录跳过上游校验、`score()` 与 `_ensure_ready()` 均 await 异步校验。

## 0.11.1 (2026-12-04)
修复插件 WebUI 后端的日志实现，改用 AstrBot 官方 logger。

### 维护
- `observability/web_api.py` 不再使用 Python 内置 `logging` 模块，改为 `from astrbot.api import logger`，全部 `_LOGGER` 调用替换为 `logger`。
- 行为不变：trace 读取、导出、判断模型状态/保存/测试接口与返回结构均保持原样。
- 新增回归测试，校验后端只使用 `astrbot.api` 的 logger，源码中不再出现 `import logging` / `logging.getLogger`。

## 0.11.0 (2026-12-04)
新增 AstrBot 判断模型支持：可直接使用 AstrBot「提供商 → 判断模型」里配置的 Provider，也可继续使用插件自己的 Jev 服务。

### 判断模型
- 新增 `decision_backend`：`auto`（默认）/ `astrbot` / `legacy`。`auto` 有可用 AstrBot 判断模型时优先使用，未配置或调用失败时回退到 `jev_provider_url` 的 Jev 服务；`astrbot` 只使用 AstrBot 判断模型，失败直接 pass（静默）；`legacy` 保持原有行为。
- 新增 `decision_provider_id`：AstrBot 判断模型 Provider ID；留空使用 AstrBot 当前默认判断模型。
- 插件问题（`noul` / `score` / `choice`）与 AstrBot 的 `DecisionBooleanQuestion` / `DecisionScoreQuestion` / `DecisionChoiceQuestion` 互转，答案再转回现有 `answers` 结构；主动判定、完整性判断、revalidate 等调用点无需改动。
- `state_as_text` 同样作用于判断模型：`true` 发送 JSON 文本，`false` 发送结构化对象。
- `system_one_decision` Provider 采用连接复用：读取其 endpoint / model / key / proxy / custom headers 发送插件原生 SystemOne 请求，兼容不返回 `confidence` 的 Jev 类服务；其它判断 Provider 走 `DecisionService` 类型化问答。
- 启动日志打印判断后端与 AstrBot 里已启用的判断模型 ID，便于填写 `decision_provider_id`。
- 插件 WebUI 新增「判断模型」面板：选择判断后端与 AstrBot 判断模型 Provider、保存配置、测试连接（`webui/decision` / `webui/decision-test`），保存后立即生效，无需重载插件。
- README 补充 `system_one_decision` / `openai_decision` 的 `api_base` 拼接规则，具体以所用服务商文档和适配器行为为准。
- 新增单测：问题/答案转换、后端选择、`auto` 回退、`astrbot` fail closed、schema 字段。

## 0.10.2 (2026-12-04)
适配 AstrBot 4.30 的 follow-up steering，修复私聊连发消息不再合并、每条消息各回一条的问题。

### 兼容性（重要）
- **AstrBot 4.30 及以上必须使用 0.10.2**。0.10.1 的私聊 follow-up 拦截按 4.29 及以下的 capture 语义编写，在 4.30+ 上会把私聊追加消息全部挡在 steering 之外，表现为连发消息逐条回复、私聊防抖失效。
- **AstrBot 4.29 及以下请使用 0.10.1**。0.10.2 只在门控窗口未释放时拦截；4.29 的运行中 capture 会被框架原生吞并，不再有 0.10.1 的“交回门控”保护。
- 元数据版本约束：0.10.1 为 `astrbot_version >=4.29,<4.30`；0.10.2 为 `>=4.30,<5`。

### 私聊 follow-up
- AstrBot 4.30 把原生 follow-up 从「runner capture 并入运行轮次」重写为「runtime steering：打断当前生成并在同一轮重新请求模型」，`try_capture_follow_up` 也随之改为 `(event, turn)` 两参签名；旧保护会把所有私聊追加消息都拦下，导致消息只能排队成第二轮、逐条回复。
- 保护改为**按发送门控窗口判定**：只有在门控还有未释放的 root 窗口、需要把消息合并进同一个请求时才拦截；root 释放、模型开始生成后放行框架 steering，追加消息合并进当前轮次，只回一条。
- 新增 `SendGateObserver.has_pending_window()` 判定未释放窗口；包装函数兼容 4.30 的 `(event, turn)` 调用并透传参数。
- 安装包装时同时注册动态谓词；插件热重载只更新谓词，不重复套娃。
- 新增回归测试：窗口内打标/窗口外放行、谓词热更新、两参 capture 调用、窗口释放与过期。

## 0.10.1 (2026-12-03)
> ⚠️ **兼容性（2026-12-04 补记）**：本版的私聊 follow-up 拦截仅适用于 **AstrBot < 4.30**。AstrBot 4.30 起原生 follow-up 改为 runtime steering（`try_capture_follow_up(event, turn)`），本版会把私聊追加消息全部挡在 steering 之外，导致连发消息逐条回复、私聊防抖失效；**4.30+ 请使用 0.10.2 的新逻辑**（门控窗口内拦截、窗口外放行 steering）。

修复私聊消息被 AstrBot 原生 follow-up capture 抢在发送门控之前消费的问题。

### 私聊门控
- 新增 `send_gate_block_native_followup_private`（默认 `true`）：私聊且 `send_gate_enforce_private=true` 时，在 `OnWaitingLLMRequestEvent` 之前给消息打标，并幂等包装 AstrBot 的 `try_capture_follow_up`，令其返回 `None`，让消息重新进入发送门控。
- `gate_mode=shadow` 或私聊门控关闭时不拦截，保持框架默认行为。
- 无标记的事件完全走原 capture 逻辑，不影响其它插件和群聊并发生态。
- 新增回归测试覆盖标记条件、包装幂等性、配置开关和插件消息处理器。

## 0.10.0 (2026-11-29)
统一运行模式与语义判定，新增发送前复核、SQLite trace/只读 WebUI 与可选图片视觉。

### 判定
- 新增 `decision_policy`：`balanced`（默认）/ `legacy`（完整保留 v0.9.4 硬门，回滚用）。
- balanced 下硬门只剩风险（`is_risky` 达到 `risk_threshold`）和明确终止语（`decision_explicit_stop_hard=true` 时，覆盖“别说了/不用回了/到此为止/闭嘴/不聊了”等）。
- `is_answer_seeking`、`is_complete_turn`、`has_reply_hook`、`is_good_moment`、`is_directed_elsewhere`、`interest_low` 改为软否决/分值，不再单独一票否决；点名、冲动、延续、新价值可覆盖软否决。
- 未说完（`is_complete_turn` 低于阈值且无点名/延续）返回 `wait`，等后续消息再判断，不再永久静默。
- 提问救援：未解决 + 回复价值达到 `question_reply_value_threshold`（新增，默认 1.35）+ 人格/群话题/冲动/点名至少一项时可以回复；旧版被 `answer_seeking` 硬门误杀的问题不再必然漏掉。
- 新增本地语义信号 `already_answered`、`conversation_closed`、`others_talking`、`repetition`、`new_value_hint`（不调用额外模型），用于软否决、救援与重复保护。
- 判定结果统一为 `DecisionResult`，输出 action / score / confidence / hard_vetoes / soft_vetoes（name、severity、overridden_by）/ positive_signals，写入 `decisions_*.jsonl` 与 trace。
- 用历史 `decisions_*.jsonl` 回放校准：人格、钩子、时机不再做普适加分（否则回复量约从 7% 升到 20% 以上），只用于问题救援和软否决覆盖。
- `legacy` 策略保留旧的硬门判定与旧阈值语义，供回滚和回放使用。

### 发送前复核
- 新增 `on_decorating_result(priority=90000)`：在引用类插件处理之后、真正发送之前复核；对本插件释放/派发的回复生效（经真实发送窗口释放，或主动回复直接派发）。
- 目标被撤回：默认 `precheck_recall_policy=reaction_allowed`，有 Reply 引用时去掉引用后继续发送、无引用则原样发送，允许对撤回做反应；`drop` 丢弃、`keep` 保留原样；去掉引用后没有内容则取消。
- 他人已答：默认 `precheck_answered_policy=allow_if_value`，补充/附和/纠错/情绪反应可发；只有回复正文与他人答案相似度达到 `precheck_duplicate_threshold`（默认 0.62），或不超过 12 字且相似度 ≥0.45 的极短重复才丢弃。
- 明确终止语：默认 `precheck_closed_policy=drop`。
- 生成期间出现新消息：记录 `new_messages(n)` 和 `revalidate_recorded`，第一版不额外阻塞，保留二次重判接口。
- 同一主动目标已发送过：丢弃，防止重复回复。
- 复核结果写 trace `precheck` 事件，拦截写 `cancel` 事件；撤回通过 recall_cancel 兼容的 `drop_buffered_message` 通知获取。

### 模式与迁移
- 新增 `gate_mode`：`auto`（默认）/ `off` / `shadow` / `enforce`，统一替代旧 `dry_run` / `send_gate_dry_run` 的语义。
- `off`：不判断、不拦截，消息事件保持原有流转；不写 cooldown/dispatch。
- `shadow`：完整执行判定并写 `decisions_*.jsonl` 与 SQLite trace，但不进入发送窗口、不 stop、不修改 `ProviderRequest`、不 `request_llm`、不写 cooldown/dispatch；台账与日志用 `would_action` 标记；主动判定本身仍按 `active_reply_settle_seconds` 聚合同一轮消息（与 v0.9.4 观察模式一致）。
- `enforce`：真实拦截、等待、合并、发送前复核与发送。
- `gate_mode=auto` 按旧字段迁移：`enable=false` → `off`；`dry_run=true` → `shadow`；`send_gate_enable=true` 且 `send_gate_dry_run=true` → `shadow`；否则 `enforce`。`enable=true` 时首次群聊判断会把迁移结果写入 `decisions_*.jsonl`（`kind=config_migrated`）。
- `dry_run` / `send_gate_dry_run` 仅迁移用；`send_gate_enforce` 不再作为开关；`send_gate_enable` 仍决定是否启用统一发送窗口；`enable=false` 仍关闭主动判定层。
- 版本升到 0.10.0，`metadata.yaml` 同步；建议首轮 `gate_mode=shadow` 观察 2–3 天再切 `enforce`；`decision_policy=legacy` 可恢复旧硬门，v0.9.4 tag 保留用于回滚。
- 不依赖 `astrbot_plugin_debounce`，不与其共享目录；同一群只保留一个回复闸门。

### 追踪与 WebUI
- 新增 `trace_enable`（默认 true）、`trace_retention_days`（默认 3）、`trace_store_content`（默认 false）。
- 数据文件 `<插件数据目录>/trace.db`，SQLite WAL；`traces` + `events` 两张表；写入走后台队列批量提交，不阻塞事件循环；读取用短连接；启动时按保留天数自动清理。
- 默认不存聊天正文，只存 `content_hash`（sha256 前 16 位）/ `content_len`；开启 `trace_store_content` 后保存截断 500 字；图片 URL 去掉 query 参数。
- 阶段事件：`decision`、`shadow`、`release`、`precheck`、`cancel`、`send`（trace 行 `kind=decision`，按链路实际发生写入）。
- 新增只读 WebUI：`views/attention-gate/index.html`，通过 AstrBot 官方 bridge SDK 打开；提供概览、近 1 小时/24 小时/7 天统计、最近判定列表、trace 时间线、脱敏 JSON 导出。
- 新增 5 条只读 GET 路由，注册为 `/<插件名>/webui/status|stats|traces|trace|export`。
- 不引入独立 Web 服务，不使用外部 CDN；页面与接口只读，不含写操作、SSE 或实时推送。

### 图片视觉
- 新增 `vision_enable`（默认 false）、`vision_provider_id`、`vision_timeout_seconds`（8）、`vision_max_images`（2）、`vision_cache_seconds`（300）、`vision_fail_policy`（neutral/skip）、`vision_min_text_chars`（8）、`vision_max_summary_chars`（600）。
- 开启后，目标消息的图片在 Jev 判定前调用 AstrBot 已注册的多模态 Provider 生成有界摘要，注入 Jev state 的 `image_observations`（source / summary / visible_text / relevance / confidence / cache）。
- 原 `ProviderRequest.image_urls` 不变，图片仍交给主模型；视觉只补充判定信息，不改变图片处理链路。
- 只缓存摘要不缓存原图（LRU，默认 300 秒）；单实例并发上限 2；超时/异常/空响应按 neutral 降级（或按 skip 跳过剩余图片），不写 trace、不产生硬否决、不拖垮判定窗口。
- 未开启或 Provider 不可用时行为与 v0.9.4 一致；目前只观察目标消息图片，引用消息/最近消息等来源尚未接入；不做图片生成或编辑。

### 测试
- 新增 `tests/test_decision_policy.py`：balanced 硬门/软否决/覆盖、wait、提问救援、本地语义信号、legacy 回滚、模式迁移、判定结果结构与 trace 集成。
- 新增 `tests/test_precheck.py`：撤回去引用、已答允许/重复丢弃、结束丢弃/保留、新消息只记录、相似度上报。
- 新增 `tests/test_trace_store.py`：建表/WAL、读写与事件顺序、统计与窗口、启动清理、默认脱敏与开正文截断、异常与关闭降级。
- 新增 `tests/test_web_api.py`：5 条路由注册、status/stats/traces/trace/export 载荷、参数边界、导出脱敏、真实 store 联动。
- 新增 `tests/test_vision.py`：开关与热更新、摘要与相关性启发式、缓存命中/过期、图片数量截断与去重、超时/异常/空响应降级、neutral/skip 策略、并发与自定义提示词。
- 既有发送窗口、晚到 root、取消/超时冷却回滚、revalidate、ONNX 模型来源等用例保留。

## 0.9.4 (2026-11-28)
修复晚到 root 的门控失效、取消路径冷却泄漏，并移除旧 debounce 依赖与个人化默认值。

### 发送门控
- root 晚于窗口进入 `on_llm_request` 时，用 root token/ticket 恢复 lane，不再走无管理的直接放行。
- 主动候选缺少 root 票据、决策器缺失或决策失败时 fail closed，停止请求并回滚预占冷却。
- 主动候选获得 `send_gate_late_decision_grace_seconds` 决策宽限，不再用 0.01 秒超时取消 Jev。
- 任务取消（`CancelledError`）、超时、拒绝、重复拦截、提交失败都会恢复进入候选前的冷却值。
- 只有真正的主动候选才触发冷却回滚；普通聊天、follow-up 等非候选事件不会再把群冷却清零。
- 新增候选待处理超时：请求长时间未进入 LLM hook 时恢复预占冷却，避免群被静默锁住。
- 所有 lane 关闭都校验归属，旧请求不会误删同一用户的新 root。
- 主动候选在 `request_llm` 前确定主聊天模型，避免延迟决策落到 functional provider。
- 非 local agent runner 下自动退回非延迟判断，并记录一次原因。
- 主动回复 dispatch 改为先完成可能失败的 provider/prompt 步骤，再写入 cooldown/dispatches。
- 普通聊天 root 晚到时恢复 lane 并合并缓冲，不重复等待完整窗口。

### Jev
- `jev_timeout_seconds` 默认从 25 秒改为 8 秒，小于发送窗口 20 秒。
- 发送窗口内的 Jev 请求按剩余时间进一步收紧，避免被外层超时在最后时刻取消。
- Jev 重试受同一 deadline 约束，避免重试拖过窗口。

### ONNX 模型来源
- 新增 ModelScope 自动下载：`advent259141/astrbot_debouncer_small` 与 `advent259141/astrbot_debouncer_normal`。
- 新增 `send_gate_onnx_auto_download` 与 `send_gate_onnx_download_timeout_seconds`。
- 删除 `astrbot_plugin_debounce` 目录回退；插件不再读取其它插件的数据目录。
- 模型缺失时后台下载/加载，期间降级为纯时间窗口；README 补充来源、文件清单和离线部署方式。
- 下载校验读取 ModelScope 当前文件元数据中的大小与 SHA256，不写死上游版本；支持损坏文件自动重下。
- 临时文件唯一化并支持插件重载取消。
- `api_key` 标记为 `secret`；README 补充借鉴来源、模型许可、预筛与日志数据说明。

### 规范化
- 默认人格、兴趣词、群话题、示例群号全部改为中性空配置，不再内置作者个人设定。
- Jev 默认地址/模型改为通用 TypeSafe 默认值，TokenRhythm/NeoHorse 仍可通过配置使用。
- 修复 User-Agent 版本残留、文件头“只做群聊”、机器人发言名硬编码。
- 配置 schema 移除精确数量断言，新增晚到/取消/ONNX 来源回归测试。
- 移除过期的第三方 context_aware 补丁文件。

## 0.9.3 (2026-11-28)
安装依赖自动化，并整理发布配置。

### 安装
- 新增 `requirements.txt`，AstrBot 安装/加载插件时自动安装 ONNX 运行依赖。
- 依赖包含 `onnxruntime`、`transformers`、`numpy`。
- README 补充自动安装说明和模型目录位置。

## 0.9.2 (2026-11-27)

### 修复重复回复
- 同一发送者的主动/跟进候选若落在已有 root 窗口内，直接 stop。
- 避免群消息已并入 root 后又作为第二个主动请求发出。

### 文档
- README 重写为当前功能说明；历史变更统一保留在 CHANGELOG。

## 0.9.1 (2026-11-27)

### 诊断
- 发送门控释放后记录 send_gate handoff；若后续插件 stop，可据此定位。
- 模型返回后记录 send_gate model response 与空回复状态。

## 0.9.0 (2026-11-27)

### 共享决策窗口
- 主动回复不再在 attention 决策层先等待 10 秒再判。
- attention 只产出候选请求；send_gate 先等待/合并，再调用主动 Jev 决策。
- 候选被拒绝时直接 stop，不进入模型；接受时写入正式 dispatch prompt。
- send_gate 真实窗口启用时自动跳过 active_reply_settle，避免双重等待。

### Jev 完整性失败重试
- Jev 完整性失败时用裁剪后的 state 重试一次，仍失败再释放。

## 0.8.6 (2026-11-27)

### ONNX 模型迁移
- ONNX 模型迁入 `data/plugin_data/astrbot_plugin_attention_gate/models/normal`。
- 默认加载本插件目录，旧 debounce 目录仅作为兼容回退。
- 为后续卸载旧 debounce 解除模型依赖。

## 0.8.5 (2026-11-27)

### 审计修复
- 修复 Jev 重试时把错误响应体当成下一次请求体的问题。
- dry-run 优先级高于 enforce：dry-run 开启时绝不 stop/延迟。
- max_window/max_wait 作为硬 deadline，ONNX/Jev/revalidate 调用受剩余时间约束。
- 群消息缓冲接受范围改用 send_gate 自身群范围，并扩大 recent 容量。
- poke/proactive 不被普通聊天窗口当 follower 吞掉。
- 增加 root 未进入 on_llm 的 lane 超时清理。
- 修复 _fit_jev_state 截短不彻底导致超限。
- 增加 revalidate_failure_policy 配置与 drop/keep/guard/retry 分支。

## 0.8.4 (2026-11-27)

### 审计整理
- 配置项重排并修正发送门控字段的描述、默认值与 hint。
- `send_gate_max_wait_seconds` 作为真实窗口总等待上限使用（与 max_window 取更小值）。
- 新增 recall_cancel 兼容桥接：可从新的 recent/lane 中移除被撤回消息。
- 清理未使用 import、常量与过期的 dry-run 文档描述。

## 0.8.3 (2026-11-27)

### 修复群聊后续消息未进入发送窗口
- 新增群消息事件缓冲：普通跟进消息即使不单独生成 LLM 请求，也会进入当前 root 窗口。
- root 创建窗口时取走 root 之后已缓冲的补充消息。
- 群聊 follower 不再依赖它自己产生 LLM 请求。
- 新增回归测试：group follow-up 在 root 请求前/请求中都能进入合并。

## 0.8.2 (2026-11-27)

### 命名调整
- 插件展示名改为「消息发送门控」。
- README 和仓库简介同步去掉「鲸鲸」前缀。

## 0.8.1 (2026-11-27)

### 插件定位更新
- 插件展示名改为「鲸鲸消息发送门控」。
- 简介、metadata 和 README 更新为“主动决策 + 统一发送门控”的完整定位。
- 补充 ONNX、Jev 完整性、全请求类型、revalidate 和真实窗口说明。

## 0.8.0 (2026-11-27)

### 完整发送门控
- 接入可选 ONNX 句尾节奏；低分时延长等待，模型缺失自动降级。
- 接入 Jev `is_burst_complete` 完整性判断；只用于普通聊天/私聊。
- 主动回复、poke、follow-up 也进入真实窗口。
- 主动回复窗口内出现补充消息时调用 Jev revalidate；drop 则停止原请求，失败保留原请求并加入 keep_silent 护栏。
- 失败/超时仍会在 max_window 内释放，不阻塞请求。

## 0.7.0 (2026-11-27)

### 真实发送窗口（灰度）
- 新增 `send_gate_enforce` / `send_gate_enforce_groups` / `send_gate_enforce_private`。
- 仅对普通群聊/私聊生效；主动回复、poke、follow-up 暂不强制。
- root 在 `on_llm_request` 内等待安静窗口，follower 在 `on_waiting_llm_request` 被 stop。
- root 合并 follower 文本和图片后释放原请求，不创建新请求。
- 原请求释放后关闭 lane，避免旧窗口继续吞消息。

## 0.6.2 (2026-11-27)

### dry-run 修正
- 原请求释放后立即关闭 lane，后续同用户消息会开启新窗口，不再并入已释放的旧窗口。
- 修正历史 dry-run 中“释放后仍出现 would_merge”和 window_age 超窗口的问题。

## 0.6.1 (2026-11-26)

### 配置页整理
- 配置项按【基础】【Jev】【人格与话题】【主动节奏】【判断阈值】【突发欲望】【预筛】【问题定义】【发送门控】重排。
- 仅调整 schema 顺序和描述前缀，不改变配置 key、默认值或读取逻辑。

## 0.6.0 (2026-11-26)

### 统一消息发送门控：dry-run 观察层
- 新增 `send_gate/` 模块和 `on_waiting_llm_request` / `on_llm_request` 观察 Hook。
- 当前只做 dry-run：不 stop、不 sleep、不改写 ProviderRequest。
- 记录 `would_root` / `would_merge` / `would_release` 到 `send_gate_dryrun_YYYYMMDD.jsonl`。
- 支持按群过滤、私聊开关、窗口长度、模拟等待和 lane 清理。
- 旧 `astrbot_plugin_debounce` 仍保留，不参与新观察层。

## 0.5.1 (2026-11-25)

### 修复
- 修复 Jev 422 `JEV_UPSTREAM_REJECTED`：限制 Jev state 字符数（默认 12000），自动裁剪最近对话、未回复消息、批次和轮次。
- 单条状态内容在进入 Jev 前截断，避免长上下文把状态推到上游输入上限。
- 新增 `jev_max_state_chars` 配置。

## 0.5.0 (2026-11-24)

### 借鉴 group_chat_plus 的优化
- P0：新增短窗口回复密度限制 `density_window_seconds` / `density_max_dispatches`。
- P0：新增未回复消息缓存 `unanswered`，并注入 Jev/生成 prompt。
- P1：等待窗口增加批次快照 `active_reply_wait_max_messages`，Jev 和生成 prompt 可看到同批消息。
- P1：新增主动回复后的动态阈值惩罚（疲劳窗口）。
- P2：新增最小用户注意力降权，同一用户近期反复触发时提高门槛。
- 所有新机制均为纯本地状态，不依赖 group_chat_plus。

## 0.4.1 (2026-11-24)

### 修复
- 主动判断增加 `active_reply_settle_seconds`，先等同一轮连续发言进入缓冲区。
- Jev 与生成 prompt 使用 `target turn`，同一发送者连续几句话一起判断。
- 新增 `is_complete_turn` 与 `complete_turn_threshold`，半句、补刀、孤立碎片直接 pass。
- 生成 prompt 明确要求先理解对话再回应完整意思，不要只抓单个词。

## 0.4.0 (2026-11-24)

### 新增
- 人格兴趣增加 `proactive` 开关：关闭后只作为正常聊天背景，不参与主动回复。
- “解题与知识问答”默认关闭主动参与，避免一有人提问就凑上去答题。
- 群话题支持行尾 `|被动`：只作为群聊背景，不参与主动触发；一次性事件、签到、纯图片、日常碎片已改为被动。
- 新增 `is_answer_seeking` 判断与 `answer_seeking_threshold`：非点名 Bot 的提问/求解直接 pass。
- 收窄群话题关键词，移除过于宽泛的“游戏”等词。

## 0.3.0 (2026-11-24)

### 新增
- 增加 `is_directed_elsewhere` 判断：一对一互聊、回应某个群友、指挥另一个 Bot 时直接 pass。
- 增加 `has_reply_hook` 判断：单字、复读、口号、纯图片、无上下文短句即使分值高也不接。
- 增加 `bot_names`：明确叫到 Bot 名字时视为对当前 Bot 说话，不被方向门误拦。
- 增加 `directed_elsewhere_threshold`、`directed_elsewhere_hook_max`、`reply_hook_threshold` 配置。
- 默认 `reply_value_threshold` 调整为 1.65。

## 0.2.6 (2026-11-24)

### 修复
- 主动回复判断前原子占住冷却，避免并发消息在 Jev 请求期间同时通过 120 秒冷却检查；判断为 pass/未发送时恢复原冷却。
- 每小时限额与冷却检查不再出现同秒多条 act。

## 0.2.5 (2026-11-24)

### 修复
- 主动回复显式设置 `selected_provider` 为当前会话主聊天模型，避免被 AstrBot 当作功能性请求路由到 `provider_settings.functional_provider_id`（此前实际使用 `starryapi_glm/glm-5.3-flash`）。
- 新增 `use_main_chat_provider` 配置，默认开启。
- 增加主聊天模型选择测试。

## 0.2.4 (2026-11-24)

### 修复
- 修复 DashScope text-embedding-v4 单批最多 10 条导致的 `prefilter_unavailable`：兴趣/群话题 embedding 现在按 `embedding_batch_size`（默认 10）分批请求。
- 增加分批 embedding 回归测试。

## 0.2.3 (2026-11-23)

### 提示词
- 主动回复 prompt 明确禁止输出 `[quote]`/`[引用]`/`[reply]`/`[quote:消息ID]`，引用由系统自动插入。
- 智能引用插件在 `active_reply_triggered` 轮次追加同样的禁止引用说明。
- 默认引用模板增加主动回复例外。
- 增加 prompt 回归测试。

## 0.2.2 (2026-11-23)

### 文档
- 增加 `patches/context_aware_attention_target.patch`，用于兼容 AstrBot Context Aware v3.7.1 的目标消息场景显示。
- 说明不打补丁时主动回复仍可正常工作，只是场景中不显示主动目标消息。

## 0.2.1 (2026-11-23)

### 改进
- `active_reply_triggered` 改为结构化 payload，附带判断原因、路径、目标消息和预筛来源。
- Context Aware 联动：支持 `attention_quote_target`，场景描述可显示主动回复正在接哪条消息。
- 新增 `prompt_context_mode`：检测到 Context Aware 时只发送目标与理由，避免重复注入最近上下文。
- 群聊入口增加 `event.is_stopped()` 检查，尊重 quiet_hours/黑名单等前置拦截。
- 主动回复引用改由插件自身插入，不再强依赖第三方引用插件补丁。

## 0.2.0 (2026-11-23)

### 新增
- 增加 `is_impulse` 第三层：不要求兴趣匹配，但要求高冲动、低风险、时机合适。
- 增加长时间未主动时的 `idle_state`：距上次主动秒数、消息数、是否有人接话。
- 增加 embedding/rerank 第一层预筛：
  - 关键词命中；
  - `dashscope_embedding` 向量匹配；
  - `bailian_rerank` 边界重排；
  - 冲动线索绕过低相关过滤；
  - Provider 不可用时回退给 Jev。
- 主动回复自带 `Reply` 引用插入，不再强依赖第三方引用插件补丁。
- 群聊白名单支持“填写时仅这些群生效，清空时全部群生效”。
- 未配置群话题的群自动移除 `is_group_topic_fit`，只走人格兴趣层。

### 配置
- 人格兴趣从 JSON 文本改为 `interest_groups` 模板列表。
- 群话题从 JSON 文本改为 `group_topic_schemes` 模板列表，每个群一条方案。
- Jev 问题改为 `judge_questions` 模板列表。
- 阈值改为独立数值字段。
- 增加预筛、冲动层配置字段。

### 修复
- Jev 服务支持 TypeSafe、TokenRhythm 平台和自托管 NeoHorse-Jev-4B。
- 兼容 `/v1/decision` 与 `/v1/systemone`。
- 无 API Key 时不再发送空 Authorization。
- 按平台文档区分可重试错误与不可重试错误。

## 0.1.0 (2026-11-23)

### 新增
- 初版注意力门控主动回复插件。
- Jev 判断、人格兴趣、群话题、dry-run、冷却与缓冲、每小时上限、引用目标。
