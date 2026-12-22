# G4 报告：共享代码拆分与管理后台骨架

日期：2026-12-22。依据 `CONTRACT-P4.md`。没有执行写 git 的命令，没有触发 GitHub Actions。

## 测试结果

| 阶段 | 数据库 | 结果 |
|---|---|---|
| 检查点 1（一次跑完） | SQLite | 2394 passed，4 skipped |
| | PostgreSQL | 2397 passed，1 skipped |
| 检查点 2（分三份并行，各份相加） | SQLite | 2473 passed，4 skipped |
| | PostgreSQL | 2476 passed，1 skipped |

- 全部数字都含 R4 的 `tests/release` 402 条。检查点 1 扣掉后是 1992 与 1995，与基线一致；检查点 2 比检查点 1 多的 79 条就是 `tests/hub`。
- 检查点 2 的全量在 13:29–13:33 跑完，早于 G5 开始改业务代码，不包含 G5 的改动。
- PostgreSQL 用临时容器，镜像与 `compose.yaml` 一致，已删除。
- `ruff check`、`ruff format --check` 对 `src tests migrations hub_migrations` 通过。
- Python 3.10.22 容器里按 `ci.yml` 的命令跑 `tests/release`：402 passed。

## 检查点 1：拆分共享代码

「需要拆分后共享」表的各项都已完成。`tests/` 下原有文件一个没改，**没有需要改的 monkeypatch 路径**。拆分前后的建表语句在两种方言下逐字相同，`Settings` 的字段相同。

与契约不同或契约没写的：

1. **`AccountLifecycleHooks` 多一个 `on_user_disabling(session, user_id)`**，在写账号状态的同一事务里调用。原来的 `on_user_disabled` 在提交之后才调用，做不到硬约束 47。前台 `SlotService` 里是空实现，行为不变。
2. `AccountReleaseReason` 定义在 `consts/auth_consts.py`，由 `account_ports.py` 转出，避免常量层反过来依赖 Service 层。
3. `TotpService` 多一个关键字参数 `issuer`，缺省值不变。
4. **少数名字没有在原位置重新导出**，因为 `src`、`tests`、`deploy` 里都没人从原位置导入：`api/app.py` 的 `apply_security_headers` 等辅助函数（在 `web_app.py`）；`config.py` 的 `DEFAULT_DATABASE_URL`、`MAX_PORT` 等（在 `config_base.py`）；`orm.py` 的 `CASCADE`、`Flag`、`USER_TABLE` 等（在 `account_orm.py`）；`system_settings_service.py` 的 `DEFAULT_REGISTRATION_OPEN`、`SYSTEM_PAGE_SETTING_KEYS`（在 `core_system_settings.py`）。
5. 移走的代码写日志时，日志器名字随模块变了（`note_cue.api.web_app`、`note_cue.service.setting_values`、`note_cue.service.owner_bootstrap`）。按日志器名字过滤的地方要留意；仓库里没有。

## 检查点 2：管理后台骨架

契约列的文件都已建好。启动、迁移、建 owner、登录、注册与审批、找回口令、二步验证、改口令、导出、注销都能用，由 `tests/hub` 走完整流程验证。真实启动 `python -m note_cue_hub.main` 在 SQLite（含第二次启动）与 PostgreSQL 上各试过，`/healthz` 返回 200，收到 SIGTERM 后正常关闭。用浏览器看了首页、账号页、注册页。

- **前台镜像**：hatchling 会跳过包列表里不存在的目录，不报错，所以根 `Dockerfile` 只要改成 `COPY src/note_cue ./src/note_cue`。实际构建后核对，镜像里没有 `note_cue_hub` 与 `note_cue_release`，前台入口能导入。三个目录都在时，wheel 里三个包都有，模板也在。
- **`ci.yml`**：lint 加 `hub_migrations`；新增 `test-release-py310` 任务。它不是 `deploy` 的前置条件：这个包目前不在前台镜像里。
- **ruff** 对 `note_cue_release` 与它的测试按 Python 3.10 检查，不会再建议 3.11 以后的写法。

契约没写、由我定的：

1. 比契约多 `api/deps.py`（`get_context`）、`dao/page.py`（`Page`，字段名与 `_macros.pager` 要求的一致）、`node_dao.revoke_for_user`。
2. 禁用用户时除了撤下节点令牌，还删除没用过的安装令牌，否则禁用后仍能用它登记。重新启用账号**不会**恢复令牌。
3. `HubSettings` 只认 `HUB_DATABASE_URL`；代码里要写 `HubSettings(HUB_DATABASE_URL=...)`，写 `database_url=` 会被忽略。
4. 认证器里显示的站点名是 `note-cue-hub`。
5. `hub_migrations/env.py` 与 `migrations/env.py` 大部分相同，按契约各留一份。

## 没验证的

- GitHub Actions 上的运行；本机没有 `actionlint`，`ci.yml` 只验证了能解析、命令在本机可跑。
- 前台与管理后台同机同时登录（Cookie 名不同已测，同机联调留给 Z4）。
- 真实 SMTP 发信（测试里截获）。
- 浏览器只看了窄屏深色一种，没看桌面宽度与浅色。

## 遗留问题

- `.dockerignore` 只排除 `.env`，没有排除 `.env.hub`。前台 `Dockerfile` 按目录复制，不会带进镜像，但它会进构建上下文。这个文件不在任何会话的归属里，建议负责人加一行 `.env.*`。
- owner 没有口令时，共享的启动日志提示「set it in .env」，管理后台实际是 `.env.hub`。
- 系统 SMTP 测试邮件与账号邮件的正文写的是「note-cue」，不区分两个应用。

## H4 你需要知道的

- **要改的文件**：五个 `src/note_cue_hub/api/admin_*_routes.py` 只有空的 `router`，已在 `app.py` 挂好，导航入口也已按权限显示，路径是 `/admin/users`、`/admin/invites`、`/admin/nodes`、`/admin/audit`、`/admin/system`（常量在 `consts/web_consts.py`）。你没写完之前点进去是 404。
- **渲染**：用 `note_cue.api.web_common.render_page`，模板变量 `nav` 传 `HubNavKey` 的值。模板继承 `base.html`，放在 `src/note_cue_hub/templates/admin/`。样式放 `src/note_cue_hub/static/css/admin.css`，直接可以用 `/static/css/admin.css` 访问；这个目录还不存在，由你建。
- **前台的模板和静态文件只能用名单里的**（`SHARED_TEMPLATES`、`SHARED_STATIC_FILES`），前台的 `admin/_admin.html` 与 `css/admin.css` 都不在里面。`_macros.html` 可以用，含 `pager`、`csrf_field`、`empty_state`。过滤器只有 `label`（角色与账号状态）、`badge_variant`、`display_time`、`moment`，审计动作等文案自己在模板里写。
- **权限**：第一期权限点用 `note_cue.api.security.require_permission`；`node.view_all` 用 `require_hub_permission`，Service 层用 `load_hub_actor`。模板里的 `current_user.can()` 不认识管理后台的权限点，要用时在路由里算好布尔值传进去。
- **服务**：`get_context(request)` 上有 `user_admin`、`invites`、`audit`、`system_settings`、`auth`。`user_admin` 没有槽位策略的方法。节点列表用 `node_dao.list_page`，主人的名字用 `user_dao.list_by_ids` 查。
- **系统 SMTP 表单**：`api/forms.py` 里的 `SmtpSettingsForm` 不在共享名单里，导入会让 `test_boundary.py` 失败。在你的路由文件里自己校验后，构造共享的 `SmtpSettingsUpdate`。
- **测试**：夹具有 `hub_web`（已登录 owner）、`hub_web.open_client()`、`make_hub_user`、`make_node`，换账号登录用 `tests.hub.conftest.hub_login`。每条管理路由都要受 `test_boundary.py` 约束。
- **部署**：入口 `python -m note_cue_hub.main`，工作目录里要有 `alembic_hub.ini` 与 `hub_migrations/`，缺 `SESSION_SECRET` 时以状态 1 退出。hub 镜像三个包都要复制。默认只监听 `127.0.0.1:8000`，容器里要设 `WEB_HOST=0.0.0.0`；端口与前台默认相同，同机运行要用 `WEB_PORT` 错开。管理后台必须用自己的数据库：指向前台的库时，迁移会因表已存在而失败退出。

## 原 F4 的内容，由「一号多 QQ」各会话接手，你们需要知道的

- `config.py`：前台自己的字段加在 `Settings` 里；公共字段在 `config_base.WebSettings`，加在那里会同时进管理后台。`NODE_MODE` 属于前者。
- `system_settings_service.py`：`SystemSettingsService` 继承 `CoreSystemSettingsService`，新开关用继承来的 `_resolve` / `_save` 加，不要加到 `core_system_settings.py`。
- `setting_consts.py`、`auth_consts.py`、`web_consts.py` 两个应用都会加载，可以加常量，但不能在里面导入业务模块。`setting_consts` 新增 `SystemSettingKey` 不影响管理后台。
- `slot_service.py` 实现 `AccountLifecycleHooks`，四个方法都要在；构造参数名从 `slot_hooks` 改成了 `account_hooks`（`UserAdminService`、`AccountDataService`）。槽位策略的管理端方法在 `slot_policy_admin_service.py`，`context.user_admin` 就是它。
- 改 `account_orm.py` 要在 `migrations/` 与 `hub_migrations/` 各写一条迁移，漏了 `tests/hub/test_hub_migration.py` 会失败。业务表只改 `orm.py` 与 `migrations/`。
- 共享模块（名单见 `tests/hub/test_boundary.py`）新增导入时，只能导入同在名单里的模块，否则 `test_boundary.py` 失败。
- `tests/hub` 依赖根 `tests/conftest.py` 的自动夹具，以及 `tests/fakes.py` 的 `create_user`、`login_as`、`test_database_url`、`SESSION_SECRET`，改这些请保持签名。

## 第二段会话需要知道的

- E4：节点登记时要在同一条 UPDATE 或同一事务里确认主人仍是 active，否则与禁用用户并发时可能重新发出令牌。登记成功要清空 `revoked_at`。
- 插入用户后再插节点要先 `flush`：两个 metadata 之间没有 `relationship`，SQLAlchemy 不会自动排先后。
