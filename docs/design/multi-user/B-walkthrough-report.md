# B 走查与文档报告（多用户第一期收尾）

日期：2026-12-21。

## 走查环境

- 临时目录里的 SQLite 库；`SESSION_SECRET`、owner 初始口令、OneBot token 在运行时用 `secrets` 生成，只放在一个内存里的保管进程中，不写进任何文件。
- 端口：看板 18471，`mock_onebot_server` 13901。`LLBOT_WEBUI_URL` 指向一个没有服务的端口，没有连真实 LLBot。工作目录用临时目录，没读仓库里的 `.env`、`data/` 和 `config/*.yaml`。
- 浏览器用 Orca 内置浏览器。第二个会话（owner 与同学同时在线）用的是隔离的浏览器配置。
- 没配系统 SMTP。`PUBLIC_BASE_URL=http://127.0.0.1:18471`。
- 截图在协调会话的草稿目录 `walk/shots/`，共 70 张，按步骤编号。

## 走过的流程与结果

| 步骤 | 结果 |
|---|---|
| owner 首次登录 | 被带到改口令页；改完后被带到开二步验证页 |
| 开 TOTP | 恢复码只在开启后的响应里显示一次，刷新后只显示「剩余恢复码 8 个」 |
| `/admin` 生成邀请码 | 明文只显示一次，列表里只有编号和备注 |
| 退出后用邀请码注册 | 提示「注册申请已提交，管理员审核通过后就可以登录」；没配 SMTP 时不提发信，和契约一致 |
| 待审核账号用正确口令登录 | 提示「账号正在等待管理员审核」；用户名和邮箱两种登录标识结果相同 |
| owner 审批 | 提示「审批结果邮件没有发出（系统发件服务器或站点地址未配置…），请另行通知对方」，说法清楚 |
| 新账号登录 | 空看板，侧栏没有「管理」，显示「QQ 未连接」 |
| 设置页七个标签各保存一次 | 外观、模型、邮件（收件、个人 SMTP、模板）、Bark、画像、日历、网络都正常保存。模型、邮件、Bark 的测试按钮在没填时给出「需要先填写…」 |
| 画像 | 保存后再打开，内容还在 |
| 日历重置 | 订阅地址只显示一次，用 curl 取 ICS 得到 200 |
| 代理 | 内网地址被拒，提示「该地址指向内网、本机或保留地址」；非法协议被拒，提示应有的写法；合法地址保存后页面只显示 `socks5://主机:端口`，输入框不回填；测试失败时提示「出口连接失败」（修过，见问题 1）；清除正常 |
| 新账号打开 `/qq` | 显示「QQ 接入将在下一版开放」 |
| 账号页导出 | 下载 `note-cue-export-<用户名>.json`，顶层键是 `format_version` `exported_at` `account` `profile` `groups` `items` `feedback`，没有密钥 |
| owner 把新账号提升为 staff | 要当前口令加验证码；提示「对方需要重新登录」 |
| staff 登录 | 被强制先开 TOTP |
| staff 的权限 | 能进「用户」「邀请码」，标签栏只有这两项；邀请码页只列自己建的；看 owner 的详情页时没有任何操作按钮。直接输 `/admin/system` `/admin/audit` `/admin/announcements` 都返回 403「没有权限访问这个页面」 |
| owner 禁用 staff | staff 那边的旧会话下一次请求就被送回登录页；再登录时提示「账号已被停用，请联系管理员」 |
| 找回口令页 | 没配 SMTP 时显示「暂时不能自助找回。请联系管理员为你生成重置链接」 |
| 重置页 | 无效令牌显示「链接无效或已过期」。owner 启用账号后生成重置链接（只显示一次），用它设新口令后跳到登录页「口令已重置」；同一链接再打开显示无效。令牌放在表单隐藏字段里提交，表单的 action 不带令牌 |
| 系统公告 | owner 发布后，owner、staff、普通用户的每个页面顶部都能看到（未登录的登录页也显示） |
| 注销 | 降回普通用户后注销，跳到登录页「账号已注销」 |
| 窄屏（390×844） | 登录、注册、看板、设置、`/admin` 用户列表都没有整页横向溢出；用户表格、设置和管理的标签栏在各自的容器里横向滚动；侧栏变成顶部横条，「账号」「管理」和退出按钮都能点到 |

核对项：

- 页面里没有对非 owner 显示「.env 里的值」，模板里相关文案都已按 `overview.is_trusted` 分支；没有「全局口令」「config/profile.yaml」。
- 除问题 1 外没有 500。owner 视角把看板、搜索、群分级、QQ、设置、账号和五个管理页各打开一遍，都正常。
- 两个浏览器页面的控制台都没有 CSP 报错或其他错误。
- 服务日志里搜了走查中用到的全部口令、令牌、TOTP 密钥、邀请码、代理口令、日历 token、重置令牌，都没有出现；也没有出现完整邮箱。代理只以 `socks5://example.com:1080` 的脱敏形式出现。看板的访问日志是关闭的。口令和令牌只出现在设计上就带令牌的地址里（重置链接、日历订阅地址）。

## 发现并修复的问题

### 1. 代理测试在对端不是 SOCKS5 代理时返回 500

- 现象：网络标签保存 `socks5://…@example.com:1080`（对端不是 SOCKS5 服务）后点「测试出口连接」，页面变成 500 错误页，日志里是 `unhandled ProtocolError on POST /settings/proxy/test`。
- 原因：SOCKS 握手收到不合格的应答时，socksio 抛 `socksio.exceptions.ProtocolError`，httpx 不把它包装成自己的异常。路由只捕获 `EgressError` 和 `httpx.HTTPError`，所以漏掉了。Bark 推送走同一个客户端，`BarkNotifier` 只捕获 `httpx.HTTPError`，遇到这种代理也会把异常抛出去。
- 改动：`manager/egress.py` 新增 `_ProxyErrorTransport`。`UserHttpClients` 给配了代理的客户端都套上它，把 `SOCKSError` 转成 `httpx.ProxyError`（错误信息是固定文本，不带对端应答）。注入的假传输层也会套上它，所以测试能覆盖到。`tests/test_egress.py` 新增 `test_socks_handshake_error_becomes_proxy_error`。改完重新走查，页面提示「出口连接失败」，日志是一条 warning：`error=ProxyError`。

### 2. 账号页和管理后台的角色名不一致

- 现象：owner 在账号页显示为「站长」，管理后台的用户列表和详情里是「所有者」；staff 在账号页是「协管员」，管理后台是「协管」。
- 原因：`account.html` 和 `admin/_admin.html` 各写了一份 `ROLE_LABELS`。
- 改动：`templates/account.html` 的 `ROLE_LABELS` 改成和管理后台一致（普通用户 / 协管 / 管理员 / 所有者），并注明要和 `admin/_admin.html` 保持一致。没有测试断言这些文字。

### 3. 没配发信服务时，「重发验证邮件」按钮是灰的，但没有说明原因

- 现象：账号页的邮箱显示「未验证」，「重发验证邮件」不能点，页面上没有任何说明。同学不知道是自己的问题还是站点的问题，也不知道会不会影响使用。
- 原因：模板在 `is_mail_available` 为假时只给按钮加了 `disabled`。
- 改动：`templates/account.html` 在邮箱未验证且站点没配发信服务时，在邮箱一栏下加一行说明：「站点还没有配置发信服务，暂时发不了验证邮件；不影响登录和使用，配好后再来这里重发。」

### 4. 公告管理页写的是「最多同时显示几条最新的」

- 现象：上限写成「几条」，管理员不知道发第几条时旧的会被挤掉。
- 原因：模板里写死了这句文案，没用常量 `MAX_ACTIVE_ANNOUNCEMENTS`（3）。
- 改动：`api/admin_routes.py` 的 `_render_announcements` 把 `max_active` 传给模板；`templates/admin/announcements.html` 改成「同时生效的超过 3 条时只显示最新的 3 条」，数字取自常量，模板头部的变量注释也一起更新了。

### 5. 首次部署漏填 `DASHBOARD_PASSWORD` 时，没有任何提示

- 现象：owner 没有口令、`DASHBOARD_PASSWORD` 又为空时，启动成功，但谁也登录不了，日志里什么都没有。这是读 `BootstrapService` 时发现的，写 README 的「首次部署」一节时需要说清楚。
- 改动：`service/bootstrap_service.py` 的 `_apply_password` 在这种情况下记一条 warning，说明在 `.env` 里填上后重启。行为没有变化。

## 已处理（原「待定」，2026-12-21 协调者裁定后全部修改）

走查时列了六条待定，协调者裁定后都改了。每条都配了测试。

1. **注册页的隐私说明**
   - 原状：写的是「服务器会保存你之后接入的 QQ 登录会话与群消息，只有你自己能看到」。
   - 改动：`templates/auth/register.html` 改成与 README 一致的说法，拆成两段。第二段是：服务器会保存你的账号、设置、密钥的密文和群消息，从下一版起还会保存你接入的 QQ 登录会话；其他用户和管理员在页面上看不到这些内容，但部署这台服务器的人掌握数据库与密钥，技术上能读到。
   - 测试：`tests/test_auth_flow.py::test_register_page_states_what_the_server_keeps`。
2. **原样保存默认邮件模板会变成「已自定义」**
   - 原因：`normalize_template` 本来就会把「与默认模板相同」的内容存成空串。但浏览器提交文本框时换行是 CRLF，逐字比较不相等，于是被当成自定义存下。
   - 改动：`service/mail_template_service.py` 新增 `is_default_template(source)`，先统一换行、去掉首尾空白再比较，两个 `normalize_template*` 都改用它。与默认相同时存空串，原来存过的自定义也随之清掉。`api/settings_routes.py` 判断「已自定义」标签时也用它，以前存下的、实际等于默认的模板显示「默认」。
   - 测试：`tests/test_mail_template.py::test_default_template_submitted_by_browser_is_not_custom`，`tests/test_web.py::test_saving_default_template_clears_custom`（先存自定义，再用 CRLF 提交默认模板，库里变空、页面不显示「已自定义」）。
3. **被挡登录的审计原因**
   - 复查结果：`AuthService.authenticate` 本来就在口令正确、状态不允许登录时往 `login.failure` 的 detail 里写 `reason`（`pending` / `disabled` / `rejected`）。走查时没看到，是因为用户详情页的「最近的相关记录」表不显示 detail；审计日志页是显示的。
   - 改动：行为不用改，只补测试锁定。返回给用户的提示没变。
   - 测试：`tests/test_auth_flow.py::test_blocked_login_audit_records_reason`。三种状态各跑一次，用邮箱登录。断言：输错口令那条没有 `reason`；口令正确那条的 `reason` 是状态枚举值；登录标识已脱敏；detail 里没有完整邮箱，也没有口令。
4. **公告只给已登录用户看**
   - 改动：`api/render.py` 的 `render_page` 在未登录时注入空的 `announcements`，并更新了 docstring。
   - 测试：`tests/test_admin_web.py::test_announcement_only_shown_to_logged_in_users`。已登录的普通用户能看到；未登录打开 `/login`、`/register`、`/forgot-password`、无效的 `/reset-password` 都没有公告条。
5. **重置链接无效页加「重新找回口令」**
   - 改动：`api/auth_routes.py` 新增常量 `FORGOT_PAGE_PATH`；`_render_notice` 加了仅限关键字的可选参数 `retry_href`；`reset_page` 和 `submit_reset` 的令牌无效分支各加一个参数，传入这个地址。`templates/auth/notice.html` 在有 `retry_href` 时显示链接。
   - 没动的部分：重置页本身（`auth/reset.html`）和重置逻辑都没改。
   - 测试：扩展了 `tests/test_auth_flow.py::test_reset_page_rejects_bad_token`，GET 和 POST 两种无效情况都要带 `href="/forgot-password"`。
6. **窄屏 `/admin` 用户表格**
   - 改动：`templates/admin/users.html` 把列顺序改成用户名、角色、状态、昵称、邮箱、二步验证、注册时间、最近登录。昵称、二步验证、注册时间三列加了 `admin-col-optional` 类，`css/admin.css` 在已有的 `@media (max-width: 720px)` 里隐藏它们。布局还是原来那张表，只是窄屏少了三列。
   - 测试：`tests/test_admin_web.py::test_users_table_keeps_key_columns_first_on_narrow_screens`，断言前三列的顺序、次要列带这个类、窄屏样式里有隐藏规则。

这一轮跑过的命令：

| 命令 | 结果 |
|---|---|
| `pytest tests/test_auth_flow.py tests/test_admin_web.py tests/test_mail_template.py tests/test_web.py tests/test_settings.py tests/test_account_pages.py tests/test_template_consts.py tests/test_reduced_motion.py tests/test_network_guard.py` | 188 passed |
| 全量 `pytest -q --ignore=tests/eval` | 1155 passed，4 skipped |
| 对本轮改过的 Python 文件跑 `ruff check` 与 `ruff format --check`（`auth_routes`、`render`、`settings_routes`、`mail_template_service` 和四个测试文件） | 通过 |
| `ruff check src tests migrations` | 9 条，都不在本轮改的文件里，是 F 正在改的文件：`admin_routes` 的 import 排序、`security` / `auth_consts` / `mailer` 的行长、`totp_service.py` 的 F821 `TotpAlreadyEnabledError` 未定义，以及 `fakes.py` 和三个测试文件的老问题 |

这一轮没在浏览器里复看窄屏表格，只靠测试检查了结构和样式规则。

## 文档

- `README.md`：
  - 开头改成多用户的说法：邀请注册加审批、不对公众开放；写明第一期只有 owner 接着 QQ。
  - 新增「账号与角色」一节：角色表、管理端可见范围、注册与审批流程、首次部署怎么建 owner、从单用户版升级后数据的去向。
  - 「隐私与安全」新增「服务器上保存了什么」：账号、设置、密钥密文、群消息，以及第二期起会保存的 QQ 登录会话。另写了隔离与出站地址限制，并改掉「回环和内网地址照常允许」「所有端口只绑定 127.0.0.1」等过时的说法。
  - 「快速体验」「本地开发」「邮件对接」「QQ 接入」「运行设置」「服务器部署」「当前状态」按现状改写，加了 `docs/deploy.md` 的链接。
- `.env.example`：逐项对照了 `config.py` 的 `Settings`。
  - 补上漏掉的 `DEEPSEEK_BASE_URL`，`LLBOT_INSTANCE` 以注释形式列出。
  - `OWNER_*`、`DASHBOARD_PASSWORD`、`SESSION_SECRET`、`PROFILE_PATH` / `GROUPS_PATH`、`QQ_PUSH_*` 的说明按现状改写，「站长」统一成「所有者」。
  - 文末新增「从单用户版升级时含义变了的变量」。没有变量被删除，只是有几个的含义变了。
  - `PUBLIC_BASE_URL`、`POSTGRES_*`、`NOTE_CUE_DOMAIN` 是 F 已经加好的，核对无误。
- `docs/roadmap.md`：
  - 新增「多用户化」一节：三期的状态和链接。第二期写的是契约已定稿、代码未开始，原型在 `deploy/llbot-slot/`、`deploy/proxy-slot/`。
  - 旧条目「config/groups.yaml 重启后以配置文件为准」补注已改。

## 改动的文件

- 第二轮（处理待定）修改：`templates/auth/register.html`、`templates/auth/notice.html`、`api/auth_routes.py`、`api/render.py`、`api/settings_routes.py`、`service/mail_template_service.py`、`templates/admin/users.html`、`static/css/admin.css`、`tests/test_auth_flow.py`、`tests/test_admin_web.py`、`tests/test_mail_template.py`、`tests/test_web.py`
- 修改：`src/note_cue/manager/egress.py`、`tests/test_egress.py`、`src/note_cue/api/templates/account.html`、`src/note_cue/api/admin_routes.py`（只改 `_render_announcements` 与 import）、`src/note_cue/api/templates/admin/announcements.html`、`src/note_cue/service/bootstrap_service.py`、`README.md`、`.env.example`、`docs/roadmap.md`
- 新建：本报告 `docs/design/multi-user/B-walkthrough-report.md`
- 没动：`tests/test_tenant_isolation.py`、`tests/test_permission_matrix.py`、`.github/workflows/ci.yml`、`deploy/deploy.sh`、`_qq_password_login.html`、真实 `.env` 与 `data/`

## 跑过的命令与结果

| 命令 | 结果 |
|---|---|
| `pytest tests/test_egress.py tests/test_settings.py tests/test_pipeline_tenancy.py`（修问题 1 之后） | 116 passed |
| `pytest tests/test_egress.py tests/test_account_pages.py tests/test_admin_web.py tests/test_settings.py tests/test_auth_flow.py tests/test_multi_user_migration.py` | 192 passed |
| `pytest tests/test_egress.py tests/test_account_pages.py tests/test_settings.py tests/test_multi_user_migration.py tests/test_template_consts.py tests/test_network_guard.py` | 130 passed |
| 全量 `pytest -q --ignore=tests/eval` | 1120 passed，13 failed，4 skipped |
| 对我改过的 Python 文件跑 `ruff check` 与 `ruff format --check` | 通过 |

全量的 13 个失败都不在我改的范围内，是走查期间别的会话正在改的内容：

- `test_permission_matrix` 11 个，涉及新权限点 `user.reset_link_view`、`system.smtp` 和 `/admin/system/smtp/test`；
- `test_admin_rank_rules::test_reset_link_stores_only_digest`：`ResetMailUnavailableError`；
- `test_admin_web::test_system_from_name_rejects_control_chars`。前面跑 `test_admin_web` 时它还是通过的。

`ruff check src tests migrations` 当时还有 8 条，都在别的会话的文件里：`admin_routes.py` 里别人新加的 `AppContext` import 排序、`security.py` / `auth_consts.py` / 若干测试的行长。`ruff format --check` 有 4 个文件没格式化，不是我的文件。

走查中途，有会话给 `app_user` 加了 `account_key` 列：ORM 先改了，迁移晚一些才补上。那段时间我起的服务重启后在 `get_owner` 报 `no such column`。迁移补上之后，我换了新库复验问题 2、3、4，都已生效。

## 没做完或没验证的

- 真实发信：没配 SMTP，所以邮箱验证邮件、审批结果邮件、自助找回邮件的发送和链接都没验证，只验证了没配 SMTP 时的降级提示。
- 没有走 admin 角色的账号；转让所有者、删除账号（管理端）、关闭注册、审计页筛选都没在浏览器里点。
- 注销时输错口令的服务端提示没看到：验证码字段是必填，浏览器先拦下了。
- 代理测试成功的情况（需要一个真实可用的代理）没验证。
- 没在 PostgreSQL 上起服务走查。
