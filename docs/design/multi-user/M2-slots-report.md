# M2 管理端槽位完成报告（第二期阶段二）

2026-12-22。`CONTRACT-P2.md`「各会话任务与验收」里 M2 的每一条都已实现并有测试，另含协调者当天裁定的三条（契约「已定事项」第 13–15 条）和「分配被拒时显示原因」。

## 文件

**新建**：`api/templates/admin/slots.html`、`api/templates/admin/slot_logs.html`、`tests/test_admin_slots.py`、本报告。

**名下修改**：`service/slot_admin_service.py`（由骨架实现）、`service/user_admin_service.py`、`service/account_data_service.py`、`service/admin_stats_service.py`、`api/admin_routes.py`、`admin/users.html`、`admin/user_detail.html`、`admin/system.html`、`css/admin.css`、`tests/test_admin_web.py`（页面权限表加 `/admin/slots`）、`tests/test_permission_matrix.py`（登记 8 条 `/admin/slots*` 路由，加槽位初始状态与替身）。

**经协调者同意的共用文件**：

- `consts/web_consts.py`：`AdminSection` 加 `SLOTS = "slots"`。
- `consts/auth_consts.py`：`AuditAction` 加 `SLOT_LOGS_VIEW = "slot.logs_view"`。
- `admin/_admin.html`：只增不改。`role_badge` 宏之前加一段（槽位的分区名与路径、`slot.*` 动作中文名、状态 / 异常 / 步骤中文名、提示语、`slot_state_badge` 宏）；`reauth_fields` 宏之前加 `user_slot_badge` 宏。
- `CONTRACT-P2.md`：审计动作清单、`SlotAdminService` 接口说明、M2 验收、「已定事项」13–15。

**`app_context.py`**：改了四处构造。`AccountDataService` 与 `UserAdminService` 加 `slot_hooks=slots`；`AdminStatsService` 加 `slots, tenants`；`SlotAdminService` 加 `gateways, settings.llbot_instance`。

U 的配额内容、系统 SMTP 只有 owner 可见、重置口令只发邮件的规则都保留，相关测试通过。

## 验证

| 检查 | 结果 |
|---|---|
| `test_admin_slots.py` | 43 passed，其中一条用 L 的真实流程走回收、删除用户、禁用 |
| 名下文件 `ruff check`、`ruff format --check` | 通过 |
| 全量 pytest，SQLite，分 6 片并行，合计 | 1756 passed，4 skipped，8 failed；失败的都在 `test_scheduler_isolation.py` |
| 浏览器看页面（临时库，假数据） | 看了桌面宽度的槽位页、用户列表、系统设置和手机宽度的槽位页；据此收窄了回收表单、合并了两列时间 |

全量里不在 M2 名下的失败（R 的文件，未改动）：

- `tests/test_scheduler_isolation.py::test_next_round_skips_only_the_stuck_user`
- `tests/test_scheduler_isolation.py::test_same_user_never_overlaps_in_any_job[pipeline]`、`[reminders]`、`[notify_retry]`、`[expire]`、`[message_retention]`、`[digest]`
- `tests/test_scheduler_isolation.py::test_timed_out_user_waits_for_cleanup`

报错以 `TimeoutError` 为主。随后单独跑这个文件，18 条全部通过。可能是并行跑全量时机器负载高、用例的时限偏紧，原因没有查证。

更早一次全量里 `test_owner_transfer_binding`、`test_qq_slot_pages`、`test_slot_foundation`、`test_tenant_isolation`、`test_web` 共 7 条 QQ 页相关的失败，最终这次已全部通过。

## 对契约的偏离与自行定夺

1. `SlotAdminService` 构造函数多两个参数 `gateways`、`legacy_instance`：看日志要取槽位网关和 0 号的实例名。已写进契约。
2. 用户的槽位元数据放在 `AdminStatsService.slots_for_users`，没有加进 `UserListRow` / `UserDetail`：在线状态要从 registry 取，放这里不用再给 `UserAdminService` 加依赖。
3. 裁定允许看「无人占用」槽位的日志，这里收紧了一处：占用者被删后还没清理完的槽位，以及没有占用者的 0 号，日志里仍是原占用者的内容，只有 owner 能看。已写进第 14 条。
4. 管理员的分配和回收各有两条审计：M2 在发起时记一条带操作者的，L 在后台完成时再记一条不带操作者的。重试没有单独的动作，按 `slot.assign` 或 `slot.reclaim` 记，带 `is_retry`。
5. 槽位动作成功后才写审计，两者不在一个事务里（动作由 `SlotService` 自己提交）。
6. 不活跃策略与注册开关共用 `POST /admin/system`；策略不合法时整张表单都不保存，策略没变时不写审计。

## 没有验证的

- 没有用 PostgreSQL 跑。
- 没有连真实 LLBot，日志页只用假 LLBot 验证。
- 浏览器里没有实际点过表单提交，提交由测试覆盖；用户详情页和日志页没有截图看过。
