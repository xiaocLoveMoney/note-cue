# 第三期「U 配额」完成报告（2026-12-22）

每人关注的群数上限、原始消息保留天数已实现：默认值在 `/admin/system`，按用户覆盖在 `/admin/users/{id}`。没有新建迁移，没有提交。

## 行为与决定

- **0 表示不限制，两项的初始默认值都是 0**。不设成有数的默认值，是因为升级后会自动删掉已有的旧消息，不能恢复。要启用，管理员在系统设置里填数。页面上写明了 0 的含义。
- **范围**：群数 1–1000；保留天数 7–3650（群分级页展示近 7 天消息量，不能更短）。Service 层校验，越界不保存。
- **「关注的群」= 分级不是「忽略」的群**。超过上限后，新出现的群以「忽略」建档：不落库、不判断，但在群分级页看得到。用户把别的群改为「忽略」后可以关注它；已到上限时把「忽略」改为关注会被拒绝并提示。已有的群不受影响，调低上限也不会动它们。
- **并发**：先插入新群，再占住该用户的 `app_user` 行，然后计数。去掉这把锁后，并发用例在 PostgreSQL 上 3 次都失败；加上后通过。
- **清理**：每小时一次，按用户执行，每批 500 条、单次最多 20 批（1 万条），每批单独提交。没有发布时间的公告（`sent_at = 0`）不清理。未判断过的过期消息也会清理。
- **事务引用的消息保留**。仓库原来没有清理逻辑；`item_source.raw_message_id` 是级联删除，删掉消息会让事务详情、改期匹配、提醒里的来源一起消失。所以仍被事务引用的消息不删，事务在它就在。
- **过期内容不再存回**：补漏和公告轮询会反复取回旧内容，落库前按同一截止时刻挡掉，否则会反复入库、反复调用模型。副作用：启用保留天数后，首次同步到的、早于保留期的公告也不会入库。
- **权限**：两处都要 `system.settings`，按用户覆盖再加等级规则。理由：staff 不能碰系统设置，而 admin 不应能改 owner 或其他 admin。
- **存储**：键在 `QuotaKey`（`consts/quota_consts.py`），默认值存 `app_setting`，覆盖值存 `user_setting`。它不在 `UserSettingKey` 里，用户设置服务不会写到它。
- **审计**：默认值记 `system.settings_update`（`section=quota`），覆盖值记新动作 `user.quota_update`，都带改前改后的数值，与写入同一事务。

## 对契约的偏离

- owner 可以改自己的配额，这是「不能操作自己」的唯一例外：没有人的等级高于 owner，不放开就谁也改不了。
- `SystemSettingKey` 之外的键进入了 `app_setting`（两个 `QuotaKey`），避免与 G 同时改 `setting_consts.py`。

## 文件

- 新建：`consts/quota_consts.py`、`dao/quota_dao.py`、`service/quota_service.py`、`service/quota_admin_service.py`、`api/quota_routes.py`、模板 `_group_quota.html` `admin/_quota_defaults.html` `admin/_quota_override.html`、`tests/test_quota.py`、本文。
- 共用文件，只加了几行：`scheduler.py`（任务 `message_retention`）、`app_context.py`（`quotas`、`quota_admin`）、`consts/auth_consts.py`（`USER_QUOTA_UPDATE`）、`api/admin_routes.py`、`api/app.py`、模板 `admin/system.html` `admin/user_detail.html` `admin/_admin.html` `groups.html`。
- 改了逻辑：`service/ingest_service.py`、`service/dashboard_service.py`（`update_group_tier`）、`api/group_routes.py`。
- 改了别人的测试：
  - `tests/test_permission_matrix.py`：登记两条新路由。
  - `tests/test_hardening.py`：`/groups` 读 `user_setting` 的次数从 1 放宽到 2，多出的一次是配额覆盖值。这是本次改动造成的，不是原有失败。

`IngestService` 的构造函数没变，R 与 G 不用传新参数。R 重写 `scheduler.py` 时请保留 `message_retention` 任务。

## 验证

| 命令 | 结果 |
|---|---|
| `pytest tests/test_quota.py`，PostgreSQL 17（临时容器，已删） | 33 通过 |
| 全量 pytest，当前工作区，SQLite，按文件分 4 份并行 | 1326 通过，4 跳过，0 失败 |
| `ruff check`、`ruff format --check`，本次改过的 Python 文件 | 通过 |
| 清理耗时：10 万条过期消息、5000 条被引用 | 每批最长：SQLite 195 ms，PostgreSQL 121 ms |

## 没做或没验证

- 页面只由测试断言了内容，没有在浏览器里看过样式。
- 全量测试没有在 PostgreSQL 上跑，只跑了本次的测试文件。
- 清理沿用调度器的 `for_each_active_user`，**被禁用账号的过期消息不会清理**，重新启用后才会清。
- admin 能改系统默认值，默认值对没有覆盖的 owner 也生效，即 admin 可以间接缩短 owner 的保留天数。owner 可以先给自己单独设置（如 0）来避免。
- `item_source.raw_message_id` 没有单独的索引，删除时的级联检查要扫这张表。目前规模够用；以后有新迁移时建议补上。
- PostgreSQL 上有一个很窄的竞态：过期消息正被流水线判断时恰好被清理，这条事务可能生成失败，或缺少来源。
