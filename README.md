# 消息门控（astrbot_plugin_attention_gate）

基于 **MaiBot 风格 LLM Planner / Replyer 解耦架构** 的 AstrBot 主动回复与续聊门控插件（适配 AstrBot `>=4.30,<5`）。

由一个多模态轻量判词模型扮演**角色本人（Planner）**，结合人格、行为准则、兴趣偏好、近期群聊与「历史行动思考记录」决定下一步动作（`reply` / `no_reply` / `wait`）；判 `reply` 才由主聊天模型（Replyer）按 Planner 给出的意图方向生成正文。主动候选与续聊窗口**共用同一个判词模型配置与同一个 Planner 核心**。

---

## 1. 核心架构（对齐 MaiBot 机制）

```
入站消息 → 本地规则过滤（冷却/时段/指向别人的 @/「别插话」硬指令，零模型调用）
   ↓
1. 候选池合并（本地零成本：突发消息合并去重）
   ↓
2. 消息防抖窗口（send_gate + ONNX 本地节奏模型）
   • 普通开放消息：默认安静等 8 秒（可合并补充发言与图片）
   • 明确 @ 或引用本机器人：快速响应，安静上限默认 3.5 秒（send_gate_direct_reply_min_wait_seconds）
   ↓
3. 统一 LLM Planner（planner.py，第一人称决策）
   输入 = persona(性格) + behavior_style(行为准则) + group_chat_prompt(群聊注意力准则)
          + 兴趣偏好（自然语言引力）+ plan_log(最近行动与思考记录) + 近期上下文（名字(你)/[Bot]/[回我]/m编号）
          + 目标消息与原图 + inner_habitat 内生心情状态（如已安装，纯内存只读）
   输出 = thought(简短心声) + JSON:
          { "action": "reply" | "no_reply" | "wait",
            "target_message_id": "m2",
            "reply_intent": "想表达的方向（不写台词）",
            "reply_style": "简短表达" | "正常回复" }
   ↓ 仅当 Planner 选 reply
4. Replyer（主聊天模型）
   接收官方 reply_group 式触发提示（带 (你) 的对话流 + 「引起了你的注意」+「你的想法」+「回复意图方向」+ 表达风格），
   同时带有本插件写入的回复契约标记（reply_turn_mode / reply_context_injected / reply_target_id），
   下游插件（suanle_bushuo / reply_budget / context_aware / smart_reply_tag / better_qq_chat）据此协同不抢决策、不重复塞上下文。
```

### 机器人防护（四层硬拦截，`other_bot_ids`）
- **名单 Bot 绝不成为回复对象**：名单 `other_bot_ids` 里的 QQ 号（其它 AI 机器人）发来的所有消息（**包括它们 @ 或引用我们**）在入站处只做上下文缓冲并立即阻断 AstrBot 原生主线唤醒；
- **续聊目标池物理剔除**：续聊窗口只把真人发言放进待判目标池；名单 Bot 的话仅进背景区供理解气氛；若窗口内只有 Bot 发言则零模型调用直接判 `no_reply`；
- **投递硬闸**：投递前与目标选择结果双校验，若目标命中名单 Bot 一律硬否决。名单内容本身不受代码修改。

### 为什么这样比「打分裁判」更不容易变成接梗机器
- **有「自我记忆」（`plan_log`）**：Planner 每次判词都能看到最近 6 条自己的想法与动作结果（比如「刚才已经说过话了」「刚才觉得不适合接」），不再每次都失忆地重新发现「这梗好笑」。
- **行为准则与表达风格分离**（对齐 MaiBot）：`behavior_style` 管「动不动」（默认准则：只在有话想说时才开口，不会没话题硬找话题），`reply_style` 管「怎么说」。兴趣偏好只作口味引力参考，不展示机械权重分。
- **Planner 负责「值不值得说」，下游负责「怎么说好」**：通过回复契约（`reply_turn_mode`），Planner 放行后 `suanle_bushuo` 和 `reply_budget` 不再反复劝主模型 `keep_silent`（普通非门控轮次仍保留原有沉默能力）。
- **第一人称自然思考**：先写心声再选动作，不给判词设置「20 字内模板理由」的硬压缩，理由真实反映角色想法。
- **fail-silent 兜底**：超时、网络异常或输出无法解析为合法 JSON 时一律判 `no_reply`，宁可少说也不乱插。

---

## 2. 安装与快速上手

1. 在 AstrBot 插件管理上传 zip 包安装（要求 AstrBot `>=4.30,<5`）。
2. 最少必要配置：
   - `gate_mode`：设为 **`enforce`**（开源默认 `auto` 按 `dry_run` 推导，默认只观察不拦截）。
   - `judge_provider_id`：选择一个便宜快速的多模态聊天模型（如 Flash 系列）；留空自动沿用已有的续聊判词模型配置，仍为空则用当前会话模型。
   - `persona`：填写角色性格简介；推荐按需补充 `behavior_style`（她的行动准则，例如何时想开口、何时安静看戏）。
   - 推荐开启：`candidate_pool_mode = "enforce"`、`send_gate_enable = True`（默认 8 秒普通防抖、3.5 秒被 @ 防抖）。
3. `other_bot_ids`：如果群里有其它 AI 机器人，建议配置它们的 QQ 号列表。标记为 `[Bot]` 的消息仍会进入上下文供理解现场，但 Planner 会对纯 Bot 起哄捧场自动保持距离。

---

## 3. 配置项总表（共 76 项，与 `_conf_schema.json` 同步）

#### 【基础】（6 项）

| 配置键 | 说明 | 默认值 |
| --- | --- | --- |
| `enable` | 启用注意力门控主动回复 | `true` |
| `gate_mode` | 运行模式（off / shadow / enforce / auto） | `auto` |
| `dry_run` | 只判断不发送（旧字段，已由 gate_mode 统一） | `true` |
| `enabled_groups` | 群聊白名单 | `[]` |
| `other_bot_ids` | 其他 Bot 的 QQ 号 | `[]` |
| `bot_names` | Bot 的称呼 | `[]` |

#### 【判词模型】（3 项）

| 配置键 | 说明 | 默认值 |
| --- | --- | --- |
| `judge_provider_id` | 统一判词模型 Provider（Planner 与续聊共用） | 空字符串 |
| `judge_timeout_seconds` | 判词模型单次调用超时（秒） | `20.0` |
| `planner_context_items` | 主动 Planner 读取的近期上下文条数 | `14` |

#### 【人格与兴趣】（7 项）

| 配置键 | 说明 | 默认值 |
| --- | --- | --- |
| `persona` | 角色人格简介（传给 Planner 与续聊判词） | `群聊助手，语气自然、简洁、友好；先理解上下文，再决定是否参与；不主动刷屏，也不为了参与硬找话说。` |
| `behavior_style` | Planner 行动准则（何时参与、何时保持安静） | `会在群里自然地看大家聊天；别人明确在跟我说话、或是聊到我感兴趣且有真实表达欲的话题时自然会想接；如果没有想参与的话题，就安静沉默，不会没话题硬找话题，有自己的节奏。` |
| `reply_style` | Replyer 表达风格（怎么说话） | 空字符串 |
| `group_chat_prompt` | 群聊通用注意力准则 | `下面是聊天中的内容，包含文字、图片和表情包等消息。
回复尽量简短一些，最好一次对一个话题进行回复，但要考虑不同群友发言之间的交互，免得啰嗦或者回复内容太乱。
根据聊天内容自由发挥，日常不浮夸，不要刻意找话题。
不用刻意回复其他人发送的表情包。如果有人不理你，就不要强行回复，回复前读空气。
不要每个人的消息都回复，适当保持沉默看戏，也可以自然顺着正在进行的聊天内容接一句或提出一个问题。` |
| `interest_groups` | 全局兴趣引力层（供 Planner 与续聊判词对齐，非话题禁区） | `[]` |
| `group_topic_schemes` | 分群兴趣话题层（供 Planner 与续聊判词对齐） | `[]` |
| `prompt_context_mode` | 主动回复 prompt 上下文模式 | `auto` |

#### 【回复护栏】（13 项）

| 配置键 | 说明 | 默认值 |
| --- | --- | --- |
| `cooldown_seconds` | 主动回复冷却秒数 | `120` |
| `hourly_limit` | 单群每小时主动次数上限 | `15` |
| `density_window_seconds` | 回复密度窗口（秒） | `900` |
| `density_max_dispatches` | 窗口内最多主动回复次数 | `2` |
| `skip_directed_messages` | 跳过指向别人的消息（总开关） | `true` |
| `skip_single_at_messages` | 跳过裸 @ 单人他人的消息 | `true` |
| `context_window` | 注入 Replyer 触发提示的近期对话窗口条数 | `20` |
| `proactive_reply_mode` | 主动回复的提及方式 | `auto` |
| `quote_target_enabled` | 主动回复强制引用目标消息（旧字段） | `true` |
| `active_reply_settle_seconds` | 主动判断等待秒数 | `10.0` |
| `active_reply_wait_max_messages` | 等待窗口最多收集消息数 | `20` |
| `decision_explicit_stop_hard` | 硬拦「别插话/闭嘴」指令 | `true` |
| `use_main_chat_provider` | 主动回复使用主聊天模型 | `true` |

#### 【候选池】（6 项）

| 配置键 | 说明 | 默认值 |
| --- | --- | --- |
| `candidate_pool_mode` | 候选池模式（off / shadow / enforce） | `off` |
| `candidate_pool_window_seconds` | 候选池窗口（秒） | `8.0` |
| `candidate_pool_max` | 候选池最多收集条数 | `8` |
| `candidate_pool_override_margin` | 候选池覆盖先到所需的最小分差 | `0.5` |
| `candidate_pool_merge_seconds` | 同发送者连续消息合并窗口（秒） | `6.0` |
| `candidate_pool_groups` | 候选池 enforce 生效群 | `[]` |

#### 【续聊】（8 项）

| 配置键 | 说明 | 默认值 |
| --- | --- | --- |
| `followup_enabled` | 启用主动回复后的退避缓存窗口 | `true` |
| `followup_after_main_reply` | 主线回复后也开启续聊窗口 | `true` |
| `followup_backoff_seconds` | 退避时间梯度（秒） | `[30, 60, 90]` |
| `followup_max_chain_rounds` | 最大连续自动跟进轮数 | `3` |
| `followup_max_chain_seconds` | 连续自动跟进最长总时长（秒） | `900` |
| `followup_reply_timeout_seconds` | 等待实际回复发出的超时（秒） | `120.0` |
| `followup_respect_quiet_hours` | 遵守 quiet_hours 静默时段 | `true` |
| `followup_ignore_uids` | 额外不进缓存的 QQ 号 | `[]` |

#### 【发送前复核】（6 项）

| 配置键 | 说明 | 默认值 |
| --- | --- | --- |
| `precheck_enable` | 启用发送前二次检查 | `true` |
| `precheck_recall_policy` | 目标被撤回时的策略 | `reaction_allowed` |
| `precheck_answered_policy` | 他人已回答时的策略 | `allow_if_value` |
| `precheck_closed_policy` | 话题明确结束时的策略 | `drop` |
| `precheck_new_message_policy` | 生成期间出现新消息时的策略 | `guard_on_new` |
| `precheck_duplicate_threshold` | 重复回答相似度阈值 | `0.62` |

#### 【发送门控】（23 项）

| 配置键 | 说明 | 默认值 |
| --- | --- | --- |
| `send_gate_enable` | 启用统一消息发送/防抖窗口 | `false` |
| `send_gate_enforce` | 启用真实窗口发送（旧字段） | `false` |
| `send_gate_enforce_groups` | 真实窗口生效群 | `[]` |
| `send_gate_enforce_private` | 真实窗口处理私聊 | `false` |
| `send_gate_dry_run` | 发送门控 dry-run（旧字段） | `true` |
| `send_gate_block_native_followup_private` | 阻止原生 follow-up capture 接管私聊 | `true` |
| `send_gate_min_wait_seconds` | 防抖安静等待秒数 | `8` |
| `send_gate_max_wait_seconds` | 真实窗口总等待上限（秒） | `20` |
| `send_gate_max_window_seconds` | 窗口硬上限（秒） | `20` |
| `send_gate_late_decision_grace_seconds` | 主动决策宽限（秒） | `8` |
| `send_gate_candidate_pending_timeout_seconds` | 主动候选待处理超时（秒） | `60` |
| `send_gate_cleanup_seconds` | lane 清理时间（秒） | `180` |
| `send_gate_onnx_enable` | 启用 ONNX 句尾节奏 | `false` |
| `send_gate_onnx_model_path` | ONNX 模型目录 | 空字符串 |
| `send_gate_onnx_auto_download` | 自动下载 ONNX 模型 | `true` |
| `send_gate_onnx_download_timeout_seconds` | ONNX 下载超时（秒） | `120` |
| `send_gate_onnx_model_type` | ONNX 模型类型 | `normal` |
| `send_gate_onnx_low_threshold` | ONNX 低分阈值 | `0.35` |
| `send_gate_onnx_low_wait_seconds` | ONNX 低分延长时间（秒） | `6` |
| `send_gate_enabled_groups` | 观察范围群（仅 dry-run） | `[]` |
| `send_gate_observe_private` | 观察私聊请求（仅 dry-run） | `true` |
| `send_gate_log_content` | 日志记录消息前缀 | `false` |
| `send_gate_direct_reply_min_wait_seconds` | 被 @/引用时的防抖上限（秒） | `3.5` |

#### 【观测】（4 项）

| 配置键 | 说明 | 默认值 |
| --- | --- | --- |
| `trace_enable` | 启用 SQLite 请求追踪 | `true` |
| `trace_retention_days` | trace 保留天数 | `3` |
| `log_retention_days` | 按日日志保留天数 | `7` |
| `trace_store_content` | 在 trace 中保存消息正文 | `false` |

---

## 4. 多插件协同约定（统一回复契约）

若本地同时安装了 `suanle_bushuo`、`reply_budget`、`context_aware`、`smart_reply_tag`、`better_qq_chat` 对应支持版本（`suanle_bushuo >= v0.1.5`、`reply_budget >= 0.6.10`、`context_aware >= 3.11.3`、`smart_reply_tag >= v1.2.1`、`better_qq_chat >= 0.7.4`），它们会自动读取本插件写入的 `reply_turn_mode` / `reply_context_injected` 契约：
- Planner 已放行的轮次：下游只提供篇幅/标签/心情等辅助，不再重复劝沉默或重复注入整段场景；
- 普通聊天轮次：各插件原有行为完全不变，向后兼容。
若本地未安装这些插件，门控依然独立完整工作。

---

## 5. 判词成本与耗时实测

- **单次判词**：输出为简短思考 + 一行 JSON（几十 token）；实测 `kimi-k3.2-flash` 耗时约 **2~3.5 秒**。
- **省钱设计**：本地硬规则过滤、候选池合并、8 秒/3.5 秒防抖合并都发生在调 LLM 之前；续聊窗口内空批次不调模型；Planner 判 `no_reply` 时直接关闭续聊退避链不再空跑。

---

## 6. 离线测试

```bash
pytest -q
ruff check .
```
所有测试均为离线 mock，不会调用真实模型 API。
