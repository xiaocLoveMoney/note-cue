# F 阶段一完成报告（地基）

日期：2026-12-21。接口签名以 `CONTRACT.md` 末尾「接口登记」为准，本报告只记结果、偏离与注意事项。

## 改动的文件

**新建**

- 常量：`consts/auth_consts.py`、`consts/egress_consts.py`
- 迁移：`migrations/versions/c5e8a1d4f7b2_multi_user.py`
- DAO：`dao/dialect.py`、`user_dao`、`invite_dao`、`auth_token_dao`、`audit_dao`、`user_setting_dao`、`profile_dao`、`announcement_dao`、`admin_stats_dao`
- Manager：`manager/password_hasher.py`、`manager/mailer.py`、`manager/egress.py`
- Service：
  - `user_settings_service`、`system_settings_service`、`profile_service`、`audit_service`、`bootstrap_service`
  - 骨架：`totp_service`、`auth_service`、`account_data_service`、`user_admin_service`、`invite_service`、`announcement_service`、`admin_stats_service`
- 路由：`api/auth_routes.py`、`group_routes.py`、`settings_routes.py`、`qq_routes.py`、`account_routes.py`（空）、`admin_routes.py`（空）
- 测试：`test_auth_consts.py`、`test_tenant_dao.py`、`test_multi_user_migration.py`、`test_security_primitives.py`、`test_egress.py`

**修改**

- 配置与依赖：`pyproject.toml`、`requirements.lock`、`.env.example`、`config.py`
- 常量与模型：`consts/setting_consts.py`、`consts/web_consts.py`、`model/orm.py`
- DAO：`dao/database.py`、`app_setting_dao`，以及租户 DAO（`group`、`sync_cursor`、`raw_message`、`item`、`feedback`、`llm_usage`、`notification`）
- Manager：`manager/secret_box.py`
- Service：`service/settings_service.py`（只做重导出）
- Web 与应用入口：
  - `api/security.py`、`render.py`、`deps.py`、`app.py`
  - `app_context.py`、`main.py`、`scheduler.py`
- 模板与样式：`templates/base.html`、`_icons.html`、`static/css/shell.css`
- 测试：`tests/conftest.py`、`tests/fakes.py`、`tests/test_network_guard.py`、`tests/test_template_consts.py`

**删除**

- `api/dashboard_routes.py`：已拆成 auth / group / settings / qq 四个路由文件。

## 跑过的命令与结果

| 命令 | 结果 |
|---|---|
| `pytest` 跑任务第 10 条列出的 11 个文件 | 152 passed |
| 用临时 PostgreSQL 18.7 容器、设 `TEST_DATABASE_URL`，跑 `test_multi_user_migration`、`test_tenant_dao`、`test_security_primitives`、`test_migration` | 43 passed |
| PostgreSQL 空库 `upgrade_to_head`，再用 `compare_metadata` 与 ORM 比对 | 差异 0 |
| `ruff check src tests migrations` | All checks passed |
| `ruff format --check` | 我名下的文件全部已格式化；只有 `manager/llm_client.py`、`service/ingest_service.py` 未格式化（P 正在改） |
| `create_app(build_context(...))` | 成功 |
| 全量 `pytest tests --ignore=tests/eval --continue-on-collection-errors` | 325 passed，138 failed，72 errors，4 skipped |

全量结果只是一个时刻的快照：阶段二会话在同时改代码，期间 `settings_routes.py` 还临时缺过 `import logging`。

### 全量失败按文件归类（都不在 F 名下，预期由阶段二各自修复）

**收集阶段报错（6 个文件）**

| 文件 | 原因 |
|---|---|
| `test_detail_settings_pages`、`test_hardening`、`test_qq_device` | 导入了已删除的 `dashboard_routes` |
| `test_qq_login`、`test_qq_wizard`、`test_settings` | 导入了已改名的 `SettingKey` |

**运行时失败或报错**

| 文件 | 失败 / 报错数 |
|---|---|
| `test_polish_pages` | 35 |
| `test_calendar_page` | 28 |
| `test_list_feedback_review` | 19 |
| `test_ingest_hardening` | 18 |
| `test_notify_hardening` | 15 |
| `test_mail_env` | 14 |
| `test_follow_up` | 13 |
| `test_triage_pages` | 9 |
| `test_item_merge_rules` | 7 |
| `test_correction` | 7 |
| `test_focus_pages` | 7 |
| `test_notify_service` | 5 |
| `test_classify_service` | 5 |
| `test_pipeline_retry` | 4 |
| `test_item_service` | 4 |
| `test_ingest_service` | 4 |
| `test_web` | 3 |
| `test_mail` | 3 |
| `test_board_web` | 2 |
| `test_pipeline_e2e` | 1 |
| `test_mail_template` | 1 |

**主要原因**

- 旧调用没有传 `user_id`：例如 `get_group()` 缺参数，共 44 处；`summarize_day`、`claim`、`list_by_fingerprint`、`get_latest_item_id` 同理。
- 用到了已删除的 `context.app_settings`。
- `NotifyMessage`、`BarkNotifier`、`UserSettingsService` 的构造参数变了。

## 对契约的偏离（均已在检查点 msg_b0dd9c6ac0d5 获协调者同意）

1. `app_user` 多一列 `totp_last_step`，用于 TOTP 防重放。
2. 过渡登录：比对 `DASHBOARD_PASSWORD`，以 owner 身份登录，阶段二由 A 替换。
3. `validate_web_secrets`：`DASHBOARD_PASSWORD` 和 `CALENDAR_TOKEN` 可以为空，非空时至少 16 位。
4. `start_session` 接收的是 `AppUser` 行。
5. `AuditService` 的构造函数需要 `ip_resolver` 参数。
6. `registration_open` 默认为 True。
7. 新增文件 `egress_consts.py`。
8. `settings_service.py` 保留为兼容层。
9. asyncpg 同时写进 `requirements.lock`。
10. `test_network_guard` 暂时去掉了 `/qq` 页面的文本断言。
11. 路由拆分时原样搬运了旧代码。
12. P、K、A、M、S 可以改 `app_context.py` 里构造自己服务的那几行，不用先问。

检查点之后按协调者要求新增：`config.Settings.public_base_url`（msg_fc2d51a3e620），已登记在 CONTRACT 第 7 节。

## 检查点之后的行为修正（签名未变）

- `EgressPolicy.check_url`：URL 里显式写了 `:0` 端口时，原来会当成没写端口、落到默认端口而放行；现在交给 `check_host` 拒绝。这是 `test_egress` 发现的。
- `tests/fakes.py`：给 `test_database_url` 设了 `__test__ = False`，避免测试模块直接导入它时被 pytest 当成用例收集。
- 迁移 `c5e8a1d4f7b2` 检查点之后没有改动，D 不用重跑搬迁测试。

## 留给阶段三的注意事项

- K 的 `dashboard.nav_counts(user_id)` 就绪后，恢复 `test_network_guard` 里 `/qq` 页面的文本断言。
- 删除 `service/settings_service.py` 兼容层，以及 `SettingsService` 别名。
- 按 CONTRACT 第 298 行，设 `TEST_DATABASE_URL` 用 PostgreSQL 再跑一遍全量。
  - 本次已在 PG 上验证迁移和 F 名下的测试。
  - 可以用 `docker run --rm -e POSTGRES_PASSWORD=<运行时生成> -p 127.0.0.1::5432 postgres:18.7-alpine3.25` 起库。
- 统计 P、K、A、M、S 在 `app_context.py` 里改过的构造行。
