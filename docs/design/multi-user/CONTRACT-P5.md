# 第五期开发契约：每日催办、QQ 私聊通道、回复即停、去重补强

本文是第五期各会话的共同依据。`CONTRACT.md`（硬约束 1–17）与 `CONTRACT-P2.md`（硬约束 18–26、「接口登记」）全部继续有效；本文只写新增和变更的部分。`CONTRACT-P2.md`「已定事项」第 12 条（QQ 私聊推送只发给初始 owner）由本文取代。

功能参考了 PR #14（外部贡献，Node 实现，按不可信代码处理：不运行、不合并、不复制代码）。本期用 Python 在多用户版本里重写，方向由仓库主人确认。起草时拿不准的 8 个问题已有结论，见文末「已定事项」。

**不做**：PR 里所有群内功能（@ 机器人聊天、`/sum`、群内定时提醒、关键词自动回复、入群欢迎）。

**起草时的代码现状**（2026-12-22，第二期正在同一工作区实现；本期在第三期之后开工，G4 开工时以代码为准）：

- `NotifyService.send_reminders(user_id)` 每 10 分钟扫一次，对 24 小时内开始或截止的活跃相关事务，开始、截止各提醒一次，去重键 `reminder:{item_id}:{start|deadline}:{时刻}:{渠道}`；失败由下一轮扫描重试，上限 `MAX_NOTIFY_ATTEMPTS = 4`。即时、改期、摘要由 `retry_failed` 每 5 分钟补发，窗口 6 小时。
- `notification_log` 以 `(user_id, dedup_key)` 唯一；`claim` 占键、`finish` 写结果。`Notifier.send` 返回 `False` 表示该用户没开这个渠道，不留记录。
- `QQPrivateNotifier` 只发给初始 owner，由 `QQ_PUSH_ENABLED` / `QQ_PUSH_USER_ID` 开启；`SyncService.send_private_message` 已用消息段数组，但丢弃了返回的 `message_id`。
- `IngestService.ingest_event` 丢弃所有非群消息。`OneBotClient` 逐条 `await` 事件回调，所以回调里不能久等。
- `ItemService.upsert` 在一个会话里查重、写入、排队推送并提交。`Pipeline` 每个用户一把 `asyncio.Lock`、候选逐个写入，所以**单进程内**没有 PR 那种「两条转发并发都推送」的问题；数据库层没有保证。
- `quota_dao.lock_user(session, user_id)` 用不改值的 UPDATE 占住账号行，SQLite 与 PostgreSQL 都有效，本期直接复用。
- 第二、三期已提交，迁移 head 是 `c1f6a9e3d724`（`item_source_message_index`）。
- `origin/main` 的 PR #7–#13 已在分支 `xiaocLoveMoney/multi-user-merge-main` 合入，会并回工作区（`I-merge-main-report.md`）。与本期有关的：
  - `BulkService` 批量确认、忽略与限时撤销；撤销靠 `status`、`is_relevant`、`gmt_modified` 三项都没变来判断。
  - `item_routes.py` 已有返回列表页的公共函数 `_list_return_query`、`_list_redirect`。
  - 模型换算相对时间以**消息发出时间**为基准，不再用处理时刻；群内讨论里跨天的发言带日期。
  - 按来源频控用 `api/client_ip.py` 的 `client_key`（IPv6 归并到 /64），审计用 `client_ip`。

## 硬约束（第五期新增，编号接第二期）

27. **只发私聊、只发给一个号**：
    - 会改变 QQ 状态的 OneBot 动作只允许 `send_private_msg`。`ActionName` 里不得出现群发、@、加好友、处理请求一类的动作，用测试断言。
    - 收件人只能取自该用户当前保存的收件 QQ 号；唯一例外是验证码，发给该用户待验证记录里的号。两者都由服务从库里读，发送接口不接收调用方传入的 QQ 号。参数只有 `user_id` 与 `message`，不带 `group_id`（不走群临时会话）。
    - 不加好友，不查好友列表。
28. **默认关闭，确认后才开**：
    - 开启渠道或更换收件号时，表单必须带风险确认勾选，服务端校验，缺了就拒绝保存。
    - 页面写明三件事：会用你自己的 QQ 号主动发私聊，有风控甚至封号的风险；收件号必须是你的好友；收件号能看到你的待办标题，还能停止催办，所以只填你自己的号。不论是否要求验证，这句提示都显示。
    - 系统设置「要求验证收件号」打开时，还要填回发到收件号的验证码才生效，见「收件号验证」。默认不要求。
    - 初始 owner 用环境变量开启的，视为已确认风险。
    - 每次开启、关闭、换号写审计 `qq_push.update`，`detail` 只记动作，不记号码。
29. **发送限额是持久的**：
    - 每小时、每天条数上限与最小间隔由数据库里的预占记录判断，重启不清零，并发下不超发。推送、测试、验证码、命令回复都计数。
    - 免打扰时段不主动发；用户当场触发的（命令回复、测试、验证码）不受免打扰限制。
    - 被限额或免打扰挡住的推送**不算失败次数、也不算发过**，留待重试；过期仍没送达、其他渠道也没送达的，进每日摘要。
30. **不解析 CQ 码**：发出的 `message` 一律是消息段数组，本期只有 `text` 段。标题、摘要、地点先 `to_single_line` 再 `mask_text`。程序不往 QQ 消息里加链接。
31. **入站私聊**：
    - 只处理同时满足「私聊门槛」一节全部条件的消息，其余私聊丢弃。
    - 不论处理与否，私聊内容不落库、不进日志、不进模型、不进异常信息；日志只记 `user_id`、命令类别、影响条数。
    - 命令按预编译正则匹配，长度先截断，正则不得有嵌套量词。群消息里的命令字样一律不当命令。
32. **越权**：停止、恢复、列表、引用查找都带运行时所属的 `user_id`，它来自槽位绑定，不来自事件。编号不存在与编号属于别人，回复同一句话；Web 路由都返回 404。
33. **邮件链接令牌**：
    - `new_token(32)` 生成，只存 `token_digest`，绑定用户、事务与当时的截止时间，一次性，过期即失效；明文只出现在那封邮件里，不进日志、审计、推送记录。
    - GET 只显示确认页，不改任何数据，也不消费令牌；POST 才执行，带 CSRF。
    - 链接只用 `PUBLIC_BASE_URL` 拼。不加 `List-Unsubscribe` 头：邮件客户端会自动触发它。
    - 页面 `Cache-Control: no-store`、`Referrer-Policy: no-referrer`。反向代理若开启访问日志，必须去掉 `/nag/stop` 的查询串。
    - 失败按来源频控，键用 `client_key`；无效、用过、过期、账号已禁用显示同一句话。
34. **停止催办不是反馈**：不写 `feedback`，不改 `status` 与 `is_relevant`，不影响 few-shot、日历与看板分组。
35. **脱敏与可见范围**：
    - 验证码只存摘要，明文只出现在那条私聊里，不进日志、审计、页面和异常信息。
    - 收件 QQ 号在日志里一律 `mask_id`；只有用户自己的设置页显示完整号码。
    - 管理端只显示「QQ 私聊：未开启 / 已开启 / 已开启（未验证）」，不显示号码、发送次数、催办内容。数据导出不含收件号、令牌与 QQ 发送记录。
36. **提示词注入面不扩大**：催办节奏、停止、命令解析、去重信号全部是确定规则，不新增模型调用，也不改 prompt。群消息能影响的只有事务字段本身，不能触发发送动作，也不能改收件人。
37. **测试**：不连真实 QQ；沿用硬约束 26。测试里的 QQ 号、令牌在运行时生成，不写像凭据的字面量。

## 数据模型

### `notice_item` 新增列（都可空，无需回填）

| 列 | 类型 | 说明 |
|---|---|---|
| `nag_stopped_at` | BigInteger | 用户停止催办的时刻 |
| `nag_stopped_deadline_at` | BigInteger | 停止那一刻的 `deadline_at` 快照 |
| `nag_stopped_via` | String(32) | `NagStopSource`：`board` / `mail` / `qq` |
| `last_change_text` | Text | 最近一次改期或更正的候选原文（已脱敏，不含讨论），去重用 |

**停止是否有效由快照推出**，全项目只用这一个判断：

```
is_nag_stopped(item) = nag_stopped_at 非空 且 nag_stopped_deadline_at == deadline_at
```

截止时间不论由群里更正（`_apply`）还是看板纠正（`apply_correction`）改变，停止都自动失效，不需要每个写入点记得清空。只改地点或摘要时停止继续有效，但「改期」推送照发。已知取舍：截止时间改走又改回原值时，原来的停止会重新生效。

不新增 `ItemStatus` 取值：停止催办与「待确认 / 已确认」是两件独立的事。

### 新表

**`nag_stop_token`**：

| 列 | 说明 |
|---|---|
| `id` | 主键 |
| `user_id` | `_owner_column`，CASCADE |
| `item_id` | FK `notice_item.id`，CASCADE，`fk_nag_stop_token_item_id` |
| `deadline_at` | BigInteger，签发时的截止时间 |
| `token_hash` | String(`TOKEN_HASH_LENGTH`)，唯一 `uq_nag_stop_token_token_hash` |
| `expires_at` | 等于 `deadline_at` |
| `used_at` | 可空 |
| `gmt_create` | |

索引 `idx_nag_stop_token_expires (expires_at)`。

**`qq_push_message`**（发送预占与 `message_id` 对应；不存正文、不存收件号）：

| 列 | 说明 |
|---|---|
| `id` | 主键 |
| `user_id` | `_owner_column`，CASCADE |
| `purpose` | String(32)，`QqPushPurpose`：`push` / `digest` / `reply` / `test` / `verify` |
| `message_id` | String(64)，可空；发送成功后写入 |
| `reserved_at` | BigInteger，预占时刻，限额按它计算 |
| `gmt_create` / `gmt_modified` | |

索引 `idx_qq_push_message_reserved (user_id, reserved_at)`、`idx_qq_push_message_ref (user_id, message_id)`。

**`qq_push_item`**（一条消息可对应多个事务）：主键 `(push_id, item_id)`；`push_id` FK `qq_push_message.id` CASCADE，`item_id` FK `notice_item.id` CASCADE；`position` Integer（在消息里的次序）；`deadline_at` BigInteger 可空（发送时的截止时间）。外键显式命名。不带 `user_id`，读写经 `qq_push_message.user_id` 校验归属，做法同 `item_source`。

**`qq_push_verification`**（待验证的收件号，每个用户最多一条）：

| 列 | 说明 |
|---|---|
| `user_id` | 主键，`_owner_column(primary_key=True)`，CASCADE |
| `qq_user_id` | BigInteger，待验证的号；验证通过才写进个人设置 |
| `code_hash` | String(`TOKEN_HASH_LENGTH`)，`token_digest("{user_id}:{qq_user_id}:{验证码}")` |
| `attempts` | Integer，已试次数 |
| `expires_at` | BigInteger |
| `gmt_create` / `gmt_modified` | |

### 迁移

- 一个脚本 `migrations/versions/<rev>_nag_and_qq_push.py`。`down_revision` 接在第三期全部迁移之后，以 G4 开工时 `alembic heads` 的输出为准；若有多个 head，先找协调者，不自行合并。
- 只用 `op.add_column`、`op.create_table`、`op.create_index`；降级删表、删列，删列用 `batch_alter_table`。不写方言专有语法。
- 不导入 `QQ_PUSH_*`：它们作为回落值现取。
- 迁移测试：带数据升级、降级、再升级，旧事务四列为空；SQLite 与 PostgreSQL 都跑。
- `tools/migrate_sqlite_to_pg.py` 按 `Base.metadata.sorted_tables` 复制，应自动包含新表，补一条断言即可。

## 常量与设置项

### `consts/nag_consts.py`（新，G4）

| 常量 | 值 | 说明 |
|---|---|---|
| `DEFAULT_NAG_ENABLED` | `False` | 用户自己在设置页打开 |
| `DEFAULT_NAG_LEAD_DAYS`，`MIN_` / `MAX_` | 3，1 / 30 | 提前几天开始 |
| `DEFAULT_NAG_HOUR` | 9 | 每天几点催，0–23 整点 |
| `DEFAULT_QUIET_START_HOUR` / `DEFAULT_QUIET_END_HOUR` | 23 / 7 | 左闭右开，可跨午夜；两者相等表示不设免打扰 |
| `DEFAULT_NAG_FINAL_HOURS`，`MAX_NAG_FINAL_HOURS` | 3，12 | 0 表示关闭最后一次提醒 |
| `NAG_DAILY_GRACE_HOURS` | 3 | 每日催办错过钟点后还能补发多久 |
| `NAG_MIN_GAP_HOURS` | 4 | 每日催办离最后一次提醒不足这么久就省掉；必须大于补发时长 |
| `NAG_QUIET_MARGIN_MINUTES` | 30 | 最后一次提醒落进免打扰时，提前到免打扰开始前这么久 |
| `NAG_DAILY_SILENCE_HOURS` | 12 | 同渠道刚推过这件事，每日催办等这么久 |
| `NAG_FINAL_SILENCE_HOURS` | 2 | 同上，用于最后一次提醒 |
| `NAG_SCAN_MINUTES` | 10 | 扫描间隔 |
| `NAG_BATCH_MAX_ITEMS` | 10 | 一条催办最多列几项 |
| `NAG_LINK_TOKEN_BYTES` | 32 | |
| `NAG_LINK_MAX_FAILURES` | 10 | 每来源 IP 猜错上限，锁定规则同 `LoginRateLimiter` |

枚举：`NagSlotKind{DAILY, FINAL}`、`NagStopSource{BOARD, MAIL, QQ}`、`NagStopResult{STOPPED, ALREADY_STOPPED, DEADLINE_CHANGED, NOT_NAGGABLE, NOT_FOUND}`。

### `consts/qq_push_consts.py`（新，G4）

| 常量 | 值 | 说明 |
|---|---|---|
| `QQ_PUSH_MAX_PER_HOUR` | 10 | 滚动一小时 |
| `QQ_PUSH_MAX_PER_DAY` | 30 | 滚动 24 小时 |
| `QQ_PUSH_RESERVED_FOR_DIGEST` | 1 | 两个上限各留 1 条给每日摘要 |
| `QQ_PUSH_MIN_INTERVAL_SECONDS` | 20 | 任意两条之间 |
| `QQ_DEFER_MAX_HOURS` | 12 | 被挡住的推送最多等多久 |
| `QQ_TEXT_MAX_LENGTH` | 1000 | 单条字数上限，按事务整项截断并注明「还有 N 项」 |
| `QQ_PUSH_RETENTION_DAYS` | 45 | 发送记录保留天数，要大于 `MAX_NAG_LEAD_DAYS` |
| `QQ_TEST_COOLDOWN_SECONDS` | 60 | 测试发送冷却，按用户 |
| `QQ_VERIFY_CODE_LENGTH` | 8 | 取自去掉易混字符（0 O 1 I L）的大写字母与数字；填写时不分大小写 |
| `QQ_VERIFY_TTL_MINUTES` | 10 | 验证码有效期 |
| `QQ_VERIFY_MAX_ATTEMPTS` | 5 | 每个验证码最多试几次，用完作废 |
| `QQ_VERIFY_COOLDOWN_SECONDS` | 60 | 两次发码的间隔 |
| `QQ_VERIFY_MAX_PER_DAY` | 5 | 每用户滚动 24 小时发码次数 |
| `QQ_NUMBER_PATTERN` | `[1-9][0-9]{4,10}` | `fullmatch` |
| `QQ_COMMAND_MAX_TEXT_LENGTH` | 200 | 命令文本先截到这么长再匹配 |
| `QQ_COMMAND_MAX_AGE_SECONDS` | 300 | 更早的消息不执行（重连补发） |
| `QQ_COMMAND_MAX_PER_HOUR` | 20 | 每用户入站命令上限 |
| `QQ_COMMAND_QUEUE_SIZE` | 5 | 每个运行时待处理的私聊上限，满了丢新的 |
| `QQ_COMMAND_SEEN_IDS` | 200 | 内存里记住的已处理 `message_id` 数 |
| `QQ_COMMAND_MAX_IDS` | 10 | 一条消息最多带几个编号 |
| `QQ_LIST_MAX_ITEMS` | 15 | `/待办` 最多列几项 |

枚举：`QqPushPurpose`、`QqReplyMode{STRICT, LOOSE}`、`QqDeferReason{QUIET, HOURLY_LIMIT, DAILY_LIMIT, MIN_INTERVAL}`、`QqPushSaveResult{SAVED, CODE_SENT}`、`QqVerifyResult{VERIFIED, WRONG_CODE, EXPIRED}`。每小时 10、每天 30、间隔 20 秒没有公开依据，按真号验证结果调整，改常量即可。

### 其他常量

- `NotifyKind.NAG = "nag"`；`MAIL_KIND_LABEL[NAG] = "催办"`、`TITLE_PREFIX[NAG] = "【催办】"`、`KIND_COLORS[NAG]`、`labels` 的 `kind_label` 同步补。
- `item_consts.py`：
  - `SOURCE_SIMILARITY_THRESHOLD = 0.7`
  - `SOURCE_SIMILARITY_UNTIMED_THRESHOLD = 0.9`
  - `SOURCE_SIMILARITY_MAX_CHARS = 400`
  - `SOURCE_SIMILARITY_MIN_CHARS = 20`（规整后的字数）
  - `RELATIVE_DATE_PATTERN`：今天、今晚、明天、明晚、后天、周几、星期几、本周、下周、月底等
- `AuditAction.QQ_PUSH_UPDATE = "qq_push.update"`；`SettingsTab.NAG = "nag"`、`SettingsTab.QQ_PUSH = "qq-push"`；`SettingsNotice` 补对应的保存与测试提示。

### 系统设置项（`app_setting`）

`SystemSettingKey.QQ_PUSH_VERIFY_REQUIRED = "qq_push_verify_required"`，没保存过时为否。

### 个人设置项（`user_setting`，都不是密钥）

| 键 | 归属会话 | 没保存过时 |
|---|---|---|
| `nag_enabled` `nag_lead_days` `nag_hour` `nag_final_hours` `quiet_start_hour` `quiet_end_hour` | N1 | 上表默认值，所有用户相同 |
| `qq_push_enabled` `qq_push_user_id` | N3 | 初始 owner 取 `QQ_PUSH_ENABLED` / `QQ_PUSH_USER_ID`；其他人关闭、空 |
| `qq_push_ack_at` | N3 | 空；初始 owner 用环境变量回落时视为已确认 |
| `qq_push_verified_user_id` | N3 | 空；验证通过时写入那个号，等于当前收件号才算已验证 |
| `qq_reply_mode` | N4 使用、N3 保存 | `strict` |

- 环境变量沿用「只给初始 owner、按 `initial_owner_id` 判断、转让不带走」的规则（`CONTRACT.md` 第 10 节、`R-phase1-review.md` M1）。做法是扩充 `_UserDefaults` 与 `_operator_defaults()`。用户在页面保存过一次后，以库里的值为准，环境变量不再影响他。升级后原有推送不中断，但开始受限额与免打扰约束。
- `QQ_PUSH_USER_ID` 不合规时启动记一条 WARNING（不带号码），按未配置处理。
- 免打扰时段在「催办」标签设置，对两件事生效：所有渠道的催办；QQ 渠道的全部主动推送。邮件与 Bark 的即时、改期、开始提醒、摘要不受它影响，与现在一致。

## 催办调度算法

### 哪些事务会被催

同时满足才算「可催」（`is_naggable(item, now)`）：

1. `status` 是待确认或已确认，且 `is_relevant` 为真；
2. `deadline_at` 非空且 `> now`；
3. `status` 是已确认（逐条或批量确认都算），或 `urgency` 不是 `BOARD_ONLY`（只进看板的低把握事务不每天打扰）；
4. `is_nag_stopped(item)` 为假。

总开关另外判断。把群设为「忽略」只影响以后的消息，已有事务照常提醒，与现在一致。

### 时段计划（纯函数，`service/nag_schedule.py`）

记截止时间为 `D`，提前天数 `N`，催办钟点 `H`，最后提醒小时数 `F`，免打扰 `[Qs, Qe)`，全部按 `settings.tz` 的本地时间计算。

`plan_slots(D, settings, tz)`：

1. **最后一次提醒**（`F > 0` 时）：`f = D − F 小时`。`f` 落在免打扰里时，改为该段免打扰的开始时刻减 `NAG_QUIET_MARGIN_MINUTES`（宁早勿晚）。窗口为 `[f, D)`。
2. **每日催办**：对本地日期 `d` 从 `date(D) − N` 到 `date(D)`，`e = d 日 H:00`，保留 `e < D` 的。保存设置时已保证 `H` 不在免打扰里；纯函数仍要兜底，落在里面就顺延到免打扰结束。
3. 有最后一次提醒时，去掉 `e > f − NAG_MIN_GAP_HOURS` 的每日催办，包括所有晚于 `f` 的：最后一次就是最后一次。
4. 每日催办的窗口为 `[e, min(e + NAG_DAILY_GRACE_HOURS, D))`。错过整个窗口就不补，不追发多天。
5. 按开始时刻升序返回。各窗口互不重叠。

`due_slot(slots, now, quiet, tz, last_push_at)`，对**一个事务、一个渠道**：

1. `now` 在免打扰里 → 没有。
2. 取窗口包含 `now` 的那个时段；没有 → 没有。
3. `last_push_at` 是该渠道对这个事务最近一次成功的即时、改期或开始提醒的时刻。`now − last_push_at` 小于静默时长（每日 12 小时，最后一次 2 小时）→ 没有。
4. 返回该时段。是否已发由去重键决定，不在这里判断。

`next_nag_at(slots, now, quiet, tz, last_push_at, sent_keys)`：对每个未发的时段，令 `t = max(now, 窗口开始, last_push_at + 静默时长)`，落在免打扰里则推到免打扰结束；`t` 仍在窗口内才算数。返回其中最早的 `t`，没有则为 `None`。看板「下次催办」与测试用它；实际发送时刻在 `[t, t + NAG_SCAN_MINUTES]` 之内。

### 去重键

- 每日：`nag:{item_id}:{deadline_at}:{YYYYMMDD}:{channel}`
- 最后一次：`nag:{item_id}:{deadline_at}:final:{channel}`

键里带截止时间，所以更正后按新截止重新计算，旧记录不会挡住新的。同一天里改了催办钟点，当天不会再催第二次。

### 例子（总开关已打开；时区 Asia/Shanghai，其余为默认设置：3 天、9 点、免打扰 23–7、最后 3 小时）

| 截止 | 每日催办 | 最后一次 | 说明 |
|---|---|---|---|
| 12-25 18:00 | 22、23、24、25 日 09:00 | 25 日 15:00 | |
| 12-25 23:00 | 22、23、24、25 日 09:00 | 25 日 20:00 | |
| 12-25 12:00 | 22、23、24 日 09:00 | 25 日 09:00 | 25 日的每日催办被最后一次取代 |
| 12-25 08:00 | 22、23、24 日 09:00 | 24 日 22:30 | 05:00 在免打扰里，提前 |
| 12-25 09:30 | 22、23、24 日 09:00 | 24 日 22:30 | 06:30 提前；25 日 09:00 晚于最后一次，去掉 |
| 12-25 02:00 | 22、23、24 日 09:00 | 24 日 22:30 | 23:00 是免打扰起点，算在内 |
| 12-25 18:00，`F = 0` | 22、23、24、25 日 09:00 | 无 | |

带发送记录的例子：

| 情形 | 结果 |
|---|---|
| 22 日 09:44 收到通知并即时推送，截止当天 23:00 | 当天 09:00 的窗口被 12 小时静默挡掉；20:00 恰好一次；之后与过截止后都不再发 |
| 截止 25 日 08:00，24 日 22:30 时服务停机，25 日 07:20 恢复 | 07:20 补发最后一次 |
| 24 日 09:00 停机，12:30 恢复 | 当天不补 |
| 24 日 09:00 发送失败，09:10 成功 | 只算催过一次，尝试次数 2 |
| 24 日 10:00 停止催办，15:00 截止由 25 日改到 28 日 18:00 | 先收到「改期」；停止失效；按 25–28 日 09:00 与 28 日 15:00 重新催 |
| 同上，但只改了地点 | 收到「改期」，继续不催 |

### 与现有提醒并存

总开关**默认关**。关着时 `send_reminders` 与现在完全一样，升级后现有用户收到的内容不变；只有用户自己停止过的事务例外。

**总开关关（默认）**：

| 事务 | 每日催办与最后一次提醒 | 截止前 24 小时提醒 | 开始前 24 小时提醒 |
|---|---|---|---|
| 未停止催办 | 不发 | 发一次，同现在 | 发一次，同现在 |
| 已停止催办 | 不发 | 不发 | 发一次 |

**总开关开**：

| 事务 | 每日催办与最后一次提醒 | 截止前 24 小时提醒 | 开始前 24 小时提醒 |
|---|---|---|---|
| 可催 | 发 | 不发，由催办取代 | 发一次 |
| 已停止催办 | 不发 | 不发 | 发一次 |
| 只进看板、未确认的低把握事务 | 不发 | 发一次，同现在 | 发一次，同现在 |
| 没有截止时间 | 不发 | 无 | 发一次，同现在 |

- 开始与截止是同一时刻：总开关关且未停止时两条都发，同现在；可催的只由催办负责，已停止的两条都不发。
- 总开关开着时，某渠道 `REMINDER_QUIET_AFTER_IMMEDIATE_HOURS` 内发过催办，开始提醒先不发，下一轮再看。
- 截止前提醒已发，随后打开催办：那条提醒计入 `last_push_at`，12 小时内不发每日催办，不会接连收到两条。
- 催办中途关掉总开关：截止前 24 小时提醒恢复，键没用过就照发；那时刚催过的，同样等 `REMINDER_QUIET_AFTER_IMMEDIATE_HOURS`。
- 即时推送、改期、每日摘要的规则与总开关无关。

设置页开关旁的说明：「打开后，有截止时间的事项会从截止前几天起每天催一次，截止前几小时再提醒最后一次，直到你点『知道了，别催了』；原来截止前 24 小时的那条提醒由它取代，开始前的提醒不变。关闭时只在开始前、截止前 24 小时内各提醒一次。」

### 扫描、合并与重试（`NotifyService.send_nags(user_id)`）

1. 读该用户的催办设置；总开关关则返回。
2. `nag_dao.list_naggable(session, user_id, now, until)` 取截止在 `N + 1` 天内的可催事务，按截止时间升序。
3. 对每个渠道逐个算 `due_slot`，得到该渠道到期的 `(事务, 时段)`；每批最多 `NAG_BATCH_MAX_ITEMS` 项，超出的留给下一轮。
4. 逐项 `claim`，占到的合成**一条**消息发送，按同一结果写回每一项。邮件、Bark、QQ 都合并。只有一项时标题是 `【催办】<标题>`，多项时是 `【催办】<n> 项待办快到截止`。
5. 发送失败记 `FAILED`，下一轮扫描在窗口内重试，每个键最多 `MAX_NOTIFY_ATTEMPTS` 次。**失败不算催过**：静默判断与看板「已催 n 次」只看 `SENT`。
6. 占键之后、发送之前再读一次事务；已停止、已忽略、截止已变的从这一批去掉并释放键。
7. 批里含最后一次提醒时 `is_urgent = True`，否则为假。

`NAG` 不进 `RETRIED_KINDS`，由扫描自己重试，做法同 `REMINDER`。

### 被挡住与未送达（所有渠道通用，实际只有 QQ 会用）

- 渠道抛 `NotifyDeferredError(reason)` 时，`NotifyService` 调 `notification_dao.defer(...)`：结果写 `FAILED`，`error = "deferred:<reason>"`，`attempts` 减回 1，不消耗次数。
- 即时、改期、摘要由 `retry_failed` 继续试，自 `gmt_create` 起超过 `QQ_DEFER_MAX_HOURS` 就放弃；提醒与催办由各自的扫描在窗口内再试。
- `retry_failed` 对 QQ 渠道把同一轮里可补发的即时、改期合成一条发送，所以免打扰结束时只收到一条汇总。`send_reminders` 对 QQ 渠道同样按批合并。
- **摘要兜底**：`send_digest` 增加「未及时送达」一段，列出过去 24 小时内 QQ 渠道有失败或被挡住的记录、且同期没有任何渠道送达的活跃事务；与新增事务去重，合计不超过 `DIGEST_MAX_ITEMS`。没有新增事务但有未送达时也要发摘要。
- 摘要时刻落在免打扰里时，QQ 的摘要顺延到免打扰结束；补发时接受当天或前一天的摘要键。
- QQ 与其他渠道各自占键、各自发送，QQ 不可用不影响邮件与 Bark。**开启 QQ 不会关闭或减少邮件。**

## 停止催办

### 语义

- `NagService.stop` 用一条条件 UPDATE：`WHERE user_id、id、status 活跃、deadline_at 非空且等于 expected_deadline_at（给了才比）`，写三列；影响 0 行时再查一次以区分原因。重复停止返回 `ALREADY_STOPPED`，不改首次停止的时刻。
- `NagService.resume` 清空三列。恢复后按原计划继续，已发过的键不会重发。
- 停止与恢复都不更新 `gmt_modified`：它没有改变事务内容，而且批量操作的撤销靠 `gmt_modified` 判断事务有没有再被改过，更新它会让撤销漏掉这一条。
- 批量忽略后再撤销，事务恢复活跃，原来的停止状态不变。

### 看板

- 详情页与聚焦列表行：可催且未停止 → 「知道了，别催了」；已停止 → 徽章「已停止催办」与「恢复催办」。没有截止时间、已忽略、已过期的不显示。
- 总开关关闭时按钮照常显示，因为它同时停掉截止前 24 小时提醒；此时文字是「知道了，别提醒了」，徽章不变。
- 列表的批量操作栏不加「停止催办」：批量批次记录的是反馈及其撤销，停止催办不是反馈。行内按钮是独立表单，不嵌进批量表单。
- 详情页显示「下次催办」；没有就不显示。

### 邮件

- 催办邮件每项带一个「不再提醒这一项」链接：纯文本是字段行 `不再提醒: <链接>`，接在该项「摘要」之后；HTML 是按钮。仅 `NAG` 邮件有，其他类型的字段不变。
- 令牌在生成邮件时签发，每次发送都签新的；重试留下的旧令牌到期清理。
- 自定义 HTML 模板没有引用 `stop_url` 时，仿照环境色条，由程序在正文末尾补一段链接。
- `PUBLIC_BASE_URL` 为空时不签令牌，改为一句「到看板可停止提醒」。
- 确认页显示标题与截止时间，按钮「不再提醒这一项」。成功页提示「想恢复可以到看板」。截止已变时提示「这条通知的截止时间改了，仍会按新时间提醒」。
- POST 在一个事务里消费令牌（`used_at` 为空且未过期的条件 UPDATE）并停止。同一令牌并发提交只有一个成功。

## QQ 私聊通道

### 发送流程（`QqPushService`）

```
push / reply / test
  → 读配置：未开启、未确认、号码不合规 → 返回未启用（渠道返回 False，不留推送记录）
  → 运行时不在线 → NotifyError（可重试；不占限额）
  → 收件号等于当前登录的 self_id → NotifyError
  → reserve：检查免打扰、每小时、每天、最小间隔 → 挡住则 NotifyDeferredError
  → tenants.send_private_message(user_id, 收件号, text) → message_id
  → 成功：回填 message_id，写 qq_push_item
```

- **预占**在一个短事务里完成：先 `quota_dao.lock_user`，再按 `reserved_at` 数最近一小时与 24 小时的条数、取最近一条的时刻，合格就插入一行并提交。锁内不做网络调用。
- `digest` 可以用满上限，其他用途最多用到上限减 `QQ_PUSH_RESERVED_FOR_DIGEST`。免打扰只挡 `push` 与 `digest`。
- 能确定没有发出（`NoRuntimeError`、发送前就未连接）时删掉预占行。OneBot 返回失败、超时、发送途中断线都**保留**计数：账号可能已经发出动作。
- 超时按失败重试，极少数情况下会重复一条；不重试则可能丢通知，取前者。
- 最小间隔未到：推送按被挡住处理；回复最多等 `QQ_PUSH_MIN_INTERVAL_SECONDS` 后再试一次。

### 哪些内容会发到 QQ

现有发给「全部渠道」的即时、改期、开始与截止提醒、每日摘要，加上催办。非紧急新事务仍只发邮件（`EVERY_ITEM_CHANNELS` 不变）。

正文每项一行：`#<事务 id> <标题> · 截止 <时间>`，催办末尾加一行用法提示：`回复 #编号 停止那一项；引用本条或发 /待办 也可以`。

### 设置页「QQ 私聊」标签

- 显示：风险说明；通道状态（未开通槽位 / QQ 离线 / 可用）；本小时与今天的已发条数；其他渠道都不可用时提醒「QQ 断线时你将收不到通知」。
- 表单：开关、收件 QQ 号、回复规则（严格 / 宽松，附一句说明）、风险确认勾选。没有槽位也可以先保存。
- 校验：开启时号码必填且合规；不得等于当前登录的 QQ 号（在线时检查，发送时再查）；从关到开或换号时必须勾选确认。关闭不需要勾选。
- 「发送测试」：必须已保存并开启；按用户冷却，计入限额；结果只显示类别（已发出、离线、被限额挡住、发送失败，请确认对方是你的好友），不显示原始错误。

### 收件号验证（系统设置，默认关）

**开关**：`/admin/system` 增加一张卡片「QQ 私聊推送」，一个勾选项「要求验证收件号」。权限 `system.settings`，写审计 `system.settings_update`，`detail = {"section": "qq_push", "is_verify_required": …}`；值没变则不写。

**何时需要验证**：开关打开时，用户从关到开、或换收件号，且新号不等于 `qq_push_verified_user_id`。已验证过的号关掉再打开不用重验；只改回复规则、关闭都不用。

**流程**（`QqPushSettingsService`）：

1. 用户提交 `POST /settings/qq-push`，照常校验号码与风险确认。需要验证时**不改现有的开关、收件号**，回复规则立即保存。换号期间旧号继续收推送；首次开启则仍是关闭。
2. 生成验证码（`secrets`），写入 `qq_push_verification`（覆盖旧的，尝试次数归零），由用户自己的 QQ 号发给待验证的号：「note-cue 验证码：<码>，10 分钟内有效。不是你本人操作请忽略。」返回 `CODE_SENT`。
3. 发送要占限额（`purpose = verify`），并受冷却与每日次数限制；这两项按 `qq_push_message` 的记录判断，重启不清零。冷却或限额不通过时不覆盖旧码。没发出去（离线、不是好友、没有槽位）就删掉待验证记录，提示原因类别，设置不变。所以要求验证时必须 QQ 在线才能开启，页面写明。
4. 用户在设置页填回验证码。先用条件 UPDATE 占一次尝试（未过期、`attempts` 未到上限才加 1），再用 `hmac.compare_digest` 比摘要。
5. 正确：在同一事务里写入开关、收件号、`qq_push_ack_at`、`qq_push_verified_user_id`，删掉待验证记录，写审计。待验证记录按删除的行数判断，并发提交只有一次生效。
6. 错误：提示剩余次数；次数用完或过期：提示重新发送。
7. 用户可以重新发送（换新码，旧码作废）或取消（删记录）。关闭推送时一并删掉。

收件号在验证通过前不是有效收件号，它发来的任何私聊都丢弃，验证码只能在网页上填。

**开关打开之前已开启推送的用户不补验证**，继续照常收发，直到他换号或重新开启。理由：

- 管理员改一个系统设置，不该让用户的提醒突然断掉，漏掉截止的后果比收件号未验证更重；
- 他们开启时已确认过风险，号码是好友，且一直在收消息，填错多半早已发现。

代价是填错而没发现的仍然留着。补救：设置页对未验证的号显示「未验证」和「现在验证」按钮（走同一流程，验证期间推送不停）；管理端用户详情显示「已开启（未验证）」，管理员可以逐个提醒。初始 owner 由环境变量开启的同样不补验证。

开关关掉后，还没填的验证码仍可填回；也可以重新保存，直接生效。

## 私聊回复与查询

### 私聊门槛

`TenantRuntime` 收到事件后先分流：私聊消息交给 `PrivateChatHandler.submit(event)`（只入队，立即返回），其余照旧进 `IngestService`。每个运行时一个处理任务，随运行时停止。全部满足才处理：

1. `post_type == "message"` 且 `message_type == "private"`；`sub_type` 若存在必须是 `friend`（不接受群临时会话）；
2. 该用户的 QQ 渠道当前已开启；
3. `user_id` 等于配置的收件号，且不等于 `self_id`；`self_id` 未知时丢弃；
4. `time` 距今不超过 `QQ_COMMAND_MAX_AGE_SECONDS`，且不晚于现在 60 秒以上；
5. `message_id` 没处理过；
6. 没超过 `QQ_COMMAND_MAX_PER_HOUR`；超过则静默丢弃。

断线期间发来的回复不会补处理，页面上写明「QQ 离线时的回复无效」。

### 解析（纯函数，`service/qq_command.py`）

文本取全部 `text` 段拼接，NFKC 规整、去首尾空白、截断。`reply_to` 取引用段的 id。按次序匹配，先中先得：

| 次序 | 条件 | 命令 |
|---|---|---|
| 1 | 整句是 `/tasks` `/deadlines` `/待办` `/催办`，不分大小写 | `LIST` |
| 2 | 整句是 `/help` `/帮助` | `HELP` |
| 3 | 整句是 `全部停止` 或 `/全部停止` | `STOP_ALL` |
| 4 | 其他以 `/` 开头的 | `NONE` |
| 5 | 含 `#数字`（1–10 位），或整句就是数字 | `STOP_IDS`，去重后最多 `QQ_COMMAND_MAX_IDS` 个 |
| 6 | 有 `reply_to` | `STOP_QUOTED` |
| 7 | 文字非空 | `STOP_IMPLICIT` |
| 8 | 其他（纯图片、表情） | `NONE` |

### 执行

「正在催」指可催、未停止，且 `now` 已到第一个时段的开始时刻；总开关关闭时没有正在催的事务，此时带编号、引用、`/待办` 仍有效。

| 命令 | 严格（默认） | 宽松 |
|---|---|---|
| `STOP_IDS` | 停指定的；找不到的编号回「没有编号 #x」，**不**转为全停 | 同左 |
| `STOP_QUOTED` | 引用的消息只含一项 → 停它；含多项 → 列出这几项让用户回编号；查不到 → 回「认不出引用的是哪一条，请回复 #编号」 | 同左 |
| `STOP_IMPLICIT`（任意文字都算） | 一项在催 → 停它；多项 → 回列表让用户选；没有 → 不回复 | 停掉全部正在催的；没有 → 不回复 |
| `STOP_ALL` | 停掉全部正在催的 | 同左 |
| `LIST` | 前 15 项活跃待办，按截止升序、无截止的排最后；注明总数与「已停止催办」 | 同左 |
| `HELP` | 用法 | 同左 |
| `NONE` | 不回复 | 同左 |

- 引用的事务截止时间已与发送时不同 → 不停，回「#x 已改期到 <时间>，要停请回复 #x」。
- 被引用的可以是任何一类推送（新通知、催办、摘要、列表回复），只要 `qq_push_item` 里有对应记录。引用新通知回「知道了」，之后就不会开始催。
- 停止成功回「已停止催办：#12 <标题>」；多项合成一条。
- **先执行再回复**：回复被限额挡住或发送失败，停止仍然生效，只记日志，不补发回复。

## 去重补强

### 信号

`service/source_similarity.py`（新，纯函数）：

- `source_dice(left, right) -> float`：NFKC、小写、去掉非字母数字，取前 `SOURCE_SIMILARITY_MAX_CHARS` 字，字符二元组**集合**的 Dice。任一边不足 `SOURCE_SIMILARITY_MIN_CHARS` 返回 0。
- `new_correction_words(new, old) -> frozenset[str]`：`CORRECTION_PATTERN` 在新文中命中、旧文中没有的词。
- `is_location_conflict(left, right) -> bool`：任一为空 → 否；规整后相同 → 否；数字序列不同 → 是；一方包含另一方 → 否；其余 → 是。
- `leftover_numbers(text) -> Counter[str]`：先去掉日期、钟点、相对日期等时间写法，剩下的数字（班级、作业次数、房间号等）。

「已有原文」有两份：`source_text`（去掉 `DISCUSSION_SEPARATOR` 之后的讨论）与 `last_change_text`（可能为空）。判「改写或转发」时逐份比，任一份满足全部条件即可；判「更正」时分数取较高的一份，更正用词要在两份里都没有才算新。新文与旧文都用脱敏后的文本。

### 判为「同一条通知的改写或转发」

候选集：该用户 14 天内、未过去、状态为活跃或**已忽略**的事务（停止催办的本来就是活跃状态），不含已过期。以下**全部**成立才算，取分数最高的，同分取最早的：

1. 模型没有判定这是更新，类别不是 `schedule_change`；
2. `new_correction_words` 为空；
3. 时间不冲突（`is_time_compatible`：新的没给，或与已有的相同）；
4. `source_dice ≥ 0.7`；若两边没有任何一个相同的非空时间，则要求 `≥ 0.9`；
5. `is_location_conflict` 为假；
6. `differs_only_in_numbers(标题)` 为假；`leftover_numbers` 一方包含另一方。

命中 → 只 `_attach` 来源，返回 `MERGED`，不推送，不改状态与停止催办，不改字段。**拿不准就当作不同**：最多多推一次，不会漏通知。时间与地点用解析后的字段比，所以「晚上23点」与「23:00」是同一时间；相对日期已按消息发出时间换算，积压或补拉后才处理也不影响比对。

### 更正不能被吞

没有命中上一节，但 `source_dice ≥ 0.7`、目标是活跃事务、时间不冲突，且满足下面任一条，按更正处理（不看模型给的类别）：调 `_apply(..., is_correction=True)`，一定返回 `RESCHEDULED` 并推送。

- `new_correction_words` 非空（取消、延期、改到……）；
- 地点冲突，且与该事务来自同一个群。

时间冲突的分两种：

- 新文含相对日期（`RELATIVE_DATE_PATTERN`）、没有新的更正用词，且与该事务首个来源不是同一天发出 → 新建事务。模型按消息发出时间换算相对日期，隔天重发的「明天交」指的是另一天，与现有指纹规则第 3 条一致；不能把旧事务改期。
- 其余继续走现有的标题相似与 `_apply`。
目标已被忽略时不改它，按现状新建事务并推送。

`_apply` 返回 `RESCHEDULED` 时写 `last_change_text`，因此更正通知再被转发到别的群会命中去重，不会反复推「改期」。

**旧通知迟到**：候选的指纹等于某事务的 `fingerprint`，而该事务 `last_change_text` 非空 → 是更正之前的旧文，并入，不推送、不改回旧安排。

### 次序

`_merge_or_create` 改为：模型判定的更新 → 纯占位消息直接新建 → 旧通知迟到 → 指纹相同（现有规则）→ **改写或转发** → **更正** → 标题相似（现有规则）→ 新建。

### 并发

- 现有保证：同一用户的流水线由进程内的锁串行。
- 补数据库层保证：`ItemService.upsert` 的事务第一条语句改为 `quota_dao.lock_user(session, user_id)`，查重、写入、排队推送都在锁内。PostgreSQL 靠行锁，SQLite 靠先取得写锁；后到的一方能看到先提交的事务。模型调用在此之前已完成，不在锁内。

### 评测

- 新 `tests/eval/merge_cases.jsonl`，每行 `{id, note, existing, incoming, expected}`：`existing` 与 `incoming` 含原文、群、发出时间与给定的模型判断，`expected` 为 `merged` / `rescheduled` / `created`。不调用模型，随 `pytest` 运行。
- 至少 30 条，其中「必须不并」不少于 15 条。必须包含：
  - 两种开头的跨群改写（PR 的 A / B 用例，重新编写文字）；「晚上23点」对「23:00」；
  - 忽略后再转发；停止催办后再转发；更正后再转发到别的群；旧通知迟到；
  - 换教室 101→102；加「（取消）」；延期；改截止；
  - 第 3 次与第 4 次作业；1 班与 2 班同一模板、同一截止；每周重复的同一句；隔天重发的「明天交」（两种写法）；积压两天才处理的转发；同模板不同讲座；没有时间的两条相似通知；短通知。
- 验收：「必须不并」与「必须是更正」的用例 100% 正确；改写转发的用例全部合并。现有 `test_item_merge_rules`、`test_item_service`、`test_correction` 不改断言即通过。
- 本期不改 prompt 与分类，`tools/run_eval.py` 的相关性指标不应变化；收尾时由协调者用同一把 key 在改动前后各跑一次核对，基线取合入 PR #9（相对时间基准）之后的代码。

## 接口约定

方法省略 `self`；`DAOError` 一律可能抛出，不再重复。

### DAO（G4 完整实现）

```python
# dao/nag_dao.py
async def list_naggable(session, user_id: int, now: int, until: int) -> list[NoticeItem]
async def stop(session, user_id: int, item_id: int, *, via: NagStopSource,
               expected_deadline_at: int | None, now: int) -> bool
async def resume(session, user_id: int, item_id: int) -> bool
async def insert_token(session, token: NagStopToken) -> None
async def get_valid_token(session, token_hash: str, now: int) -> NagStopToken | None   # 只返回 active 用户的
async def consume_token(session, token_hash: str, now: int) -> NagStopToken | None     # 条件 UPDATE；用过返回 None
async def purge_tokens(session, expired_before: int) -> int

# dao/qq_push_dao.py
async def usage(session, user_id: int, now: int) -> QqPushUsage      # last_hour, last_day, last_reserved_at
async def insert(session, user_id: int, purpose: QqPushPurpose, now: int) -> int
async def mark_sent(session, user_id: int, push_id: int, message_id: str,
                    items: Sequence[PushedItem], now: int) -> None
async def remove(session, user_id: int, push_id: int) -> None
async def list_items_by_message(session, user_id: int, message_id: str) -> list[PushedItem] | None  # None：没有这条消息
async def purge(session, reserved_before: int) -> int
async def verify_usage(session, user_id: int, now: int) -> QqVerifyUsage          # last_day, last_sent_at
async def save_verification(session, row: QqPushVerification) -> None             # 覆盖同一用户的旧记录
async def get_verification(session, user_id: int) -> QqPushVerification | None
async def claim_attempt(session, user_id: int, now: int, max_attempts: int) -> QqPushVerification | None
async def delete_verification(session, user_id: int, code_hash: str | None = None) -> bool
async def purge_verifications(session, expired_before: int) -> int

# dao/notification_dao.py 新增
async def defer(session, user_id: int, log_id: int, reason: str, now: int) -> None
async def last_sent_at(session, user_id: int, item_ids: Collection[int], channel: str,
                       kinds: Collection[str]) -> dict[int, int]
async def list_undelivered_item_ids(session, user_id: int, channel: str, since: int) -> list[int]
```

`PushedItem(item_id: int, deadline_at: int | None)`、`QqPushUsage` 是冻结数据类，放 `model/schemas.py`。

### Service

```python
# service/nag_schedule.py（N1，纯函数）
@dataclass(frozen=True, slots=True)
class QuietHours: start_hour: int; end_hour: int
@dataclass(frozen=True, slots=True)
class NagSettings: is_enabled: bool; lead_days: int; hour: int; final_hours: int; quiet: QuietHours
@dataclass(frozen=True, slots=True)
class NagSlot: kind: NagSlotKind; key: str; opens_at: int; closes_at: int    # key 是日期或 "final"

def is_quiet(moment: int, quiet: QuietHours, tz: ZoneInfo) -> bool
def plan_slots(deadline_at: int, settings: NagSettings, tz: ZoneInfo) -> tuple[NagSlot, ...]
def due_slot(slots, now, quiet, tz, last_push_at: int | None) -> NagSlot | None
def next_nag_at(slots, now, quiet, tz, last_push_at: int | None, sent_keys: Collection[str]) -> int | None

# service/nag_service.py（N1；构造参数 session_factory, user_settings, tz, public_base_url）
def is_nag_stopped(item: NoticeItem) -> bool
def is_naggable(item: NoticeItem, now: int) -> bool
async def stop(user_id, item_id, via, *, expected_deadline_at: int | None = None) -> NagStopResult
async def resume(user_id, item_id) -> bool
async def list_nagging(user_id) -> list[NoticeItem]                    # 「正在催」，按截止升序
async def issue_stop_url(user_id, item: NoticeItem) -> str             # 没有 PUBLIC_BASE_URL 返回 ""
async def peek_token(token: str) -> NagTokenView | None                # GET 用；标题、截止、是否已改期
async def stop_by_token(token: str) -> NagStopResult | None            # None：令牌无效

# service/notify_service.py（N1）
async def send_nags(user_id: int) -> int

# service/qq_push_service.py（N3；构造参数 session_factory, user_settings, tz）
def bind_sender(sender: PrivateSender) -> None                         # build_context 里注入 tenants
async def push(user_id, text, purpose, items: Sequence[PushedItem] = ()) -> bool
async def reply(user_id, text, items: Sequence[PushedItem] = ()) -> bool   # 不抛渠道异常；没发出返回 False
async def send_test(user_id) -> QqTestResult
async def send_code(user_id, code: str) -> None                        # 收件号从待验证记录读；失败抛 NotifyError
async def status(user_id) -> QqPushStatus                              # 设置页用

# service/qq_push_settings_service.py（N3；构造参数 session_factory, user_settings, system_settings, qq_push, audit）
async def save(actor, form: QqPushUpdate, request=None) -> QqPushSaveResult      # 设置页保存的唯一入口
async def start_verification(actor, request=None) -> None              # 「现在验证」与「重新发送」
async def verify(actor, code: str, request=None) -> QqVerifyResult
async def cancel(actor) -> None

# service/qq_command.py（N4，纯函数）
def parse_command(text: str, reply_to: str | None) -> QqCommand

# service/qq_command_service.py（N4；构造参数 session_factory, user_settings, nags, qq_push, tz）
async def execute(user_id: int, command: QqCommand) -> None

# service/private_chat.py（N4，每个运行时一个）
class PrivateChatHandler:
    def submit(event: dict[str, Any]) -> None
    async def start() -> None
    async def close() -> None

# service/user_settings_service.py（G4）
async def get_nag_settings(user_id) -> NagSettings                     # 库里的越界值按默认值算
async def update_nag_settings(user_id, settings: NagSettings) -> None  # InvalidInputError
async def get_qq_push_config(user_id) -> QqPushConfig                  # is_active, qq_user_id（repr=False，防进日志）, reply_mode, is_from_env, is_verified
async def update_qq_push(session, user_id, values: QqPushValues) -> None   # 只写库，在调用方的事务里；校验与审计在 N3

# service/system_settings_service.py（G4）
async def is_qq_push_verify_required() -> bool
async def set_qq_push_verify_required(is_required: bool) -> None

# service/user_admin_service.py（N3）
async def update_qq_push_policy(actor, is_verify_required: bool, request=None) -> None  # system.settings，写审计
```

### 渠道

```python
class NotifyDeferredError(NotifyError):      # manager/notifier.py（G4）
    reason: str

@dataclass NotifyMessage:
    items: tuple[PushedItem, ...] = ()       # 新增；item_id 仍只在单项时填

class QQPrivateNotifier:                     # N3 改写，总是注册
    def __init__(self, push_service: QqPushSender) -> None
```

- `TenantRegistry.send_private_message(user_id, qq_user_id, text) -> str`、`SyncService.send_private_message(...) -> str` 改为返回 `message_id`；响应里没有时返回空串，空串不参与引用查找（G4 改）。
- `SyncService` 的模块说明「只调用读取类动作」相应更正。

### `AppContext` 与调度

- 新字段：`nags: NagService`、`qq_push: QqPushService`、`qq_push_settings: QqPushSettingsService`、`qq_commands: QqCommandService`。
- 构造次序：`user_settings → nags → qq_push → qq_commands → runtime_factory（收 qq_commands、qq_push、user_settings）→ tenants → qq_push.bind_sender(tenants) → notifiers → notify`。
- 新任务：`send_nags`（按用户，每 `NAG_SCAN_MINUTES`）；`nag_purge`（每天一次，全站一个任务，直接调两个 DAO 的 `purge*`，清理过期令牌、过期验证码与超期的 QQ 发送记录；G4 完整实现）。

## 路由与模板

| 路由 | 权限 | 说明 | 会话 |
|---|---|---|---|
| `POST /items/{id}/nag/stop`、`/nag/resume` | 登录，CSRF | 别人的事务 404；返回去向复用 `item_routes` 现有的 `_list_return_query` / `_list_redirect` 与白名单，移到两个路由文件都能用的位置 | N1 |
| `GET /nag/stop?token=` | 公开 | 确认页，不改数据；令牌长度有上限 | N1 |
| `POST /nag/stop` | 公开，CSRF，按 `client_key` 频控 | 执行；不自动登录，也不显示看板内容 | N1 |
| `POST /settings/nag` | 登录，CSRF | 催办设置；催办钟点落在免打扰里时拒绝并说明 | N1 |
| `POST /settings/qq-push` | 登录，CSRF | 保存；需要验证时转为发码 | N3 |
| `POST /settings/qq-push/verify` | 登录，CSRF，尝试次数上限 | 填回验证码 | N3 |
| `POST /settings/qq-push/verify/send` | 登录，CSRF，冷却与每日上限 | 「现在验证」「重新发送」 | N3 |
| `POST /settings/qq-push/verify/cancel` | 登录，CSRF | 取消待验证 | N3 |
| `POST /admin/system/qq-push` | `system.settings`，CSRF | 是否要求验证收件号 | N3 |
| `POST /settings/qq-push/test` | 登录，CSRF，按用户冷却 | 测试 | N3 |

- 新路由文件 `api/nag_routes.py`（N1）、`api/qq_push_routes.py`（N3），由 G4 建空壳并在 `api/app.py` 挂好。`settings_routes.py` 只由 G4 改：两个新标签与数据加载。
- 模板：`_settings_nag.html`、`nag_stop.html`（N1），`_settings_qq_push.html`（N3），G4 建占位并在 `settings.html` 里 `include`。
- 管理端：`admin/_qq_push_policy.html`（N3，仿 `_quota_defaults.html`，由 G4 在 `admin/system.html` 里 `include` 并传入当前值）；用户详情的元数据加 QQ 私聊状态（N3）。

## 阶段与文件归属

每个会话只改自己名下的文件，其余只读；要动别人的文件找协调者。表里没列的文件默认不改。`app_context.py` 里构造自己服务的那几行可以直接改。

### 前置条件

**第五期排在原定三期全部完成之后开工**，不提前拆出任何一部分。G4 开工前必须满足：

1. 第二期、第三期的收尾都已完成，工作区全量测试通过；
2. `xiaocLoveMoney/multi-user-merge-main`（PR #7–#13）已并回工作区；
3. `alembic heads` 只有一个。

G4 开工时先对照代码核一遍「起草时的代码现状」与接口签名，有出入的先改本文再写代码。

| 会话 | 依赖前几期的什么 | 需要本期的什么 |
|---|---|---|
| G4 | `app_context.py`、`scheduler.py`、`settings_routes.py`、`admin_routes.py`、`tenant_runtime.py` 都已定稿 | — |
| N1 催办与停止 | 不依赖槽位；用到合并进来的列表返回函数 | G4 |
| N2 去重补强 | 不依赖槽位；用到合并进来的相对时间基准 | G4 的列 `last_change_text` |
| N3 QQ 私聊通道 | `TenantRegistry`、设置页、管理端系统设置与用户详情 | G4；渠道的合并与延后由 N1 实现，联调等 N1 |
| N4 回复与查询 | `TenantRuntime` | G4；联调等 N1 的 `NagService` 与 N3 的 `QqPushService`，此前用假实现 |

### 阶段一：G4 地基（单独进行，保持很薄）

- 常量与枚举：`consts/nag_consts.py`、`consts/qq_push_consts.py`（新），`notify_consts.py`、`item_consts.py`、`setting_consts.py`、`web_consts.py`、`auth_consts.py`、`labels.py`。
- 数据层：`model/orm.py`、`model/schemas.py`、迁移、`dao/nag_dao.py`、`dao/qq_push_dao.py`、`dao/notification_dao.py`。
- `service/user_settings_service.py` 的四个方法、`service/system_settings_service.py` 的两个方法；`manager/notifier.py` 的 `NotifyDeferredError` 与 `NotifyMessage.items`；`send_private_message` 的返回值。
- `service/nag_schedule.py` 里的三个数据类（`UserSettingsService` 要用），函数留给 N1。
- 骨架（方法抛 `NotImplementedError`，不得被调度器或页面触发到）：N1、N3、N4 名下的新 Service 与路由文件。
- 接线：`app_context.py`、`scheduler.py`、`api/app.py`、`settings_routes.py`、`settings.html`、`admin_routes.py` 与 `admin/system.html`（只加验证开关卡片的数据与 `include`）。`send_nags` 先不注册，由 N1 交付时打开。
- `account_data_service.py` 的导出白名单加 `nag_stopped_at`；`tools/mock_onebot_server.py` 支持推送私聊事件，并记录收到的 `send_private_msg` 参数、返回可预测的 `message_id`。
- `tests/conftest.py`：假时钟夹具、开启 QQ 推送的用户夹具、开启催办的用户夹具、`FakePrivateSender`。
- 交付时在文末补「接口登记」。**G4 交付后，现有行为与现有测试全部不变。**

### 阶段二：并行

| 会话 | 文件 |
|---|---|
| **N1 催办与停止催办** | `service/nag_schedule.py` `nag_service.py` `notify_service.py` `mail_template_service.py` `mail_templates/notice.html` `dashboard_service.py` `agenda.py`；`api/nag_routes.py` `item_routes.py`；`scheduler.py`（只打开自己的任务）；模板 `_settings_nag.html` `nag_stop.html` `_item_detail.html` `lists/_focus_row.html` `lists/_triage_pane.html`；`css/detail.css` `focus.css` `triage.css`；测试 `test_nag_schedule.py` `test_nag_service.py` `test_nag_notify.py` `test_nag_links.py` `test_nag_board.py`（新）、`test_notify_*` |
| **N2 去重补强** | `service/source_similarity.py`（新）`item_service.py` `correction_service.py` `dao/item_dao.py`；`tests/eval/merge_cases.jsonl` `tests/eval/README.md`；测试 `test_source_similarity.py` `test_merge_eval.py` `test_upsert_concurrency.py`（新）、`test_item_*` `test_correction.py` |
| **N3 QQ 私聊通道** | `service/qq_push_service.py` `qq_push_settings_service.py` `manager/notifier.py` `service/sync_service.py`；`api/qq_push_routes.py`；`service/user_admin_service.py`（元数据加一项、`update_qq_push_policy`）与 `admin/user_detail.html` `admin/_qq_push_policy.html`；模板 `_settings_qq_push.html`；`css/settings.css`；测试 `test_qq_push_service.py` `test_qq_push_pages.py` `test_qq_push_verification.py` `test_onebot_actions_allowlist.py`（新） |
| **N4 回复即停与查询** | `service/qq_command.py` `qq_command_service.py` `private_chat.py` `tenant_runtime.py`；测试 `test_qq_command_parser.py` `test_qq_command_service.py` `test_private_chat.py` `test_qq_reply_e2e.py`（新）、`test_tenant_runtime.py` |

完成标准同前两期：自己名下的测试全部通过；跑一次全量，把不在自己文件里的失败原样列进报告。

### 阶段三：G4 收尾

- 全量 `pytest -q`、`ruff check`、`ruff format --check`；设 `TEST_DATABASE_URL` 用 PostgreSQL 再跑一遍全量。
- 新 `tests/test_nag_isolation.py`：两个用户，A 的会话、A 的私聊、A 的邮件令牌都碰不到 B 的事务。
- 用 `mock_onebot_server` 走一遍：群通知 → 即时推送 → 催办 → 引用回复 → 停止 → 看板恢复。
- 根 `README.md`：
  - 开头与「隐私与安全」的「只读」改为「默认只读：不发群消息、不 @ 人、不加好友；QQ 私聊推送由用户自愿开启，只发给他自己填的一个号」；
  - 功能表「推送」行加每日催办与 QQ 私聊；「邮件对接」加 `催办` 类型与 `不再提醒` 字段，并注明一封催办可含多项，用现有的事务分隔符隔开；
  - 新增「致谢」，注明催办、回复即停与去重的设计参考了 PR #14（写明贡献者的 GitHub 用户名但不带 `@`）。
- `.env.example` 与 `docs/deploy.md`：`.env.example` 的 `QQ_PUSH_*` 写明风险：「用槽位里的 QQ 号主动发私聊，有风控甚至封号的风险；在这里开启等于已确认。只给初始 owner 作默认值，设置页保存过之后以设置页为准」；说明 `PUBLIC_BASE_URL` 为空时催办邮件不带链接；反向代理日志要去掉 `/nag/stop` 的查询串。`docs/roadmap.md` 加第五期一条。

## 各会话任务与验收

每条都要有对应测试。时间一律用假时钟。

### G4

1. 迁移在两种数据库上升级、降级、再升级通过，旧数据不变。
2. `QQ_PUSH_*` 只对初始 owner 生效；转让 owner 后不跟随；用户保存关闭后，环境变量不再把它打开。
3. 没保存过任何催办设置的用户，`get_nag_settings().is_enabled` 为假；验证开关缺省为否；`claim_attempt` 并发时不超过次数上限。
4. `update_nag_settings`：各项越界、催办钟点在免打扰里（含跨午夜）→ 拒绝；`start == end` 视为无免打扰。
5. `consume_token` 并发两次只有一次返回记录；`defer` 后 `attempts` 不增加且能再次 `claim`。

### N1

1. 「例子」两张表逐行成测试；另加：提前 1 天与 30 天、跨午夜与不跨午夜的免打扰、非整点截止、夏令时切换日（用 `America/New_York`）、`next_nag_at` 与 `due_slot` 一致。
2. 不变式（随机生成设置与截止时间）：时段升序；窗口不重叠；不晚于截止；最后一次之后没有每日催办；任何 `due_slot` 结果都不在免打扰里。
3. 没有截止、已忽略、已过期、低把握未确认、已停止的事务不催。
4. 「与现有提醒并存」两张表与下面各条逐项成测试。现有提醒测试在默认设置下不改断言即通过；默认设置下 `send_nags` 不发任何东西、不留记录。
5. 同一轮到期的 3 项在邮件、Bark、QQ 上都各合成一条，推送记录每渠道 3 行；12 项分两轮发完，没有重复。
6. 发送失败不算催过：下一轮重试；4 次后本时段放弃，次日照常。一个渠道失败不影响另一个。
7. 截止更正（群里、看板各一条用例）后停止失效并按新截止催；只改地点则仍停止。
8. 停止与恢复不产生 `feedback` 行，不改 `status`，few-shot 样例不变；别人的事务 404，且数据不变。批量忽略 → 停止其中一条 → 撤销批量，全部恢复；批量确认的低把握事务开始催。
9. 邮件链接：GET 十次不改数据、令牌仍可用；POST 后停止；再次 POST、过期、伪造、账号禁用显示同一句话；截止已变时不停止；缺 CSRF 拒绝；超过失败上限 429；库里没有令牌明文，日志里也没有。
10. `PUBLIC_BASE_URL` 为空时没有链接也没有令牌行；伪造 `Host` 头不影响链接；旧的自定义模板自动补上链接；标题里的 HTML 被转义。
11. 延后：抛 `NotifyDeferredError` 不消耗次数；免打扰结束后多条合成一条；超过 12 小时放弃，并出现在下一次摘要的「未及时送达」；邮件已送达的不出现。

### N2

1. 「评测」一节的用例集全部通过，并达到那里的两条验收线。
2. 改写转发到已忽略、已停止催办的事务：不推送，状态不变，来源增加一条。
3. 原通知 → 101 改 102 → 加「（取消）」→ 改截止：恰好 4 次推送（1 次新通知、3 次改期），只有一个事务。
4. 更正被转发到另一个群：不再推送。更正之后旧文迟到：不推送，也不改回旧地点或旧时间。
5. 两个 `ItemService` 实例并发写入两条改写转发：一条 `created`、一条 `merged`，排队的推送只有一份；两种数据库都跑。
6. 用户 A 的事务不参与用户 B 的比对。隔天重发的「明天交」新建事务，旧事务的截止不变。
7. 400 字以上与全是标点的输入不报错；单次比对对 500 个候选的耗时在报告里给出实测值。

### N3

1. 未开启、未确认、号码不合规：不发送、不留记录，邮件与 Bark 照常。没有槽位、QQ 离线：QQ 记为失败，其他渠道照常。
2. 第 10 条（非摘要为第 9 条）之后被挡；并发 20 个预占不超发；重建服务对象后限额仍在；推送、测试、验证码、回复都计数。
3. 免打扰内的推送被延后，命令回复、测试、验证码不受影响；间隔不足 20 秒的推送被延后。
4. 标题为 `[CQ:at,qq=all]` 或含换行时，发出的仍是单个 `text` 段，内容不变成其他段，也不多出行。
5. `ActionName` 除 `send_private_msg` 外都是读取类；全源码没有群发、加好友的动作名；发送参数不含 `group_id`。
6. 设置页：开启或换号缺勾选、缺 CSRF、非法号码、填自己登录的号都被拒；只改回复规则或关闭不要求勾选；审计里没有号码；始终显示「只填你自己的号」；测试发送有冷却；错误只显示类别。
7. 日志与管理端页面里搜不到完整收件号；管理端只有三种状态。
8. 用户 A 的推送只经 A 的运行时发给 A 的收件号；A 没有运行时时，不会借用别人的。
9. 发送成功后按 `message_id` 能查回事务及次序；超过保留期的记录被清理。
10. 验证开关：没有 `system.settings` 的角色 403；改动写审计，值没变不写；默认关时保存直接生效。
11. 验证流程：填对前开关与旧收件号不变、旧号继续收到推送；填对后切到新号并标为已验证；验证码只发到待验证的号，且只有一个 `text` 段。
12. 错 5 次、过期、重发后填旧码、并发提交两次同一个码：分别为作废、失效、失效、只成功一次。A 的验证码填在 B 的会话里无效。
13. 60 秒内重发、当天第 6 次被拒，重建服务对象后仍被拒；QQ 离线或发送失败时没有残留的待验证记录，设置不变。
14. 数据库、日志、审计、页面里搜不到验证码明文。
15. 打开开关前已开启的用户（含环境变量开启的 owner）继续收到推送，页面显示「未验证」；换号或关掉再开时需要验证；已验证过的号再次开启不用。

### N4

1. 「解析」表逐行成测试，含全角 `＃１２`、大小写、超长文本、空白、`#0`、11 位数字；10 万字输入在 50 毫秒内返回。
2. 「执行」表逐格成测试，两种模式都覆盖；找不到编号、认不出引用时**一条都不停**。
3. 「私聊门槛」逐条成测试：陌生人、群临时会话、自己、渠道关闭、过旧、重复 `message_id`、超过频率，都没有任何回复与状态变化。待验证的号发来消息同样丢弃。
4. 私聊文本放入随机标记串：处理后数据库所有表、捕获的日志、假模型收到的请求里都搜不到它。
5. 群消息里出现 `全部停止`、`/待办`：不触发命令，照常按群消息处理。
6. 用户 A 回复 B 的事务编号：与不存在的编号回复相同，B 的事务不变。
7. 回复被限额挡住时停止仍生效；处理慢（假发送延迟 20 秒）时群消息照常入库。
8. 运行时停止后处理任务结束，没有残留；处理中抛异常只记该用户的日志，后续命令照常。
9. `/待办` 有 16 项时列 15 项并注明总数；标题含 QQ 号时已脱敏。

### 上线前需真实 QQ 号验证（★，只能由用户本人完成；结论回填本文）

1. ★ `send_private_msg` 返回的 `message_id` 与对方引用回复时 `reply` 段的 `id` 是否一致、类型是否相同。不一致则「引用停止」不可用，要改用别的字段。
2. ★ 私聊事件的 `sub_type`、`user_id`、`time` 字段；自己发出的消息是否会以 `message` 事件回到本端。
3. ★ 收件号不是好友时返回什么错误，还是显示成功但对方收不到。
4. ★ 标题为 `[CQ:face,id=1]` 的测试推送，手机上显示为原文。
5. ★ 手机上引用一条合并催办并回复，得到那几项的列表；回复编号后只停那一项。
6. ★ 从 QQ 断线到重连之间发出的回复，重连后是否会被补推（预期过旧的不执行）。
7. ★ 限额数值（每小时 10、每天 30、间隔 20 秒）：先由 owner 一人开启，观察至少一周，记录实际条数与有无风控提示，据此调整常量，再向其他人开放。
8. ★ 打开验证开关后，验证码能发到收件号；收件号不是好友时，页面给出正确的提示。
9. 主流邮箱（QQ 邮箱、Gmail、Outlook）收到催办邮件后，不点链接时令牌仍未使用（验证预取无害）；点开后确认页显示正常。

## 已定事项

2026-12-22 由协调者答复，前 4 条由仓库主人本人决定。

1. **催办总开关默认关**（`DEFAULT_NAG_ENABLED = False`）。关闭时「开始前、截止前 24 小时内各提醒一次」照旧，升级后现有用户收到的内容不变。设置页说明打开后的变化。
2. **初始 owner 用环境变量开启的 QQ 推送视为已确认风险**，升级后不中断；`.env.example` 写明风险。
3. **严格模式下，不带编号也不引用的回复，任意文字都算**：只有一项在催就停它，多项时回列表让用户选。误停可在看板恢复。
4. **是否验证收件号归属做成系统设置**，管理端可调，默认不验证；不验证时页面提示「只填你自己的号」。打开之前已开启推送的用户不补验证，理由见「收件号验证」。
5. **QQ 限额先用每小时 10 条、每天 30 条、间隔 20 秒**，没有公开依据，列入真号验证清单。
6. **同时到期的多项催办合并成一条**，邮件与 Bark 同样合并。下游解析「催办」邮件要支持一封多项，格式与每日摘要相同。
7. **停止催办同时停掉截止前 24 小时的提醒**，开始前的提醒保留；不论总开关是否打开。
8. **第五期排在原定三期全部完成之后开工**；迁移接在届时的迁移头之后。
