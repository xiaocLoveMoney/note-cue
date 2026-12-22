# 第二期补充契约：一个账号最多接三个 QQ

M3 于 2026-12-22 起草，待协调者审定。只写设计，没有改代码，也没有跑测试。

`CONTRACT.md`、`CONTRACT-P2.md`、`CONTRACT-P4.md` 继续有效，本文只写新增与变更。硬约束从 56 编起（第四期用到 55）。

## 结论

- **可行，改动是中等偏大**：约 68 个源码、模板与静态文件，1 个迁移，约 32 个测试文件要改、约 9 个要新增。难点在采集去重和看板筛选，不在容器：`gen_slots.py`、compose、边车都不用为它改。
- **分五步并行**：地基一个会话，随后五个会话并行，最后收尾。
- **与第四期第一段**：能和 R4（清单签名库）、H4（管理后台页面）并行；**不能和 G4、F4 并行**，它们改的是同一批文件。地基要等 G4、F4 都交付。
- **必须排在第五期之前**：第五期的 QQ 推送与私聊回复假设一人一个 QQ，见「对第五期的影响」。

## 用户已定的

| # | 事项 | 决定（均为 2026-12-22） |
|---|---|---|
| 1 | 归属 | 一台自带服务器最多 3 个 QQ，都属于服务器主人这一个账号 |
| 2 | Auth Token | 每台服务器一个，用户自己填；三个容器各登一个 QQ、共用它，登录会话互相隔离 |
| 3 | 绑定额度 | 用户本人看过 Token 管理页，「绑定的 QQ 号」上限够 3 个 |
| 4 | 看板 | 合并与分开可以切换，并可筛选；切换参照 Gmail 的账号切换 |

## 用语

- **槽位**：一个 LLBot 容器加边车。会回收，之后可能分给别人。
- **位置**（`ordinal`）：账号的第几个接入位，1–3。释放后可以再用。QQ 接入页用它。
- **QQ 档案**（`user_qq`）：该账号登录过的一个 QQ 号，长期保留。看板、来源标注、筛选用它。

**消息与事项的来源记到 QQ 档案，不记槽位编号。** 槽位回收后会换人，同一个槽位也可能换登另一个号；直接记编号，旧事项就会标错来源。当前槽位对应哪个 QQ，由 `qq_slot.user_qq_id` 给出。

## 一、现状：哪里写死了「一个账号一个槽位」

行号以提交 `65adf54` 为准；第四期 G4 正在拆 `orm.py` 等文件，G5 开工时要重新核对。省略前缀 `src/note_cue/`。

### 数据与 DAO

| 位置 | 现状 |
|---|---|
| `model/orm.py:496`、迁移 `e7b3c9d2a615` | 唯一约束 `uq_qq_slot_user(user_id)`，这是总闸 |
| `model/orm.py:536` `QqSlotRequest` | 主键 `user_id`，每人至多一条排队（保留） |
| `model/orm.py:256` `GroupInfo`、`:272` `RawMessage`、`:308` `SyncCursor` | 都按 `(user_id, group_id)`，没有来源 QQ |
| `dao/qq_slot_dao.py:105` `get_by_user` | 只返回一个 |
| `dao/qq_slot_dao.py:232` `claim_free` | 条件里要求「用户还没有槽位」 |
| `dao/qq_slot_dao.py:517` `slot_meta_by_users` | 返回 `{user_id: 一行}`，多槽位时互相覆盖 |

### 槽位生命周期 `service/slot_service.py`

| 位置 | 现状 |
|---|---|
| `view_for_user`(353)、`request_slot`(378)、`cancel_request`(397)、`resume`(410) | 都按用户取唯一槽位；已有槽位就拒绝开通 |
| `release_for_user`(442)、`on_user_disabled`(459) | 只处理一个，多槽位时会**漏掉其余的** |
| `process_queue`(497) 与 `_finish`(904) | 排队记录到分配完成才删，期间靠「用户已有槽位」挡住重复分配，见陷阱 1 |
| `suspend`(607)、`_start_runtime`(922) | 按 `user_id` 启停运行时，暂停一个会停掉该用户唯一的运行时 |
| `_reconcile_slot`(1094) | 用 `registry.get(user_id) is None` 判断要不要补建 |
| `_warn_reclaim`(1055)、`_mail_reclaim_notice`(1080) | 邮件不说是哪个 QQ |
| `_start_stopped`(1153)、`_legacy_occupant`(1294)、`slot_meta`(758) | 按用户查 |

### 运行时、出口与调度

| 位置 | 现状 |
|---|---|
| `service/tenant_runtime.py:254` 起 | `_runtimes` 以 `user_id` 为键；`start`、`stop`、`get`、`require`、`is_online`、`send_private_message` 都只有一个；`start` 取第一个可运行槽位 |
| `service/slot_gateways.py` | 全部按 `slot_id`，**不用改** |
| `service/slot_egress_service.py:142、165、291、296、409` | 代理变更、角色变更、边车状态、设置页视图都只看一个槽位，转让 owner 时其余槽位会保留旧权限；其余方法已按槽位 |
| `service/user_settings_service.py:648` | 判断代理是否须兼容边车时取唯一槽位 |
| `scheduler.py:48` `for_each_active_user` | 按用户，不用改 |
| `scheduler.py:112` 公告轮询 | 按运行时跑，两个 QQ 同群时会重复拉取 |

### 采集

| 位置 | 现状 |
|---|---|
| `service/ingest_service.py:161` | 每个对象只有一个 `self_id`，`is_at_me` 只认它 |
| `:164` `_event_lock` | 每个对象一把，两个 QQ 之间不互斥 |
| `:546` `insert_ignore_duplicate` | 重复即忽略，见陷阱 2 |
| `:686` `_advance_cursor` | 游标按群，两个 QQ 共用，见陷阱 3 |
| `service/sync_service.py:41` | 「在哪些群里」只存在内存 |

### 页面与管理端

| 位置 | 现状 |
|---|---|
| `api/qq_device_routes.py:74` 及 `/qq*` 全部路由 | `tenants.require(user.id)`，不带「哪个 QQ」；`qq-slot.js`、`qq-device.js` 写死状态地址 |
| `qq.html`、`_qq_slot.html`、`_qq_slot_notice.html`、`_qq_egress.html`、`_qq_device.html`、`_qq_password_login.html` | 按一个槽位渲染 |
| `api/settings_routes.py`、`settings.html` | 只显示一个出口状态 |
| `api/render.py:77`、`base.html`、`api/health_routes.py:14` | 只有「已连接 / 未连接」 |
| `item_routes.py`、`calendar_page_routes.py`、`dashboard_service.py`、`item_dao.py` | 没有按 QQ 筛选 |
| `service/slot_admin_service.py:234`、`:392` | 目标已有槽位就拒绝分配；在线状态按用户取，多 QQ 时会误报 |
| `service/admin_stats_service.py:32、100` 及用户列表、详情模板 | 一人一个槽位状态 |
| `service/quota_service.py`、`quota_admin_service.py`、`consts/quota_consts.py` | 只有两项配额，且 0 表示不限制 |

### 推送、注销与部署

| 位置 | 现状 |
|---|---|
| `app_context.py:131`、`manager/notifier.py` | QQ 私聊从初始 owner 唯一的运行时发出 |
| `service/account_data_service.py:179`、`user_admin_service.py:393、581、635` | 经钩子调用上面只处理一个槽位的方法 |
| `service/account_data_service.py:25` | 导出格式版本 1，没有来源 QQ |
| `deploy/gen_slots.py`、compose、`slot_watchdog.py` | 只认槽位编号，没有账号概念，**不用改**；数据目录按槽位分开，三个 QQ 的会话、设备标识、Token 文件天然隔离 |

### 只删唯一约束会踩的陷阱

1. **一个人被连续塞槽位**：分配中的用户还在队列里，`process_queue` 每次运行都会再给他一个。
2. **丢「@我」**：QQ 1 与 QQ 2 同群，有人 @QQ 2，而 QQ 1 先收到，落库时 `is_at_me = false`；QQ 2 后到的那条被当作重复丢弃。
3. **漏补消息**：QQ 1 离线期间，QQ 2 收到新消息把共用游标推到前面；QQ 1 恢复后以为没有缺口。两个 QQ 都离线过时，这段消息会永久缺失。
4. **误伤看不见的事项**：在「只看 QQ 1」时点「选择全部符合条件的」并忽略，如果批量条件不带 QQ，会把 QQ 2 的也忽略掉。
5. **注销后残留在线的 QQ**：只释放一个槽位，其余的还登着。

## 二、设计

### 硬约束

56. **改写硬约束 21 第一条**：一个账号最多占 `min(SLOT_LIMIT, 3)` 个槽位，由 `UNIQUE(user_id, ordinal)` 兜底。该条其余内容不变。
57. **来源不出账号**：按 QQ 的查询先用 `(user_id, seq)` 或 `(user_id, ordinal)` 取到自己的记录，再用内部 id 往下查。页面与接口不接受槽位编号和内部 id。不属于自己的与不存在的返回相同的 404。
58. **筛选一致**：凡是列表支持的 QQ 筛选，同页的计数、分页、批量操作、反馈后返回都必须带同一个筛选。
59. **去重不丢信息**：重复消息可以不新建行，但必须补记来源；`is_at_me` 对该账号**全部** QQ 判断。
60. **QQ 号脱敏**：页面、日志、邮件只出 `mask_id` 的结果或用户自己写的备注名。管理端仍不出 QQ 号与备注名（硬约束 25）。
61. **Auth Token**：加密保存，只写不回显；不进日志、审计 `detail`、导出，也不进管理端。
62. **一个 QQ 出问题不影响另外两个**：启停、暂停、回收、代理切换、Token 下发都逐个槽位执行，单个失败只标记它自己。
63. **注销、删除、禁用覆盖全部槽位**，不能因为其中一个失败就跳过其余的。

### 数据模型

**`user_qq`（新）**

| 列 | 说明 |
|---|---|
| `id` | 主键，只在内部用 |
| `user_id` | 外键，CASCADE |
| `seq` | 账号内编号，从 1 递增、不复用。地址参数 `qq` 用它 |
| `self_id` | QQ 号，可空（迁移来的先为空）。`raw_message.sender_id` 已是明文存储，这里相同 |
| `label` | 用户写的备注名，可空，有长度上限 |
| `gmt_create`、`gmt_modified` | |

唯一约束：`(user_id, seq)`、`(user_id, self_id)`。

**`user_qq_group`（新，取代 `sync_cursor`）**：主键 `(user_qq_id, group_id)`；列 `is_joined`、`last_message_seq`、`last_notice_at`、`gmt_modified`。既记「哪个 QQ 在哪个群」，也记它自己的同步进度。

**`raw_message_qq`（新）**：主键 `(raw_message_id, user_qq_id)`，两个外键都是 CASCADE，另建索引 `(user_qq_id, raw_message_id)`。

**`qq_slot`**：删 `uq_qq_slot_user`；加 `ordinal`（可空）、`user_qq_id`（可空，SET NULL）、`is_token_sync_pending`；加唯一约束 `(user_id, ordinal)` 与 `(user_qq_id)`。空值在 SQLite 与 PostgreSQL 里都不算重复。

**不变的**：`group_info`、`raw_message` 及其唯一键、`notice_item`、`item_source`。事项的来源由 `item_source → raw_message_qq` 推出，不在事项上另存一份，否则后补的来源要改两处。

### 迁移

接在前台唯一的 head 之后（现在是 `f4d2b8a7c130`），SQLite 上用 batch。

1. 有槽位、群、消息或游标的用户各建一条 `user_qq`：`seq = 1`，`self_id` 为空。
2. 已占用的槽位 `ordinal = 1`，指向它。
3. `sync_cursor` 逐行搬进 `user_qq_group`，`is_joined` 按真；`group_info` 里没有游标的群也补一行。然后删 `sync_cursor`。
4. 每条已有 `raw_message` 补一行来源，用 `INSERT … SELECT` 完成。

升级后第一次登录的号码填进 `seq = 1` 的 `self_id`。如果用户正好在升级后换了号，历史会记到新号名下，写进升级说明。

降级：任何用户占着两个以上槽位时拒绝，并提示先释放；游标取该用户各 QQ 中的**最小值**搬回，宁可重复拉取也不漏。

### 登录时绑定 QQ 档案

连上 OneBot、拿到 `self_id` 后：

- 该账号已有这个号：槽位指向原档案，历史接上。
- 没有：有 `self_id` 为空的 `seq = 1` 就填它，否则新建档案。
- 这个号已经绑在自己的另一个槽位：不绑定、不采集，页面提示「这个 QQ 已在第 N 个位置登录」，由用户退出其中一个。

换号后旧档案保留，它的群关系全部置为 `is_joined = false`。

### 采集、归属与去重

**同一条群消息只存一行。** 依据：OneBot 插件的 `message_id` 由会话类型、群、`msgSeq`、`msgRandom` 算 MD5 得出，不含登录账号，源码注释也写明这些字段「所有人一致」（nt-protocol 1.1.9 `src/store.ts`，1.3.0 的算法相同）。实时事件与历史拉取走同一个转换函数。现有唯一键 `(user_id, group_id, message_id)` 因此可以直接去重，**不改成按 `message_seq` 去重**：`message_id` 相同已经包含了 `msgSeq` 相同。I5 于 2026-12-22 复核了实际部署的插件源码，见 `I5-report.md`「追加」。真实环境里两个 QQ 是否得到相同的值，仍要实测。

**公告**的编号是腾讯公告接口返回的 `fid`，插件原样透传，不在本地生成。

**来源规则**：消息落库时，来源 = 实际收到它的 QQ ∪ 当时在这个群里的该账号其他 QQ。重复到达时不新建消息行，只补来源。公告相同。

按「在群里」而不只按「收到」来记，是因为同群的 QQ 可能正好掉线；它本来就会看到这条通知，不应因为几分钟断线就从它的视图里消失。

**@我**：用该账号全部 `self_id` 判断，包括当时离线的。不论哪个 QQ 先收到，结果都一样，陷阱 2 随之消失。

**同步进度各记各的**：每个 QQ 用自己的游标补漏，陷阱 3 随之消失。代价是同群时多拉几页历史，由唯一键去重。

**同账号同群落库共用一把锁**，因为补充说明、引导消息、更正的判断依赖先后顺序。锁不得跨网络请求持有，取合并转发仍在锁外。

**公告**：每个群只由一个在线且在群里的 QQ 轮询，取 `seq` 最小的；它掉线后，下一轮自动换人。

**流水线不变**：仍按用户串行，每条消息只处理一次，所以不会因为多个 QQ 多花模型费用。不同群里的同文通知仍由现有的合并逻辑处理，合并后的事项有多个来源。

### 归属的边界

> 收尾时的补充（2026-12-22，按 R5 审阅）：
>
> - `user_qq` 加列 `is_disowned`（迁移 `b8d2f4a6c917`），路由 `POST /qq/ownership` 供用户把**已停用**的号标为「不再是我的号」，之后不再算「@我」；重新登录自动清除。没有做成删除档案：历史消息按 `seq` 标来源，删了会丢来源，编号还会被下一个号复用。
> - 另一个 QQ 先收到同一条消息时补记「@我」，要先核对是同一条：发送者相同，且序号相同（任一方没有序号时比发送时间）。
> - `unbind_slot(slot_id, user_id, user_qq_id)` 改为带条件更新，槽位已换人时不动新占用者。

| 情形 | 单独看某个 QQ 时 | 合并视图 |
|---|---|---|
| 只有 QQ 1 在群里 | 只在 QQ 1 | 一条，标 QQ 1 |
| QQ 1、QQ 2 同群，同一条通知 | 两边都有，是**同一条事项** | 一条，标两个 QQ |
| QQ 1 在甲群、QQ 2 在乙群收到同文通知，被合并 | 两边都有 | 一条，标两个 QQ |
| 在 QQ 1 视图里确认或忽略 | QQ 2 视图同步变化 | 同步变化 |
| QQ 2 暂时掉线或槽位暂停 | 仍算在群里，新通知照样归它，**前提是同群有别的 QQ 收到** | 不变 |
| QQ 2 掉线，且该群只有它 | 恢复后按游标补漏，超出补漏上限的缺失 | 同左 |
| QQ 2 退群 | 已有事项保留；下次刷新群列表后的新通知不再归它 | 不变 |
| QQ 2 后来才进群 | 进群前的事项不补 | 不变 |
| QQ 2 退出登录、换号或槽位回收 | 历史仍可单独查看，标「已停用」 | 历史仍标 QQ 2 |

- 所以各 QQ 的数量加起来可以大于合并视图的总数，切换器里不显示加总。
- 群列表在每次连上时整体刷新；长期不断线时另由定时任务刷新，不依赖退群事件。

### 看板：切换与筛选

**切换器**（参照 Gmail 的账号切换，只借交互）

- 位置：侧栏顶部、品牌名下方，一个按钮显示当前视图。点开是列表：「全部 QQ」在最前，下面每个 QQ 一行：备注名或「QQ 1」、脱敏号码、在线状态、待确认数；最后是「管理 QQ」，链到 `/qq`。
- 选中即跳转到**当前页面**的对应视图，保留状态、排序等其他筛选，去掉页码与选中项。
- 用 `<details>` 加链接实现，不开脚本也能用；键盘可操作，当前项带 `aria-current`，窄屏可用。
- 样式只用 ProtoKit 组件与 `app-tokens.css` 的变量。
- 只有一个 QQ 且没有停用的历史 QQ 时不显示，页面与现在一样。
- 已停用但还有事项的 QQ 收在「已停用」分组里。

**筛选**：在「全部 QQ」视图的工具栏上，与紧急度、状态筛选并列，可勾选一个或多个 QQ。切换器与筛选**共用同一个参数**，不设两套状态：没有参数是全部，一个值是单独视图，多个值是部分合并。

**参数 `qq`**：值是 `user_qq.seq`，可重复，如 `?qq=1&qq=3`。

- 个数上限与数值范围取常量，非法格式 422；重复值去重。
- 每个值都要在当前用户自己的 QQ 里找到，有一个找不到就整体 404，不悄悄忽略。
- 选择只存在地址里，不写库、不写 Cookie：不同标签页可以看不同的 QQ，链接可以收藏。侧栏导航带上当前选择；重新打开首页时是全部。

**来源标注**：合并或部分合并视图里，每条事项在群名旁标出来自哪个 QQ，两个以上时并列。详情页逐条来源消息标注。单独视图里不重复标，但事项另有来源时显示「也来自 QQ 2」。

**群名**：单独视图下，事项的群名取该 QQ 收到的那条来源所在的群。

**实现要点**：`item_dao` 的列表、计数、逾期、搜索、时间范围、批量取 id 等约 12 个查询统一接收 `QqFilter`（已校验的 `user_qq_id` 元组，空为不限），用 `EXISTS` 关联来源，不用 `JOIN`，免得多来源的事项重复出现。`BulkCriteria`、`RETURN_QUERY_KEYS`、翻页重定向、导航计数、右栏统计都要带上它。

### 其他输出跟不跟随筛选（建议）

| 输出 | 跟随 | 理由 |
|---|---|---|
| 今天、收件箱、全部、归档、搜索、导航计数 | 是 | 都是同一个看板 |
| 日历页、右栏月历 | 是 | 从看板切过去，口径应一致 |
| 日历订阅（ICS） | 否，总是全部 | 在另一个程序里长期订阅，不该受网页上临时选择影响 |
| 每日摘要 | 否，总是全部，每条标来源 | 漏掉一个 QQ 的通知比多看一条代价大 |
| 即时推送、到期提醒 | 否，总是全部，标来源；同一事项只推一次 | 同上 |
| 群分级页 | 可按 QQ 筛群；**分级本身对该群所有 QQ 生效** | 同一个群不需要两套分级 |

不想收到某个 QQ 的推送时，用群分级即可；本期不做「按 QQ 关推送」。

### Auth Token

**现状**：note-cue 不保存，`POST /qq/token` 透传给唯一的运行时；接口读不回明文。

**改为按账号保存一份**：键 `llbot_auth_token` 放 `user_setting`，用 `SecretBox.for_user` 加密。不放系统设置，因为托管模式下每人用自己的。

- 填写或更换：先存，再逐个下发到该账号的全部槽位；没成功的标 `is_token_sync_pending`，由 `reconcile` 重试。
- 开第 2、3 个 QQ：槽位通过「全新状态」校验后自动下发，用户直接到扫码。
- 更换时提示「会影响你的全部 QQ」；三个槽位不同时操作，避免一起掉线。
- 「清除」只删 note-cue 里的副本，页面写明已登录的槽位里仍有文件。
- 槽位回收照旧清掉容器里的文件，账号里的副本保留；注销账号时随 `user_setting` 级联删除。
- 升级后，旧 Token 读不回来：第 1 个 QQ 照常用，开第 2 个时请用户重新填一次。
- LLBot 状态里的 `loginError` 会给出「可用 QQ 数量已达上限」之类的原因，在对应的 QQ 上脱敏显示。
- 现有「note-cue 不保存 Token」的注释与页面文案一并改掉。

### 代理出口

**建议账号共用一条代理设置**，三个槽位各写各的 `egress.conf`，各自有待同步标记，逐个切换。

- 三层一致的规则（硬约束 23）对每个槽位分别成立：哪个没生效就停哪个。
- 设置页按 QQ 列出各自的出口状态。
- 每个 QQ 各配一条代理要把设置移到 `user_qq`，还要决定 note-cue 自己的外呼走哪一条，本期不做。

共用意味着三个 QQ 从同一个 IP 出去，这在自带服务器上本来就是默认情况。对风控有没有影响，没有查到依据。

### 配额、分配与生命周期

- **`QuotaKey.SLOT_LIMIT`**：范围 1–3，**不允许 0**（现有配额里 0 是不限制）。托管默认 1、节点默认 3，上限都是常量 3。默认值要按部署模式取，所以由 `quota_service` 在构造时接收模式，不写进静态的 `DEFAULT_QUOTAS`。
- 与第四期 `NODE_SLOT_LIMIT = 3` 同时生效：那是整台服务器的总数，这是每个账号的数。
- 调低后已有的不回收，只是不能再开。
- **占槽位**：同一条带条件的 UPDATE 里检查已占数量，取最小的空位置写入 `ordinal`；并发冲突由唯一约束挡下，当作「没占到」处理，不报 500。
- **排队**：每人仍至多一条，一次加一个。**占到槽位时在同一个事务里删掉排队记录**；分配失败沿用现有的异常重试，不重新排队。
- **恢复、暂停、回收、退出登录**按槽位。不活跃按每个槽位自己的在线时间算，邮件写明是哪个 QQ。用户可以主动释放第 2、3 个。
- **恢复的冷却**按槽位计，否则恢复第一个会挡住第二个。
- **禁用、删除、注销**处理全部槽位；转让 owner 时，双方名下**全部**槽位的出口配置都要按新角色重写，漏掉的会继续允许访问内网。0 号槽位沿用现有规则，占位置 1。

### 运行时与调度

- `TenantRegistry` 以 `slot_id` 为键：`start(slot_id)`、`stop(slot_id)`、`get(slot_id)`、`for_user(user_id) -> tuple[TenantRuntime, …]`、`require(user_id, ordinal)`、`presence(user_id)`（在线数与总数）。启停的锁也按槽位。
- `for_each_active_user`：一人一次，**并发 4 与单用户 300 秒的约束仍然成立**，不用改。
- `for_each_running`：单位变成连接。节点上最多 3 个，低于并发上限。托管放开后，一个用户可能占掉 4 个并发里的 3 个，所以改为按用户分组：组内串行，组间并发，时限仍按单个运行时算。
- 侧栏状态显示「2/3 个 QQ 在线」。`/healthz` 沿用现有含义：初始 owner 至少一个在线即为已连接。
- 内存按 `llbot-instances.md` §11 的实测，提交 Token 后每槽位约 106 MiB（docker stats）/157 MiB（cgroup），边车约 5–9 MiB；登录后的占用没有测过。

### QQ 接入页

- `/qq` 先列出位置 1 到上限：已接入的显示备注名、脱敏号码、状态；空位显示「接入一个 QQ」。
- `/qq?slot=<ordinal>` 是单个 QQ 的向导，现有页面内容放这里。`/qq/status`、扫码、快速登录、口令登录、设备切换、退出、恢复的路由都带 `slot`，按 `(user_id, ordinal)` 查，查不到 404。只有一个位置时缺省为它；有多个时修改类请求必须带。
- Token 卡片移到列表页，因为它属于账号。备注名在这里改。
- JS 的状态地址改由模板用 `data-` 属性给出。

`slot`（位置）与 `qq`（档案）是两套编号，不能混用：前者会复用，后者不会。

### 管理端与导出

- 槽位页在线状态按槽位取；可以给同一用户分配多个，到上限才拒绝。
- 用户列表显示「2/3」，详情页逐个列出；用户详情页可改 `SLOT_LIMIT`。
- 导出格式升到版本 2：加 `qqs`（编号、备注名、脱敏号码），每条事项加来源编号，每个群加所在 QQ 的编号。

### 对第五期的影响

`CONTRACT-P5.md` 在本文落地后要改三处，本文不动它：

- QQ 私聊推送要指定由哪个 QQ 发，建议默认 `seq` 最小的在用 QQ，离线时**不自动换号**，按推送失败处理。
- 只有负责发送的那个 QQ 处理私聊命令；收件号不得是该账号的任何一个 `self_id`。
- 它的迁移接在本文迁移之后。

本文只保证现有的初始 owner 推送照常：从位置最小的在线 QQ 发出。

## 三、工作量与拆分

| 会话 | 主要文件 | 源码文件 | 改 / 新增测试文件 |
|---|---|---|---|
| **G5 地基** | `model/orm.py`、迁移、`qq_slot_dao`、新 `user_qq_dao`（取代 `sync_cursor_dao`）、`raw_message_dao`、`item_dao`（`QqFilter`）、常量、`tenant_runtime`（按槽位的接口）、`conftest.py` 与假网关 | 约 13 | 7 / 2 |
| **L5 生命周期与出口** | `slot_service`、`slot_egress_service`、`user_settings_service`、`settings_routes`、`settings.html`、`scheduler`、回收邮件 | 约 7 | 6 / 1 |
| **I5 采集与归属** | `ingest_service`、`sync_service`、`message_parser`、新的群锁与公告分工模块、`tools/mock_onebot_server.py` | 约 5 | 4 / 1 |
| **Q5 QQ 页与 Token** | `qq_routes`、`qq_device_routes`、新的 Token 服务、六个 `qq` 模板、两个 JS、一个 CSS | 约 13 | 4 / 1 |
| **B5 看板** | `dashboard_service`、`agenda`、`bulk_service`、`calendar_view_service`、`notify_service`、`item_routes`、`calendar_page_routes`、`group_routes`、`render`、`base.html`、列表与详情模板、`_macros.html`、CSS、`seed_demo` | 约 20 | 7 / 2 |
| **A5 管理端、配额、导出** | `slot_admin_service`、`admin_stats_service`、`quota_*`、`account_data_service`、`user_admin_service`、`admin_routes`、四个管理模板 | 约 10 | 4 / 1 |
| **Z5 收尾** | 联调、README、部署与升级说明 | 文档为主 | 0 / 1 |

以上是读代码后的估计。改动最集中的测试是 `test_slot_lifecycle`、`test_qq_login`、`test_slot_foundation`、`test_tenant_runtime`、`test_qq_device`、`test_qq_wizard`、`test_ingest_hardening`、`test_slot_convergence`、`test_admin_slots`、`test_quota`。

**顺序**：G5 → L5、I5、Q5、B5、A5 并行 → Z5。`app_context.py` 沿用第一期规则，各自只改构造自己服务的那几行。Q5 的 Token 重试由 L5 在 `reconcile` 里调用，接口由 G5 先定好。

G5 交付时现有行为不变：上限仍按 1 处理，全部现有测试通过。**等五个会话都合入后，由 Z5 放开上限。**

### 与第四期第一段并行

| 第四期会话 | 能否并行 | 原因 |
|---|---|---|
| R4 清单签名库 | 能 | 只写 `note_cue_release/` 与 `tests/release/` |
| H4 管理后台页面与部署 | 能 | 只写 `note_cue_hub/`、`deploy/hub/` |
| G4 地基 | 不能 | 它要拆 `orm.py`、`config.py`、`user_admin_service`、`account_data_service`、`render.py` |
| F4 前台节点模式 | 不能 | 同改 `slot_service`、`qq_slot_dao`、`qq_routes`、`admin_routes`、`_qq_slot*.html` |

所以 **G5 等 G4、F4 交付后开工**，届时可与 H4、R4、Z4 的剩余工作并行；Z4 若要改到 G5 名下的文件，找协调者排队。

### 验收

- **迁移**：带数据升、降、再升，两种数据库；来源、游标、位置 1 正确；多槽位时降级被拒。
- **分配**：同一用户并发开通不超过上限；分配过程中多次运行 `process_queue` 只占一个；调低上限不影响已有的。
- **采集**：两个 QQ 同群，先后到达的两种次序都只有一行、两个来源；@QQ 2 而 QQ 1 先到，仍是「@我」；一个掉线时由另一个收到，两边都有；先后掉线再恢复，中间的消息都补齐。
- **看板**：「归属的边界」每一行一条用例；单独视图下「全部符合条件的」批量忽略不碰其他 QQ 的事项；多来源事项不重复计数；切换后翻页、反馈、返回都保持选择。
- **越权**：用户 A 用 B 的 `qq`、`slot` 编号访问全部相关路由，得到 404，B 的假网关收不到请求。
- **隔离**：一个槽位的启动、代理、Token 下发失败，另外两个不受影响。
- **注销与禁用**：三个槽位全部处理，其中一个失败时其余照常。
- **Token**：日志、页面、审计、导出、管理端都搜不到明文。
- **单 QQ 回归**：只有一个 QQ 时看板没有切换器，页面与现在一致。
- 两种数据库跑全量；浏览器走查明暗主题与 390 像素宽。

## 四、外部查证

2026-12-22 查。网页内容只取事实。

| 问题 | 结论 | 依据 |
|---|---|---|
| 一个 Token 能否用于多个 QQ | **同一个 LLBot 里可以**：官方文档让多个个人 QQ 用多实例登录，而 Token 文件「跨实例共享」 | LuckyLilliaDoc `9d42b5a` 的 `faq.mdx`、`config_file.mdx` |
| **三个容器**同时用一个 Token | **不确定**，没有查到官方说明，也没有实测 | — |
| 绑定额度 | 按 QQ 个数计；**本用户的够 3 个，由用户本人确认**。官方默认值没有查到 | [#948](https://github.com/LuckyLilliaDev/LuckyLilliaBot/issues/948) 的申请内容；插件源码注释「auth_token 可用 QQ 数量已达上限」 |
| 「绑定的 QQ 号：0/0」 | 确有其事：审核通过后显示 0/0，登录报 403。没有查到维护者公开说明原因 | [#945](https://github.com/LuckyLilliaDev/LuckyLilliaBot/issues/945) |
| 服务端怎样限制 | 按 Token 维护允许的 QQ 列表，不在其中就 403。列表能放几个，是从字段名的复数形式推断的 | [#923](https://github.com/LuckyLilliaDev/LuckyLilliaBot/issues/923) 的报错 `uin not in this token's allowed_uins` |
| 一个 QQ 能否绑在两个 Token 账号 | 有人遇到「QQ 被其他账号绑定」的提示 | [#848](https://github.com/LuckyLilliaDev/LuckyLilliaBot/issues/848) |

额度与绑定的判断都在签名服务端，插件源码里看不到规则，服务端可以随时调整。

**如果实测三个容器不能同时在线**：退路是一个容器跑三个实例，这是官方文档写明的用法。但那样三个 QQ 共用一个网络出口和进程，回收、暂停、口令、边车都不再按 QQ 独立，第二期的槽位模型要重做，规模远大于本文。所以这一项应**在 G5 开工前先测**。

## 待确认

都有默认做法，标「建议」的在没有答复时采用。

1. **note-cue 能否加密保存 Auth Token？** 建议保存。不保存的话，每开一个 QQ、每次回收后重开，都要重新粘贴。
2. **三个 QQ 是否共用一条代理？** 建议共用。
3. **群数上限按账号合计，还是每个 QQ 各算？** 建议按账号合计，同群只算一个。
4. **托管模式下，管理员能否把某个用户调到 2 或 3？** 建议可以，默认仍是 1。
5. **日历页跟随筛选，日历订阅、每日摘要、推送总是包含全部 QQ**，这样是否合适？建议如此。
6. **（第五期）QQ 私聊由哪个 QQ 发？** 建议用户指定，默认第一个。

## 没法在本机验证的

都需要真实 QQ 与 Auth Token，由用户本人完成；结论回填本文。

1. **★ 同一个 Token，三个容器各登一个 QQ，能否同时在线并持续一天以上**，有没有互相顶下线。先用两个测；开工前做。
2. **★ 两个 QQ 在同一个群收到同一条消息，`message_id` 是否相同**；实时收到的与历史拉取的是否相同。按源码应当相同（见「采集、归属与去重」）；若实测不同，说明 `msgRandom` 不一致，再改用 `(user_id, group_id, message_seq)` 去重。同时核对群公告的编号。核对用的 SQL 在 `I5-report.md`「追加」。
3. 退群后群列表多久更新；补漏分页在真实环境里的行为。
4. 超出额度时，状态里实际出现什么文字。
5. 三个 QQ 登录后的内存；同一 IP 登三个 QQ 是否更容易触发风控。
6. 更换 Token 后，已在线的 QQ 会不会掉线。
