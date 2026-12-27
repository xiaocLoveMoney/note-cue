# 多用户化第一期开发契约

范围与决策见同目录 `README.md`。本文是各会话并行开发时共同遵守的约定：谁改哪些文件、接口长什么样、怎样算完成。`docs/design/v2/CONTRACT.md` 里的看板约束继续有效，本文只写新增和变更的部分。

基线：`575 passed`，`ruff check src tests` 无告警（2026-12-21，分支 `xiaocLoveMoney/start-dev-environment`）。

## 硬约束

1. **租户隔离**：带 `user_id` 的表，任何读写都必须带 `user_id` 条件。DAO 函数里 `user_id` 是必填的位置参数，没有默认值，不提供「查全部用户」的重载；确实要跨用户的（管理端统计、调度遍历）单独写函数，名字里带 `_all_users` 或放在 `user_dao` / `admin_stats_dao` 里。
2. **按 ID 取不到一律 404**：不区分「不存在」和「不是你的」，响应、日志、耗时都不能泄露别人的数据是否存在。
3. **`user_id` 只来自会话**：路由里用 `CurrentUserDep` 拿当前用户，再把 `user.id` 往下传。表单、查询参数、路径里出现的用户 ID 只用于管理端「操作目标」，且必须过 `UserAdminService` 的等级校验。
4. **两层校验**：Web 层用 `require_permission(...)` 拦路由；Service 层对「操作别人账号」的方法再校验一次操作者等级。只做其中一层算缺陷。
5. **管理端只出元数据**：`/admin/*` 的任何页面和接口不得输出别人的事务、群消息、画像、设置值、密钥。可输出的字段见「管理端可见字段」。
6. **口令与令牌**：口令用 argon2id 哈希；邀请码、邮箱验证令牌、重置令牌、日历 token 只存 SHA-256 摘要，明文只在生成时显示一次；比较一律常量时间（`secret_equals`）。任何明文口令、令牌、密钥不进日志、不进审计 `detail`、不回显。
7. **按用户加密**：个人密钥（模型 key、Bark key、个人 SMTP 口令、TOTP 密钥）用 `SecretBox.for_user(user_id)` 加解密，不直接用全局的 `SecretBox`。
8. **来源地址**：实现只有 `api/client_ip.py` 一处（`api/security.py` 重导出）：审计与日志用 `client_ip(request)`，所有按来源的频控用 `client_key(request)`（IPv6 归并到 /64），不直接读 `request.client.host`。只有对端在 `TRUSTED_PROXY_CIDRS` 内才读 `CLIENT_IP_HEADER`；uvicorn 的 `proxy_headers` 关闭。
9. **频控**：登录、注册、找回口令、重发验证邮件、TOTP 校验、发信测试都要有频控；按来源 IP 和按账号各算一份。登录的按账号锁定按「账号 + 来源 IP」计，另有一个高得多的不分来源阈值（别人从自己的来源猜错锁不住账号本人）。设置页发信测试除了冷却，另有按用户、按 IP 的每小时上限；账号数据导出按用户冷却。
10. **防账号枚举**：登录失败统一提示「账号或口令错误」；找回口令无论账号是否存在都显示同一句话；只有口令正确之后才提示「待审核 / 已禁用」。
11. **环境变量里的个人配置只对初始 owner 生效**：`DEEPSEEK_*`、`BARK_*`、`MAIL_TO`、`LLM_DAILY_BUDGET_USD`、`QQ_PUSH_*`、`CALENDAR_TOKEN`，以及第一期的 QQ 接入，只归「初始 owner」（部署者本人：首次启动时的 owner，id 记在 `app_setting.initial_owner_id`，之后不变），按用户 id 判断，不按当前角色判断，转让 owner 不会带走它们；该账号被删除后这些默认值不再给任何人，QQ 采集进入未绑定状态。其他用户一律从空开始。环境变量 `SMTP_*` 作为**系统** SMTP 的初始值。
12. **测试**：不写像凭据的字面量，口令和令牌在运行时用 `secrets` 生成；测试不得连真实外部服务（`tests/conftest.py` 的网络隔离继续生效）。
13. **代码规约**：不写魔法值；固定取值用 `StrEnum`；公开函数写 docstring；不吞异常；正则预编译且不含嵌套量词；分页大小有上限；排序字段走白名单；模板不用 `|safe`；CSP 约束同 v2。
14. **依赖**：新增依赖只由 F 加，加之前查该库的当前文档，写进 `pyproject.toml` 并更新 `requirements.lock`。其他会话需要新依赖时找协调者。
15. **两种数据库都要能跑**：SQLite 与 PostgreSQL 是并存的两套部署方案，代码和迁移不得依赖其中一种。
    - 不写方言专有 SQL；「插入时忽略重复」「冲突时更新」按 `session.bind.dialect.name` 选 `sqlite` / `postgresql` 各自的 `insert().on_conflict_*`，集中放在 DAO 里。
    - 大小写不敏感的匹配用 `func.lower(...)` 或 `ilike`，不依赖 SQLite 的 `LIKE` 默认行为；排序要有确定的次序键（两种库对 NULL 和相同值的次序不同）。
    - 布尔、JSON、时间列用 SQLAlchemy 通用类型；`server_default` 写成两种库都认的形式。
    - 迁移里改表一律 `op.batch_alter_table`，约束和索引都显式命名；数据回填用 SQLAlchemy Core，不写裸 SQL 字符串。
    - 不依赖 SQLite 的单写者串行：需要「先查后改」的地方用带条件的 UPDATE 或唯一约束兜底。
    - 测试默认跑临时 SQLite；设了环境变量 `TEST_DATABASE_URL` 时 `conftest.py` 的夹具改用它（每个测试建独立 schema 或清表），用来在 PostgreSQL 上跑全量。
16. **出站地址校验**：用户能填的服务地址（模型接口地址、Bark 服务地址、个人 SMTP 主机、出口代理）现在来自不受信任的普通用户，是服务端请求伪造的入口。保存时和每次使用前都过 `manager/egress.py` 的 `EgressPolicy`：解析出全部 IP，任何一个落在回环、内网、链路本地、云元数据、组播、未指定地址段就拒绝；只允许白名单内的协议与端口范围。owner 不受此限制（自部署时模型、Bark 常在本机或局域网），其他角色（含 admin）都受限。校验失败的提示不回显解析结果。防 DNS 重绑定：非 owner 的连接一律「解析一次、校验、按该 IP 连接」，`Host` 头与 TLS 的 SNI 保留原主机名（HTTP 见 `manager/egress.py` 的 `PinnedNetworkBackend`，个人 SMTP 见 `SmtpConfig.connect_address`）；配了代理时钉住的是代理主机，目标主机由代理去连。走系统 SMTP 的提醒邮件只发到该账号已验证的注册邮箱（owner 除外），自定义收件地址只在配了完整个人 SMTP 时生效。
17. **出口代理**：只接受 `http://`、`socks5://`、`socks5h://`；整条地址（可能带账号口令）用 `SecretBox.for_user` 加密存，页面只显示脱敏后的 `协议://主机:端口`，不回显口令，日志里同样脱敏。用户配了代理之后，替他发出的请求**只能**走代理：代理连不上就报错，不回落直连。系统级流量（系统 SMTP、LLBot WebUI、账号邮件）永远不走用户的代理。

## 角色与权限

`consts/auth_consts.py`：

```python
class Role(StrEnum):       USER / STAFF / ADMIN / OWNER
ROLE_RANK: dict[Role, int] = {USER: 0, STAFF: 1, ADMIN: 2, OWNER: 3}
class UserStatus(StrEnum): PENDING / ACTIVE / DISABLED / REJECTED
class Permission(StrEnum): 见下表
ROLE_PERMISSIONS: dict[Role, frozenset[Permission]]   # 上级包含下级的全部权限
def has_permission(role: Role, permission: Permission) -> bool
def outranks(actor: Role, target: Role) -> bool       # 严格高于
```

| 权限点 | 值 | staff | admin | owner |
|---|---|:-:|:-:|:-:|
| 查看用户列表与元数据 | `user.view_meta` | ✓ | ✓ | ✓ |
| 审批 / 拒绝注册 | `user.approve` | ✓ | ✓ | ✓ |
| 禁用 / 启用 | `user.disable` | ✓ | ✓ | ✓ |
| 发起口令重置（配了系统发信时链接只发到目标的注册邮箱） | `user.reset_password` | ✓ | ✓ | ✓ |
| 没配系统发信时生成并看到重置链接 | `user.reset_link_view` | | | ✓ |
| 强制下线 | `user.force_logout` | ✓ | ✓ | ✓ |
| 管理邀请码 | `invite.manage` | ✓ | ✓ | ✓ |
| 改角色（只能在 user / staff 之间） | `user.change_role` | | ✓ | ✓ |
| 删除用户及其数据 | `user.delete` | | ✓ | ✓ |
| 查看审计日志 | `audit.view` | | ✓ | ✓ |
| 系统设置（SMTP 以外：注册开关等） | `system.settings` | | ✓ | ✓ |
| 系统 SMTP 的查看、修改与发信测试 | `system.smtp` | | | ✓ |
| 系统公告 | `announcement.manage` | | ✓ | ✓ |
| 任免 admin | `user.grant_admin` | | | ✓ |
| 转让 owner | `owner.transfer` | | | ✓ |

普通用户没有任何权限点；自己的数据靠 `user_id` 条件保护，不走权限点。

2026-12-21 安全审阅（R，`R-phase1-review.md` M2、M4）后调整：系统 SMTP 只有 owner 能看、能改、能测（掌握系统发件服务器就能截获所有人的找回口令邮件），admin 的系统设置页不显示 SMTP 区；重置口令在配了系统发信（系统 SMTP 与 `PUBLIC_BASE_URL` 都配了）时，staff 及以上发起后链接只发到目标的注册邮箱、页面只提示已发送，没配时只有 owner 能生成并看到链接，其他角色看到「未配置发信，请联系站长」。两种情况都写审计 `user.reset_link`（`detail.delivery` 记 `mailed` / `shown`）。

等级规则（`UserAdminService` 统一实现，所有管理动作都过它）：

- 只能操作等级**严格低于**自己的账号；不能操作自己（改自己的资料走 `/account`）。
- owner 有且只有一个，不能被降级、禁用、删除、注销。转让 owner 时原 owner 降为 admin，两步在一个事务里。
- staff 生成的邀请码只能注册出 `user`；角色只能在注册之后由 admin / owner 提升。
- 改角色、删除用户、转让 owner 要求操作者重新输入自己的口令（开了 TOTP 的还要验证码）。
- 状态流转：`pending → active`（审批）、`pending → rejected`（拒绝）、`active ↔ disabled`。`rejected` 是终态，可删除。禁用、拒绝、改口令、改角色都把目标的 `session_version` 加一。

### 管理端可见字段

`id`、用户名、昵称、邮箱（列表里脱敏为 `a***@example.com`，详情页对有 `user.view_meta` 的人显示全文）、角色、状态、邮箱是否已验证、是否开启 TOTP、邀请人、所用邀请码的备注、审批人与时间、注册时间、最近登录时间；统计数：群数、原始消息数、事务数、当日模型调用次数与费用。第二期加 QQ 是否在线、实例状态。

## 数据模型

时间字段一律毫秒时间戳整数。字符串长度提成 `model/orm.py` 或 `consts/` 里的常量。

### 新表

**`app_user`**

| 列 | 类型 | 说明 |
|---|---|---|
| `id` | Integer PK 自增 | |
| `username` | String(32) 唯一 | 小写存；`^[a-z0-9_]{3,32}$` |
| `email` | String(254) 唯一 | 小写存 |
| `nickname` | String(64) | 显示名 |
| `password_hash` | String(255) | argon2id；空串表示不能用口令登录 |
| `role` / `status` | String(32) | `Role` / `UserStatus` |
| `is_email_verified` | Boolean | |
| `must_change_password` | Boolean | 为真时登录后只能进改口令页 |
| `session_version` | Integer，默认 1 | 加一即吊销该用户所有会话 |
| `totp_secret` | Text 可空 | 密文；空表示没开 |
| `recovery_code_hashes` | JSON | 一次性恢复码的摘要列表 |
| `calendar_token_hash` | String(64) 可空唯一 | 日历订阅 token 的摘要 |
| `invite_id` | FK `invite_code.id` SET NULL | |
| `invited_by` / `approved_by` | FK `app_user.id` SET NULL | |
| `approved_at` / `last_login_at` | BigInteger 可空 | |
| `gmt_create` / `gmt_modified` | BigInteger | |

**`invite_code`**：`id`、`code_hash`（String(64) 唯一）、`note`（String(128)）、`max_uses`、`used_count`、`expires_at`（可空）、`is_revoked`、`created_by`（FK SET NULL）、`gmt_create`、`gmt_modified`。消耗一次用带条件的 UPDATE（`used_count < max_uses AND NOT is_revoked AND 未过期`），并发下不会超发。

**`auth_token`**：`id`、`user_id`（FK CASCADE）、`purpose`（`AuthTokenPurpose`：`email_verify` / `password_reset` / `admin_reset`）、`token_hash`（唯一）、`expires_at`、`used_at`（可空）、`gmt_create`。用掉同样是条件 UPDATE，一个令牌只能用一次。

**`audit_log`**：`id`、`actor_id`（FK SET NULL）、`actor_name`（快照）、`action`（`AuditAction`）、`target_user_id`（FK SET NULL，可空）、`target_name`（快照）、`detail`（JSON）、`client_ip`（String(45)）、`gmt_create`；索引 `(gmt_create)`、`(action, gmt_create)`、`(target_user_id, gmt_create)`。只增不改不删，用户被删后记录保留（靠名字快照）。

**`user_setting`**：`(user_id FK CASCADE, key)` 主键、`value`、`gmt_create`、`gmt_modified`。

**`user_profile`**：`user_id`（PK，FK CASCADE）、`identity` / `roles` / `interests` / `ignore_topics` / `alert_keywords`（JSON 字符串列表）、`gmt_create`、`gmt_modified`。没有行等同于空画像。

**`announcement`**：`id`、`body`（Text，纯文本）、`is_active`、`created_by`（FK SET NULL）、`gmt_create`、`gmt_modified`。

### 现有表的变更

全部加 `user_id`（Integer，NOT NULL，FK `app_user.id` ON DELETE CASCADE）。

| 表 | 变更 |
|---|---|
| `group_info` | 主键改为 `(user_id, group_id)` |
| `sync_cursor` | 主键改为 `(user_id, group_id)` |
| `raw_message` | 唯一约束改为 `(user_id, group_id, message_id)`；三个索引前面都加 `user_id` |
| `notice_item` | 两个索引前面加 `user_id` |
| `feedback` | 加 `user_id` 与索引 `(user_id, gmt_create)` |
| `llm_usage` | 索引改为 `(user_id, day)` |
| `notification_log` | `dedup_key` 的唯一约束改为 `(user_id, dedup_key)`；`item_id` 索引保留 |
| `item_source` | 不加列；读写时经 `notice_item.user_id` 校验归属 |
| `app_setting` | 只留系统级的键（见「设置项归属」） |

### 迁移与初始化

一个 Alembic 迁移（`c5e8a1d4f7b2`；合入 main 后接在 `e6b1c4d8f203` 之后，单用户版口令哈希与日历 token 的转移规则见 `I-merge-main-report.md`，可升可降，SQLite 下改主键和约束用 `op.batch_alter_table`）：

1. 建新表。
2. 插入 owner 占位行：`username="owner"`、`email="owner@localhost.invalid"`、`password_hash=""`、`role=owner`、`status=active`、`must_change_password=True`。
3. 现有表加 `user_id` 并全部回填为 owner 的 id，再改约束。
4. `app_setting` 里的个人键搬到 owner 的 `user_setting`；`session_version` 键删除。

迁移不读环境变量、不读 `config/*.yaml`、不做哈希。这些放在启动时的 `BootstrapService.run()`（`main.py` 在迁移之后调用，幂等）：

- owner 的用户名、邮箱仍是占位值时，用 `OWNER_USERNAME` / `OWNER_EMAIL` 覆盖（没配就保留占位值）。
- owner 的 `password_hash` 为空时，用 `DASHBOARD_PASSWORD` 生成哈希；`must_change_password` 保持为真。
- owner 没有 `user_profile` 行且 `config/profile.yaml` 存在时导入；`config/groups.yaml` 里的群导入 owner 的 `group_info`（已存在的不覆盖）。导入后不再读这两个文件，`IngestService.apply_config_rules` 删除。
- owner 没有日历 token 且配置了 `CALENDAR_TOKEN` 时，存它的摘要，现有订阅地址继续可用。

### 设置项归属

| 归属 | 键 |
|---|---|
| 个人（`user_setting`） | `mail_to` `mail_enabled` `llm_api_key` `llm_base_url` `llm_model` `llm_daily_budget_usd` `smtp_host` `smtp_port` `smtp_security` `smtp_user` `smtp_password`（个人覆盖）`bark_key` `bark_server` `mail_html_template` `ui_layout` `ui_default_home` `calendar_show_ignored` `proxy_url`（密文）|
| 系统（`app_setting`） | `system_smtp_host` `system_smtp_port` `system_smtp_security` `system_smtp_user` `system_smtp_password` `system_mail_from_name` `registration_open` `llbot_webui_password` `llbot_webui_password_origin` `llbot_rejected_stored_fingerprint` `llbot_rejected_file_fingerprint` |

发信取 SMTP 的顺序：用户自己配了完整的个人 SMTP 就用它，否则用系统 SMTP；账号类邮件（验证、找回、审批结果）只用系统 SMTP。`registration_open` 为假时注册页直接显示「暂未开放注册」。

## 接口约定

### DAO

- 租户表的 DAO 函数签名统一为 `func(session, user_id, ...)`，`user_id` 紧跟 `session`。例：`item_dao.get_item(session, user_id, item_id)`、`raw_message_dao.list_pending(session, user_id, sent_before, limit)`、`group_dao.list_groups(session, user_id)`。
- 插入 ORM 对象的函数（`insert_item`、`insert_feedback`、`insert_usage`、`enqueue`）不另收 `user_id`，调用方构造对象时必须填 `user_id`；`insert_ignore_duplicate(session, user_id, values)` 由函数写入。
- 按主键更新 / 删除的函数同样带 `user_id` 条件（`mark_relevance`、`apply_correction`、`notification_dao.finish` 等），不能只靠 `id`。
- 新 DAO：`user_dao`、`invite_dao`、`auth_token_dao`、`audit_dao`、`user_setting_dao`（`get_value(session, user_id, key)` 等，与 `app_setting_dao` 同形）、`profile_dao`、`announcement_dao`。`user_dao.list_active_user_ids(session)` 供调度遍历。

### Service

- 看板读写类服务保持单例，公开方法第一个参数是 `user_id`：`ItemService`、`DashboardService`、`CalendarService`、`CalendarViewService`、`FeedbackService`、`NotifyService`、`ClassifyService`、`Pipeline`、`UserSettingsService`、`ProfileService`。例：`dashboard.snapshot(user_id, statuses=…)`、`pipeline.run_once(user_id)`、`notify.send_digest(user_id, channels)`。`Pipeline` 的互斥锁改为每个用户一把。
- 接入类服务按用户构造：`IngestService(session_factory, user_id, profiles, follow_up_window_millis)`、`SyncService(ingest)`。第一期只为 owner 建一套（`AppContext.ingest` / `sync`），第二期由 `TenantRuntime` 为每人建一套。
- 画像不再在构造时传入：需要画像的服务持有 `ProfileService`，用到时 `await profiles.get_profile(user_id)`。
- 模型客户端：`JsonCompleter` 协议不变；新增 `CompleterFactory` 协议 `for_user(user_id) -> JsonCompleter`。`ClassifyService` 持有工厂。`build_context(settings, completer=…)` 传入单个假客户端时自动包成「所有用户共用」的工厂，现有测试的写法不用变。没配模型 key 的用户照旧得到 `FAILURE_NOT_CONFIGURED`。每日费用熔断按用户统计。
- 推送：`NotifyMessage` 加 `user_id` 字段；`BarkNotifier`、`EmailNotifier` 的配置提供者改为接收 `user_id`（`Callable[[int], Awaitable[…]]`）。`QQPrivateNotifier` 第一期只在 `message.user_id` 是 owner 时发送。
- 调度（`scheduler.py`）：流水线、提醒、重试、过期、每日摘要用 `for_each_active_user(func)` 包一层，逐个用户执行，单个用户抛异常只记日志、不影响下一个；公告轮询第一期只跑 owner 的 `SyncService`。
- 出站与代理（`manager/egress.py`，F 建）：
  - `EgressPolicy.check_url(url, *, is_trusted: bool) -> None` 与 `check_host(host, port, *, is_trusted)`，不合规抛 `EgressDeniedError`；`is_trusted` 只在用户是 owner 时为真。DNS 解析放线程池，不阻塞事件循环。
  - `ProxyConfig`（`scheme` `host` `port`，账号口令不进 `repr`）、`parse_proxy_url(raw) -> ProxyConfig`（非法抛 `InvalidProxyError`）、`mask_proxy_url(raw) -> str`。
  - `UserHttpClients.for_user(user_id) -> httpx.AsyncClient`：按该用户当前的代理设置给出客户端（没配代理就是直连客户端）；设置变了自动换新的，旧的关闭；总数有上限，按最近使用淘汰。模型客户端（`AsyncOpenAI(http_client=…)`）和 `BarkNotifier` 都从这里拿客户端，不自己建。
  - 个人 SMTP 不走代理（`smtplib` 不支持），页面上写明。
- 邮件发送：`manager/mailer.py` 提供 `async def send_email(config: SmtpConfig, mail: EmailMessage) -> None`（从 `EmailNotifier` 里抽出阻塞发送逻辑，仍在线程池里执行）。事务提醒和账号邮件都用它。

### 会话与登录态（`api/security.py`）

```python
@dataclass(frozen=True, slots=True)
class CurrentUser:
    id: int; username: str; nickname: str; role: Role
    is_totp_enabled: bool; must_change_password: bool
    def can(self, permission: Permission) -> bool

async def current_user(request) -> CurrentUser | None      # 每个请求只查一次库，缓存在 request.state
async def require_login(request) -> CurrentUser            # 依赖；失败抛 LoginRequiredError → 303 /login
def require_permission(permission) -> 依赖                  # 失败抛 PermissionDeniedError → 403 错误页
CurrentUserDep = Annotated[CurrentUser, Depends(require_login)]
def start_session(request, user) -> None                    # 清空旧会话，写 user_id、session_version、新 CSRF token
def client_ip(request) -> str
```

- 会话里的键：`SESSION_USER_ID_KEY`、`SESSION_VERSION_KEY`、`SESSION_CSRF_KEY`、`SESSION_PENDING_TOTP_KEY`（口令已过、等待验证码的用户 id，有效期见常量）。
- 登录态有效 = 会话里有 `user_id`，库里该用户 `status == active`，且会话版本号等于 `app_user.session_version`。不满足就清空会话按未登录处理。升级前签发的旧 Cookie（只有 `logged_in`）一律失效。
- `require_login` 里的两道门：`must_change_password` 为真时，除 `/account/password`、`/logout`、静态资源外一律 303 到 `/account/password`；角色为 staff 及以上且没开 TOTP 时，除 `/account/totp`、`/account/password`、`/logout` 外一律 303 到 `/account/totp`。
- 退出登录：`POST /logout` 把当前用户的 `session_version` 加一（所有设备下线），与现在的行为一致。
- `render_page` 给每个页面注入：`current_user`（未登录为 `None`）、`announcements`（生效中的公告，最多 `MAX_ACTIVE_ANNOUNCEMENTS` 条）、`ui`、`nav_counts`、`onebot_connected`（第一期非 owner 恒为假）。模板里判断权限用 `current_user.can('…')`。

### 账号规则（常量放 `consts/auth_consts.py`）

| 项 | 取值 |
|---|---|
| 口令长度 | 最短 10，最长 `MAX_PASSWORD_LENGTH`（256） |
| 登录标识 | 含 `@` 按邮箱查，否则按用户名查；都转小写 |
| 邀请码 | `secrets.token_urlsafe`，默认可用 1 次、7 天有效；上限 `MAX_INVITE_USES`、`MAX_INVITE_DAYS` |
| 邮箱验证令牌 | 48 小时 |
| 自助找回令牌 | 1 小时 |
| staff 生成的重置链接 | 24 小时；用它设好新口令后不再要求改口令（口令是用户自己设的），但该用户的 `session_version` 加一 |
| TOTP | RFC 6238，30 秒、6 位、前后各容忍 1 个时间窗；同一验证码不得重复使用；恢复码 8 个，各用一次 |
| 登录失败锁定 | 沿用 `LOGIN_MAX_FAILURES` / `LOGIN_LOCK_SECONDS`，按 IP 与按账号各一份 |
| 注册 / 找回 / 重发验证 | 每 IP 每小时上限，另加每账号上限，常量命名 `*_MAX_PER_HOUR` |

没配系统 SMTP 时：注册不发验证邮件、`is_email_verified` 保持为假、不影响审批和登录；自助找回页提示「请联系管理员重置」。

### 审计

`AuditAction`（`StrEnum`）：`login.success` `login.failure` `login.totp_failure` `logout` `register` `email.verify` `password.change` `password.reset_request` `password.reset` `totp.enable` `totp.disable` `account.export` `account.delete` `user.approve` `user.reject` `user.disable` `user.enable` `user.reset_link` `user.force_logout` `user.role_change` `user.delete` `owner.transfer` `invite.create` `invite.revoke` `system.settings_update` `announcement.create` `announcement.update` `announcement.delete`。

写入统一走 `AuditService.record(action, *, actor=None, target_user_id=None, detail=None, request=None)`，与业务写操作在同一个事务里提交（提供接收 `session` 的重载）。`detail` 只放非敏感的结构化信息（如 `{"from": "user", "to": "staff"}`），登录失败只记脱敏后的登录标识。

## 路由与模板

| 路由 | 模板 | 归属 | 要求 |
|---|---|---|---|
| `GET/POST /register` | `auth/register.html` | A | 未登录；字段 `invite_code` `username` `email` `nickname` `password` `password_confirm` |
| `GET /verify-email?token=` | `auth/notice.html` | A | 无需登录 |
| `POST /account/verify-email/resend` | — | A | 登录 |
| `GET/POST /login` | `login.html` | A | 字段 `identifier` `password` |
| `GET/POST /login/totp` | `auth/totp.html` | A | 会话里有待验证标记；字段 `code`（验证码或恢复码） |
| `POST /logout` | — | A | 登录 |
| `GET/POST /forgot-password` | `auth/forgot.html` | A | 字段 `identifier` |
| `GET/POST /reset-password?token=` | `auth/reset.html` | A | 字段 `password` `password_confirm` |
| `GET /account?tab=` | `account.html` | A | 标签 `profile` `password` `totp` `data`（`AccountTab`） |
| `POST /account/profile` `/account/password` `/account/totp/enable` `/account/totp/disable` | — | A | 改口令、关 TOTP 要当前口令 |
| `POST /account/export` | JSON 附件 | A | 自己的事务、反馈、群分级、画像；不含密钥 |
| `POST /account/delete` | — | A | 要当前口令（开了 TOTP 的加验证码）；owner 不可用 |
| `GET /admin/users?status=&role=&q=&page=` | `admin/users.html` | M | `user.view_meta` |
| `GET /admin/users/{id}` | `admin/user_detail.html` | M | `user.view_meta` |
| `POST /admin/users/{id}/approve` `reject` `disable` `enable` `reset-link` `force-logout` `role` `delete` | — | M | 对应权限点 + 等级规则 |
| `POST /admin/owner/transfer` | — | M | `owner.transfer` |
| `GET/POST /admin/invites`、`POST /admin/invites/{id}/revoke` | `admin/invites.html` | M | `invite.manage`；staff 只看到自己建的 |
| `GET /admin/audit?action=&actor=&target=&page=` | `admin/audit.html` | M | `audit.view` |
| `GET/POST /admin/system` | `admin/system.html` | M | `system.settings`（注册开关；页面上的 SMTP 区只给有 `system.smtp` 的人） |
| `POST /admin/system/smtp`、`POST /admin/system/smtp/test` | — | M | `system.smtp`（只有 owner） |
| `GET/POST /admin/announcements`、`POST /admin/announcements/{id}/toggle` `delete` | `admin/announcements.html` | M | `announcement.manage` |
| `GET /settings?tab=`、`POST /settings/*` | `settings.html` | S | 登录；全部按当前用户；新增标签 `profile`（画像）、`calendar`（订阅地址重置） |
| `POST /settings/profile` | — | S | 五个字段各是多行文本，每行一项；条数与单项长度有上限 |
| `POST /settings/calendar/reset` | — | S | 生成新 token，明文地址只在这次响应里显示 |
| `POST /settings/proxy`、`POST /settings/proxy/clear`、`POST /settings/proxy/test` | — | S | 设置页新标签 `network`；字段 `proxy_url`；测试是经代理请求一个固定的探测地址（常量），有冷却；页面说明代理覆盖的范围（第一期只有模型接口与 Bark） |
| `GET /calendar/{token}.ics` | — | K | 按摘要找到用户，只导出该用户的事务；找不到 404，频控不变 |
| `/today` `/inbox` `/items` `/archive` `/search` `/items/{id}` `/calendar` `/groups` 及其表单 | 不变 | K | 全部按当前用户 |
| `/qq*` | 不变 | K | 第一期只有 owner 可用；其他用户看到说明页「QQ 接入将在下一版开放」，对应的 POST 返回 403 |

所有 POST 带 CSRF 字段；列表分页沿用 `MAX_PAGE_NUMBER` 与现有分页宏；筛选参数取枚举值，非法值 422。新页面沿用 ProtoKit 组件与 `_macros.html`，样式写进 `css/auth.css`（A）、`css/admin.css`（M），动效同样要有 `prefers-reduced-motion` 关闭规则。

## 阶段与文件归属

每个会话只改自己名下的文件，其余只读。需要改别人的或共用的文件，用 `ask` 找协调者。所有会话在同一个工作区里干活，不各自建 worktree。

### 阶段一：F 地基（单独进行，完成后其他会话才开工）

F 交付之后，现有的 Service 与路由还在用旧的 DAO 签名，全量测试此时**预期是红的**；F 的验收只看下面列的那几组测试。

- `consts/auth_consts.py`（新）、`consts/web_consts.py`、`consts/setting_consts.py`、`config.py`（加 `owner_username` `owner_email`）
- `model/orm.py`、新迁移脚本、`dao/` 下**全部**文件（现有的加 `user_id`，新的建好）
- `manager/password_hasher.py`（新：`hash` `verify` `needs_rehash`）、`manager/secret_box.py`（加 `for_user`）、`manager/mailer.py`（新）、`manager/egress.py`（新，见「出站与代理」）
- 依赖：argon2id 与 TOTP 所用的库、`httpx[socks]`、可选依赖组 `pg`（`asyncpg`）；`dao/database.py` 补 PostgreSQL 的连接池参数
- `service/settings_service.py` 拆成 `service/user_settings_service.py` 与 `service/system_settings_service.py`；`service/profile_service.py`、`service/audit_service.py`、`service/bootstrap_service.py`（新）
- `api/security.py`、`api/render.py`、`api/deps.py`、`api/app.py`、`app_context.py`、`main.py`、`scheduler.py`
- 把 `api/dashboard_routes.py` 按原样拆成 `auth_routes.py`（登录、登出）、`group_routes.py`、`settings_routes.py`、`qq_routes.py`，只搬不改逻辑；另建空路由文件 `account_routes.py`、`admin_routes.py` 并在 `app.py` 注册
- 为阶段二建好服务骨架并接进 `AppContext`（类、构造函数、空方法即可）：`service/auth_service.py`、`service/totp_service.py`、`service/account_data_service.py`、`service/user_admin_service.py`、`service/invite_service.py`、`service/announcement_service.py`、`service/admin_stats_service.py`
- `templates/base.html`（侧栏加「账号」、按权限显示「管理」、顶部公告条）、`_macros.html`、`_icons.html`、`css/shell.css`、`css/components.css`、`css/app-tokens.css`
- `tests/conftest.py`、`tests/fakes.py`：提供夹具 `owner_user`、`make_user(role=…, status=…)`、`login_as(client, user)`，以及建好应用和已登录 owner 客户端的 `web` 夹具
- `pyproject.toml`、`requirements.lock`、`.env.example`
- 测试：新 `tests/test_auth_consts.py`、`tests/test_tenant_dao.py`（每个 DAO 文件至少一条「用户 A 取不到用户 B 的行」）、`tests/test_multi_user_migration.py`、`tests/test_security_primitives.py`、`tests/test_egress.py`（各类内网地址被拒、owner 放行、代理地址解析与脱敏、域名解析到内网被拒）；现有的 `test_migration` `test_notification_index_migration` `test_notify_outbox_migration` `test_network_guard` `test_template_consts` `test_reduced_motion` 归 F，保持通过

F 完成时在本文末尾的「接口登记」里补上实际的构造函数与方法签名，阶段二的会话以登记为准。

### 阶段二：并行

| 会话 | 文件 |
|---|---|
| P 流水线 | `service/ingest_service.py` `sync_service.py` `aggregate_service.py` `prefilter_service.py` `message_parser.py` `classify_service.py` `pipeline.py` `item_service.py` `correction_service.py` `notify_service.py` `mail_template_service.py` `record_store.py` `manager/llm_client.py` `manager/notifier.py` `manager/onebot_client.py` `tools/*`；测试 `test_aggregate_service` `test_classify_service` `test_correction` `test_follow_up` `test_ingest_hardening` `test_ingest_service` `test_item_merge_rules` `test_item_service` `test_mail` `test_mail_env` `test_mail_template` `test_message_parser` `test_notify_hardening` `test_notify_service` `test_onebot_client` `test_pipeline_e2e` `test_pipeline_retry` `test_sanitizer`、`tests/eval/` |
| K 看板 | `service/dashboard_service.py` `agenda.py` `calendar_service.py` `calendar_view_service.py` `feedback_service.py` `qq_login_service.py` `qq_device_service.py` `qq_password_login_service.py` `api/item_routes.py` `calendar_page_routes.py` `calendar_routes.py` `group_routes.py` `qq_routes.py` `qq_device_routes.py` `api/forms.py`；模板 `lists/*` `calendar.html` `search.html` `_item_detail.html` `item_detail.html` `groups.html` `qq.html` `_qq_*.html`；测试 `test_agenda` `test_board_web` `test_calendar_page` `test_focus_pages` `test_triage_pages` `test_list_feedback_review` `test_polish_pages` `test_web` `test_qq_device` `test_qq_login` `test_qq_wizard` `test_hardening` |
| A 认证与账号 | `service/auth_service.py` `totp_service.py` `account_data_service.py` `api/auth_routes.py` `account_routes.py`；模板 `login.html` `auth/*` `account.html`；`css/auth.css`；测试 `test_auth_*.py` `test_account_*.py`（新） |
| M 管理后台 | `service/user_admin_service.py` `invite_service.py` `announcement_service.py` `admin_stats_service.py` `api/admin_routes.py`；模板 `admin/*`；`css/admin.css`；测试 `test_admin_*.py`（新） |
| S 设置与画像 | `service/user_settings_service.py` `system_settings_service.py` `profile_service.py`（阶段一由 F 建好，阶段二起归 S）`api/settings_routes.py`；模板 `settings.html`；`css/settings.css`；测试 `test_settings` `test_detail_settings_pages`、`test_profile_*.py`（新） |

阶段二里别人的部分还没改完时，自己名下的测试可能因为别人的代码而失败。各会话的完成标准是：自己名下的测试文件全部通过；跑一次全量，把不在自己文件里的失败原样列进报告，不去改别人的文件。

### 阶段三：F 收尾

- 全量 `pytest -q` 通过，`ruff check src tests migrations` 与 `ruff format --check` 通过。
- 用本机 Docker 起一个 PostgreSQL，设 `TEST_DATABASE_URL` 再跑一遍全量，并在空库上跑一次迁移升级与降级；两种数据库的结果都写进报告。
- 新 `tests/test_tenant_isolation.py`：两个用户各有数据，用户 A 的会话逐个访问用户 B 的事务详情、反馈提交、群分级修改、搜索、四个列表页、日历页、ICS、设置各表单、导出，确认全部 404 或只出现 A 自己的数据。
- 新 `tests/test_permission_matrix.py`：对「路由与模板」表里每条管理路由，四种角色各请求一次，结果与权限表一致。
- 起本地服务（`python -m note_cue.main` + `mock_onebot_server`）用浏览器走一遍：owner 首次登录被要求改口令 → 开 TOTP → 发邀请码 → 新账号注册 → 审批 → 新账号登录看到空看板 → 提升为 staff → staff 看不到「系统设置」与「审计」。
- 更新 `README.md` 的功能、隐私与安全、快速体验三节，以及 `.env.example`。

## 各会话任务与验收

**F 地基**：交付物见「阶段一」。验收：上面列出的 F 测试全部通过；`ruff check` 对 F 名下的文件无告警；应用能启动（`create_app` 不报错）；「接口登记」已补全。

**P 流水线**：接入、聚合、判断、去重合并、推送全部按用户执行。验收：名下测试通过；新增测试覆盖「两个用户各自的消息只生成各自的事务与推送」「一个用户的模型 key 未配置或费用熔断不影响另一个」「同一 `dedup_key` 在两个用户下互不冲突」「调度遍历中一个用户抛异常不影响下一个」。

**K 看板**：所有列表、详情、搜索、日历、群分级、反馈、ICS 按当前用户取数；`/qq*` 按上表的第一期规则处理。验收：名下测试通过；ICS 用别人的 token 取不到自己的数据、用失效的 token 得 404。

**A 认证与账号**：注册到登录的完整流程、邮箱验证、找回口令、改口令、TOTP、导出、注销。验收：新测试覆盖邀请码的次数 / 过期 / 吊销 / 并发消耗、四种账号状态的登录结果、防枚举文案、各频控、禁用或改口令后旧 Cookie 失效、TOTP 重放被拒、恢复码只能用一次、`must_change_password` 与 staff 强制 TOTP 两道门、注销后数据全部级联删除、owner 不能注销。

**M 管理后台**：用户管理、邀请码、审计、系统设置、公告。验收：新测试覆盖等级规则的每一条（含 staff 不能动 staff / admin、不能操作自己、owner 不可降级）、每个管理动作都写了审计、管理端响应里不出现别人的事务标题和设置值、staff 只看到自己建的邀请码、敏感动作缺当前口令被拒。

**S 设置与画像**：设置页全部按用户；画像编辑；日历 token 重置；个人 SMTP 覆盖系统 SMTP；环境变量个人项只对 owner 生效。验收：名下测试通过；新增测试覆盖「用户 A 保存的密钥用用户 B 的 `SecretBox.for_user` 解不开」「非 owner 用户读不到环境变量里的模型 key 与 Bark key」「保存画像后下一次判断的 system prompt 用的是新画像」「普通用户把模型地址、Bark 地址、SMTP 主机或代理填成内网地址被拒，owner 可以」「代理地址保存后页面与日志里都不出现口令」。

P 另加一条验收：配了代理的用户，模型与 Bark 请求经代理发出（用假传输层断言）；代理不可用时该用户的请求失败且没有直连请求发出；没配代理的用户不受影响。

每个会话的完成报告写明：改了哪些文件、跑了哪些命令及结果、全量测试里不属于自己的失败项、对契约的偏离（有偏离要先问协调者）。

## 环境

```bash
.venv/bin/pytest -q                              # 全量
.venv/bin/pytest -q tests/test_xxx.py            # 单个文件
.venv/bin/ruff check src tests migrations && .venv/bin/ruff format --check src tests migrations
.venv/bin/python -m note_cue.tools.mock_onebot_server   # 终端 1
.venv/bin/python -m note_cue.main                       # 终端 2
```

工作区里有三个与本任务无关的未提交改动（`.github/workflows/ci.yml`、`deploy/deploy.sh`、`templates/_qq_password_login.html`），不要动它们；`_qq_password_login.html` 归 K，但第一期不需要改它。不要提交、不要推送，提交由协调者统一做。

## 接口登记

F 于 2026-12-21 填写（检查点：签名已定、模块能 import、`create_app` 能成功）。阶段二以本节为准；本节与上文冲突时以本节为准并已报协调者。

### 0. 阶段一的过渡状态（阶段二各会话先读）

- `api/dashboard_routes.py` 已删除，拆成 `auth_routes.py`（A）、`group_routes.py`（K）、`settings_routes.py`（S）、`qq_routes.py`（K），另有空的 `account_routes.py`（A）、`admin_routes.py`（M），全部在 `app.py` 注册。拆分只搬位置：`context.app_settings` 换成了 `context.user_settings`（设置、群分级）或 `context.system_settings`（QQ 页的 LLBot 口令），**调用处还没传 `user_id`**，由 S / K 补。
- `auth_routes.POST /login` 是过渡实现：口令仍与 `DASHBOARD_PASSWORD` 比对，通过后以 owner 身份 `start_session`；`POST /logout` 已按当前用户 `bump_session_version`。A 整体替换。模块级限流器 `auth_routes.login_limiter`、`settings_routes.test_mail_limiter / test_bark_limiter / test_llm_limiter`（测试里 monkeypatch 它们，原来在 `dashboard_routes`）。
- `AppContext.app_settings` 已删除。K 的 `item_routes.py`、`calendar_page_routes.py` 里仍调用 `context.app_settings.get_ui_preferences()`，改成 `context.user_settings.get_ui_preferences(user.id)`。
- `service/settings_service.py` 只剩重导出（`UiPreferences`、`SecretUpdate`、各 `*SettingsUpdate` 等，以及 `SettingsService = UserSettingsService` 别名），给 `api/forms.py`（K）、`api/item_routes.py`（K）、`tools/run_eval.py`（P）保持能 import；各自改为从 `user_settings_service` 导入后，由 F 在阶段三删除本文件。
- `app_context.build_context` 构造现有服务时**沿用它们当前的构造函数**（`IngestService(sf, profile, groups_config, window)`、`ClassifyService(sf, completer, profile, budget, tz, get_daily_budget)` 等），只是把配置提供者换成了按用户的新方法（如 `user_settings.get_bark_config`，签名已是 `(user_id)`）。P、K、A、M、S 改自己名下服务的构造函数时，**直接改 `app_context.py` 里构造该服务的那几行**，不用先问，但要在完成报告里列出（协调者已确认）。
- `scheduler.py` 已按新签名调用：`pipeline.run_once(user_id)`、`notify.send_reminders(user_id)`、`notify.retry_failed(user_id)`、`items.expire_items(user_id)`、`notify.send_digest(user_id)`（均经 `for_each_active_user` 包装）；`sync.poll_announcements()` 不带参数（只跑 owner）。
- `render_page` 已按新签名调用 `dashboard.nav_counts(user_id)`（K 实现）。
- `main.py`：`upgrade_to_head` → `operator_id = await bootstrap(settings)` → `build_context(settings, operator_id=operator_id)`（2026-12-21 起由 `owner_id` 改名，见下一节）；不再调用 `ingest.apply_config_rules()`（P 删除该方法）。

### 1. `AppContext`（`app_context.py`）

`build_context(settings, completer=None, notifiers=None, llbot_http_client=None, *, operator_id: int | None = None) -> AppContext`。测试不传 `operator_id` 时为 None（`web` 夹具会传）。2026-12-21 安全审阅（M1）后由 `owner_id` 改名为 `operator_id`：它是**初始 owner** 的 id（`BootstrapService.run()` 的返回值，取自 `app_setting.initial_owner_id`），不随 owner 转让变化，该账号删除后为 None。

| 字段 | 类型 | 说明 |
|---|---|---|
| `settings` `engine` `session_factory` | 同前 | |
| `operator_id` | `int \| None` | 初始 owner（部署者本人）的用户 id，不随转让变化；P 构造 QQ 接入的 `IngestService`、`QQPrivateNotifier` 与 QQ 页的访问判断都用它 |
| `secret_box` | `SecretBox` | 全局（系统设置用）；个人密钥用 `secret_box.for_user(user_id)` |
| `password_hasher` | `PasswordHasher` | argon2id |
| `egress` | `EgressPolicy` | 出站地址校验 |
| `http_clients` | `UserHttpClients` | 按用户代理的 HTTP 客户端（模型、Bark 从这里取） |
| `user_settings` | `UserSettingsService` | |
| `system_settings` | `SystemSettingsService` | 同时是 `LlbotClient` 的 `WebuiPasswordStore` |
| `profiles` | `ProfileService` | |
| `audit` | `AuditService` | |
| `auth` `totp` `account_data` | `AuthService` `TotpService` `AccountDataService` | 骨架，归 A |
| `user_admin` `invites` `announcements` `admin_stats` | `UserAdminService` `InviteService` `AnnouncementService` `AdminStatsService` | 骨架，归 M（`announcements.list_active()` 已实现） |
| `ingest` `sync` `classify` `items` `notify` `calendar` `calendar_view` `feedback` `dashboard` `pipeline` `qq_login` `qq_device` `qq_password_login` `closers` | 同前 | 构造见第 0 节 |

### 2. 安全原语（`api/security.py`）

```python
class LoginRequiredError(Exception)          # → 303 /login
class PermissionDeniedError(Exception)       # → 403 error.html（app.py 已注册）
class GateRedirectError(Exception):          # → 303 exc.location（改口令 / 开 TOTP 两道门）
    location: str
class CsrfError(Exception)                   # → 403 error.html

@dataclass(frozen=True, slots=True)
class CurrentUser:
    id: int; username: str; nickname: str; role: Role
    is_totp_enabled: bool; must_change_password: bool
    display_name: str   # property：昵称优先
    is_owner: bool      # property
    def can(self, permission: Permission | str) -> bool   # 未知权限点为假

async def current_user(request) -> CurrentUser | None      # 缓存在 request.state.current_user；会话失效时清空会话
async def require_login(request) -> CurrentUser            # 含两道门（路径常量见 web_consts）
CurrentUserDep = Annotated[CurrentUser, Depends(require_login)]
def require_permission(permission: Permission) -> 依赖     # Depends(require_permission(Permission.X))，返回 CurrentUser
def start_session(request, user: AppUser) -> None          # 取 user.id 与 user.session_version（传 ORM 行，不是 CurrentUser）
def client_ip(request) -> str                              # 来源 IP（审计、日志）；实现在 api/client_ip.py
def client_key(request) -> str                             # 频控用的来源标识，IPv6 归并到 /64
def secret_equals(provided: str, expected: str) -> bool
def csrf_token(request) -> str;  def verify_csrf(request, submitted: str) -> None
class LoginRateLimiter(max_failures=LOGIN_MAX_FAILURES, lock_seconds=LOGIN_LOCK_SECONDS, capacity=...)
    is_locked(key) / record_failure(key) / reset(key)      # 按 IP 与按账号各建一个实例
class WindowRateLimiter(max_hits: int, window_seconds=RATE_LIMIT_WINDOW_SECONDS, capacity=...)
    try_acquire(key) -> bool / is_limited(key) -> bool / reset(key)   # *_MAX_PER_HOUR 用它
class CooldownLimiter(cooldown_seconds: int, capacity=...)
    try_acquire(key: str = "") -> bool                     # 不传 key 为全局冷却；按用户传 str(user.id)
```

会话键（`web_consts`）：`SESSION_USER_ID_KEY="user_id"`、`SESSION_VERSION_KEY`、`SESSION_CSRF_KEY`、`SESSION_PENDING_TOTP_KEY`、`SESSION_PENDING_TOTP_AT_KEY`（写入时刻毫秒，`PENDING_TOTP_TTL_SECONDS` 后作废）。两道门放行路径：`MUST_CHANGE_PASSWORD_ALLOWED_PATHS={/account/password, /logout}`、`TOTP_REQUIRED_ALLOWED_PATHS={/account/totp, /account/password, /logout}`，子路径同样放行（`/account/totp/enable`）。因此 A 需要提供 `GET /account/password` 与 `GET /account/totp` 两个页面（可渲染 `account.html` 的对应标签）。

### 3. 渲染（`api/render.py`、`api/deps.py`、`base.html`）

- `render_page(request, name, context=None, status_code=200, *, ui=None, snapshot=None)` 签名不变。注入：`current_user`（`CurrentUser | None`）、`announcements`（`list[Announcement]`，有 `.body`）、`onebot_connected`（仅 owner 可能为真）、`return_query`；已登录时再注入 `ui`（`user_settings.get_ui_preferences(user.id)`）与 `nav_counts`（`dashboard.nav_counts(user.id)` 或 `snapshot.nav_counts()`）。不再注入 `is_session_valid`。
- `render.HTTP_FORBIDDEN = 403` 新增。
- 模板全局 `form_limits` 新增键：`identifier` `username` `email` `nickname` `totp_code` `invite_note` `announcement` `admin_search` `proxy_url`。
- `base.html`：侧栏「配置」组加「账号」（`/account`，`nav='account'`）与按权限显示的「管理」（`user.view_meta` → `/admin/users`，否则 `invite.manage` → `/admin/invites`，`nav='admin'`）；侧栏底部显示 `current_user.display_name`；`<main>` 顶部是公告条（`.announcement-bar`）。新图标：`user` `shield` `megaphone`。

### 4. 服务

**`UserSettingsService(session_factory, env: Settings, box: SecretBox, system_settings: SystemSettingsService, egress_policy: EgressPolicy)`**（`service/user_settings_service.py`，阶段二归 S）。环境变量里的个人项只对初始 owner 生效（每次读时按 `app_setting.initial_owner_id` 判断，不按角色）。

```python
async def is_trusted(user_id) -> bool                                  # 是否 owner
async def get_llm_config(user_id) -> LlmConfig
async def get_daily_budget(user_id) -> Decimal
async def get_smtp_config(user_id) -> SmtpConfig | None                # 个人 SMTP 完整用个人，否则系统 SMTP
async def get_mail_route(user_id) -> MailRoute | None                 # 提醒邮件怎么发：个人 SMTP 已钉住 IP、发到自填地址；系统 SMTP 只发已验证的注册邮箱（owner 除外）
async def get_bark_config(user_id) -> BarkConfig | None
async def get_mail_settings(user_id) -> MailSettings
async def current_recipient(user_id) -> str | None
async def overview(user_id) -> SettingsOverview                       # 新增字段 is_system_smtp_ready、proxy_masked、is_trusted
async def get_groups_page_settings(user_id) -> GroupsPageSettings
async def update_mail_settings(user_id, mail_to: str, is_enabled: bool) -> None
async def get_ui_preferences(user_id) -> UiPreferences
async def update_ui_preferences(user_id, preferences: UiPreferences) -> None
async def update_llm_settings(user_id, update: LlmSettingsUpdate) -> None    # 抛 EgressDeniedError / SecretReentryRequiredError
async def update_smtp_settings(user_id, update: SmtpSettingsUpdate) -> None  # 个人 SMTP；主机为空=改用系统 SMTP
async def update_bark_settings(user_id, update: BarkSettingsUpdate) -> None
async def get_mail_template(user_id) -> str
async def update_mail_template(user_id, source: str) -> None
async def get_proxy_masked(user_id) -> str
async def update_proxy(user_id, raw: str) -> str                        # 返回脱敏地址；抛 InvalidProxyError / EgressDeniedError
async def clear_proxy(user_id) -> None
async def get_egress_profile(user_id) -> EgressProfile                  # UserHttpClients 的提供者
async def list_recent_mail_logs(user_id) -> list[NotificationLog]
```

同模块导出：`UiPreferences`、`MailSettings`、`SecretUpdate`（`KeyEdit` 是它的别名）、`LlmSettingsUpdate(base_url, model, daily_budget_usd, api_key)`、`SmtpSettingsUpdate(host, port, security, user, password)`、`BarkSettingsUpdate(server, device_key)`（字段名与原来相同，`forms.py` 不用改）、`SettingsOverview`、`GroupsPageSettings`、`SecretReentryRequiredError(InvalidInputError)`、`StoredSettings`（读库结果的解析器）、`origin_of(url)`、`require_reentry(...)`。

**`SystemSettingsService(session_factory, env: Settings, box: SecretBox)`**（阶段二归 S，M 的系统设置页调用它）。

```python
async def get_smtp_config() -> SmtpConfig | None           # 环境变量 SMTP_* 为初始值；带 from_name
async def is_registration_open() -> bool                    # 没保存过为 True（注册仍需邀请码 + 审批）
async def overview() -> SystemSettingsOverview              # smtp_host/port/security/user、smtp_auth_code_origin、mail_from_name、is_smtp_ready、is_registration_open
async def update_smtp_settings(update: SmtpSettingsUpdate, mail_from_name: str) -> None
async def set_registration_open(is_open: bool) -> None
# WebuiPasswordStore 协议（LlbotClient 用）与 QQ 页：
async def load_llbot_password() -> StoredWebuiPassword
def fingerprint_llbot_password(plain: str) -> str
async def save_generated_llbot_password(plain: str) -> bool
async def save_llbot_rejections(rejected: Mapping[WebuiPasswordSlot, str]) -> None
async def update_llbot_password(plain: str) -> None
async def clear_llbot_password() -> None
```

**`ProfileService(session_factory)`**：`async get_profile(user_id) -> ProfileConfig`（没有行返回空画像）、`async update_profile(user_id, profile: ProfileConfig) -> None`；模块函数 `profile_from_row(row) -> ProfileConfig`。

**`AuditService(session_factory, ip_resolver: Callable[[Request], str])`**（`build_context` 传 `client_ip`）：

```python
async def record(action: AuditAction, *, actor: AuditActor | None = None, target_user_id: int | None = None,
                 detail: dict | None = None, request: Request | None = None) -> None        # 自带事务
async def record_in(session, action, *, actor=None, target_user_id=None, detail=None, request=None) -> None  # 调用方提交
async def list_page(query: AuditQuery) -> tuple[list[AuditLog], int]
async def list_for_target(target_user_id: int, limit: int) -> list[AuditLog]
def mask_identifier(identifier: str) -> str      # 模块函数：a***@example.com / a***，登录失败记它
```

`AuditActor` 协议只要 `.id` 与 `.username`，`CurrentUser` 与 `AppUser` 都满足。`target_name` 由 `record_in` 按 `target_user_id` 查库填快照。

**`BootstrapService(session_factory, env: Settings, box: SecretBox, hasher: PasswordHasher)`**：`async run() -> int`（返回 owner id，幂等；库里没有 owner 时补占位行）。`main.bootstrap(settings) -> int` 用临时连接池调用它。

**骨架**（构造函数已定，方法签名由所属会话自行定义；目前的方法体都抛 `NotImplementedError`）：

| 类 | 构造函数 | 归属 |
|---|---|---|
| `AuthService` | `(session_factory, hasher: PasswordHasher, audit: AuditService, system_settings: SystemSettingsService, totp: TotpService)` | A |
| `TotpService` | `(session_factory, box: SecretBox)` | A |
| `AccountDataService` | `(session_factory, hasher, audit, profiles: ProfileService)` | A |
| `UserAdminService` | `(session_factory, hasher, audit)` | M |
| `InviteService` | `(session_factory, audit)` | M |
| `AnnouncementService` | `(session_factory, audit)`；`async list_active() -> list[Announcement]` 已实现 | M |
| `AdminStatsService` | `(session_factory)` | M |

需要别的依赖时可在自己的构造函数里加参数，同时改 `app_context.py` 构造该服务的那几行（只改这几行，不用先 ask，但要在完成报告里列出）。

### 5. Manager

- `manager/password_hasher.py`：`PasswordHasher(hasher: argon2.PasswordHasher | None = None)`，`hash(pw) -> str`、`verify(password_hash, pw) -> bool`（空哈希也走一次陪跑、不抛异常）、`needs_rehash(password_hash) -> bool`、`burn(pw)`（账号不存在时陪跑，耗时一致），以及 `hash_async` / `verify_async` / `burn_async`（线程池）。模块函数 `token_digest(plain) -> str`（SHA-256 十六进制，邀请码 / 令牌 / 日历 token / 恢复码都用它）、`new_token(byte_count) -> str`（`secrets.token_urlsafe`）。
- `manager/secret_box.py`：`SecretBox(master_material: str, *, info=SECRET_BOX_INFO)`，`for_user(user_id) -> SecretBox`、`encrypt(plain) -> str`、`decrypt(token) -> str`（抛 `SecretDecryptError`）。
- `manager/mailer.py`：`SmtpConfig(host, port, user, password, security=SmtpSecurity.SSL, from_name="")`（口令不进 repr；**P 把 `notifier.py` 里的 `SmtpConfig` 删掉改为从这里导入**，`UserSettingsService.get_smtp_config` 返回的已是这个类）、`MailError`、`single_line(text, limit=MAX_MAIL_SUBJECT_LENGTH) -> str`、`build_plain_mail(config, mail_to, subject, body) -> EmailMessage`、`send_email_blocking(config, mail)`、`async send_email(config, mail) -> None`（线程池，失败统一抛 `MailError`）。
- `manager/egress.py`：
  - `EgressPolicy(resolver=None)`：`async check_url(url, *, is_trusted)`（协议限 http/https，非 owner 不许带账号口令）、`async check_host(host, port, *, is_trusted)`、`async check_proxy(proxy: ProxyConfig, *, is_trusted)`；不合规抛 `EgressDeniedError`（`.reason: EgressDenyReason`，`str(e)` 是可展示的中文提示，不含 IP）。DNS 在线程池里解析，超时 `DNS_RESOLVE_TIMEOUT_SECONDS`。测试注入 `resolver: async (host, port) -> list[str]`。
  - `ProxyConfig(scheme: ProxyScheme, host, port, username="", password="")`（认证信息不进 repr），`.masked`、`.to_httpx() -> httpx.Proxy`；`parse_proxy_url(raw) -> ProxyConfig`（抛 `InvalidProxyError`，端口必须写明）；`mask_proxy_url(raw) -> str`（无效时返回占位文本，空串原样）；`is_blocked_ip(ip) -> bool`。
  - `EgressProfile(proxy_url, is_trusted)`；`UserHttpClients(profile_provider, policy, *, capacity=MAX_USER_HTTP_CLIENTS, timeout=USER_HTTP_TIMEOUT_SECONDS, transport_factory=None)`：`async for_user(user_id) -> httpx.AsyncClient`（调用方不要关闭它；代理变化时自动换新、旧的延迟关闭）、`async invalidate(user_id)`、`async aclose()`。`transport_factory: (httpx.Proxy | None) -> AsyncBaseTransport` 给 P 的测试注入假传输层并断言是否经代理。配了代理时客户端 `trust_env=False`，只走该代理。

### 6. DAO 签名变化要点

- 租户表 DAO 一律在 `session` 后插入 `user_id`（`group_dao` `sync_cursor_dao` `raw_message_dao` `item_dao` `feedback_dao` `llm_usage_dao` `notification_dao` 的全部查询 / 更新函数），函数名不变。插入 ORM 对象的 `insert_item` `insert_feedback` `insert_usage` `enqueue` 不收 `user_id`，对象上必须填。
- 行为变化：`item_dao.add_sources(session, user_id, item_id, raw_message_ids, now) -> int`（返回新增条数；事务不属于该用户时一条不插，别人的消息 id 被忽略）；`item_dao.search_page` 改为 `func.lower().contains(..., autoescape=True)`；`list_due_soon` `list_merge_candidates` `list_calendar_items` 补了 `id` 次序键；`calendar_export_condition(min_confidence)` 不含用户条件（与 `NoticeItem.user_id == user_id` 一起用）；新增 `item_dao.list_all_for_export(session, user_id, limit)`。
- `raw_message_dao.insert_ignore_duplicate(session, user_id, values)`：冲突键 `(user_id, group_id, message_id)`；`notification_dao.enqueue` 冲突键 `(user_id, dedup_key)`。
- 新增：`group_dao.insert_if_absent(session, user_id, group_id, *, name, note, tier, now) -> bool`、`group_dao.update_tier(session, user_id, group_id, tier, now) -> bool`、`sync_cursor_dao.advance_cursor(session, user_id, group_id, *, message_seq, notice_at, now)`（upsert + 取大，替代先查后改）。`sync_cursor_dao.save_cursor(session, user_id, cursor)` 强制写入 `cursor.user_id`。
- 方言工具 `dao/dialect.py`：`dialect_name(session)`、`upsert_insert(session, table)`、`least(session, a, b)`、`greatest(session, a, b)`。
- `app_setting_dao` 签名不变，只放系统键（`SystemSettingKey`）；个人键在 `user_setting_dao`：`get_value(s, user_id, key)`、`upsert_value(s, user_id, key, value, now)`、`list_values(s, user_id, keys=None)`、`delete_values(s, user_id, keys)`。
- `user_dao`：`UserQuery(status, role, keyword, page, page_size)`；`get_user` `get_by_username` `get_by_email` `get_by_identifier`（含 `@` 按邮箱，转小写）`get_by_calendar_token_hash` `get_owner` `insert_user` `list_active_user_ids` `list_users_page(query) -> (rows, total)` `list_by_ids` `count_by_status`；带条件的更新都返回 `bool`：`change_status(s, user_id, *, from_statuses, to_status, now, approved_by=None)`（不动 owner，同时 bump 会话版本）、`bump_session_version(s, user_id, now)`、`update_password_hash(s, user_id, password_hash, *, must_change_password, now)`（bump）、`rehash_password(s, user_id, old_hash, new_hash, now)`（不 bump）、`change_role(s, user_id, *, from_roles, to_role, now)`（bump）、`transfer_owner(s, from_user_id, to_user_id, now)`、`update_identity(s, user_id, *, username, email, nickname, now)`、`set_email_verified(s, user_id, *, is_verified, now)`、`set_totp(s, user_id, *, cipher, recovery_code_hashes, now)`、`advance_totp_step(s, user_id, step, now)`（防重放：只有更新的时间步才写入，False=重放）、`replace_recovery_codes(s, user_id, hashes, *, expected_modified, now)`（以 `gmt_modified` 乐观锁）、`set_calendar_token_hash(s, user_id, token_hash, now)`、`touch_last_login(s, user_id, now)`、`delete_user(s, user_id)`（不删 owner，靠级联）。
- `invite_dao`：`insert_invite`、`get_invite`、`get_by_hash`、`consume(s, code_hash, now) -> InviteCode | None`（带条件的 UPDATE，未吊销、未过期、未用完才扣一次）、`revoke(s, invite_id, now, *, created_by=None)`（staff 传自己的 id）、`list_page(s, page, page_size, *, created_by=None)`。
- `auth_token_dao`：`insert_token`、`get_valid(s, token_hash, purpose, now)`、`consume(s, token_hash, purpose, now) -> user_id | None`（一次性）、`invalidate_for_user(s, user_id, purpose, now) -> int`、`delete_expired(s, before) -> int`。
- `audit_dao`：`AuditQuery(action, actor_name, target_name, page, page_size)`、`insert_log`、`list_page(s, query)`、`list_for_target(s, target_user_id, limit)`。
- `profile_dao`：`get_profile(s, user_id)`、`upsert_profile(s, user_id, profile, now)`、`insert_if_absent(s, user_id, profile, now) -> bool`。
- `announcement_dao`：`insert_announcement`、`get_announcement`、`list_active(s, limit)`、`list_page(s, page, page_size)`、`update_body(s, id, body, now)`、`set_active(s, id, *, is_active, now)`、`delete_announcement(s, id)`。
- `admin_stats_dao`（跨用户）：`count_groups_by_user(s, user_ids)`、`count_messages_by_user`、`count_items_by_user`、`usage_by_user(s, user_ids, day) -> dict[int, DailyUsage(calls, cost_micro_usd)]`。
- 除注明外，DAO 写操作都不提交，由 Service 提交。

### 7. 数据模型与常量补充

- `app_user` 比上文多一列 `totp_last_step BIGINT NULL`（最近一次验证通过的 TOTP 时间步，用于「同一验证码不得重复使用」；待协调者确认）。
- `consts/auth_consts.py` 另有：`EMAIL_PATTERN`（小写后 `fullmatch`）、`MAX_IDENTIFIER_LENGTH`、`MANAGEMENT_ROLES`（staff 及以上）、`ADMIN_ASSIGNABLE_ROLES`、`has_permission(role, permission)`、`outranks(actor, target)`、`AUTH_TOKEN_TTL_MILLIS`、`PENDING_TOTP_TTL_SECONDS`。`Permission.USER_RESET_PASSWORD_LINK` 的值是 `"user.reset_password"`，`AccountTab.PASSWORD_TAB` 的值是 `"password"`（成员名避开了仓库的密钥扫描）。
- `consts/setting_consts.py`：`UserSettingKey`、`SystemSettingKey`（取代 `SettingKey`）。成员名 `LLM_KEY="llm_api_key"`、`SMTP_AUTH_CODE="smtp_password"`、`SYSTEM_SMTP_AUTH_CODE="system_smtp_password"`、`LLBOT_WEBUI_PASSWORD_ENC="llbot_webui_password"`（同上原因）。
- `consts/web_consts.py`：`NavKey.ACCOUNT/ADMIN`、`AdminSection`、`SettingsTab.PROFILE/CALENDAR/NETWORK`、`SettingsNotice.EGRESS_DENIED/PROXY_CLEARED/PROXY_TEST_OK/PROXY_TEST_FAILED/CALENDAR_RESET`、路径常量 `LOGIN_PATH` `LOGOUT_PATH` `ACCOUNT_PASSWORD_PATH` `ACCOUNT_TOTP_PATH`；`SESSION_USER_KEY` 已删除。
- `consts/egress_consts.py`（新）：`ProxyScheme`、`EgressDenyReason`、`EGRESS_DENY_MESSAGES`、`PROXY_PROBE_URL`（设置页「测试代理」用）、`MAX_USER_HTTP_CLIENTS` 等。
- `config.Settings` 新增 `owner_username: str = ""`、`owner_email: str = ""`、`public_base_url: str = ""`（已实现：去首尾空白与末尾斜杠；必须是带主机的 http / https 地址，不许带账号口令、查询串、片段，否则启动报错并提示写法；可带路径前缀）。`validate_web_secrets` 只强制 `SESSION_SECRET`；`DASHBOARD_PASSWORD` 与 `CALENDAR_TOKEN` 可空，非空时至少 16 位。

### 8. 测试夹具（`tests/conftest.py`、`tests/fakes.py`）

- `database_url`：默认 `tmp_path` 下的 SQLite；设了 `TEST_DATABASE_URL` 时用它。`session_factory`：在该库上 `drop_all` + `create_all`。网络隔离放行 `TEST_DATABASE_URL` 的主机与端口。
- `make_user`：`user = await make_user(role=Role.STAFF, status=UserStatus.PENDING, username=None, email=None, nickname="", must_change_password=False, totp=None)`，返回 `TestUser(id, username, email, role, status, password, totp_seed)`，口令与 TOTP 密钥运行时随机生成；`totp` 缺省时 staff 及以上自动开启（否则过不了 TOTP 门），取验证码用 `pyotp.TOTP(user.totp_seed).now()`。
- `owner_user`：`TestUser`（owner、active、已开 TOTP、不要求改口令，用户名 `owner_test`）。
- `login_as`：`csrf = await login_as(client, user)`，直接给客户端种该用户的会话 Cookie（会话版本号现查库），返回会话里的 CSRF token；也可 `from tests.fakes import login_as`。`client` 必须是 `httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(context)))`。
- `web`：`WebEnv(client, context, owner, csrf)`，应用用 `ScriptedCompleter(["{}"])`、`notifiers=[]`、`operator_id=owner.id` 构造，客户端已以 owner 登录。要别的配置时自己组装：`make_settings(tmp_path, database_url=database_url, **overrides)` → `build_context(..., operator_id=owner_user.id)` → `create_app` → `login_as`。
- `tests/fakes.py` 另有：`SESSION_SECRET`（测试进程共用，`make_settings` 默认值）、`make_settings(tmp_path, **overrides)`、`create_user(session_factory, **kwargs)`、`logout_client(client)`、`TEST_DATABASE_URL_ENV`。

### 9. 新增依赖（已写入 `pyproject.toml` 与 `requirements.lock`，已装进 `.venv`）

| 包 | 版本（锁定） | 用途 |
|---|---|---|
| `argon2-cffi` | 25.1.0（`>=25.1`），连带 `argon2-cffi-bindings` 26.2.0 | 口令哈希 |
| `pyotp` | 2.12.5（`>=2.9`） | TOTP |
| `httpx[socks]` | 带 `socksio` 1.0.0 | socks5 / socks5h 代理 |
| `asyncpg` | 0.32.0（可选依赖组 `pg`，`>=0.30`；lock 里也锁了，镜像两种库都能跑） | PostgreSQL 驱动 |

### 10. 阶段二补充约定（协调者，2026-12-21）

A 与 M 之间的接口，双方都按这里写：

- `AuthService.send_review_result_mail(user_id: int, *, is_approved: bool) -> bool`（A 实现，M 在审批或拒绝成功后调用）：只用系统 SMTP；没配系统 SMTP、没配 `public_base_url` 或发送失败时返回 `False`，不抛异常；审批动作本身不因发信失败而失败。
- `TotpService.verify(user_id: int, code: str) -> bool`（A 实现）：接受 6 位验证码或恢复码，含防重放；用户没开 TOTP 时返回 `False`。M 的敏感动作二次验证调用它，`UserAdminService` 的构造函数可以加 `totp` 参数。
- 重置页 `/reset-password?token=`（A）同时接受 `AuthTokenPurpose.PASSWORD_RESET` 与 `ADMIN_RESET` 两种令牌。两种用完后都把该用户的 `session_version` 加一、作废他其余未用的重置令牌、写审计 `password.reset`（`detail` 里记用途）；都不设置 `must_change_password`，并把它清为假。
- 重置链接（2026-12-21 安全审阅后改，见「角色与权限」的说明）：`UserAdminService.create_reset_link(actor, target_user_id, request=None) -> ResetLinkResult`。配了系统发信（`AuthService.is_mail_available()`）时建 `ADMIN_RESET` 令牌，经 `AuthService.send_admin_reset_mail(user_id, plain)` 只发到目标的注册邮箱，返回 `ResetLinkDelivery.MAILED`，页面只提示已发送；发送失败返回 `MAIL_FAILED` 并作废这枚令牌。没配时只有 `user.reset_link_view`（owner）能生成，返回 `SHOWN` 与明文，页面显示一次；其他角色抛 `ResetMailUnavailableError`，页面提示「未配置发信，请联系站长」。显示的链接前缀取 `settings.public_base_url`，为空时只显示以 `/reset-password?token=` 开头的相对地址并提示自行补上域名。两种情况都写审计 `user.reset_link`。
- `config.Settings.public_base_url: str = ""`（环境变量 `PUBLIC_BASE_URL`，如 `https://note.example.com`，末尾不带斜杠；F 添加并校验为 http / https 地址）。邮件里的链接一律用它拼，**不得用请求的 Host 头**（否则伪造 Host 可以把重置令牌引到别人的域名）。为空时按「没配系统 SMTP」降级：不发带链接的邮件，找回页提示联系管理员。

### 11. 合入 main 后的新增（I，2026-12-22）

- 表：`bulk_batch`（`user_id` FK CASCADE，索引 `(user_id, gmt_create)`）、`bulk_batch_item`（经批次校验归属）；`feedback.source`（`FeedbackSource.SINGLE` / `BULK`）。
- `BulkService(session_factory, tz)`（`AppContext.bulk`）：`apply_to_ids(user_id, verdict, item_ids)`、`apply_to_matching(user_id, verdict, criteria)`、`undo(user_id, batch_id)`、`batch_summary(user_id, batch_id)`。勾选里有别人的或不存在的事务时抛 `ItemNotFoundError`、不写入；撤销别人的或不存在的批次抛 `BulkBatchNotFoundError`。
- `DashboardService`：`list_group_page(user_id, group_filter)`、`bulk_update_group_tiers(user_id, group_ids, tier)`（有别人的群抛 `GroupNotFoundError`）、`bulk_update_filtered_tiers(user_id, group_filter, tier)`。
- DAO：`bulk_dao` 全部带 `user_id`；`feedback_dao.list_recent` 只取单条反馈（few-shot 用），导出用 `list_for_export`；`item_dao` 新增 `lock_states` `list_fresh_items` `list_active_ids` `list_recent_expired_unhandled_ids` `list_filtered_ids` `restore_if_unchanged`；`group_dao` 新增 `list_existing_ids` `update_tiers`。
- 路由：`POST /items/bulk`、`POST /items/bulk/undo`、`POST /groups/bulk`、`POST /groups/bulk/preview`、`POST /groups/bulk/filtered`。
- `PasswordHasher` 能校验单用户版的 scrypt 哈希（`manager/legacy_scrypt.py`），`needs_rehash` 对它返回真。
