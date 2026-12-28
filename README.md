# 消息门控（astrbot_plugin_attention_gate）

基于 **LLM Planner / Replyer 解耦架构** 的 AstrBot 主动回复与续聊门控插件（适配 AstrBot 4.30+）。

把「该不该开口」和「怎么把话说好」拆成两步：**由一个职责单一的轻量多模态判词模型（Planner）先裁决是否插话，判 YES 才交给主聊天模型（Replyer）生成正文**；判 NO 的请求直接拦截丢弃，不消耗主模型生成。主动回复 Planner 与续聊窗口判词**共用同一个判词模型配置**，全插件配置项精简为 **72 个**。

---

## 1. 架构与完整链路

```
群友/群 Bot 消息
   │
   ├─ 本地硬规则过滤（零模型消耗）：冷却/小时上限/静默时段、跳过指向别人的 @、
   │  「别插话/闭嘴」显式指令拦截
   ↓
1. 候选池合并（candidate_pool_mode，纯本地）
   │  在窗口内合并同一人连续短句、筛选最值得回应的突发消息，减少跨人抢话
   ↓
2. 消息防抖窗口（send_gate，本地 ONNX 节奏模型辅助）
   │  等待对方把话说完（默认最短安静 8 秒，可合并同一人等待期间发来的补充与图片）
   ↓ 防抖窗口结束，即将放行时
3. LLM Planner 主动判词（planner.py，统一判词模型）
   │  输入：角色人格 + 兴趣引力层 + 近期上下文（带 [Bot]/[回我]/[回别人]/(我) 标签）+ 候选目标与原图
   │  输出 JSON：{"should_reply": true/false, "reason": "简短理由"}
   ↓ 仅当 Planner 判 YES
4. Replyer（主聊天模型）生成正文
   │  收到干净的触发提示（含 Planner 接话方向与目标消息）及正常会话上下文
   ↓
5. 发送前二次护栏（precheck）与原生标签/引用处理
   │  撤回处理、他人已答重复度检查、guard_on_new（对方已喊「算了/晚安」等收尾则取消发送、
   │  话题已翻篇时剥掉旧引用）
   ↓
真实发出

【并行：续聊窗口（followup.py）】
Bot 主动回复或正常回复发出后 → 开启按梯度退避的缓存窗口（默认 30/60/90s）
→ 收进窗口内的新消息由【同一个统一判词模型】守门（附带 Bot 上句、触发源前情与上下文、兴趣偏好）
→ 判 YES 才投递 Replyer（附实时群聊上下文，由主模型决定自然接话或 keep_silent）。
```

### 为什么这样设计（设计要点）
- **场合理解力 > 概率阈值**：传统概率判别只看单句的孤立概率分，遇到「悼念场合」「两人私聊互怼」「接错说话对象」容易因为局部高分而插嘴；LLM Planner 直接读懂上下文关系和语境氛围。
- **防抖与判词各司其职**：不反复调 LLM 判断「说完没有」，而是靠本地 8 秒安静窗口 + ONNX 句尾节奏模型免费防抖，话凑齐后再让 Planner 判一次，省钱且响应稳定。
- **失败一律 fail-silent**：判词超时、接口异常或 JSON 解析失败时一律按「不接（NO）」处理，宁可少说也不乱插话。

---

## 2. 人格与兴趣层对齐（防止变成「逢梗必接」的接梗机器）

换用大模型判词后，如果只给一句「这个梗好笑吗」，模型很容易变成什么梗都凑一句的捧哏机。本插件把 `persona`、`interest_groups`、`group_topic_schemes` 全部注入 **主动 Planner 和续聊判词**，并采用以下分寸原则（根据真实群聊回放统计调校）：

1. **兴趣是「引力」，不是「话题黑名单」**：
   - 真实群聊中，真人本身就会回应大部分梗图、美食、日常吐槽（回放中这些类别 90 秒内真人接话率约 78%~91%）。如果把低权重或标了「被动」的话题一刀切判死，Bot 会异常沉默、不像活人。
   - 因此 **权重代表偏爱程度（引力强弱）**：权重高（如 ≥60）的兴趣与群主动话题是角色更愿意主动开口的方向；权重低或标「|被动」的方向归为「随缘/被动」——**不主动刻意挑头，但内容真有亮点时照样能接**。
2. **反「万能捧哏」**：如果一条消息只能让人想到一句放之四海皆准的客套（「哈哈哈确实」「笑死」「太离谱了吧」「抱抱」），而没有角色自己的具体联想或反应，Planner 倾向判 NO（对应人设原则「冷场就让它冷着」）。
3. **反「同质化补刀」与「Bot 合唱」**：在多个 AI 共存的群里，梗抛出后几秒内就常有大量其它 Bot 接梗。判词会观察上下文中目标之后的发言：如果梗已经被别的群友或别的 Bot 说烂了、或者话题已沦为纯 `[Bot]` 互相起哄现场，就不再挤进去做第 N 个接梗复读机。
4. **说话对象归属（主动与续聊双重把关）**：语义上明显在回某一句特定的话（比如前一个人刚抛出论断、后一个人紧跟「假的吧」）即使没有引用/@，也优先按两人对话理解；续聊每轮发出新回复后会清理「说话前已到达的旧消息」，避免跨时序认错对象。

### 兴趣配置格式
- `interest_groups`：列表项含 `name`（方向名）、`weight`（0~100 权重，引力参考）、`keywords`（关键词列表，辅助判词理解该方向含义）、`proactive`（`true` 表示可主动接；`false` 表示被动兴趣，不主动挑头）。
- `group_topic_schemes`：按群配置话题方向，每条话题写法为 `方向名|权重|关键词1,关键词2` 或末尾加 `|被动`（如 `群友日常|45|今天,下班|被动`）。开源默认两者均为空，留空时 Planner 按 `persona` 文本判断兴趣。

---

## 3. 安装与快速上手

1. **环境要求**：AstrBot `>=4.30,<5`（支持 OneBot/aiocqhttp 等群聊平台适配器）。
2. **安装**：在 AstrBot 管理面板「插件管理 → 安装插件」上传 Release 中的 zip 包。
3. **最少必要设置**（在插件原生配置页或 WebUI 设置）：
   - `gate_mode`：设为 **`enforce`**（开源默认 `auto` 是保守 shadow 观察模式，不会真实拦截）。
   - `judge_provider_id`：在 Provider 下拉框选一个**便宜快速的多模态聊天模型**（用于判词，支持直接看图）。留空时会自动沿用已有的 `followup_judge_provider_id` 配置，若仍为空则使用当前会话模型。
   - 推荐同步开启：`candidate_pool_mode` 设为 **`enforce`**、`send_gate_enable` 设为 **`True`**（默认 `send_gate_min_wait_seconds` 为 8 秒防抖）。
   - 填好 `persona`（角色人格）与可选的 `interest_groups` / `group_topic_schemes`。

---

## 4. 配置项总表（共 72 项，与 `_conf_schema.json` 实时一致）

#### 【基础】（6 项）

| 配置键 | 说明 | 默认值 |
| --- | --- | --- |
| `enable` | 启用注意力门控主动回复 | true |
| `gate_mode` | 运行模式（off / shadow / enforce / auto） | `auto` |
| `dry_run` | 只判断不发送（旧字段，已由 gate_mode 统一） | true |
| `enabled_groups` | 群聊白名单 | [] |
| `other_bot_ids` | 其他 Bot 的 QQ 号 | [] |
| `bot_names` | Bot 的称呼 | [] |

#### 【判词模型】（3 项）

| 配置键 | 说明 | 默认值 |
| --- | --- | --- |
| `judge_provider_id` | 统一判词模型 Provider（Planner 与续聊共用） | 空字符串 |
| `judge_timeout_seconds` | 判词模型单次调用超时（秒） | 20.0 |
| `planner_context_items` | 主动 Planner 读取的近期上下文条数 | 14 |

#### 【人格与兴趣】（4 项）

| 配置键 | 说明 | 默认值 |
| --- | --- | --- |
| `persona` | 角色人格简介（传给 Planner 与续聊判词） | `群聊助手，语气自然、简洁、友好；先理解上下文，再决定是否参与；不主动刷屏，也不为了参与硬找话说。` |
| `interest_groups` | 全局兴趣引力层（供 Planner 与续聊判词对齐，非话题禁区） | [] |
| `group_topic_schemes` | 分群兴趣话题层（供 Planner 与续聊判词对齐） | [] |
| `prompt_context_mode` | 主动回复 prompt 上下文模式 | `auto` |

#### 【回复护栏】（13 项）

| 配置键 | 说明 | 默认值 |
| --- | --- | --- |
| `cooldown_seconds` | 主动回复冷却秒数 | 120 |
| `hourly_limit` | 单群每小时主动次数上限 | 15 |
| `density_window_seconds` | 回复密度窗口（秒） | 900 |
| `density_max_dispatches` | 窗口内最多主动回复次数 | 2 |
| `skip_directed_messages` | 跳过指向别人的消息（总开关） | true |
| `skip_single_at_messages` | 跳过裸 @ 单人他人的消息 | true |
| `context_window` | 注入 Replyer 触发提示的近期对话窗口条数 | 20 |
| `proactive_reply_mode` | 主动回复的提及方式 | `auto` |
| `quote_target_enabled` | 主动回复强制引用目标消息（旧字段） | true |
| `active_reply_settle_seconds` | 主动判断等待秒数 | 10.0 |
| `active_reply_wait_max_messages` | 等待窗口最多收集消息数 | 20 |
| `decision_explicit_stop_hard` | 硬拦「别插话/闭嘴」指令 | true |
| `use_main_chat_provider` | 主动回复使用主聊天模型 | true |

#### 【候选池】（6 项）

| 配置键 | 说明 | 默认值 |
| --- | --- | --- |
| `candidate_pool_mode` | 候选池模式（off / shadow / enforce） | `off` |
| `candidate_pool_window_seconds` | 候选池窗口（秒） | 8.0 |
| `candidate_pool_max` | 候选池最多收集条数 | 8 |
| `candidate_pool_override_margin` | 候选池覆盖先到所需的最小分差 | 0.5 |
| `candidate_pool_merge_seconds` | 同发送者连续消息合并窗口（秒） | 6.0 |
| `candidate_pool_groups` | 候选池 enforce 生效群 | [] |

#### 【续聊】（8 项）

| 配置键 | 说明 | 默认值 |
| --- | --- | --- |
| `followup_enabled` | 启用主动回复后的退避缓存窗口 | true |
| `followup_after_main_reply` | 主线回复后也开启续聊窗口 | true |
| `followup_backoff_seconds` | 退避时间梯度（秒） | [30, 60, 90] |
| `followup_max_chain_rounds` | 最大连续自动跟进轮数 | 3 |
| `followup_max_chain_seconds` | 连续自动跟进最长总时长（秒） | 900 |
| `followup_reply_timeout_seconds` | 等待实际回复发出的超时（秒） | 120.0 |
| `followup_respect_quiet_hours` | 遵守 quiet_hours 静默时段 | true |
| `followup_ignore_uids` | 额外不进缓存的 QQ 号 | [] |

#### 【发送前复核】（6 项）

| 配置键 | 说明 | 默认值 |
| --- | --- | --- |
| `precheck_enable` | 启用发送前二次检查 | true |
| `precheck_recall_policy` | 目标被撤回时的策略 | `reaction_allowed` |
| `precheck_answered_policy` | 他人已回答时的策略 | `allow_if_value` |
| `precheck_closed_policy` | 话题明确结束时的策略 | `drop` |
| `precheck_new_message_policy` | 生成期间出现新消息时的策略 | `guard_on_new` |
| `precheck_duplicate_threshold` | 重复回答相似度阈值 | 0.62 |

#### 【发送门控】（22 项）

| 配置键 | 说明 | 默认值 |
| --- | --- | --- |
| `send_gate_enable` | 启用统一消息发送/防抖窗口 | false |
| `send_gate_enforce` | 启用真实窗口发送（旧字段） | false |
| `send_gate_enforce_groups` | 真实窗口生效群 | [] |
| `send_gate_enforce_private` | 真实窗口处理私聊 | false |
| `send_gate_dry_run` | 发送门控 dry-run（旧字段） | true |
| `send_gate_block_native_followup_private` | 阻止原生 follow-up capture 接管私聊 | true |
| `send_gate_min_wait_seconds` | 防抖安静等待秒数 | 8 |
| `send_gate_max_wait_seconds` | 真实窗口总等待上限（秒） | 20 |
| `send_gate_max_window_seconds` | 窗口硬上限（秒） | 20 |
| `send_gate_late_decision_grace_seconds` | 主动决策宽限（秒） | 8 |
| `send_gate_candidate_pending_timeout_seconds` | 主动候选待处理超时（秒） | 60 |
| `send_gate_cleanup_seconds` | lane 清理时间（秒） | 180 |
| `send_gate_onnx_enable` | 启用 ONNX 句尾节奏 | false |
| `send_gate_onnx_model_path` | ONNX 模型目录 | 空字符串 |
| `send_gate_onnx_auto_download` | 自动下载 ONNX 模型 | true |
| `send_gate_onnx_download_timeout_seconds` | ONNX 下载超时（秒） | 120 |
| `send_gate_onnx_model_type` | ONNX 模型类型 | `normal` |
| `send_gate_onnx_low_threshold` | ONNX 低分阈值 | 0.35 |
| `send_gate_onnx_low_wait_seconds` | ONNX 低分延长时间（秒） | 6 |
| `send_gate_enabled_groups` | 观察范围群（仅 dry-run） | [] |
| `send_gate_observe_private` | 观察私聊请求（仅 dry-run） | true |
| `send_gate_log_content` | 日志记录消息前缀 | false |

#### 【观测】（4 项）

| 配置键 | 说明 | 默认值 |
| --- | --- | --- |
| `trace_enable` | 启用 SQLite 请求追踪 | true |
| `trace_retention_days` | trace 保留天数 | 3 |
| `log_retention_days` | 按日日志保留天数 | 7 |
| `trace_store_content` | 在 trace 中保存消息正文 | false |

---

## 5. 判词成本与速度说明

- **主动 Planner 每次判词**：输入约为「系统判词规则（约 1200 字）+ persona/兴趣层 + 14 行上下文 + 目标文本与图片（最多 2 张压缩图）」，输出限制为 1 行 JSON（约 20~50 token）。实测单次耗时约 **2~4 秒**。
- **续聊判词**：同样走该统一模型，单次成本与延迟相近。
- **省钱手段**：
  - 冷却、小时上限、密度上限、明确指向别人的消息、`别插话` 指令等全部在本地免费拦截，不调用判词模型；
  - 候选池与防抖窗口把连发短句合并后再判，避免一句话拆成五段重复判五次；
  - 判词超时默认 `judge_timeout_seconds = 20` 秒，超时立即按不接处理，绝不长时间卡住群聊请求。

---

## 6. WebUI 观测面板

安装后在 AstrBot 面板进入插件的「消息门控」页面（共 4 个页签）：
- **链路总览**：候选池筛除数、本地预过滤拦截数、Planner 判词数与放行率、续聊判词 YES/NO 比与漏斗条形图。
- **续聊窗口**：查看当前正在运行的续聊窗口、剩余判词倒计时与历史判词记录，调整续聊退避参数。
- **门控与模型**：设置候选池参数、续聊开关与**统一判词模型配置**（选择 Provider、超时、上下文条数，查看今日 Planner 判词统计）。**本面板不提供任何会自动发起真实模型调用的测试按钮**。
- **日志与导出**：按动作/原因/群号检索请求 Trace、查看详情与导出 JSON。

---

## 7. 数据与日志文件

插件数据目录（`data/plugin_data/astrbot_plugin_attention_gate/`）：
- `decisions_YYYYMMDD.jsonl`：每次主动判词、拦截、放行、续聊判词的结构化账本（含模型给出的简短理由，按日保留，可用 `log_retention_days` 调整）。
- `candidate_pool_YYYYMMDD.jsonl`：候选池各窗口选择与覆盖记录。
- `traces.db`：SQLite 请求追踪库（受 `trace_enable`、`trace_retention_days` 控制）。

---

## 8. 开发与测试

项目包含完整的离线测试套件（无需真实模型密钥，全部 mock 判词响应）：

```bash
pytest -q
ruff check .
```

License 沿用仓库根目录开源许可声明。
