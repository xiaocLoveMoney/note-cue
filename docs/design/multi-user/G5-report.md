# G5 报告：一号多 QQ 的地基（含第四期 F4 的地基）

2026-12-22。依据 `CONTRACT-P2-multi-qq.md` 与 `CONTRACT-P4.md`「事务前台：节点模式与托管开关」。

**结论**：数据模型、迁移、DAO、按槽位的运行时登记处、五个会话要用的接口都已就位。账号槽位上限仍是 1，用户看到的行为不变。两种数据库全量测试通过。改动没有提交。

## 做了什么

### G5 本体

- **数据模型**：新增 `user_qq`、`user_qq_group`、`raw_message_qq`，删除 `sync_cursor`；`qq_slot` 去掉一人一个的约束，加 `ordinal`、`user_qq_id`、`is_token_sync_pending`。
- **迁移** `a3c7e5d91b48`（接在 `f4d2b8a7c130` 之后）：可升、可降、可再升；有人占着两个以上槽位时拒绝降级，并列出用户 id。
- **DAO**：新增 `user_qq_dao`（取代 `sync_cursor_dao`）；`qq_slot_dao` 按位置占用与查询；`raw_message_dao` 记来源；`item_dao` 的看板查询都能带 `QqFilter`。
- **运行时**：`TenantRegistry` 以槽位编号为键。`for_each_running` 按用户分组，组内串行、组间并发。
- **登录绑定**：连上后把槽位指向 QQ 档案；换号时旧档案保留；同一个号已在自己另一个位置登录时不采集。
- **采集**：同步进度按 QQ 各记各的；消息落库或重复到达时，都记下收到它的那个 QQ。
- **新服务**：`user_qq_service`（已实现）、`qq_token_service`（空壳）。

### F4 地基

- `NODE_MODE`：只认 `true` / `false`，留空等于 `false`，其他取值拒绝启动。
- 节点模式下清单超过 3 个槽位抛 `ManifestError`，拒绝启动；没配清单时记一条告警。
- 托管开关的设置键与读写函数、节点上限常量、每人可占槽位数的计算。

## 测试

在真实目录里跑，不含 `tests/hub`、`tests/release`。每种数据库分 6 片并行，下面是各片的原样输出：

```
SQLite                                       PostgreSQL（临时容器，镜像与 compose.yaml 一致）
355 passed in 84.51s                         355 passed in 120.27s
244 passed in 46.01s                         244 passed in 77.12s
268 passed in 67.84s                         267 passed, 1 skipped in 97.34s
348 passed in 28.41s                         348 passed in 56.59s
552 passed, 4 skipped in 77.96s              556 passed in 143.10s
267 passed in 56.01s                         267 passed in 80.57s
```

| | 改动前 | 改动后 |
|---|---|---|
| SQLite | 1992 passed / 4 skipped（我重跑过） | **2034 passed / 4 skipped** |
| PostgreSQL | 1995 passed / 1 skipped（派发时给的数字，没有重跑） | **2037 passed / 1 skipped** |

- 多出的 42 条是新用例：`test_multi_qq_foundation.py` 24 条、`test_multi_qq_migration.py` 3 条、`test_node_settings.py` 15 条。
- `tests/hub` 在 SQLite 上顺带跑了一遍：345 passed。它还在建，不算我的交付。
- `ruff check`、`ruff format --check` 通过。
- 全量跑完之后删掉了已清空的 `sync_cursor_dao.py`（0 字节，无人引用），又跑了四个相关测试文件：45 passed。

## 没验证的

- 真实 QQ、真实 LLBot：两个 QQ 同群时 `message_id` 是否相同，仍要实测。
- 真实规模的库升级要多久；只用少量数据测过。
- 两个 QQ 都连着 mock 进程的端到端。采集的用例用进程内假 OneBot。
- `NODE_MODE=true` 的完整启动。只测了配置、清单与开关。

## 与契约不同、或契约没写明的地方

1. **降级取最小进度时忽略 0**。0 表示「没同步过」；当成最小值会让补漏只取最近一页，反而漏消息。
2. **重复登录会一直退避重试**：连接握手成功后，`on_connected` 抛 `DuplicateQqError`，每次重试重新判断。用户退出其中一个后会自动恢复，不用重启。
3. **总闸** `slot_consts.ACCOUNT_SLOT_LIMIT_CAP = 1`：配额算出来再大也不超过它。Z5 改成 `MAX_ACCOUNT_SLOTS` 即放开。
4. **节点模式目前还会用 0 号槽位**：解绑的 DAO 已写好，`sync_manifest` 里的调用归 L5。
5. **托管开关还没有拦任何东西**：读写函数已写好，判断归 L5、页面归 Q5、开关归 A5。
6. **禁用与删除账号已经覆盖全部槽位**：登记处改键后必须逐个停，顺手写成了循环；只有一个槽位时行为不变。
7. `quota_service._parse` 只认各自范围内的值，所以库里的 `quota_slot_limit = 0` 当作没保存过，并记告警。

## 需要负责人处理

- **缺一个审计原因**：用户主动释放槽位时，`AccountReleaseReason`（`auth_consts.py`，归 G4）没有合适的取值。建议加 `USER_REQUEST = "user_request"`，L5 做 `SlotService.release` 前要有。

## 接口与约定

通用规则：

- `ordinal`（地址参数 `slot`）是位置，会复用；`seq`（地址参数 `qq`）是档案编号，不复用。`user_qq.id` 与 `slot_id` 不出现在页面和接口里。参数名用 `qq_consts.SLOT_PARAM`、`QQ_PARAM`。
- 名字里带「过渡」说明的函数（`qq_slot_dao.get_by_user`、`slot_meta_by_users`、`SlotService.slot_meta`）只看位置最小的槽位。没有调用方之后由最后改掉调用的会话删除。
- 测试里给同一用户第二个槽位：`await make_slot_user(context, 2, user=user)`；按用户取运行时：`fakes_llbot.runtime_of` / `start_runtime_of`。要测多个槽位的分配，用 `monkeypatch.setattr(slot_consts, "ACCOUNT_SLOT_LIMIT_CAP", 3)`。

### L5（生命周期与出口）

已就绪，直接调用：

```
QuotaService.load_slot_limit(session, user_id) -> int            # self._quotas；已含部署模式与总闸
qq_slot_dao.claim_free(session, slot_id, user_id, now, *, limit) # 写最小空位置；占满或并发冲突返回 False
qq_slot_dao.count_occupied(session) -> int                       # 整台已占用，不含 0 号
qq_slot_dao.unbind_legacy_slot(session, now) -> bool
qq_slot_dao.list_by_user / get_by_ordinal
SystemSettingsService.is_slot_request_open() -> bool             # 节点模式总为真，否则看托管开关
QqTokenService.push_to_slot(slot_id) / retry_pending()           # self._tokens；现在什么都不做，Q5 填实现
TenantRegistry.start / stop / get(slot_id)、stop_user(user_id)、for_user(user_id)
SyncService.refresh_groups() -> int
UserQqService.list_accounts(user_id)
```

要做的：

- `request_slot`：开头判断 `is_slot_request_open()`，为假抛 `HostedSlotsClosedError`；「已有槽位」改成「已占满」。
- `process_queue`：开关关闭时不分配，排队保留。管理员手动 `assign`、`resume` 不看开关。
- `_claim_first`：把 `limit` 传给 `claim_free`，占到时在**同一事务**里 `delete_request`。节点模式下在同一事务里再数 `count_occupied`，上限 `NODE_SLOT_LIMIT`。PostgreSQL 上「先数再占」挡不住并发，要靠 `_claim_lock`（单进程够用）或锁行，请写用例。
- `sync_manifest`：`settings.node_mode` 时对 0 号调用 `unbind_legacy_slot`；`insert_legacy_slot` 的占用者传 None。`main.load_slot_specs` 仍会带上 0 号。
- `release(user_id, ordinal)`：现在抛 `NotImplementedError`；审计原因见上一节。
- `_provision`：通过「全新状态」校验之后调用 `push_to_slot`，此时持有槽位锁，它不取锁；`reconcile` 里调用 `retry_pending`，此时不得持锁。
- **回收时**在 `reset_after_reclaim` 之前对 `slot.user_qq_id` 调用 `user_qq_dao.mark_all_left`，否则群分级页仍显示那个 QQ 在群里。
- `slot_egress_service`：`sidecar_status(user_id, ordinal=None)` 已支持位置。`on_proxy_changed`、`view_for_user`、`on_role_changed` 仍只处理位置最小的槽位，要改成全部（`sync_saved`、`retry_pending` 本来就逐个槽位处理）；**转让 owner 时漏掉一个就会继续允许访问内网**。
- `user_settings_service._needs_sidecar_compatible` 仍用 `get_by_user`，只判断有没有槽位，可换成 `list_by_user`。
- `scheduler.py`：加一个任务，每 `QQ_GROUP_REFRESH_MINUTES` 分钟用 `for_each_running` 调 `runtime.sync.refresh_groups()`。
- 默认关闭的托管开关会让现有的开通用例失败。建议在 `conftest.SlotEnv.open_context` 里默认打开，专门的用例再关。

### I5（采集与归属）

已就绪：

```
IngestService(session_factory, user_id, profiles, window, *, slot_id=None)
IngestService.bind_account(self_id) -> int | None      # 返回重复所在的位置；正常为 None
IngestService.replace_joined_groups(group_ids)
SyncService.duplicate_ordinal / refresh_groups()、DuplicateQqError
user_qq_dao.list_self_ids(session, user_id)            # 该账号全部号码，判断「@我」用
user_qq_dao.list_group_member_ids(session, user_id, group_id)  # 仍占着槽位且在群里的 QQ，按编号升序
raw_message_dao.add_sources(session, user_id, raw_id, user_qq_ids)  # 只认本人的，已有的跳过
user_qq_dao.advance_cursor / get_last_message_seq(session, user_qq_id, group_id)
```

要做的：

- 来源现在只记**实际收到的那个 QQ**（`_insert_with_source`）；改成它与 `list_group_member_ids` 的并集，公告相同。
- `parse_segments` 现在只传一个 `self_id`，「@我」要改成全部号码。
- 同账号同群落库共用一把锁；取合并转发要等网络，留在锁外。
- 公告只由在线且在群里的、编号最小的 QQ 轮询。在线情况用 `TenantRegistry.is_slot_online(slot_id)`。
- 已知缺口：换号重连后、拿到登录信息之前到达的事件，仍会记到旧号名下；重试队列里的旧消息，在换号后重试也会记到当前号。
- `_user_qq_id()` 会开自己的事务，不能在写事务里调用，否则 SQLite 会锁住。
- `tenant_runtime.py` 之后归你；登记处的方法签名其他会话都在用，不要改。

### Q5（QQ 页与 Token）

已就绪：

```
SlotService.views_for_user(user_id) -> UserSlotsView    # slots、limit、is_request_open、queue_position、can_request
SlotService.view_for_user(user_id, ordinal=None)、resume(user_id, ordinal=None)
SlotService.release(user_id, ordinal)                   # L5 实现，现在抛 NotImplementedError
TenantRegistry.require(user_id, ordinal=None)           # NoRuntimeError；有几个又没指明时抛 SlotSelectionRequiredError
TenantRuntime.ordinal / duplicate_ordinal
SlotEgressService.sidecar_status(user_id, ordinal)
UserQqService.list_accounts(user_id)、rename(user_id, seq, label)、unbind_slot(slot_id)
UserSettingKey.LLBOT_AUTH_TOKEN、常量 qq_consts.*
```

要做的：

- `qq_token_service.py` 归你，实现全部方法；签名与锁的约定在 docstring 里，`push_to_slot` 与 `retry_pending` 由 L5 调用，不要改签名。加密用 `SecretBox.for_user(user_id)`，存 `user_setting`。
- `qq_device_routes.require_tenant_runtime` 现在不传位置，要加 `slot` 参数。查不到位置时 404；多个运行时又没带 `slot` 时处理 `SlotSelectionRequiredError`（现在会变成 500，但总闸放开之前不会出现）。
- 退出登录成功后调用 `context.user_qqs.unbind_slot(slot_id)`，否则档案仍显示为在用。
- 接住 `HostedSlotsClosedError`，显示「这个站点暂不提供 QQ 托管」；按 `UserSlotsView.is_request_open` 决定要不要显示申请按钮。
- `duplicate_ordinal` 不为 None 时提示「这个 QQ 已在第 N 个位置登录」。

### B5（看板）

已就绪：

```
UserQqService.resolve_filter(user_id, seqs) -> QqFilter  # 空为 ALL_QQ；QqNotFoundError→404，InvalidInputError→422
UserQqService.list_accounts(user_id) -> tuple[QqAccountView, …]  # seq、name、masked_id、ordinal、is_online、is_retired
item_dao.ItemQuery(qq=…)                                 # list_page、list_filtered_ids
item_dao 的关键字参数 qq=：count_by_status、count_by_group、get_latest_item_id、list_active、count_active、
    count_due_by、list_recent_expired_unhandled、count_recent_expired_unhandled、search_page、list_timed_between、
    list_active_ids、list_recent_expired_unhandled_ids
item_dao.count_by_qq(session, user_id, statuses=…) -> {seq: 数量}
item_dao.map_item_qq_seqs(session, user_id, item_ids) -> {item_id: (seq, …)}
item_dao.map_item_groups(session, user_id, item_ids, qq) -> {item_id: group_id}   # 单独视图下的群名
raw_message_dao.map_sources(session, user_id, raw_ids) -> {raw_id: (seq, …)}      # 详情页逐条标来源
user_qq_dao.map_group_seqs(session, user_id) -> {group_id: (seq, …)}
TenantRegistry.presence(user_id) -> Presence(online, total)
```

要点：

- `QqFilter` 里是内部 id，只能由 `resolve_filter` 产生，不要拿地址参数直接构造。查询同时带 `user_id` 条件，误传别人的也查不出数据。
- 地址参数的个数与范围在 Web 层再用 `MAX_QQ_FILTER_VALUES`、`MIN_QQ_SEQ`、`MAX_QQ_SEQ` 校验一次，直接得到 422。
- 日历订阅、每日摘要、即时推送用的查询没有 `qq` 参数，按契约总是全部。
- `Presence.total` 只算运行中的，不含暂停的；侧栏要显示「2/3」时，总数用 `views_for_user`。
- `raw_message_qq` 在升级后把旧消息都算作 QQ 1；`seed_demo` 要自己写来源，否则筛选后是空的。

### A5（管理端、配额、导出、节点部署脚本）

已就绪：

```
SystemSettingsService.is_hosted_slots_enabled() / set_hosted_slots_enabled(is_enabled)
SlotService.slot_metas(user_ids) -> {user_id: (UserSlotMeta, …)}   # 含 ordinal，没有槽位的为空元组
TenantRegistry.is_slot_online(slot_id)、presence(user_id)
QuotaKey.SLOT_LIMIT、QUOTA_RANGES、QUOTAS_WITHOUT_UNLIMITED、is_valid_quota(key, value)
QuotaService.load_slot_limit(session, user_id)
user_qq_dao.list_accounts / map_group_seqs、item_dao.map_item_qq_seqs                # 导出版本 2
slot_consts.NODE_SLOT_LIMIT、NODE_MODE_ENV_VAR
```

要做的：

- `admin/system.html` 与 `admin_routes`：托管开关，权限 `system.settings`，写审计。节点模式下注明开关不起作用。
- `QuotaValues` / `QuotaOverride` 与 `quota_admin_service._as_items` 目前只有群数与保留天数。`SLOT_LIMIT` 不允许 0，也没有静态默认值，表单要单独处理。`quota_service.py` 之后归你，`load_slot_limit` 的签名不要改，L5 在用。
- `slot_admin_service.py:234` 仍是「已有槽位就拒绝」，改成与 `load_slot_limit` 比较；`:392` 的在线状态改用 `is_slot_online(slot.id)`。
- `admin_stats_service` 仍用过渡的 `slot_meta`。
- `deploy/gen_slots.py --node`：大于 `NODE_SLOT_LIMIT` 时拒绝。脚本不依赖应用包，数值要写在脚本里，请加一条用例核对两处一致。
- `account_data_service.py`、`user_admin_service.py` 是两个应用共用的，新增导入受 `tests/hub/test_boundary.py` 约束。

## 文件归属（G5 之后，已并入 F4）

每个文件只归一个会话；没列出的维持原归属，要改先找负责人。

| 会话 | 源码与部署文件 | 测试 |
|---|---|---|
| **L5** | `service/{slot_service,slot_egress_service,slot_gateways,user_settings_service,system_settings_service}.py`、`dao/qq_slot_dao.py`、`api/settings_routes.py`、`templates/{settings,_qq_egress}.html`、`scheduler.py`、`main.py`、`config.py`、`.env.example`、`manager/slot_manifest.py`、`consts/slot_consts.py` | `conftest.py`、`fakes_llbot.py`、`test_slot_{lifecycle,convergence,egress,foundation,manifest}.py`、`test_owner_transfer_binding.py`、`test_scheduler_isolation.py`、`test_settings.py`、`test_node_settings.py`；新增 `test_node_mode.py`、`test_hosted_slots.py` |
| **I5** | `service/{ingest_service,sync_service,message_parser,tenant_runtime}.py`、`dao/{raw_message_dao,user_qq_dao}.py`、新的群锁与公告分工模块、`tools/mock_onebot_server.py` | `test_ingest_{service,hardening}.py`、`test_message_parser.py`、`test_tenant_runtime.py`、`test_mock_onebot_server.py`、`test_multi_tenant_e2e.py`、`test_multi_qq_foundation.py`；新增采集用例 |
| **Q5** | `api/{qq_routes,qq_device_routes}.py`、`service/{qq_token_service,user_qq_service,qq_login_service,qq_device_service}.py`、`consts/{qq_consts,setting_consts}.py`、`templates/{qq,_qq_slot,_qq_slot_notice,_qq_device,_qq_password_login}.html`、QQ 页的 JS 与 CSS | `test_qq_{login,device,wizard,slot_pages}.py`、`test_slot_isolation.py`；新增 Token 用例 |
| **B5** | `service/{dashboard_service,agenda,bulk_service,calendar_view_service,notify_service}.py`、`dao/item_dao.py`、`api/{item_routes,calendar_page_routes,group_routes,render}.py`、`templates/{base,calendar,groups,search,item_detail,_item_detail,_macros}.html`、`templates/lists/*`、看板 CSS、`tools/seed_demo.py` | `test_agenda.py`、`test_board_web.py`、`test_bulk_actions.py`、`test_calendar_page.py`、`test_triage_pages.py`、`test_focus_pages.py`、`test_web.py`、`test_groups_bulk.py`、`test_notify_service.py`；新增筛选用例 |
| **A5** | `service/{slot_admin_service,admin_stats_service,quota_service,quota_admin_service,account_data_service,user_admin_service}.py`、`consts/quota_consts.py`、`api/{admin_routes,quota_routes}.py`、`templates/admin/{slots,users,user_detail,system,_quota_defaults,_quota_override}.html`、`deploy/gen_slots.py` | `test_admin_slots.py`、`test_admin_web.py`、`test_quota.py`、`test_gen_slots.py`、`test_account_pages.py`；新增导出用例 |
| **Z5** | 总闸 `ACCOUNT_SLOT_LIMIT_CAP`（L5 完成后移交 `slot_consts.py`）、README、部署与升级说明 | `test_tenant_isolation.py`、`test_tenant_dao.py`、`test_permission_matrix.py`、联调用例 |
| **冻结** | `model/orm.py`、`migrations/versions/a3c7e5d91b48_multi_qq.py`、`dao/dialect.py`：要改找负责人 | `test_multi_qq_migration.py`、`test_main_upgrade.py` |
| **沿用旧规则** | `app_context.py`：各会话只改构造自己服务的那几行 | |

- `render.py`、`base.html`、`_macros.html`、`account_data_service.py`、`user_admin_service.py` 原属 G4 或两个应用共用，需要负责人确认已移交再开工。
- 路由变多后 `test_permission_matrix.py`、`test_tenant_isolation.py` 会要求登记，Q5、B5、A5 都会碰到。并行期间把要加的条目写进各自报告，由 Z5 统一合入。

## 受影响测试的改动

除标 ★ 的三处外，断言内容都没有变，只换了调用方式或取数方式。

| 文件 | 改动 |
|---|---|
| `conftest.py` | `make_slot_user` 写 `ordinal`，可用 `user=` 给已有用户加槽位；`start` 改传槽位编号；PostgreSQL 上每个测试前重建 schema（原来的 `drop_all` 会被迁移测试留下的 `sync_cursor` 挡住） |
| `fakes_llbot.py` | `bind_legacy_slot` 写 `ordinal`、按槽位编号启动；新增 `runtime_of`、`start_runtime_of` |
| `test_ingest_hardening.py` | `SyncCursor` 换成 `user_qq_dao`（写游标 1 处、读游标 2 处）；`tenants.get` 换成 `runtime_of` 1 处 |
| `test_ingest_service.py`、`test_quota.py` | 读游标改经 `user_qq_dao`，各 1 处 |
| `test_tenant_dao.py` | `test_sync_cursor_dao_isolated_and_monotonic` 改测 `user_qq_dao` 的同名行为 |
| `test_tenant_isolation.py` | 写游标改经 `user_qq_dao`；`tenants.get` 换成 `runtime_of` 2 处；★ 数据快照的表清单里 `sync_cursor` 换成 `user_qq` 与 `user_qq_group` |
| `test_main_upgrade.py` | ★ 唯一 head 改为 `a3c7e5d91b48`，修订链多核对一环 |
| `test_slot_lifecycle.py` | `tenants.get` / `start` 换成 `runtime_of` / `start_runtime_of`；★ `test_provision_order` 期望的 `UserSlotView` 多了 `ordinal=1` |
| `test_slot_foundation.py`、`test_tenant_runtime.py` | `tenants.get` / `start` 同上；`tenants.stop(user_id)` 换成 `stop_user(user_id)` |
| `test_slot_convergence.py`、`test_web.py` | `tenants.get` 换成 `runtime_of` |
| `test_owner_transfer_binding.py` | `tenants.start` 换成 `start_runtime_of`，2 处 |
| `test_multi_tenant_e2e.py` | `tenants.stop` 换成 `stop_user`，`tenants.get` 换成 `runtime_of` |
| `test_qq_slot_pages.py` | 替身 `sidecar_status` 多收一个可选的 `ordinal`；`tenants.stop` 换成 `stop_user` |

## 升级说明里要写的（Z5）

- 升级后第一次登录的号码会接上原来的历史。如果恰好在升级后换了号，历史会记到新号名下。
- 降级会丢掉备注名与消息来源；有人占着两个以上槽位时要先释放。
