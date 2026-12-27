# 多用户化第一期安全审阅（R）

日期：2026-12-21。范围：工作区里 `src/` 与 `migrations/` 的未提交改动与新文件（`git diff` + `git status --short`）。只读审阅，没有改任何代码。各会话报告里写的「已覆盖」没有作为依据，结论都来自读代码或自己写的验证脚本。

标记说明：**已验证**表示用脚本或 pytest 复现过；**仅读代码判断**表示没有运行验证。验证脚本放在会话草稿目录（`chat-scratch/…/rreview/`），没有放进仓库。

## 结论速览

| 级别 | 条数 | 编号 |
|---|---|---|
| 高 | 1 | H1 |
| 中 | 5 | M1–M5 |
| 低 | 8 | L1–L8 |

**高危项摘要**

- **H1**：SQLite 部署下删除账号后 id 会被复用，被删账号手里的旧 Cookie 能直接登录成下一个注册并通过审批的新用户，看到并修改他的全部数据。已验证。

---

## 高

### H1 SQLite 下账号 id 复用，已删除账号的旧 Cookie 接管新账号（已验证）

- 位置：
  - `src/note_cue/model/orm.py:89`：`AppUser.id` 是普通的 `Integer` 主键。
  - `migrations/versions/c5e8a1d4f7b2_multi_user.py:150`：建 `app_user` 时没有 `sqlite_autoincrement=True`。
  - `src/note_cue/api/security.py:171-177`：会话是否有效只比较 `user_id` 和 `session_version`。
  - `src/note_cue/dao/user_dao.py:310-317`：删除账号。
- 原因：SQLite 的 `INTEGER PRIMARY KEY` 不带 `AUTOINCREMENT` 时，新行的 id 取「当前最大 rowid + 1」，所以删掉 id 最大的账号后，下一个新账号会拿到同一个 id。会话 Cookie 是客户端保存的签名 Cookie，服务端只凭 `(user_id, session_version)` 认人。新账号的 `session_version` 从 1 开始，审批时加一变成 2；一个正常注册、审批、登录过的旧账号，手里的 Cookie 也正好是 `(N, 2)`。
- 复现：
  1. 普通用户 A（当前 id 最大）注册、审批通过后登录，保存好自己的 Cookie。
  2. A 执行 `POST /account/delete` 自助注销（被管理员删除也一样）。
  3. B 注册，拿到同一个 id，staff 审批 B。
  4. A 拿第 1 步保存的 Cookie 请求 `GET /account`，看到的是 B 的账号页，之后可以读写 B 的事务、设置、导出，也能改 B 的口令。
- 验证：`test_r_idreuse.py`（草稿目录），断言「旧 Cookie 看不到 B 的用户名」失败，页面侧栏显示了 B 的用户名。PostgreSQL 的序列不会回收 id，不受影响；默认的小规模部署用的是 SQLite。
- 建议：
  1. `app_user` 加 `sqlite_autoincrement=True`（ORM 的 `__table_args__` 与迁移都要改，SQLite 下需要重建表）。
  2. 另加一层与 id 无关的绑定：会话里再存一个随机的账号标识（例如在 `app_user` 新增建号时生成的 `session_salt`，或把 `gmt_create` 一起写进会话并比对），`_load_current_user` 时一并校验。
  3. 补一条回归测试：删号、新建同 id 账号后，旧 Cookie 必须 303 到 `/login`。

---

## 中

### M1 转让 owner 后，按角色生效的个人配置与 QQ 接入跟着转到新 owner，造成跨用户数据流动（部分已验证）

- 位置：
  - `src/note_cue/service/user_settings_service.py:350-371`：`_owner_defaults` 每次读取时按 `role == owner` 判断。
  - `src/note_cue/service/bootstrap_service.py:68`：取当前 owner。
  - `src/note_cue/service/bootstrap_service.py:146-152`：`_apply_calendar_token`。
  - `src/note_cue/main.py:68-69`、`src/note_cue/app_context.py:121`：启动时取 owner 的 id。
  - `src/note_cue/api/qq_routes.py:79`、`src/note_cue/api/qq_device_routes.py:70`：QQ 页只认 `is_owner`。
- 问题：环境变量里的个人项（`MAIL_TO`、`BARK_*`、`DEEPSEEK_*`）、QQ 接入以及 `CALENDAR_TOKEN` 都是运维者（原 owner）本人的东西，但代码是按「当前谁是 owner」来决定给谁用：
  1. 转让后，新 owner 没有自己填收件地址时，他的事务提醒会发到原 owner 的 `MAIL_TO` 与 Bark 设备，模型调用也用原 owner 的模型 key 计费。原 owner 自己反而失去这些默认值。
  2. 重启后，`bootstrap` 返回新 owner 的 id，`AppContext.ingest` 改为给新 owner 建：原 owner 那个 QQ 号的群消息从此写进新 owner 的账号。新 owner 也能在 `/qq` 操作原 owner 的 LLBot（退出登录、快速登录、看群列表）。
  3. 新 owner 没有日历 token 时，`bootstrap` 会把 `CALENDAR_TOKEN` 的摘要写给新 owner，原 owner 手里的旧订阅地址从此导出新 owner 的日程。
- 复现（第 1 点）：`MAIL_TO` 配为运维者的邮箱，owner 把 owner 转让给普通用户 B，之后 `current_recipient(B)` 返回运维者的邮箱。见 `test_r_owner_transfer.py`，断言失败，输出 `newcomer recipient before/after: None op…@example.com`。第 2、3 点仅读代码判断。
- 建议：
  1. 环境变量个人项只认「迁移时的初始 owner」：第一次启动时把它们写进该用户的 `user_setting`（加密）之后不再读环境变量；或者在 `app_setting` 记下首个 owner 的 id，按 id 判断，不按角色判断。
  2. `bootstrap` 只在 owner 是迁移产生的占位账号时导入 `CALENDAR_TOKEN`。
  3. 转让 owner 前在页面上明确提示 QQ 接入的归属；第一期可以先禁止在已接入 QQ 时转让，或者转让后 QQ 接入仍归原账号（第二期槽位按 `user_id` 绑定时一并解决）。

### M2 个人 SMTP 主机只在保存时校验，发信前不复验；系统 SMTP 完全不过 EgressPolicy（仅读代码判断）

- 位置：
  - `src/note_cue/service/user_settings_service.py:497-498`：只在保存时 `check_host`。
  - `src/note_cue/manager/notifier.py:168-200`：`EmailNotifier.send` 直接 `send_email`。
  - `src/note_cue/manager/mailer.py:67-72`：`smtplib` 自己解析并连接。
  - `src/note_cue/api/settings_routes.py:330-344`：发信测试。
  - `src/note_cue/service/system_settings_service.py:125`：系统 SMTP 的保存。
  - `src/note_cue/api/admin_routes.py:649`：系统 SMTP 的发信测试。
- 问题：契约第 16 条要求「保存时和每次使用前」都校验，但模型与 Bark 在使用前复验了，SMTP 没有。端口只排除了 0，任何端口都能填。
- 复现：
  1. 普通用户把个人 SMTP 主机填成自己控制的域名，保存时让它解析到公网 IP。
  2. 之后把 A 记录改成 `127.0.0.1` 或内网地址。
  3. 反复调用 `POST /settings/mail/test`，按用户冷却，没有每小时上限。看「已发送 / 发送失败」的提示，就能探测内网主机与端口；连上之后 `smtplib` 会把 `EHLO`、`AUTH <用户名> <口令>`、`MAIL FROM` 等用户可控的行发给目标服务，构成跨协议请求。
- admin（不是 owner）在 `/admin/system` 填系统 SMTP 时没有任何出站校验，同样可以用 `/admin/system/smtp/test` 探测内网。另外，系统 SMTP 由 admin 掌握，就能截获任何人的找回口令邮件：对同级 admin 或 owner 发起 `/forgot-password`，令牌经 admin 自己的 SMTP 服务器发出，拿到后就能改掉对方的口令。对方开了 TOTP，所以不能登录，但口令被改、对方被锁在门外。
- 建议：
  1. `EmailNotifier.send` 与发信测试在连接前对个人 SMTP 调 `check_host`。
  2. 更稳的做法是自己解析一次、校验后按 IP 连接，TLS 的 `server_hostname` 仍用原主机名。
  3. 系统 SMTP 的保存与测试同样过 `check_host`（只有 owner 放行），或把 `system.settings` 收紧为只有 owner 能改 SMTP 主机。

### M3 模型地址、Bark 地址、代理主机存在 DNS 重绑定窗口（仅读代码判断）

- 位置：`src/note_cue/manager/egress.py:10`（文件说明里自认这个局限）、`:196`、`:255`、`:386-401`（行号按审阅收尾时其他会话改过之后的版本）；`src/note_cue/manager/llm_client.py:244-245`；`src/note_cue/manager/notifier.py:142-143`。
- 问题：`check_url` 用 `getaddrinfo` 解析一次，httpx 连接时再解析一次。攻击者控制的域名用 TTL 为 0 的记录让两次解析结果不同，就能让服务端请求打到 `127.0.0.1`、`169.254.169.254` 或 compose 内网。代理主机只在建客户端时校验一次，之后客户端会被缓存复用，每次新建连接都重新解析，窗口更大。
- 复现：普通用户把模型接口地址填成 `http://rebind.attacker.example/`，第一次解析返回公网 IP，之后返回 `172.x` 上 LLBot 或数据库的地址；在设置页点「测试连接」，或等流水线自动调用。由于不跟随重定向，响应体不会原样回显，但可以借此对内网发 POST 并凭成功或失败来探测。
- 已核实不构成绕过的情况：
  - 不跟随重定向：自建 `httpx.AsyncClient` 默认 `follow_redirects=False`，openai SDK 只在它自己默认的客户端上打开跟随。
  - 十进制、十六进制、`127.1`、IPv4 映射的 IPv6、NAT64、6to4、`100.64/10`、`198.18/15`、`fd00::/8`、`::` 都会被拒（`egress_probe.py`）。
  - `0177.0.0.1` 在 macOS 上通过了校验（被解析成 177.0.0.1），但 httpx 拒绝这种写法，不能利用。
  - 配了代理时，连不上会报错，不回落直连。
- 建议：用自定义传输层把 `check_host` 解析出的 IP 钉住再连接（httpcore 的 `network_backend` 包一层，按校验通过的 IP 连接，`Host` 头与 SNI 保留原主机名）；代理主机同理，或者在每次 `for_user` 时都复验。

### M4 staff 生成的重置链接显示给操作者本人，可接管任何没开 TOTP 的普通用户（仅读代码判断）

- 位置：`src/note_cue/service/user_admin_service.py:379-416`、`src/note_cue/api/admin_routes.py:371-385`、`src/note_cue/service/auth_service.py:610-641`。
- 问题：`POST /admin/users/{id}/reset-link` 把一次性重置链接明文显示给操作者。staff 自己打开链接、设一个新口令，就能用目标账号登录，看到他的事务、群、画像、设置，并做导出。这违背了 README 的决策「任何角色都只能看别人的账号元数据」。普通用户不强制开 TOTP，所以大多数人都暴露在这条路径上。审计里会留下 `user.reset_link` 与 `password.reset`，但这是事后追查，不能防止。
- 建议（需要协调者或用户拍板，这是契约层面的取舍）：
  1. 配了系统 SMTP 时，链接只发到目标用户的邮箱，不显示给操作者。
  2. 没配 SMTP 时才显示，并把目标账号标记为「下次登录先改口令」。
  3. 或者限定只有 admin 及以上能生成链接。

### M5 收件地址不验证 + 系统 SMTP 兜底，普通用户可以用站点邮箱给任意地址发内容可控的邮件（仅读代码判断）

- 位置：`src/note_cue/api/settings_routes.py:278-292`（改收件地址）、`:330-344`（发信测试）、`:349-365`（HTML 模板）；`src/note_cue/service/user_settings_service.py:387-390`（个人 SMTP 不完整时回落系统 SMTP）。
- 问题：普通用户可以把 `mail_to` 填成任何地址（不需要验证），把 HTML 邮件模板改成任意内容（沙箱渲染，但正文完全可控），再调发信测试。这样就是用站点的系统邮箱对外发钓鱼邮件。频控只有按用户的冷却，没有每小时上限和按 IP 的上限；多个账号叠加，会让系统发件域名进垃圾邮件黑名单，连带影响验证与找回邮件。
- 建议：
  1. 走系统 SMTP 时，收件地址只能是该账号已验证的邮箱，或者要先验证新填的地址。
  2. 发信测试加每小时上限（按用户、按 IP 各一份）。
  3. 系统 SMTP 发出的提醒邮件只用默认模板，或者在邮件头部固定标注发起账号。

---

## 低

### L1 迁移 c5e8a1d4f7b2 在 SQLite 上中途失败后不能重跑（已验证）

- 位置：`migrations/versions/c5e8a1d4f7b2_multi_user.py` 的 `upgrade()`、`migrations/env.py`。
- 现象：在 `361ed094ab61` 的库上用触发器让最后一步（删除 `app_setting` 的旧键）失败，`app_user` 等新表已经提交（SQLite 的 DDL 在没有显式事务时自动提交），业务表的改动却回滚了，`alembic_version` 仍是旧版本。去掉触发器重跑，报 `table app_user already exists`，应用无法启动，只能手工删表。业务数据没有丢失。验证脚本见 `migration_reentry.py`。PostgreSQL 的 DDL 有事务，理论上会整体回滚，这一点没有实测。
- 建议：`env.py` 在 SQLite 上显式 `BEGIN`（SQLAlchemy 文档里 pysqlite 的「可序列化隔离 / SAVEPOINT」做法：在 `connect` 事件里把 `isolation_level` 设为 None，在 `begin` 事件里发 `BEGIN`），让整个迁移在一个事务里；或者在 `_create_user_tables` 前检查表是否已存在，做成可重入。部署脚本升级前先备份 `data/note_cue.db`。

### L2 开启 TOTP 时不检查是否已开启，开关 TOTP 也不吊销其他会话（仅读代码判断）

- 位置：`src/note_cue/api/account_routes.py:296-318`、`src/note_cue/dao/user_dao.py:256-267`。
- 问题：`/account/totp/enable` 只要会话里有一份没过期的加密种子，就会覆盖已有的 TOTP 密钥和恢复码，而且不要求当前口令。
- 场景：用户在设备甲打开过绑定页（甲的 Cookie 里因此带着种子），随后在设备乙完成绑定。开启 TOTP 不加 `session_version`，所以甲的会话仍然有效；拿到甲 Cookie 的人可以直接重新绑定 TOTP、换掉恢复码，不需要口令。
- 建议：已开启时拒绝 enable；开启、关闭 TOTP 后把 `session_version` 加一，并为当前请求重新 `start_session`。

### L3 登录锁定可被用来持续锁住他人账号（仅读代码判断）

- 位置：`src/note_cue/api/auth_routes.py:197-204`、`src/note_cue/api/security.py:249-289`。
- 问题：按账号的锁定与来源 IP 无关。任何人每 5 分钟对某个用户名错 5 次，就能让该账号一直登不上。用户名和邮箱是两个独立的计数键，只锁其中一个时，受害者还能用另一个登录。
- 建议：
  1. 按账号的锁定改成「账号 + 来源 IP」组合，另设一个更高的全局按账号阈值。
  2. 或者锁定期间仍允许已开 TOTP 的账号继续登录。
  3. 计数键统一用库里的用户 id，查不到账号时再用登录标识。

### L4 日历订阅地址用请求的 Host 头拼接（仅读代码判断）

- 位置：`src/note_cue/api/settings_routes.py:464-471`，`f"{request.base_url}…"`。
- 问题：与契约第 10 节「链接一律用 `public_base_url`」不一致。目前只显示给发起请求的本人，页面 `no-store`，不构成对他人的攻击。但在反向代理没有改写 Host 的部署里，用户会拿到错误的域名。
- 建议：有 `public_base_url` 时优先用它。

### L5 导出与邀请码没有数量和频率上限（仅读代码判断）

- 位置：
  - `src/note_cue/api/account_routes.py:340-350`：导出没有频控。
  - `src/note_cue/service/account_data_service.py:25-28`：单次导出上限是 5 万条事务加 5 万条反馈，在内存里拼成带缩进的 JSON。
  - `src/note_cue/service/invite_service.py`：`create` 不限制每人的邀请码条数。
- 问题：任何登录用户都能反复导出，消耗内存和 CPU。staff 能无限生成邀请码，每个最多 `MAX_INVITE_USES` 次。
- 建议：导出加按用户冷却，并改成流式输出；每个操作者「有效邀请码」的条数设上限。

### L6 调度任务逐个用户串行执行，一个用户的慢接口拖住所有人（仅读代码判断）

- 位置：`src/note_cue/scheduler.py:32-54`。
- 问题：用户可以把 Bark 地址或模型地址指向自己控制的慢速服务器（每次都卡到超时，模型调用还会重试），`for_each_active_user` 串行执行，其他用户的提醒、摘要就会被推迟。第一期非 owner 没有 QQ 消息，影响主要在提醒与摘要；第二期每人接 QQ 后影响会放大。
- 建议：给每个用户的任务设总时限（`asyncio.timeout`），并用有上限的并发（契约里第二期本来就要求「并发数有上限」）。

### L7 找回口令存在时间差，可借此判断账号是否存在（仅读代码判断）

- 位置：`src/note_cue/service/auth_service.py:573-592`。
- 问题：账号存在时要多做一次令牌写库和一次审计写库（发信已经放到响应之后），账号不存在时只做一次查询，两者耗时有毫秒级差别。按 IP 每小时 10 次的上限大大限制了采样次数，实际利用价值低。
- 建议：账号不存在时也做一次等价的写库，或者把令牌生成也放进后台任务。

### L8 审计页与系统设置页只有 Web 层校验（仅读代码判断）

- 位置：
  - `src/note_cue/api/admin_routes.py:540-568`：`audit.list_page` 与 `list_for_target`。
  - `src/note_cue/api/admin_routes.py:571-603`：`system_settings.overview()`。
- 问题：这两处服务层没有再按库里的角色校验一次。契约第 4 条的「两层」只明确要求「操作别人账号」的方法，所以这里不算违约。不过等级降低后，旧请求里缓存的 `CurrentUser` 不会过期，好在每个请求都会重新读库，目前没有可利用的路径。
- 建议：读取类管理接口也经 `load_actor` 做一次校验，保持一致。

---

## 审过、没有发现问题的部分

- **租户 DAO**：7 个租户 DAO 加上 `user_setting_dao` 与 `profile_dao`，逐个函数核对过，查询、更新、删除都带 `user_id` 条件。插入类函数由调用方填 `user_id`，Service 层的调用里也都填了。`item_source` 写入前会校验事务和消息都属于同一个用户。DAO 以外没有 `session.get`、裸 `update` / `delete`，也没有 `text()` 拼接的 SQL。排序字段走白名单，搜索用 `contains(autoescape=True)`。
- **按 ID 取不到一律 404**：事务详情、反馈、群分级三条路径都是 `user_id` 加主键一起查，查不到返回 404，不区分「不存在」与「不是你的」。
- **CSRF**：用 AST 扫描了 `api/*_routes.py` 里的全部 POST 处理函数，都调用了 `verify_csrf`，包括 `/logout`。Cookie 设了 `SameSite=Lax`，登录成功和改口令后都会换新会话，没有会话固定问题。
- **会话吊销**：禁用、拒绝、改口令、重置口令、改角色、强制下线、转让 owner、退出登录都会把 `session_version` 加一。登录态每个请求都重新读库，只认 `active` 状态的账号。TOTP 第二步完成后，`finish_login` 会再确认一次账号仍是 `active`。
- **两道门**：只放行改口令、开 TOTP 与登出这几个固定路径，前缀匹配要求后面紧跟 `/`。`/qq*` 与设备路由另挂了 `require_qq_access`。ICS 凭 token 访问、不受两道门约束，这符合设计，而且只导出 `active` 账号的数据。
- **TOTP 与恢复码**：同一时间步不能重复使用（带条件的 UPDATE）；恢复码只存摘要，用乐观锁保证只能用一次；验证码比较用常量时间。登录第二步、敏感操作的二次验证、注销各有失败频控。
- **令牌**：邀请码、邮箱验证令牌、重置令牌、日历 token 都只存 SHA-256 摘要。邀请码与令牌的消耗都是带条件的 UPDATE，只能用一次。重置成功后会作废该用户其余的重置令牌。邮件里的链接用 `public_base_url` 拼接，不用 Host 头。
- **SecretBox.for_user**：HKDF 的 `info` 是 `前缀/<user_id>`，全局密钥用的是另一个 `info`，不同用户之间互相解不开。迁移前用全局密钥加密的 owner 密钥，由 `bootstrap` 改用按用户密钥重新加密。
- **XSS**：Jinja 开着自动转义，模板里没有 `|safe`、`Markup`，也没有关闭自动转义的地方。公告、昵称、邀请码备注、群名都是转义后输出的。用户邮件模板在 `ImmutableSandboxedEnvironment` 里渲染。CSP 只允许同源资源，不允许内联脚本。
- **管理端可见字段**：列表里的邮箱做了脱敏，详情页只有元数据和统计数。审计 `detail` 只记脱敏后的登录标识和非敏感字段。日志里没有口令、令牌、完整邮箱、代理口令。代理地址的显示与日志都只有 `协议://主机:端口`。
- **等级规则**：每个管理动作都在服务层重新读出操作者并校验权限点和等级（严格高于目标、不能操作自己、owner 不可被操作）。改角色、删除用户、转让 owner 都要求二次验证。
- **分页与输入长度**：页码上限是 `MAX_PAGE_NUMBER`，每页条数固定；表单字段都有 `max_length`；画像最多 50 条，每条最长 100 字。

## 跑过的命令

| 命令 | 结果 |
|---|---|
| `PYTHONPATH=. .venv/bin/pytest -q -s --rootdir=. -c pyproject.toml <草稿>/test_r_idreuse.py` | 1 failed（复现 H1） |
| `PYTHONPATH=. .venv/bin/pytest -q -s --rootdir=. -c pyproject.toml <草稿>/test_r_owner_transfer.py` | 1 failed（复现 M1 第 1 点） |
| `.venv/bin/python <草稿>/egress_probe.py` | 21 种写法中只有 `0177.0.0.1` 通过校验，而 httpx 拒绝这种地址，不能利用 |
| `.venv/bin/python <草稿>/migration_reentry.py` | 首次升级失败后 `app_user` 已存在、业务表回滚，重跑报 `table app_user already exists`（L1） |
| 用 AST 扫描全部 POST 路由是否调用 `verify_csrf` | 没有遗漏 |

验证只用了临时目录里的 SQLite，没有碰 `.env` 和 `data/`，也没有起 Docker 容器。

## 没做或没验证的

- PostgreSQL 路径：迁移的事务性、id 不复用这两点只是按 PostgreSQL 的语义推断，没有起库实测。
- M1 的第 2、3 点（重启后 QQ 消息归属、`CALENDAR_TOKEN` 转给新 owner），以及 M2–M5、L2–L8，都是读代码得出的判断，没有写脚本复现。
- 没有审 `tools/migrate_sqlite_to_pg.py` 的数据搬迁正确性，只确认了它会对齐序列。
- 没有审 `deploy/`、`compose.yaml` 与 Caddy 的配置。可信代理与 `client_ip` 按契约留到第三期。

## 处理结果

2026-12-21，由 F 按协调者的决定修复。每条都配了回归测试。

**回归测试怎么核实的**：
- H1、M1 第 1 点由 R 的草稿脚本改写而来，修复前已确认失败。
- 其余用例是按修复前的代码逻辑写的。这些文件不在版本库里，没有修复前的版本可以回滚，所以没有逐条回滚重跑，只核对了修复前的代码路径会让断言失败。

**最终验证**：
- SQLite：全量 `pytest -q` 全部通过；`ruff check`、`ruff format --check` 通过。
- PostgreSQL 18.7（本机 Docker 临时容器，用完已删）：迁移测试与下列改动涉及的测试共 664 项通过，跳过 1 项。跳过的是 L1 的故障注入用例，它只在 SQLite 上跑。

| 编号 | 结果 | 改了什么 | 回归测试 |
|---|---|---|---|
| H1 | 已修 | 报告三条建议都做了：<br>① `app_user` 用 AUTOINCREMENT：ORM `__table_args__` 加 `sqlite_autoincrement`；迁移 `c5e8a1d4f7b2` 建表时加上它，之后对 `app_user` 的 batch 改表也带 `table_kwargs`，SQLite 重建表时不会丢掉。<br>② 新增 `app_user.account_key`：建号时随机生成，与 id 无关，带唯一约束；`start_session` 写进会话，`_load_current_user` 用常量时间比较校验。<br>③ 迁移直接改 `c5e8a1d4f7b2`，没有新建迁移。<br>文件：`model/orm.py`、`consts/auth_consts.py`、`consts/web_consts.py`、`api/security.py`、`migrations/versions/c5e8a1d4f7b2_multi_user.py`、`tests/fakes.py` | `tests/test_account_identity.py`：`test_deleted_account_cookie_cannot_take_over_next_account`、`test_session_with_other_account_key_is_rejected`；`tests/test_multi_user_migration.py::test_deleted_user_id_is_not_reused` |
| M1 | 已修 | **初始 owner 的记录**：`app_setting.initial_owner_id` 记初始 owner，首次 `bootstrap` 时写入（`insert_if_absent`），之后不变。<br>**按 id 判断**：环境变量个人项、画像与群配置导入、`CALENDAR_TOKEN`、旧密钥重新加密、第一期 QQ 接入（`ingest`、QQ 私聊推送、`/qq*` 的访问判断、导航里的 OneBot 状态），全部改为按这个 id 判断，不再看角色。<br>**账号删除后**：`bootstrap` 返回 None，默认值不再给任何人，`IngestService(user_id=None)` 进入未绑定状态。<br>**改名**：`AppContext.owner_id` 改为 `operator_id`，`build_context` 的关键字参数同步改名，测试里的调用一并改了。<br>**页面**：转让页加了一句说明「环境变量里的个人配置与 QQ 接入留在原部署者的账号」。<br>**文档**：CONTRACT.md 硬约束 11、接口登记 0 / 1 / 4 / 8，CONTRACT-P2.md 的「第一期代码现状」、迁移、`build_context`、已定事项 3 / 12 都已同步。<br>文件：`service/bootstrap_service.py`、`service/user_settings_service.py`、`dao/app_setting_dao.py`、`consts/setting_consts.py`、`app_context.py`、`main.py`、`manager/notifier.py`、`api/qq_device_routes.py`、`api/qq_routes.py`、`api/render.py`、`templates/admin/user_detail.html` | `tests/test_owner_transfer_binding.py`（3 条：转让后默认值留在原账号；重启后日历 token 与 QQ 不归新 owner；初始 owner 删除后不给任何人） |
| M2 | 已修 | **个人 SMTP**：<br>新增 `UserSettingsService.get_mail_route`，每次发信与发信测试前都用 `EgressPolicy.resolve_allowed` 重新解析、校验主机，把 IP 填进 `SmtpConfig.connect_address`。<br>`mailer` 用子类覆盖 `smtplib` 的 `_get_socket`，按这个 IP 建 TCP 连接；SSL 与 STARTTLS 的 `server_hostname` 仍是原主机名。<br>`EmailNotifier` 改为只收一个 `MailRouteProvider`。<br>**系统 SMTP**：新增权限点 `system.smtp`，只给 owner。SMTP 的保存拆成 `POST /admin/system/smtp`（`UserAdminService.update_system_smtp`），发信测试也改要 `system.smtp`；`/admin/system` 只剩注册开关，仍是 admin；admin 看到的页面不显示 SMTP 区，服务层返回给 admin 的 overview 里 SMTP 字段也清空了。<br>CONTRACT.md 的权限矩阵与路由表已同步。<br>文件：`manager/mailer.py`、`manager/egress.py`、`manager/notifier.py`、`service/user_settings_service.py`、`service/user_admin_service.py`、`api/admin_routes.py`、`api/settings_routes.py`、`templates/admin/system.html`、`consts/auth_consts.py` | `tests/test_egress_pinning.py`：`test_personal_smtp_is_rechecked_and_pinned_before_every_send`、`test_mailer_connects_to_pinned_address_not_the_hostname`、`test_ssl_smtp_uses_original_hostname_for_tls`、`test_admin_does_not_see_or_change_system_smtp`；路由权限由 T 的 `tests/test_permission_matrix.py` 覆盖 |
| M3 | 已修 | 先查了 httpcore 1.0.9 / httpx 0.28 的文档与已装源码：<br>• `httpcore` 的三种连接池（直连、HTTP 代理、SOCKS 代理）都用 `_network_backend.connect_tcp(host, port)` 建连接；<br>• TLS 的 `server_hostname` 取自请求地址里的主机名，`Host` 头也来自请求地址，与连接用的 IP 无关；<br>• `httpx.AsyncHTTPTransport` 不接受 `network_backend` 参数。<br>做法：<br>• 新增 `PinnedNetworkBackend`：解析一次、校验，再按通过校验的 IP 连接；不通过时抛 `httpcore.ConnectError`，httpx 会转成 `httpx.ConnectError`。<br>• 新增 `PinnedHTTPTransport`：构造后替换连接池的 `_network_backend`；属性不存在就抛错，并有测试守着，升级 httpx / httpcore 时会第一时间发现。<br>• `UserHttpClients` 对非 owner 一律用它。模型调用（openai SDK 经 `http_client=` 传入）、Bark、设置页的「测试代理」都走这条路径。<br>• 配了代理时 TCP 只连代理，钉住的就是代理主机，目标主机由代理去连。<br>文件：`manager/egress.py` | `tests/test_egress_pinning.py`：`test_rebinding_to_loopback_after_check_never_connects`（假解析器第一次给公网、第二次给 127.0.0.1，请求不会打到第二个地址）、`test_connects_to_checked_ip_and_keeps_host_header`、`test_proxy_host_is_pinned_and_target_is_left_to_the_proxy`、`test_user_http_clients_resolve_through_policy_at_connect_time`、`test_pinned_transport_replaces_backend_of_every_pool_kind` |
| M4 | 已修 | **配了系统发信**（系统 SMTP 与 `PUBLIC_BASE_URL` 都配了）：staff 及以上点「发送重置链接到对方邮箱」后，经 `AuthService.send_admin_reset_mail` 只发到目标的注册邮箱，页面只提示已发送；发送失败就作废这枚令牌。<br>**没配**：只有 owner（新权限点 `user.reset_link_view`）能生成并看到链接；其他角色的按钮换成「未配置发信，请联系站长」，直接 POST 也被拒。<br>两种情况都写审计 `user.reset_link`，`detail.delivery` 记 `mailed` / `shown`。<br>CONTRACT.md 第 10 节与权限矩阵说明已同步。<br>文件：`service/user_admin_service.py`、`service/auth_service.py`、`api/admin_routes.py`、`templates/admin/user_detail.html`、`templates/admin/_admin.html`、`app_context.py` | T 的 `tests/test_permission_matrix.py::test_reset_link_delivery`（3 个管理角色 × 配 / 没配发信）、`test_plain_user_cannot_request_reset_link`；`tests/test_admin_rank_rules.py::test_reset_link_stores_only_digest` 改成按 owner 取链接 |
| M5 | 已修 | **收件地址**：走系统 SMTP 时，收件地址固定为已验证的注册邮箱，没验证就不发；自定义收件地址只在配了完整个人 SMTP 时生效。<br>**设置页**：「收件邮箱」下写明了这一规则。<br>**频控**：发信测试在原有冷却之外加了每小时上限，按用户、按 IP 各一份，常量 `MAIL_TEST_ACCOUNT_MAX_PER_HOUR`、`MAIL_TEST_IP_MAX_PER_HOUR` 在 `consts/web_consts.py`。<br>**需要协调者确认的例外**：owner 走系统 SMTP 时仍发到自己填的地址。理由有二：系统 SMTP 本来就由 owner 配置，借它发信没有越权；单用户部署里 owner 的注册邮箱是 `OWNER_EMAIL`，没走过验证，严格执行的话部署者升级后就收不到提醒。如果要求 owner 也严格执行，只需改 `get_mail_route` 里的一行，并给 owner 补一个验证邮箱的入口。 | `tests/test_egress_pinning.py`：`test_system_smtp_only_reaches_the_verified_registration_email`、`test_mail_test_has_hourly_account_limit` |
| L1 | 已修 | `migrations/env.py` 在 SQLite 上按 SQLAlchemy 文档 SQLite 方言一节「Enabling Non-Legacy SQLite Transactional Modes」的做法改：`connect` 事件里把驱动的 `isolation_level` 置为 None，`begin` 事件里发 `BEGIN`。这样建表、改表与数据回填在同一个事务里，中途失败会整体回滚，去掉故障后可以直接重跑。R 的 `migration_reentry.py` 修复后的输出是 `app_user exists: False`，重跑成功。 | `tests/test_multi_user_migration.py::test_failed_upgrade_can_be_rerun` |
| L2 | 已修 | 已开启 TOTP 时拒绝 `/account/totp/enable`，返回 409。服务层的 `set_totp` 也改成带条件的 UPDATE，只在还没开启时写入，否则抛 `TotpAlreadyEnabledError`。开启、关闭 TOTP 都把 `session_version` 加一，并为当前请求重建会话。<br>文件：`dao/user_dao.py`、`service/totp_service.py`、`api/account_routes.py`、`api/render.py`（`HTTP_CONFLICT`） | `tests/test_account_pages.py`：`test_stale_setup_seed_cannot_rebind_totp`、`test_enable_refused_when_already_enabled`、`test_disable_totp_revokes_other_sessions` |
| L3 | 已修（改动约 60 行，没超过 100 行） | **计数键**：按账号的计数键统一成库里的用户 id，查不到账号时才用登录标识（`AuthService.login_lock_key`），所以用户名与邮箱共用一份计数。<br>**锁定**：按账号的锁定改成「账号 + 来源 IP」；另加一个不分来源的按账号锁定，阈值 `LOGIN_ACCOUNT_GLOBAL_MAX_FAILURES = 50`。<br>旧用例 `test_login_locks_by_account_across_ips` 断言的正是被改掉的行为，已改写。<br>文件：`api/auth_routes.py`、`service/auth_service.py`、`consts/web_consts.py` | `tests/test_auth_flow.py`：`test_attacker_ip_cannot_lock_out_the_account_owner`、`test_login_locks_by_account_across_many_ips` |
| L4 | 已修 | 日历订阅地址在配了 `public_base_url` 时用它拼，没配才退回请求地址。文件：`api/settings_routes.py` | `tests/test_settings.py::test_calendar_url_uses_public_base_url_not_host_header` |
| L5 | 已修 | **导出**：按用户冷却，`EXPORT_COOLDOWN_SECONDS = 60`。输出改成 `StreamingResponse`，逐条序列化输出，不再在内存里拼一整串带缩进的 JSON。读库仍是一次读出（上限不变），这一点没改。<br>**邀请码**：每个操作者手里的可用邀请码（未吊销、未过期、还有次数）上限 `MAX_USABLE_INVITES_PER_CREATOR = 20`，达到上限返回 429 并提示。<br>文件：`api/account_routes.py`、`dao/invite_dao.py`、`service/invite_service.py`、`api/admin_routes.py`、`templates/admin/_admin.html` | `tests/test_account_pages.py::test_export_contains_own_data_without_secrets`（追加：紧接着再导出得 429，不再写审计）；`tests/test_admin_web.py::test_usable_invites_per_creator_are_capped` |
| L6 | 未修（按决定） | 第二期调度改为有上限的并发，并给每个用户的任务设总时限，可以覆盖这一条。CONTRACT-P2.md 的 `scheduler.py` 一节与验收 R-3 已加上指向本条的说明，以及常量 `TENANT_JOB_TIMEOUT_SECONDS`。 | — |
| L7 | 已修 | 找回口令的查账号、发令牌、写审计、发信全部放进响应之后的后台任务（`AuthService.request_and_deliver_reset`），响应耗时与账号是否存在无关。文件：`api/auth_routes.py`、`service/auth_service.py` | `tests/test_auth_flow.py::test_forgot_password_does_account_work_after_the_response`（包一层 ASGI 记下响应何时发完，断言账号相关的工作都在那之后） |
| L8 | 已修 | 审计页、用户详情里的审计记录、系统设置页的读取改经 `UserAdminService.list_audit_page` / `list_audit_for_target` / `system_overview`，服务层按库里的角色用 `load_actor` 再校验一次。文件：`service/user_admin_service.py`、`api/admin_routes.py` | `tests/test_admin_rank_rules.py::test_read_only_admin_pages_recheck_role_in_service` |

**没做或要注意的**：
- **等待 TOTP 那一步没有绑定账号标识**：登录第二步（等验证码）的会话标记仍只存用户 id。它有效期很短，而且要接管还得知道新账号的 TOTP 验证码，所以没有一并改。
- **初始 owner 在运行中被删除**：要等下次重启，`bootstrap` 才会返回 None。在这之前，QQ 采集仍按原 id 写库，会因外键失败而报错。数据不会落到别人名下，但日志里会有报错。
- **M3 依赖 httpx / httpcore 的内部结构**：做法依赖连接池的 `_network_backend` 属性，这是内部属性。升级时 `test_pinned_transport_replaces_backend_of_every_pool_kind` 会先失败，提醒重新核对。
- **M5 owner 例外待确认**：见上表 M5 一行。
