# 更好的消息门控（LLM Planner / Replyer 解耦版）

> **⚠️ v0.15.0 重大架构升级说明**：自 **v0.15.0** 起，本插件**已彻底移除 NeoHorse-Jev / systemone 概率判别、向量与重排预筛、本地小模型二筛（local_gate）和独立视觉预观察模块**。
> 现在采用 **LLM Planner / Replyer 解耦架构**：本地候选池合并突发消息后，由**统一判词模型**（多模态 Flash LLM，配置 `judge_provider_id`）结合上下文关系与目标原图直接判断「该不该主动插话」；判 YES 才交给主聊天模型（Replyer）生成。主动回复 Planner 与续聊窗口守门**共用同一个判词模型**。配置项从 129 个精简至 **75 个**。
>
> 下文若为早期版本介绍中的 Jev / 阈值表等内容属于历史架构文档，配置与判定逻辑一律以 `_conf_schema.json` 和当前 WebUI「门控与模型」面板为准。

---


项目仓库：<https://github.com/AcceleratorYue/astrbot_plugin_attention_gate>

AstrBot 的消息发送门控插件（v0.12.4）。它把“要不要主动接话”“什么时候真正发送”“发送前是否仍然成立”拆成三层，并可选记录完整判定链路。

```text
主动判定层（v0.10 语义策略）：
  要不要主动接话？接哪条？引用谁？
  未说完时返回 wait，等后续消息再判断，不永久静默

发送门控层：
  用户这一轮说完没有？
  同一用户的补充消息怎么合并？
  主动回复窗口内话题变了还要不要按原目标回复？

发送前复核层（v0.10）：
  目标被撤回、他人已经答过、话题已经结束、同一目标重复？

可观测层（v0.10，可选）：
  SQLite trace + WebUI（trace 只读，判断模型可调）；目标图片视觉摘要（可选）
```

插件不生成回复正文，不直接发送消息，也不创建第二份 LLM 请求。人格、上下文、工具、长期记忆、静默规则等仍由 AstrBot 主线和其它插件处理。

---

## 兼容性：AstrBot 版本与插件版本

> **当前版本（v0.14.3）基于 AstrBot 4.30 及以上设计，元数据声明 `>=4.30,<5`，不兼容 AstrBot 4.29 及以下。**
> - **AstrBot 4.29 及以下**：请使用 **v0.10.1**（元数据 `>=4.29,<4.30`）。
> - **AstrBot 4.30.0 – 4.30.3**：可使用 `>=4.30` 的 0.10.2 / 0.11.x / 0.12.x。基础门控与判定可用；v0.12.x 的官方插件间服务（`context.service`，4.30.4 引入）自动降级跳过，续聊退避窗口若遇宿主不支持原生唤醒则 fail-silent 不触发回复。
> - **AstrBot 4.30.4 – 4.30.5+**：支持官方插件间服务（`>=4.30.4`）；**推荐 `>=4.30.5`**（支持 WebUI 判断模型等 `_special` Provider 选择器，完整支持续聊退避窗口原生管线，本版在 4.30.5 实测）。

AstrBot 4.30 重写了原生 follow-up 的实现：

- **4.29 及以下**：`try_capture_follow_up(event)` 是单参，Agent runner 运行中会把同一发送者的新消息 capture 进当前轮次；
- **4.30 及以上**：改为 runtime steering，`try_capture_follow_up(event, turn)` 两参，新消息会打断当前生成并在同一轮里重新请求模型。

因此 **v0.10.1 的私聊防抖 / follow-up 拦截只在 AstrBot < 4.30 有效**。它按旧 capture 语义拦截所有私聊追加消息；在 4.30+ 上会把消息全部挡在 steering 之外，导致连发消息只能排成下一轮、逐条回复。

**AstrBot 4.30 及以上请使用 v0.10.2 及以上版本的新逻辑**：只有发送门控窗口还有未释放的 root 时才拦截并合并；root 释放、模型开始生成后放行 steering，把追加消息合并进当前轮次，只回一条。

| AstrBot 版本 | 插件版本 | 行为与支持范围 |
| --- | --- | --- |
| ≤ 4.29 | **v0.10.1**（`>=4.29,<4.30`） | 拦截旧式 capture，交回发送门控合并；**不支持** 0.10.2+ 与当前 0.12.x |
| 4.30.0 – 4.30.3 | v0.10.2 及以上（`>=4.30,<5`） | 门控窗口内拦截合并，生成期间交给 steering；v0.12.x 插件间服务降级跳过 |
| 4.30.4 | v0.12.x | 含官方插件间服务；`_special` 判断模型选择器在部分子版本不可用时可手填 ID |
| **≥ 4.30.5（推荐）** | **v0.12.x / v0.13.x（当前 v0.13.0）** | 完整支持插件间服务、Provider 选择器、续聊退避窗口原生 pipeline |

---

## 一、功能

```text
群消息 / 私聊消息
→ 主动判定（balanced 语义策略，可选图片视觉摘要）
→ 已决定回复后进入统一发送窗口（仅 enforce）
→ ONNX 判断句尾节奏（可选）
→ Jev 判断这一轮是否说完（可选）
→ 合并同一用户补充消息和图片
→ 主动回复窗口内出现新消息时 revalidate
→ 释放原请求，交给 AstrBot 主模型管线
→ 发送前复核（撤回 / 已答 / 结束 / 重复）
→ 发送；判定与复核链路写入 decisions JSONL 与 trace.db，可在 WebUI 查看
```

### 主动判定层

- **Jev 主判断**：输出是否点名、是否在跟别人说话、是否有接话钩子、是否答题求助、是否说完、时机、风险、回复价值等。
- **balanced 语义策略（默认）**：只有风险过高和明确终止语是硬门；方向、钩子、时机、兴趣、已答、别人在聊、重复、话题结束都降级为软否决或分值，不再单独一票否决。
- **未说完返回 `wait`**：`is_complete_turn` 低时先等待，等同一用户后续消息再判断，不是永久静默。
- **提问救援**：未解决且回复价值达到 `question_reply_value_threshold`（默认 1.35），并有人格/群话题/冲动/点名至少一项时允许回复；不再因为 `is_answer_seeking` 一票否决而漏掉。
- **本地语义信号**：从最近消息推断 `already_answered`、`conversation_closed`、`others_talking`、`repetition`、`new_value_hint`，不调用额外模型。
- **人格兴趣层（全局）**：所有群共享，按需配置。
- **群聊话题层（独立）**：每个群一个方案，不串群。
- **突发回复欲望层**：不要求兴趣匹配，但要求高冲动、低风险、时机合适。
- **legacy 策略**：完整保留 v0.9.4 的硬门行为，用于回滚。
- **无随机概率**：按阈值和规则决定 act / wait / silence。
- **Jev 不可用直接 pass**：不降级到其他模型。

默认不内置任何人格、兴趣词、示例群号或群话题。未配置时只使用通用人格判断，不会伪造兴趣匹配。

### 统一发送门控

- **普通聊天、私聊、主动回复、poke 进入真实窗口（enforce）。**
- **群聊普通跟进由消息事件缓冲合并**，不要求它自己产生 LLM 请求。
- **同一用户连发合并**：follower 被 stop，root 合并文本和图片。
- **只释放原请求**：不创建新的 `request_llm`，不重复调用主模型。
- **ONNX 句尾节奏**：低分时延长等待。
- **Jev 完整性判断**：只问“这一轮是否说完”，不重复做主动门控。
- **主动回复 revalidate**：窗口内出现新消息时，重新确认是否仍适合按原目标回复。
- **共享决策窗口**：主动候选先等待/合并，再在窗口内执行主动 Jev 决策；act 才进入主模型。
- **候选失败关闭**：主动候选没有 root 票据、决策器缺失或决策失败时拦截，绝不在未决策的情况下放行。
- **冷却回滚**：候选被拒绝、超时、取消、重复拦截或提交失败时，恢复到进入候选前的冷却值。
- **重复保护**：原请求释放后立即关闭 lane；同一发送者的主动候选不会在窗口内二次发送。

### 续聊退避窗口（follow-up window）

模型在群里实际发出回复后，开启一个退避缓存窗口来承接「不@不引用、顺着刚才的话往下接」的消息。这条链路**不走 Jev、不受旧 `cooldown_seconds` / 候选池 / 预筛限制**，用聊天模型做语境判别。

工作流程：

1. **开启时机**：插件发出主动回复，或（默认开启 `followup_after_main_reply`）主线 LLM 回复后；
2. **退避收集**：按 `followup_backoff_seconds`（默认 `[30, 60, 90]`）依次等待互不重叠的时间段；每档结束时把这一小段时间内的新消息整合成一块（保留时间与 `[引用...]`、`[At:...]` 对象关系，附上机器人上一句话）交给 `followup_judge_provider_id`（默认留空，跟随当前会话主聊模型）判别；空窗口直接跳过不调模型；
3. **判不接**：进入下一档退避；全部档位都不接 → 关闭窗口；
4. **判值得接**：通过官方 `AgentWakeupEvent(source="plugin")` 走原生 AstrBot pipeline 生成并发送回复（人格、记忆、分段、keep_silent 等照常生效）；真正发出后（`after_message_sent`）重开一轮新退避链；模型调 `keep_silent` 或超时未发出则当本档未接上、继续下一档；
5. **安全护栏**：判别超时/异常/无法解析一律 fail-silent（不接）；窗口期间有人 @/引用/喊唤醒词找机器人立即取消窗口让位主线；窗口激活期间暂停该群旧 Jev 主动插话判定；连续自动跟进受 `followup_max_chain_rounds`（默认 4）与 `followup_max_chain_seconds`（默认 900 秒）封顶。

| 字段 | 含义 |
|---|---|
| `followup_enabled` | 启用续聊退避窗口，默认 `true` |
| `followup_after_main_reply` | 主线回复后是否也开启，默认 `true`（覆盖全聊天环境）；设 `false` 则仅主动回复后开启 |
| `followup_backoff_seconds` | 退避梯度（秒），默认 `[30, 60, 90]` |
| `followup_max_chain_rounds` / `followup_max_chain_seconds` | 连续自动跟进最大轮数（默认 4）/ 最长总时长（默认 900 秒） |
| `followup_judge_provider_id` / `followup_judge_timeout_seconds` | 第 1 段判别模型（默认留空，跟随当前会话主聊模型；可用选择器指定任意聊天模型）与超时（默认 30 秒） |
| `followup_reply_timeout_seconds` | 等待实际回复发出的超时（默认 120 秒）；超时后若该笔回复才晚到发出，仍会一次性补记这次跟进并续链（受轮数/总时长上限约束，且不会打断中途新 @ 的让位） |
| `followup_respect_quiet_hours` | 遵守 quiet_hours 静默时段，默认 `true` |
| `followup_ignore_uids` | 额外不进续聊缓存的 QQ 号（默认空，**不会改动 `other_bot_ids`**）。此外续聊窗口内部强制继承 `other_bot_ids`：名单内账号不进续聊缓存、也不会因其发言取消窗口；未列入名单的账号一律按普通群友处理，不做特殊拦截 |

判别采用「第 1 段粗筛守门、第 2 段决定发言」的两段式语义（v0.14.0 起基于人工盲测对照结果校准）：第 1 段只拦截明确不该接的（别人对话链/发话者连续独白、换词附和/元评论/设定接龙/群体喊话互刷、话题无关或封闭技术事务、图片物理时序不符或图文配对指向别人），把「可接可沉默」的玩笑互动、新观点反驳、同人合理延时图、涉及机器人或开放有趣的问题放行给第 2 段用完整上下文和 `keep_silent` 决定；输入会附带机器人上句精确时间与每条消息「上句后 +Xs」相对秒数、触发该上句的前情源消息、【此前背景】跨档保留旧消息，并把裸 @ 别人的消息以 `[回别人]`、名单内 `other_bot_ids` 账号发言以 `[Bot]` 标签**完整保留在信息流中**（v0.14.1 起取消对 `other_bot_ids` 的物理剔除以免判别模型看不见背后的 Bot 互刷现场而误判孤图，名单内 Bot 仍不让位关窗、不修改名单本身；`followup_ignore_uids` 仍硬过滤），遇到一段主要是多个 `[Bot]` 互相评论刷屏时会优先判 false。内置了通用的「防 Bot 互刷与车轱辘话」判别要点（基于本机群聊记录里 Bot 交替互答片段提炼，不硬编码任何昵称）：拦截互相引用/@ 接力对话链、换主语复读与比喻翻花样、虚构规章/协议/委员会/盖章头衔设定接龙、排比解释与术语接龙表演、舞台旁白与状态/报错回显，以及**元评论**（只点评上一句措辞/潜台词/画风/反差/打分评级而不回应事情本身、没有推进对话的分析评论）；输入批次里对明确 @ 或引用本机器人的消息额外加 `[回我]` 标记帮助模型识别对象。判别过程会写入 `decisions_*.jsonl`（`reason` 为 `followup_judge_yes` / `followup_judge_no` / `followup_judge_error`，带 `followup` 详情字段，不影响原有 Jev 统计口径）。

### 本地二筛（调用判断模型前的轻量闸门，默认关闭）

在预筛通过、真正调用判断模型之前，再用一个本地逻辑回归模型预测「这条消息值不值得送判断模型」。特征与模型都在本地计算，不增加任何模型/网络调用。

| 字段 | 含义 |
|---|---|
| `local_gate_mode` | `off`（默认）/ `shadow`（只打分并写入判定日志、仍调用判断模型）/ `enforce`（分数低于阈值时跳过判断模型并记 `local_gate_low` 静默） |
| `local_gate_threshold` | 跳过阈值，默认 `0.04`；模型输出是 P(值得回复) |
| `local_gate_model_path` | 模型 JSON 路径（相对插件数据目录或绝对路径），默认 `local_gate_model.json` |

特征全部来自调用判断模型前已有的本地信息：预筛通道与分数、文本特征（长度/引用/@/图片/问号/点名）、本地语义信号（提问/已回答/别人在聊/话题结束/重复/新信息）、候选池分数与信号、空闲状态。模型文件缺失、损坏或特征不匹配时自动按未启用处理（fail-open），不会阻断判定；判定日志的 `judge.local_gate` 记录 `mode / score / threshold / would_skip`，建议先开 `shadow` 校准阈值再切 `enforce`。

训练脚本：`tools/train_local_gate.py`，读取数据目录下的 `decisions_*.jsonl` 与 `candidate_pool_*.jsonl`，输出模型 JSON；标签为该条是否触发主动回复（`act`），会在 `--holdout` 指定的日期上打印 keep%/recall 曲线。不同部署的数据分布不同，模型需要用自己实例的数据训练。

### 发送前复核（v0.10）

- **新增 `on_decorating_result(priority=90000)` hook**：在引用类插件处理之后、真正发送之前复核；对本插件释放/派发的回复生效。
- **目标被撤回**：默认去掉 Reply 引用后继续发送，允许对“撤回”这件事做反应；不是一律取消。
- **他人已经答过**：补充、附和、纠错、情绪反应可以发送；只有回复正文与他人答案高度重合或极短重复才丢弃。
- **话题明确结束**：默认丢弃。
- **生成期间出现新消息**：记录 revalidate 事件，第一版不额外阻塞。
- **同一主动目标已发送过**：丢弃，防重复。
- **全部结果写 trace**：记录 `precheck` 事件，被拦截时记录 `cancel` 事件。

### 追踪与 WebUI（v0.10，可选）

- **SQLite trace**：`<插件数据目录>/trace.db`，WAL 模式；`traces` + `events` 两张表；后台线程批量写入，不阻塞事件循环；启动时按保留天数清理。
- **默认不存聊天正文**：只存 `content_hash` / `content_len`；打开 `trace_store_content` 才存截断正文；图片 URL 去掉 query。
- **WebUI**：插件页面 `views/attention-gate/index.html` 通过 AstrBot 官方 bridge SDK 调用本插件接口，提供概览、统计、最近判定、trace 时间线、脱敏 JSON 导出，以及判断模型（后端 / Provider）选择与连通性测试。
- **不引入独立 Web 服务**：页面与接口都由 AstrBot 本身提供，不使用外部 CDN。

### 图片视觉（v0.10，可选）

- **默认关闭**。开启后，带图消息在 Jev 判定前调用 AstrBot 已注册的多模态 Provider，生成有界摘要并注入 Jev state 的 `image_observations`。
- **只影响判定**：原 `ProviderRequest.image_urls` 不变，图片仍交给主模型。
- **失败安静降级**：超时/异常按 neutral（或 skip）处理，不产生硬否决、不拖垮判定窗口，也不写 trace。
- **未开启或 Provider 不可用时**，行为与 v0.9.4 一致。

### 其它

- **主动回复的提及方式**：默认 `proactive_reply_mode=auto`，由模型按上下文自己决定引用 / @ / 直接发；`none` / `at` / `quote` 为锁定单一形式的强制模式。发送前复核可能按撤回策略去掉引用。
- **回复密度限制**：默认 15 分钟最多 2 次主动回复。
- **回复后疲劳**：刚主动回复后提高接话阈值。
- **最小用户注意力**：同一用户近期反复触发时提高门槛。
- **未回复消息缓存**：让 Jev 看到近期没有被接上的内容。
- **模板列表配置**：兴趣、群话题、Jev 问题都可在面板逐条维护。
- **诊断日志**：记录发送窗口交接、模型返回状态、判定理由与 trace_id，便于定位无响应。

---

## 实测效果

以下数据来自一个真实部署：单实例、AstrBot 4.30、全部群聊开启，观察期 2026-12-04 至 12-09，对比的是 v0.11.5 与 v0.11.6 两代判定链路。不同群、不同人格的绝对数值会有差异，但方向值得参考。

### 更少无效判定，更多实际接话

同样是一整天，改动前后：

| | 判定次数 | 实际接话 | 接话率 |
| --- | --- | --- | --- |
| 改动前（12-04 全天） | 1,419 | 116 条 | 8.2% |
| 改动后（12-08 全天） | 1,006 | 149 条 | 14.8% |

判定次数少了约三成，实际接话反而多了近三成。省下的是同一批消息被反复判定的部分——一个人连发三句，以前当成三个独立候选，现在先合并成一条再判；同一波突发消息里只挑最值得接的那条送进判定，其余的记一笔就放走，不再走完整个链条。

对使用者来说，这件事的体感是：**该接的话接得更准，不该接的话不再被反复琢磨。**

### 引用不再一家独大

`proactive_reply_mode` 默认改为 `auto` 之后，主动回复用什么形式由模型自己判断，不再一律强制引用：

| 日期 | 仅引用 | 仅 @ | 引用 + @ | 都不加 | 引用占比 |
| --- | --- | --- | --- | --- | --- |
| 12-04（强制引用） | 51 | 0 | 2 | 67 | 42.5% |
| 12-06 | 40 | 14 | 0 | 96 | 26.7% |
| 12-09 | 26 | 4 | 0 | 124 | 16.9% |

强制引用时 **@ 一次都没出现过**，因为每条主动回复都被套上了引用。放开之后，纯 @ 开始按场景出现——要找某个人、要催一句、要回应的人不是当前发言人，模型才会去 @，其余时候直接说。

### 判定链路不再报错

请求送进判断模型前会先按上游的真实上限裁剪输入。之前有一个字段是按「只算正文」的体积估的，实际发给上游时还带着问题定义，于是长消息会超限：

| | 判断请求被上游拒绝 |
| --- | --- |
| 改动前（12-05） | 45 次 |
| 改动后（12-06 起） | 0 次 |

同时修正了裁剪顺序：先压固定的人格与画像描述，再截断单条超长内容，最后才删较早的对话——极端情况下目标消息和当前这一轮发言始终保留。

### 合并进来的图片不再丢失

群聊里「先发一句话、两秒后补一张图」是常见动作，这张图会被并进同一个请求。此前有一处类型判断写错，导致**并入的图片被静默丢掉**，模型只能靠文字猜，回复里会出现「你发的这张我看不清」。修复后这类请求能正常带图，实测单次请求最多带上 2 张。

### 自己怎么验证

想在自己的群里看类似数据，把候选池设成观察模式即可：

```text
candidate_pool_mode = shadow
```

它只记录「这一波消息里，按候选池排序会选谁」，不改变任何实际派发行为。跑几天后对照 `candidate_pool_*.jsonl` 里的 `same_choice` 字段，就能看出「先到先得」在你的群里到底丢不丢更值得接的消息。

---

## 二、安装

1. 把本目录放到：

```text
AstrBot/data/plugins/astrbot_plugin_attention_gate
```

2. 通过 AstrBot 插件管理安装/更新插件（或在 import 失败后重载）。AstrBot 会读取插件根目录的 `requirements.txt`，为当前运行环境安装 ONNX 相关依赖；普通重载在依赖已可导入时不会重复安装。

3. 在插件配置中填写 Jev 服务地址、模型和 API Key（如服务商要求）。

4. 可选：启用图片视觉（需要 AstrBot 中已注册多模态 Provider）、启用 SQLite trace / WebUI、启用发送门控的 ONNX 句尾节奏。ONNX 模型缺失时插件会自动从 ModelScope 下载；也可以手动放置模型，详见下文。

### 运行环境

```text
AstrBot >=4.30,<5（推荐 >=4.30.5；插件间服务 >=4.30.4；4.29 及以下请使用 v0.10.1）
平台适配器：aiocqhttp（OneBot v11）
```

插件使用 AstrBot 的 `on_waiting_llm_request`、`on_llm_request`、`on_decorating_result`、`on_llm_response`、`after_message_sent` 等生命周期钩子；需要 AstrBot 4.30 及以上版本；AstrBot 4.29 及以下请使用 v0.10.1。

WebUI 页面依赖 AstrBot 的插件页面 bridge 与 Web API 注册能力。运行环境不支持时页面/接口不可用，插件本体仍正常工作（不影响判定与发送门控）。

### 外部依赖

- **Jev 服务**：默认地址 `https://api.typesafe.ai/v1`，默认模型 `jev-latest`。也可以填写自托管服务、兼容中转服务或其它 Jev 部署；地址可填根地址、`/v1/systemone` 或 `/v1/decision`。
- **ONNX（可选）**：`onnxruntime`、`transformers`、`numpy`，由 `requirements.txt` 自动安装。
- **判断模型（可选）**：可复用 AstrBot「提供商 → 判断模型」中的 Provider（`system_one_decision` / `openai_decision`），无需在插件里重复配置 Jev 地址、Key 和模型。
- **视觉模型（可选）**：复用 AstrBot 已注册的多模态 Provider，不新增 Python 依赖。
- **trace（可选）**：使用 Python 标准库 `sqlite3`，不新增依赖。
- **模型（可选）**：句尾节奏模型不随插件打包，首次启用时自动下载到插件数据目录；来源见“ONNX 模型”一节。

### 最小可用配置

```json
{
  "gate_mode": "shadow",
  "enabled_groups": [],
  "jev_provider_url": "https://api.typesafe.ai/v1",
  "model": "jev-latest",
  "api_key": "你的 Jev API Key",
  "reply_value_threshold": 1.65
}
```

`enabled_groups` 为空表示所有群生效。`gate_mode` 未填写时默认为 `auto`：全新默认配置（`enable=true`、`dry_run=true`）会推导为 `shadow`，只判定、记录，不真正发送。确认判定日志符合预期后，再把 `gate_mode` 改为 `enforce`；若要使用统一发送窗口，同时开启 `send_gate_enable`。

---

## 三、配置

推荐的真实运行配置（enforce）：

```json
{
  "gate_mode": "enforce",
  "decision_policy": "balanced",
  "decision_backend": "auto",
  "send_gate_enable": true,
  "send_gate_enforce_groups": [],
  "send_gate_enforce_private": true,

  "send_gate_min_wait_seconds": 5,
  "send_gate_max_wait_seconds": 20,
  "send_gate_max_window_seconds": 20,
  "send_gate_late_decision_grace_seconds": 8,

  "send_gate_onnx_enable": true,
  "send_gate_onnx_low_wait_seconds": 6,
  "send_gate_jev_enable": true,
  "send_gate_jev_complete_threshold": 0.65,
  "send_gate_revalidate_proactive": true,
  "send_gate_revalidate_failure_policy": "keep_with_guard",

  "precheck_enable": true,
  "vision_enable": false,
  "trace_enable": true,
  "trace_retention_days": 3,
  "trace_store_content": false
}
```

### 运行模式与判定策略

| 字段 | 含义 |
|---|---|
| `gate_mode` | 统一运行模式：`auto` / `off` / `shadow` / `enforce`，默认 `auto`。`auto` 仅在按旧字段迁移时使用；显式填写后以填写值为准 |
| `decision_policy` | 主动判定策略：`balanced`（默认，软否决+分值）/ `legacy`（v0.9.4 硬门，回滚用） |
| `decision_explicit_stop_hard` | 明确终止语（如“别说了/不用回了/到此为止/闭嘴/不聊了”）直接静默，默认 `true`；关闭后降级为软否决 |
| `question_reply_value_threshold` | balanced 下未解决问题可回复的最低回复价值，默认 `1.35` |
| `reply_value_threshold` | 常规回复价值阈值，默认 `1.65`；`question_reply_value_threshold` 专用于问题救援 |
| `enable` | 旧总开关：`false` 时主动判定层不运行；`gate_mode=auto` 时同时映射为 `off`。新配置建议统一用 `gate_mode` |
| `dry_run` | 旧字段，仅 `gate_mode=auto` 迁移时读取：`true` 迁移为 `shadow` |
| `send_gate_dry_run` | 旧字段，仅 `gate_mode=auto` 迁移时读取：发送门控开启且该值为 `true` 时迁移为 `shadow` |
| `send_gate_enforce` | 旧字段，v0.10 不再作为开关（由 `gate_mode` 取代），保留以兼容旧配置 |

### 发送窗口

| 字段 | 含义 |
|---|---|
| `send_gate_enable` | 启用统一消息发送门控（默认 `false`）。`gate_mode` 决定它真实执行（enforce）、只观察（shadow）还是关闭（off） |
| `send_gate_enforce_groups` | enforce 生效群，空=全部 |
| `send_gate_enforce_private` | enforce 处理私聊 |
| `send_gate_block_native_followup_private` | 门控窗口内阻止 AstrBot follow-up / steering 抢走私聊消息，默认 `true`；root 释放后放行 steering 合并进当前轮（v0.10.2+；v0.10.1 仅在 AstrBot < 4.30 有效） |
| `send_gate_enabled_groups` | shadow 观察范围群，空=全部 |
| `send_gate_observe_private` | shadow 观察私聊请求，默认 `true` |
| `send_gate_min_wait_seconds` | 最后一条消息后的最短安静时间 |
| `send_gate_max_wait_seconds` | 从 root 到达开始的等待上限；主动决策宽限另计 |
| `send_gate_max_window_seconds` | lane 合并/等待的硬上限；主动决策宽限另计 |
| `send_gate_late_decision_grace_seconds` | 等待结束后主动决策额外获得的时间；root 晚于窗口时也至少获得该宽限 |
| `send_gate_candidate_pending_timeout_seconds` | 候选预占冷却后，请求长时间未进入 LLM hook 时的恢复超时 |
| `send_gate_cleanup_seconds` | 无活动 lane / recent 缓冲的清理阈值 |
| `send_gate_onnx_enable` | 启用 ONNX 句尾节奏 |
| `send_gate_onnx_model_type` | `small` 或 `normal` |
| `send_gate_onnx_model_path` | 自定义模型目录；留空使用插件数据目录 |
| `send_gate_onnx_auto_download` | 模型缺失时自动从 ModelScope 下载 |
| `send_gate_onnx_download_timeout_seconds` | 单个模型文件下载的 socket 超时 |
| `send_gate_onnx_low_threshold` | ONNX 低分阈值，低于该值时延长等待 |
| `send_gate_onnx_low_wait_seconds` | ONNX 低分时至少等待时间 |
| `send_gate_jev_enable` | 启用 Jev 完整性判断 |
| `send_gate_jev_complete_threshold` | Jev 完整阈值 |
| `send_gate_revalidate_proactive` | 主动回复出现补充消息时重新验证 |
| `send_gate_revalidate_failure_policy` | revalidate 失败策略：`keep` / `drop` / `keep_with_guard` / `retry_once_then_drop` |
| `send_gate_log_content` | 发送门控日志记录消息前 80 字（仅调试，默认关闭） |

### 主动回复的提及方式

| 字段 | 含义 |
|---|---|
| `proactive_reply_mode` | `auto`（默认，模型自己决定引用 / @ / 直接发）/ `none` / `at` / `quote`（后三者锁定单一形式） |
| `quote_target_enabled` | 旧字段；仅在 `proactive_reply_mode` 缺失或填非法值时作为回退，`false` 等价于 `none` |

`auto` 模式下插件只把目标发言人、目标消息 ID、目标之后有没有别人插话作为事实注入，并给出「引用」与「@」的分工和判断顺序，形式由模型的标签决定；模型什么都不写就是普通消息。锁定模式则由插件直接插入消息段，并提示模型不要重复写标签。

连续多条引用且无人插话时，`auto` 会额外提醒一次「这条可以不加引用」，避免引用惯性。

### 候选池（突发消息排序）

同一时间窗里多条消息同时到达时，旧行为是「先到先得占住冷却、其余静默丢弃」。候选池把它们放进同一窗口，本地零模型调用打分后只放行一条。

| 字段 | 含义 |
|---|---|
| `candidate_pool_mode` | `off`（默认）/ `shadow`（只记录不拦截）/ `enforce`（只放行 top1） |
| `candidate_pool_groups` | enforce 生效群，留空=全部群 |
| `candidate_pool_window_seconds` | 收集窗口，默认 8 秒 |
| `candidate_pool_max` | 窗口内最多收集条数，默认 8 |
| `candidate_pool_merge_seconds` | 同发送者合并窗口，默认 6 秒；设 0 关闭合并 |
| `candidate_pool_override_margin` | 覆盖先到所需的最小分差，默认 0.5；设 0 表示始终按排序覆盖 |

打分只用零成本信号：关键词命中、冲动钩子、被点名、引用形态、文本长度、图片。两条规则避免噪声：

- **同发送者合并**：同一人在合并窗口内连发的消息合并成一个候选再评分，避免「前半句」「后半句」互相竞争；
- **覆盖护栏**：分差不到阈值且无强信号时保留先到那条，只有明显更优才替换。

结算异常与等待超时都只放行先到消息，不会让多条同时进入后续判定。`off` 与 `shadow` 不改变任何派发行为。

### 发送前复核

| 字段 | 含义 |
|---|---|
| `precheck_enable` | 启用发送前二次检查，默认 `true` |
| `precheck_recall_policy` | 目标被撤回时：`reaction_allowed`（默认，去掉引用后继续发送）/ `drop` / `keep`（不推荐） |
| `precheck_answered_policy` | 他人已答时：`allow_if_value`（默认，补充/附和/纠错可发）/ `drop` |
| `precheck_closed_policy` | 话题明确结束时：`drop`（默认）/ `keep` |
| `precheck_new_message_policy` | 生成期间出现新消息时：`revalidate`（默认，记录事件）/ `keep` |
| `precheck_duplicate_threshold` | 与他人答案的字符二元组相似度达到该值时视为重复，默认 `0.62` |

### 图片视觉（默认关闭）

| 字段 | 含义 |
|---|---|
| `vision_enable` | 让目标消息图片参与主动判定，默认 `false` |
| `vision_provider_id` | 视觉模型 Provider ID；留空回退到当前会话主模型（仅当它支持图片） |
| `vision_timeout_seconds` | 单次视觉调用超时（秒），默认 `8` |
| `vision_max_images` | 每条消息最多观察图片数，默认 `2` |
| `vision_cache_seconds` | 摘要缓存秒数，默认 `300`；`0` 关闭缓存 |
| `vision_fail_policy` | `neutral`（默认，失败仅降级）/ `skip`（单图失败后跳过剩余图片） |
| `vision_min_text_chars` | 文字少于该值时提示模型以图片为主要信息，默认 `8` |
| `vision_max_summary_chars` | 注入 Jev 的摘要最大字符数，默认 `600` |

### 追踪与 WebUI

| 字段 | 含义 |
|---|---|
| `trace_enable` | 启用 SQLite trace，默认 `true`；关闭后只保留 JSONL 决策日志 |
| `trace_retention_days` | trace 保留天数，默认 `3`；启动时自动清理过期数据 |
| `trace_store_content` | 在 trace 中保存消息正文；默认 `false`，只存哈希与长度，开启后正文截断到 500 字 |

### Jev 超时

`jev_timeout_seconds` 默认 8 秒，小于发送窗口的 20 秒。发送窗口内的 Jev 请求还会按当前剩余时间进一步收紧；不会出现“配置 25 秒、窗口只剩 0.01 秒”的必然取消。

### 判断模型（AstrBot Provider）

除了插件自己的 Jev 地址、Key 和模型，也可以直接用 AstrBot「提供商 → 判断模型」里配置的 Provider：

```json
{
  "decision_backend": "auto",
  "decision_provider_id": ""
}
```

| 字段 | 含义 |
|---|---|
| `decision_backend` | `auto`（默认）：有可用 AstrBot 判断模型时使用它，未配置或调用失败时回退到 `jev_provider_url` 的 Jev 服务；`astrbot`：只使用 AstrBot 判断模型，失败直接 pass；`legacy`：只使用插件自己的 Jev 服务 |
| `decision_provider_id` | AstrBot 判断模型 Provider 的 ID；留空使用 AstrBot 当前默认判断模型。`decision_backend=legacy` 时忽略 |

也可以直接在插件 WebUI 的「判断模型」面板里选择后端与 Provider 并保存，页面会调用 `webui/decision` 写入这两个配置项。

在 AstrBot 里新建判断模型时，按所用服务的协议选择适配器：

- `system_one_decision`：System One / Jev 协议，适合提供 `state` + `questions` 判定的服务；
- `openai_decision`：OpenAI Decisions API，适合 `/decisions` 风格的服务。

**`api_base` 的填法**（以适配器的拼接规则和所用服务商文档为准）：

- `system_one_decision`：填服务根地址时，适配器会在其后补 `/systemone`；如果服务只暴露一个完整的判定路径（例如以 `/v1/decision` 结尾），把 `api_base` 填成该完整路径并**保留结尾 `/`**，适配器会按原样使用、不再拼接。模型 ID 按服务商文档填写。
- `openai_decision`：填服务根地址即可，适配器会在其后补 `/decisions`。

插件对 `system_one_decision` Provider 采用连接复用：读取该 Provider 的 endpoint / model / key / proxy / custom headers，发送插件原本的 SystemOne 请求（不经过 `DecisionService` 的答案校验），因此兼容只返回 `noul` / `score` / 概率、不带 `confidence` 的 Jev 类服务；`openai_decision` 等其它判断 Provider 走 AstrBot `DecisionService` 的类型化问答。

`state_as_text` 同样作用于判断模型：`true` 时把 state 序列化成 JSON 文本发送，`false` 时直接发送结构化对象。

启动日志会打印当前判断后端和 AstrBot 里已启用的判断模型 ID，便于填写 `decision_provider_id`：

```text
[astrbot_plugin_attention_gate] 判断模型: backend=auto | provider=(AstrBot 默认) | AstrBot 可用判断模型: xxx,yyy
```

`decision_backend=auto` 下 AstrBot 判断模型调用失败会回退到 Jev 服务；`astrbot` 模式下失败按现有逻辑直接 pass（静默），不会回退。

### ONNX 模型

默认目录：

```text
data/plugin_data/astrbot_plugin_attention_gate/models/normal
```

模型来源（ModelScope，作者 advent259141）：

- Small（约 12MB）：<https://modelscope.cn/models/advent259141/astrbot_debouncer_small>
- Normal（约 154MB）：<https://modelscope.cn/models/advent259141/astrbot_debouncer_normal>

启用 `send_gate_onnx_enable` 后，如果默认目录缺少文件，插件会在后台从 ModelScope 下载，下载完成后读取 ModelScope 当前文件元数据中的大小与 SHA256 进行校验并自动加载；损坏文件会被重新下载。上游更新文件后无需跟版升级插件。首次下载期间发送门控使用纯时间窗口，不会阻塞回复。

首次下载失败后约 10 分钟会在下一次真实发送窗口重试；期间使用纯时间窗口。离线部署时，从 ModelScope 仓库下载文件后，把上游的 `model/model.onnx` 放到本地的 `models/<small|normal>/model.onnx`，tokenizer 文件放到本地同名 `tokenizer/` 目录：

```text
model.onnx
tokenizer/tokenizer.json
tokenizer/tokenizer_config.json
tokenizer/special_tokens_map.json
tokenizer/vocab.txt
```

`send_gate_onnx_model_path` 只指向本插件可用的模型目录；插件不会读取、回退或依赖 `astrbot_plugin_debounce` 的模型目录。

模型文件不包含在插件发布包内；发布包体积限制为 16MB。自定义 `send_gate_onnx_model_path` 为相对路径时按 AstrBot 进程工作目录解析；`send_gate_onnx_download_timeout_seconds` 小于 10 时按 10 秒处理。

如果部署环境已经安装 `onnxruntime-directml`，请先确认 AstrBot 的依赖安装不会用 CPU 版 `onnxruntime` 覆盖它。

---

## 四、主动判定（balanced 与 legacy）

插件用 Jev 的多个字段共同判断：

```text
is_mentioned
is_directed_elsewhere
has_reply_hook
is_answer_seeking
is_complete_turn
is_persona_fit
is_group_topic_fit
is_good_moment
is_risky
reply_value
is_continuation
is_impulse
```

### balanced（默认）

```text
硬安全门：is_risky 达到 risk_threshold
          明确终止语（decision_explicit_stop_hard=true 时）
软否决：  时机、指向别人、接话钩子低、兴趣低、
          他人已答、别人在聊、话题结束、重复
正向信号：点名、冲动、延续、新价值、未解决提问
```

- 硬门命中直接 `silence`，没有任何覆盖。
- 软否决会降分；未被覆盖且严重度较高的软否决仍会静默，但点名、冲动、延续、新价值可以覆盖，覆盖记录在 `soft_vetoes[].overridden_by`。
- `is_complete_turn` 低于阈值且没有点名/延续时返回 `wait`，等同一用户后续消息再判断。
- 其余情况按“Jev `reply_value` + 少量正向加权 − 软否决惩罚”与 `reply_value_threshold` 比较；冲动和点名另有快捷通道，未被覆盖的方向、话题结束等强软否决仍会在快捷通道前生效。

### 提问救援

提问不再被 `is_answer_seeking` 一票否决。满足以下全部条件时可以回复：

```text
问题未解决（already_answered < 0.5）
+ 回复价值 >= question_reply_value_threshold（默认 1.35）
+ 人格兴趣 / 群话题 / 冲动 / 点名至少一项成立
+ 没有被方向、话题结束等强软否决拦截
```

旧版被 `answer_seeking` 硬门误杀的问题，在 balanced 下有机会进入回复。

### 本地语义信号

不调用额外模型，直接根据缓冲区里“目标消息之后”的消息推断：

| 信号 | 含义 |
|---|---|
| `explicit_stop` | 目标或最新消息在明确要求停止/别回 |
| `already_answered` | 目标之后是否已有人答过（含直接回复、多个答案、Bot 已回） |
| `conversation_closed` | 明确终止或自然收尾（如晚安、散了） |
| `others_talking` | 两个群友互相在聊 |
| `repetition` | 与 Bot 上一条回复或同一发送者历史高度重复 |
| `new_value_hint` | 未解决提问、短回答、目标本身有上下文等新价值线索 |

### 判定输出

`DecisionResult` 统一输出以下字段，并写入 decisions JSONL 与 trace：

```text
action            reply / wait / silence
score             计算后的分值
confidence        置信度
hard_vetoes       命中的硬门
soft_vetoes       [{name, severity, overridden_by, detail}, ...]
positive_signals  正向信号
reason            可读的判定理由
decision_policy   balanced / legacy
threshold         本次使用的价值阈值
details           原始 nouls、本地信号等
```

### 校准说明

v0.10 用历史 `decisions_*.jsonl` 回放校准过阈值与权重。校准结论：如果人格、钩子、时机都作为普适加分，回复量会从约 7% 升到 20% 以上；因此这些信号只用于“问题救援”和“软否决覆盖”，不参与普适加分。

### legacy（回滚）

`decision_policy=legacy` 完整恢复 v0.9.4 的硬门行为：方向、答题求助、未说完、钩子、时机、兴趣、风险等硬门任一不通过即 pass。旧配置和回放仍可使用该策略，新部署建议 balanced。

---

## 五、发送窗口行为

只有同时满足 `gate_mode=enforce` 与 `send_gate_enable=true` 时，发送窗口才真实等待、合并和停止请求。`shadow` 不进入发送窗口：发送门控部分只写观察日志（`would_root` / `would_merge` / `would_release` 等），主动判定部分照常判定并写入 decisions/trace（以 `would_action` 标记）；都不等待、不 stop、不改写请求。`off` 不参与。

### root / follower

```text
root：第一个进入窗口的请求
follower：同一发送者在窗口内继续发来的消息
```

处理：

```text
root 在 on_llm_request 中等待
普通群聊跟进消息由群消息事件缓冲，不要求它产生 LLM 请求
follower 请求在 on_waiting_llm_request 中被 stop
root 合并 follower 文本和图片
root 释放原请求
```

发送窗口内的同一用户连续消息会合并，不会产生第二个正式 LLM 请求；root 释放后、模型生成期间追加的私聊消息交给 AstrBot steering 合并进当前轮次（只回一条），不会再排成下一轮。

### 请求类型

```text
普通群聊：真实窗口
私聊：真实窗口
主动回复：真实窗口
poke：真实窗口
群聊普通跟进：由群消息事件缓冲合并
框架 follow-up capture / steering：私聊仅门控窗口内拦截，窗口外交给框架合并；群聊仍可能被框架消费
```

AstrBot 4.29 会在 `OnWaitingLLMRequest` 之前 capture 同发送者消息；4.30 起改为 runtime steering：新消息会打断当前生成并在同一轮里重新请求模型。被消费的消息都不会产生独立 LLM 请求，因此不会经过 send_gate。

处理方式：
- **私聊**：`send_gate_enforce_private=true` 且 `send_gate_block_native_followup_private=true` 时，只在发送门控还有未释放的 root 窗口时拦截——消息交回 `OnWaitingLLMRequestEvent`，由门控合并进同一个请求。root 一旦释放、模型开始生成就放行，交给框架 steering 把追加消息合并进当前轮次（只回一条），避免排成下一轮。`gate_mode=shadow` 或私聊门控关闭时不拦截，保持框架默认行为；包装幂等，没有标记时完全走原逻辑。该「按窗口判定」是 **v0.10.2** 起的行为；**v0.10.1 不区分窗口，直接拦截所有私聊 follow-up，因此只适用于 AstrBot < 4.30**，4.30+ 请升级到 v0.10.2 及以上版本。
- **群聊**：未产生独立 LLM 请求的普通跟进仍由本插件的群消息缓冲覆盖；同发送者在 Agent 运行中的 capture 暂不强制拦截，避免破坏群聊并发生态。

### 群聊与私聊

```text
私聊：每条消息通常都会产生 LLM 请求，直接走 on_waiting 合并。
群聊：普通消息通常不产生 LLM 请求，额外由群消息事件缓冲合并。
```

群聊额外包含主动候选、主动 revalidate、poke 独立排队等逻辑。

### 共享决策窗口

```text
attention 只产出候选
→ send_gate 等待/合并
→ send_gate 内调用主动 Jev
→ act 才进入模型
→ reject 直接 stop
```

主动候选在窗口内进入模型前必须完成决策。若候选缺少 root 票据、决策器不可用或决策超时，插件会停止该候选并回滚预占冷却，而不是把占位提示词直接交给主模型。

### 晚到 root

root 可能在前一个 LLM 请求释放 session lock 后很久才进入 `on_llm_request`。此时原来的等待 lane 已被清理，但事件仍带 root token：

```text
用 root token/ticket 恢复 lane
保留原始 first_at，不再重新等待一个完整窗口
等待窗口结束后，主动决策最多额外获得 late_decision_grace 的时间
root 晚到时至少获得 late_decision_grace 的决策时间
决策失败/超时则 stop，并恢复冷却
普通聊天 root 合并缓冲后释放
```

这避免了“窗口已过期就无决策放行”和“冷却被白锁 120 秒”两种问题。

### ONNX + Jev

```text
等待安静
→ ONNX 判断句子完整度
→ Jev 判断这一轮是否说完
→ 完整则释放
→ 不完整则额外等待一小段（受 max_window 限制）
```

### 主动回复 revalidate

主动回复窗口内出现补充消息时调用 Jev：

```text
keep：继续按原目标回复
drop：停止原请求，不发送
keep_with_guard：保留原请求并加 keep_silent 护栏
retry_once_then_drop：裁剪 state 重试一次，仍失败再 drop
```

---

## 六、发送前复核（precheck）

发送前复核在引用类插件之后、真正发送之前执行，用于处理“模型已经生成完，但此刻条件又变了”的情况。

**生效范围**：发送前复核对本插件释放/派发的回复生效——经真实发送窗口释放的请求（快照由 send_gate 写入），以及不经过发送窗口、由插件直接派发的主动回复（派发路径写入快照）。完全绕过本插件的普通聊天请求没有快照，不触发 precheck。

### 各场景行为

| 场景 | 默认行为 | 说明 |
|---|---|---|
| 目标消息被撤回 | 去掉引用后继续发送 | `precheck_recall_policy=reaction_allowed`；有 Reply 引用时去掉引用，无引用则原样发送，允许对撤回做反应。去掉引用后若没有可发送内容则取消 |
| 他人已经答过 | 允许发送 | `allow_if_value`；补充、附和、纠错、情绪反应都可以发 |
| 他人答案与回复高度重合 | 丢弃 | 相似度 ≥ `precheck_duplicate_threshold`（默认 0.62），或 ≤12 字且相似度 ≥0.45 的极短重复 |
| 话题明确结束 | 丢弃 | `precheck_closed_policy=drop`；`keep` 可保留 |
| 生成期间出现新消息 | 记录 revalidate | 第一版只记录 `new_messages(n)` / `revalidate_recorded`，不额外阻塞，也不做 LLM 二次重判 |
| 同一主动目标已发送过 | 丢弃 | 防重复；目标在成功发送后进入 `sent_targets` |

### 撤回感知

撤回通过 recall_cancel 兼容桥通知本插件：外部在撤回时调用 `drop_buffered_message(session_id, message_id)`，本插件记录该消息 ID，供发送前复核使用。没有收到撤回通知时，按普通消息处理。

### trace

每次复核都会写 `precheck` 事件（action、reasons、details、target_message_id）；被拦截时再写 `cancel` 事件。主动回复链路的 `trace_id` 会复用到复核与发送事件。

### 未包含

precheck 的 LLM 二次重判（对生成期间的新消息重新调用模型判断）尚未实现，`precheck_new_message_policy=revalidate` 目前只记录事件，接口为后续版本预留。

---

## 七、升级与旧配置迁移

### 版本变化

- 新增 `gate_mode` 统一运行模式，旧 `dry_run` / `send_gate_dry_run` 不再是主要开关。
- 默认判定策略改为 `decision_policy=balanced`；需要完全旧行为时设为 `legacy`。
- 新增发送前复核（默认开启），撤回/已答不再一律取消或丢弃。
- 新增 SQLite trace（默认开启，3 天保留、默认脱敏）和 WebUI。
- 新增图片视觉（默认关闭）。
- 版本号升到 `0.10.0`，`metadata.yaml` 同步；0.10.1 增加私聊 follow-up capture 保护；0.10.2 让该保护适配 AstrBot 4.30 steering（窗口内拦截、窗口外放行合并）。
- 0.11.0 新增 `decision_backend` / `decision_provider_id`：可直接使用 AstrBot「判断模型」Provider，`auto` 未配置或调用失败时回退插件自己的 Jev 服务。
- 0.11.1 修复 WebUI 后端日志实现：改用 `astrbot.api` 的 `logger`，不再使用 Python 内置 `logging`。
- 0.11.2 新增 `proactive_reply_mode`（none / at / quote），并让 ONNX 模型校验离开事件循环线程。
- 0.11.3 把 `proactive_reply_mode` 默认改为 `auto`：主动回复不再强制引用，交回模型判断。
- 0.11.4 把「指向别人」拆成裸@单人 / 裸@多人 / 引用三类：只跳过第一种。
- 0.11.5 再把引用细分为引用+@同一人（弱指定）/ 引用+@他人（讨论）/ 裸引用（泛回复）。
- 0.11.6 新增候选池（突发消息排序），并修复 Jev 输入预算与合并图片丢失。
- 0.11.7 文档：新增「实测效果」章节，整理真实部署的观察数据。
- 0.11.8 新增按日日志保留期清理，避免 JSONL 无限增长。
- 0.11.9 修正主动提及 hook 排序（110000 → 95000），确保排在 smart_reply_tag(100000) 之后、precheck(90000) 之前。
- 版本与 AstrBot 对应：**0.10.1 仅适用于 AstrBot < 4.30**（元数据 `>=4.29,<4.30`）；**0.10.2 及以上（含 0.11.x、0.12.x）用于 AstrBot >= 4.30**（元数据 `>=4.30,<5`；官方插件间服务需 >=4.30.4，`_special` 选择器需 >=4.30.5）。

### 自动迁移规则

`gate_mode` 为空、`auto` 或非法值时，按旧字段推导一次；`enable=true` 时会在首次群聊判断时把迁移结果写入 `decisions_*.jsonl`（`kind=config_migrated`）：

| 旧配置 | 迁移结果 |
|---|---|
| `enable=false` | `off` |
| `dry_run=true` | `shadow` |
| `send_gate_enable=true` 且 `send_gate_dry_run=true` | `shadow` |
| 其它情况 | `enforce` |

显式填写 `off` / `shadow` / `enforce` 时以显式值为准，不再推导。

### 字段变化

- **`dry_run` / `send_gate_dry_run`**：旧字段，只在 `gate_mode=auto` 迁移时读取，新配置请不要再依赖它们。
- **`send_gate_enforce`**：旧字段，v0.10 不再作为开关，由 `gate_mode` 取代。
- **`send_gate_enable`**：仍决定是否启用统一发送窗口；`gate_mode` 决定它是真实执行还是只观察。
- **`enable`**：仍是最外层开关；`false` 时主动判定层不运行。`gate_mode=auto` 时也会映射为 `off`。

### 推荐升级步骤

1. 备份当前插件配置与 `data/plugin_data/astrbot_plugin_attention_gate/`（尤其是 `decisions_*.jsonl`）。
2. 首轮设置 `gate_mode=shadow`，观察 2–3 天：查看 `decisions_*.jsonl`、`trace.db` 和 WebUI 的判定分布，确认 balanced 的行为符合预期。
3. 如果希望先对比旧行为，可在 shadow 期间用 `decision_policy=legacy`，确认无误后再切 `balanced`。
4. 确认后再把 `gate_mode` 改为 `enforce`，需要统一发送窗口时同时开启 `send_gate_enable`；建议先在 `send_gate_enforce_groups` 中只填一个群灰度。
5. 观察 precheck 的 `cancel` / `drop` 事件，确认撤回、已答、结束场景符合预期。

### 回滚

- 仓库保留 v0.9.4 tag，可直接回退旧版本。
- `gate_mode=off` 可停用新增的判定/复核拦截行为（trace 存储与 WebUI 仍可访问，但不会产生新的判定记录）。
- `decision_policy=legacy` 恢复 v0.9.4 的硬门判定。
- 不想用发送前复核时设置 `precheck_enable=false`；不想用视觉时保持 `vision_enable=false`；不想写 trace 时设置 `trace_enable=false`。

### 兼容与依赖

- 不依赖 `astrbot_plugin_debounce`，也不与其共享模型或数据目录。
- 同一群只保留一个回复闸门：不要同时启用会 stop 同一请求的其它发送门控插件。

---

## 八、追踪与 WebUI

### trace.db

位置：

```text
data/plugin_data/astrbot_plugin_attention_gate/trace.db
```

- SQLite，WAL 模式，读写互不阻塞；`traces` 表存判定主记录，`events` 表存阶段事件。
- 写入只进后台队列，由单独线程批量提交，不阻塞事件循环；写失败只记 debug，不影响门控。
- 读取使用短连接；trace 存储初始化失败时自动降级为空实现。
- 启动时按 `trace_retention_days`（默认 3 天）清理过期记录。

### 默认隐私策略

- 默认不保存聊天正文：`content`、`text`、`prompt`、`completion_text` 统一转成 `content_hash`（sha256 前 16 位）与 `content_len`。
- 打开 `trace_store_content=true` 后才保存正文，且截断到 500 字。
- 图片 URL 去掉 query 参数后保存。
- `trace_enable=false` 时不建立/写入 trace，只保留 `decisions_*.jsonl`。

### 记录阶段

trace 行的 `kind` 为 `decision`；事件阶段按链路实际发生的情况写入：

```text
decision   判定结果与理由
shadow     shadow 模式下的 would_action
release    直接派发路径中请求释放给主模型
precheck   发送前复核结果
cancel     复核拦截
send       发送完成
```

不同链路只包含实际发生的阶段；没有 `trace_id` 的普通请求只写发送门控 JSONL，不写 trace.db。

### WebUI 页面

页面文件：`views/attention-gate/index.html`（遵循 AstrBot **4.30+ 插件页面新规范**：`metadata.yaml` 通过 `views` 声明 `target: plugin_page` 的独立页面与图标 `views/attention-gate/icon.svg`，标题与文案通过 `.astrbot-plugin/i18n/{zh-CN,en-US}.json` 提供，前端优先使用官方 `window.AstrBotPluginView`（`AstrBotPluginPage` 兼容别名），支持 `api.onContext` 实时跟随宿主深浅色主题与语言切换、使用 `api.t` 翻译和官方 `api.download` 下载桥接；宿主 `process_plugin_page_html` 自动为 `/api/plugin/page/bridge-sdk.js` 注入会话 `asset_token`。在 AstrBot 插件管理 → 消息发送门控 中打开「消息门控」页面）。页面通过 AstrBot 官方 bridge SDK（`apiGet` / `apiPost`）与后端通信，所有渲染走 DOM `textContent`（不拼接 `innerHTML`，防聊天正文脚本注入），不依赖外部 CDN。

当前 WebUI 已升级到 v0.13 链路逻辑：

- **漏斗总览（来自 `decisions_*.jsonl` 与 `candidate_pool_*.jsonl`，近 1 小时 / 24 小时 / 7 天可选）**：候选池 `pool_not_chosen` 筛除、预筛 `rerank_low/prefilter_low` 拦截、本地二筛 `local_gate` 跳过（shadow 模式显示 `would_skip` 数）、Jev 实际判定数与回复率、续聊判别 `yes/no/error`、SQLite trace 记录数，并配漏斗比例条。这解决了旧版只看 trace（漏掉池内筛除与部分预判拦截）的问题；
- **续聊退避窗口面板**：实时显示当前活跃窗口（群号、第几档退避、已收集消息条数、距下次判别秒数或等待回复状态、当前链深度与时长）与本次加载以来的运行统计（开窗/判 YES/判 NO/失败/空段跳过/实际续聊发出/@ 让位关闭）以及 **`other_bot_ids` 继承过滤计数**；面板内还内置**历史续聊判定记录表**（默认近 7 天，可按结论 yes/no/error、时间范围、条数筛选，直接读 `decisions_*.jsonl` 台账展示时间、群、结论、批次条数、机器人上句与本批新消息摘要、模型判别理由与所用模型；新记录带批次摘要，早期未存摘要的老记录显示判别理由与时间）；可直接修改并保存 `followup_enabled`、`followup_after_main_reply`、`followup_respect_quiet_hours`、退避梯度、最大轮数、最长总时长、判别超时与判别聊天模型（下拉框为真实聊天模型 Provider，留空跟随主聊）；
- **本地二筛与候选池面板**：显示当前模式、阈值、模型文件是否就绪、训练元信息；可直接切换 `off` / `shadow` / `enforce` 与关键参数保存；
- **判断模型面板**：配置 `decision_backend`（`auto`/`astrbot`/`legacy`）与 `decision_provider_id`；显示题数与兜底接口地址。「测试连接」按钮明确标注「1 次调用，可能计费」并弹出确认框，未确认绝不发起模型调用；
- **最近 Trace 列表与详情**：支持动作筛选、原因关键字（如 `local_gate` / `veto` / `score`）筛选、条数选择，点击展开时间线详情（新记录的详情 `extra` 中包含 `local_gate` 与 `pool` 字段）。主动候选延迟判定的原因栏已修复：入库时占位 `candidate_waiting` 会在判定结束/取消/异常时回填真实 `reason`，列表读取时也会从终态事件回填历史占位行（历史遗留超时未回写的行显示「判定中断（未回写结果）」，仅真正在途 3 分钟内的候选显示「候选等待判定中」）；
- **导出 JSON**：脱敏导出（最多 500 条，不含正文原文）。

页面可勾选「10 秒自动刷新」（默认关闭）；自动刷新时不会覆盖你正在编辑但尚未保存的参数输入框。除用户主动点击「测试连接」并确认外，WebUI 只做只读查询和白名单参数保存。

### Web API 路由

页面内使用相对路径；后端注册在插件名前缀下：

| 路由 | 方法 | 参数 / 说明 |
|---|---|---|
| `/{插件名}/webui/status` | GET | 无（保留兼容） |
| `/{插件名}/webui/stats` | GET | `window=1h\|24h\|7d`（默认 24h，SQLite trace 口径） |
| `/{插件名}/webui/overview` | GET | `window=1h\|24h\|7d`：完整漏斗、候选池统计、本地二筛状态、续聊实时快照、聊天模型列表 |
| `/{插件名}/webui/followup-history` | GET | `limit`、`window=1h\|24h\|7d`（默认 7d）、`verdict=yes\|no\|error`、`group`：读 JSONL 台账的历史续聊判别列表 |
| `/{插件名}/webui/settings` | POST | 仅接受白名单字段（续聊/本地二筛/候选池参数），校验后写入配置并落盘；含未知键或非法值整批拒绝 |
| `/{插件名}/webui/traces` | GET | `limit`（默认 50，上限 200）、`group`、`action`、`since`、`keyword`（原因/动作关键字） |
| `/{插件名}/webui/trace` | GET | `trace_id` |
| `/{插件名}/webui/export` | GET | `days`（默认 3，上限 30），脱敏 |
| `/{插件名}/webui/decision` | GET | 判断模型状态：后端、Provider 列表、默认项、legacy 接口信息 |
| `/{插件名}/webui/decision` | POST | JSON `{backend, provider_id}`，保存判断模型配置 |
| `/{插件名}/webui/decision-test` | POST | **真实调用 1 次判断模型（可能计费）**，前端带确认弹窗 |

路由异常统一收敛为 `{"ok": false, "error": ...}` JSON 返回。除 `decision`（POST）、`decision-test`（POST，有计费提示）和 `settings`（POST，白名单保存）外其余接口只读；不支持 SSE 推送，使用页面手动/10 秒定时刷新。

## 九、日志与诊断

主动决策日志：

```text
data/plugin_data/astrbot_plugin_attention_gate/decisions_YYYYMMDD.jsonl
```

发送门控日志：

```text
data/plugin_data/astrbot_plugin_attention_gate/send_gate_dryrun_YYYYMMDD.jsonl
```

关键字段（示例为 shadow 模式下判定为“本会回复”）：

`decisions_*.jsonl`（主动判定）：

```json
{
  "mode": "shadow",
  "policy": "balanced",
  "action": "shadow",
  "would_action": "reply",
  "reason": "semantic:score(1.82>=1.65)",
  "decision": {"action": "reply", "score": 1.82, "confidence": 0.71},
  "signals": {"already_answered": 0.0, "others_talking": 0.35},
  "trace_id": "9f0c…",
  "content": "消息正文",
  "dry_run": true
}
```

`send_gate_dryrun_*.jsonl`（发送门控）：

```json
{
  "stage": "llm",
  "action": "would_release",
  "kind": "chat",
  "window_count": 2,
  "window_age_ms": 15320,
  "would_wait_ms": 4800,
  "prompt_chars": 812,
  "image_count": 0,
  "onnx_score": 0.98,
  "jev_score": 0.99,
  "dry_run": true,
  "enforce": false
}
```

- `decisions_*.jsonl` 记录群号、发送者、消息内容和判定结果，用于复盘主动回复；`gate_mode=auto` 的迁移事件也会写入（`kind=config_migrated`）。
- `send_gate_dryrun_*.jsonl` 是发送门控的观察/执行日志；默认不记录消息正文，`send_gate_log_content` 打开时才记录前 80 字。
- `trace.db` 是结构化判定链路，可在 WebUI 中查看，也可通过 `webui/export` 脱敏导出。

运行日志中的诊断：

```text
[astrbot_plugin_attention_gate] v0.11.9 已加载 | mode=... | policy=...
[astrbot_plugin_attention_gate] 判断模型: backend=... | provider=... | AstrBot 可用判断模型: ...
send_gate handoff
send_gate model response
shadow would act: ...
```

用于判断请求是否真正交给模型、模型是否返回空回复，以及 shadow 模式下“本会回复”的判定。

请按部署环境的数据保留要求定期清理 `decisions_*.jsonl`、`send_gate_dryrun_*.jsonl` 和 `trace.db`；trace 默认 3 天自动清理，JSONL 不会自动删除。

---

## 十、与其它插件

- **Context Aware**：可选共存；存在时自动注入场景，发送门控不接管其上下文。
- **LivingMemory**：继续注入记忆；发送门控只合并 prompt/图片。
- **quiet_hours**：静默硬门继续生效。
- **suanle_bushuo**：`keep_silent` 仍可最终否决。
- **smart_reply_tag**：普通引用继续工作；主动引用由本插件插入；发送前复核可能按撤回策略去掉引用。
- **recall_cancel**：兼容其撤回通知，通过 `drop_buffered_message` 标记被撤回消息，供发送前复核使用。
- **astrbot_plugin_debounce**：不依赖、不读取其目录/状态/模型，也不与其共享数据目录。
- **其它发送门控插件**：本插件不读取其目录、状态或模型。不要同时启用会 stop 同一请求的发送门控插件；同一群只保留一个回复闸门。

---

## 十一、已知限制

- Jev / AstrBot 判断模型请求失败、超时或限流时，主动判定直接 pass；`decision_backend=auto` 会先回退到 Jev 服务，仍失败才 pass，`astrbot` 模式不回退；
- Jev 完整性失败时按时间窗口释放，不永久阻塞普通聊天；
- 主动候选决策失败时拦截并回滚冷却，不会无决策放行；
- `send_gate_max_wait_seconds` 与 `max_window` 取更小值作为等待上限；主动候选决策宽限另计，最长可能多出 `send_gate_late_decision_grace_seconds`；
- `gate_mode=shadow` 不真正发送、不进入发送窗口（发送窗口不 stop、不 sleep、不改写 `ProviderRequest`）、不写 cooldown/dispatch，只产生 `would_action` 等判定记录；发送窗口的 `would_*` 观察需要同时开启 `send_gate_enable`。主动判定本身仍会按 `active_reply_settle_seconds` 聚合同一轮消息（与 v0.9.4 观察模式一致）；
- 发送前复核只对本插件的回复链路生效：经真实发送窗口释放或主动回复直接派发的请求才有快照；完全绕过本插件的普通请求不触发 precheck；
- precheck 的“生成期间出现新消息”第一版只记录 revalidate，不做 LLM 二次重判；
- 撤回感知依赖 recall_cancel 兼容通知；没有收到通知时按正常消息处理；
- 图片视觉只观察目标消息的图片；引用消息、最近消息等其它图片来源尚未接入，也不会替代主模型的图片输入；
- 视觉只生成图片理解摘要，不做图片生成或编辑；
- 视觉失败按中性处理，不产生硬否决；Provider 不可用或未开启时行为与 v0.9.4 一致；
- WebUI 的 trace / 导出只读（不触发发送、没有 SSE/实时推送，导出为脱敏 JSON，最多 500 条）；判断模型面板可写入 `decision_backend` / `decision_provider_id`，不修改其它插件配置；
- `trace_enable=false` 时只保留 JSONL 日志，WebUI 无数据；
- 只有 `agent_runner.runner_type=local` 会触发 waiting hook；第三方 agent runner 下发送窗口不生效，主动回复退回非延迟判断；
- 群聊中同发送者的原生 follow-up capture 仍可能在 `OnWaitingLLMRequest` 之前消费消息；私聊在门控窗口内由 `send_gate_block_native_followup_private` 阻止，窗口外交给 AstrBot steering 合并进当前轮；
- 图片仍作为附件和合并内容交给主模型；视觉摘要只注入 Jev state，不改变原始请求的图片；
- 重启 AstrBot 后内存缓冲、窗口状态、视觉摘要缓存会清空；
- 判断 / 向量 / 重排 / 视觉 / 续聊判别模型均可通过 Provider ID 配置；在支持 `_special` 选择器的 AstrBot（`>=4.30.5`）中也可在下拉框直接选择 Provider，续聊判别模型（`followup_judge_provider_id`）留空时跟随当前会话主聊模型。判断模型 ID 填错时 `decision_backend=auto` 回退插件内 Jev 服务，`astrbot` 模式直接 pass；
- 不依赖 `astrbot_plugin_debounce`，也不与其共享目录；同一群只保留一个回复闸门。

---

## 十二、开发测试

测试需要 AstrBot 运行环境中的 Python（依赖 `astrbot` 包）：

```powershell
cd AstrBot/data/plugins/astrbot_plugin_attention_gate
python -m unittest discover -s tests -v
```

测试覆盖：

```text
语义判定 balanced / legacy、硬门与软否决、提问救援、本地语义信号、
模式迁移、发送前复核、SQLite trace（脱敏/保留/队列/WAL）、
Web API（trace 只读 + 判断模型读写）与导出脱敏、图片视觉（缓存/超时/失败策略/并发上限）、
请求分类、配置契约、Jev state 裁剪、root/follower 合并、
主动候选共享决策、晚到 root 恢复、late decision、
取消/超时冷却回滚、revalidate、ONNX 模型来源与自动下载、
AstrBot 判断模型的问题/答案转换与后端回退。
```

版本：

```text
v0.11.9
```

---

## 十三、第三方与许可

- 插件代码：MIT License，见 [LICENSE](LICENSE)。
- AstrBot 插件框架：<https://github.com/AstrBotDevs/AstrBot>
- Jev / SystemOne：按所使用服务商的文档和条款配置。
- ONNX 句尾节奏模型：来自 ModelScope 的 `advent259141/astrbot_debouncer_small` 与 `advent259141/astrbot_debouncer_normal`（Apache License 2.0），版权归原作者；本插件只下载和加载，不重新分发模型文件。
- 设计思路参考：`Him666233/astrbot_plugin_group_chat_plus` 的群聊读空气/主动参与机制（AGPL-3.0），以及 `astrbot_plugin_debounce` 的发送窗口思路（AGPL-3.0）。当前插件为独立的 MIT 实现，不包含上述项目的代码，也不依赖其运行；如未来复用其代码或资源，需按 AGPL-3.0 处理并保留版权声明。
- 预筛为可选项：`prefilter_enabled` 默认开启，但 `embedding_provider_id` / `rerank_provider_id` 默认空，未配置时跳过向量/重排，直接交给 Jev。
