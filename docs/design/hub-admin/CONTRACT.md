# 管理后台改版：开发契约

目标：把管理后台（`src/note_cue_hub`，下称 hub）从「邮箱的壳装着管理页」改成常见的后台样子：按管理对象分组的侧栏、统一的数据表格、分区清楚的详情页，登录先看到要处理的事。普通用户仍在同一站点管理自己的服务器，但看不到管理后台的外壳。

本文与 `docs/design/gmail/CONTRACT.md` 冲突时，hub 登录后的页面以本文为准；那份里的硬约束（CSP、无 JS 可用、输入校验、颜色、可访问、代码规约）继续有效。hub 的业务规则、权限表、节点协议仍以 `docs/design/multi-user/CONTRACT-P4.md` 为准，本文不改它们。

文中标 **待核对** 的是方案里依据不足、还没有证实的内容，做到那一步时先核对再写代码。

## 1. 硬约束

1. **CSP**：`script-src 'self'; style-src 'self'`。不能有 `<style>`、`style=`、内联 `<script>`、`on*=`、第三方资源；不引入前端框架或组件库；hub 不加载 GSAP。
2. **无 JS 可用**：头像菜单、窄屏侧栏、筛选、排序、分页、危险操作都要能用。JS 只做增强。
3. **权限不因换壳变松**：隐藏入口或区块只是为了好用，每条路由自己校验权限点，Service 层再按库里现在的角色校验一次。模板用 `granted` 决定显示什么，不直接比较角色。
4. **动效**：每条 `transition` / `animation` 在同一文件的 `@media (prefers-reduced-motion: reduce)` 里对同一选择器写 `none`；时长与缓动只用 token。只做悬停变色、菜单和弹窗的短淡入。
5. **颜色只引用 token**，hub 不覆盖任何颜色。`--border` 与底色对比只有约 1.8:1（按 token 色值计算），边框只作装饰，不能单独传达信息。
6. **共享文件走名单**：只能用 `SHARED_TEMPLATES` / `SHARED_STATIC_FILES` 里的事务前台文件，增减要同步测试。改共享文件要连前台测试一起跑，前台外观不能变。
7. **不设计、不实现**：发布或上传版本；远程更新、回滚、重启、改更新方式；展示或保存服务器的域名、IP；「返回前台」链接（hub 不知道前台在哪）。依据 `CONTRACT-P4.md`。
8. 代码规约照旧：不写魔法值，公开函数写文档注释，不吞异常，不用 `| safe`，不留注释掉的旧代码；测试里不出现像密钥的字面量。

## 2. 信息架构与可见性

侧栏定义在 `api/render.py` 的 `CONSOLE_NAV`（`NavGroup` → `NavEntry`）。加一个入口只要：`HubNavKey` 加一个值、分组里加一行、图标由脚本生成；模板不用改。整组都没有权限时连标题一起不显示。

| 分组 | 名称 | 图标 | 地址 | 权限点 | 协管 | 管理员 | 所有者 |
|---|---|---|---|---|:-:|:-:|:-:|
| （无标题） | 概览 | `layout-dashboard` | `/admin` | `user.view_meta` | ✓ | ✓ | ✓ |
| 账号与访问 | 用户（带待审核数） | `users` | `/admin/users` | `user.view_meta` | ✓ | ✓ | ✓ |
| | 邀请码 | `ticket` | `/admin/invites` | `invite.manage` | ✓ | ✓ | ✓ |
| 服务器与版本 | 服务器 | `server` | `/admin/nodes` | `node.view_all` | | ✓ | ✓ |
| | 版本 | `package` | `/admin/releases` | `release.view` | | ✓ | ✓ |
| 系统 | 审计日志 | `history` | `/admin/audit` | `audit.view` | | ✓ | ✓ |
| | 系统设置 | `settings` | `/admin/system` | `system.settings` | | ✓ | ✓ |

- 只有一层，分组标题不可点、不折叠。只有等着人处理的事才配数字（`NavCount`），目前只有待审核。
- 「我接入的服务器」`/nodes`、「我的账号」`/account` 是个人的事，在头像菜单里，不在侧栏。
- 监控看板另行设计，入口预定放在「服务器与版本」组的服务器与版本之间；页面做好之前不加入口。

**两种外壳**由权限决定（`hub_security.is_console_user`，看有没有 `CONSOLE_PERMISSION`，即 `user.view_meta`），不比较角色：

| | 管理端（`data-shell="console"`） | 普通用户（`data-shell="portal"`） |
|---|---|---|
| 侧栏 | 有 | 没有，也没有菜单按钮 |
| 顶栏左侧 | 「管理后台」→ `/` | 「我的服务器」→ `/nodes` |
| 内容 | 铺满 | 居中，最宽 `--page-narrow` |
| `<title>` 后缀 `site_title` | `notice·cue 管理后台` | `notice·cue` |
| `/` 跳到 | `/admin` | `/nodes` |

- 普通用户能看到的页面不出现「管理后台」四个字（`tests/hub/test_hub_shell.py`）。例外：认证器里显示的站点名 `HUB_TOTP_ISSUER` 不改，改了会让已绑定的人对不上号。
- 登录、注册、找回口令的外观不变，仍用共享的 `shell.css` + `auth.css`。强制改口令、强制二步验证的流程不变。
- 不经 `render_page` 的错误页（403、CSRF 失效、422、500）没有登录信息，按未登录的样子显示；404 有完整外壳。

## 3. 外壳结构与 token

```
.shell[data-shell]
  header.topbar      [data-nav-toggle]（仅管理端，≤768px 显示） a.brand | 外观 [data-quick-settings]、details.account-menu[data-menu]
  .shell-body
    aside.sidebar#sidebar   .drawer-head、nav.nav > section.nav-group > h2.nav-group-title + a.nav-item（仅管理端）
    main.content#main
  .shell-scrim[data-drawer-close]（仅管理端）
  aside.quick-settings#quick-settings[hidden]
```

共用的 `app.js` 靠下列标记工作，不能改名：`#sidebar`、`.sidebar .nav-item[href]`、`.topbar`、`#main`、`[data-nav-toggle]`、`[data-drawer-close]`、`#quick-settings`、`[data-quick-settings]`、`[data-quick-settings-close]`、`details[data-menu]`、`.menu-item`、`.top-progress-bar`、`[data-density-choice]`、`[data-theme-choice]`。

**样式加载顺序**（登录后）：`tokens` → `ui` → `app-tokens` → `hub-tokens` → `hub-shell` → `icons-motion` → `components` → `hub` → 页面自己的 → `hub-ui`。`hub-ui.css` 放最后，才能盖住还没迁移的页面用的 `admin.css`、`auth.css`；页面自己的样式要覆盖它时用更具体的选择器。登录后不引用 `shell.css`。

| 文件 | 放什么 |
|---|---|
| `css/hub-tokens.css` | 只覆盖尺寸：顶栏 `--space-12`、侧栏 `14rem`、`--page-narrow: 60rem`、`--radius-xl` / `-2xl` 各降一档、默认档行高 36px。不改颜色 |
| `css/hub-shell.css` | 重置、基础类（`.icon` `.muted` `.mono` `.numeric` `.link` `.visually-hidden` `.js-only`）、外壳 |
| `css/hub-ui.css` | 第 4 节的部件，类名 `hub-` 开头；末尾「过渡」一段在对应页面迁移后删除 |
| `css/hub.css` | 登录前后都要的：焦点、行内错误、确认弹层、整行可点、一次性内容 |

- 密度只有「默认」（36px）与「紧凑」（28px）。以前存过「适中」的浏览器由 `hub.js` 改记为默认。行高不能写在 `:root` 上，触屏 44px 要在 `hub-tokens.css` 里重写，原因见文件注释。
- 侧栏宽屏常驻，不做收起成图标；≤768px 变抽屉，没有脚本时排在内容前面。断点与 `app.js` 一致。
- `.content` 的直接子元素每个占一行，间距是 `--space-section`。

**`render_page` 注入的变量**：`current_user`、`is_console`、`granted`（权限点的值的集合，写 `{% if 'node.view_all' in granted %}`）、`nav_groups`、`nav_counts`、`site_title`。页面要传 `nav`（`HubNavKey` 的值）。

## 4. 通用模式

宏都在 `templates/_ui.html`：`{% import "_ui.html" as hub with context %}`。

| 宏 | 用法 |
|---|---|
| `hub.page_header(title, hint, crumbs, status)` | 页头；页面级操作写在 `call` 块里，主操作放最后。`crumbs` 是（文字, 地址）列表，只有详情页给 |
| `hub.breadcrumb(crumbs, current)` | 面包屑，确认页直接用；上级链接带 `data-back`，有脚本时回到列表仍带原筛选 |
| `hub.status(tone, text)` | 状态标记：图标 + 文字 + 底色 |
| `hub.banner(variant, title, text)` | 操作结果横幅 |
| `hub.panel(title, id, link, count)` | 面板，内容写在 `call` 块里，不嵌套。`count` 可选，是里面有几条：显示在标题后面、不在 `<h2>` 里，读屏念成「4 条」；不传或为 0 时不显示 |
| `hub.view_tabs(label, views, hint)` | 状态视图；`views` 是（文字, 地址, 是否当前, 数量） |
| `hub.filter_bar(action, active, reset_href, hidden)` | 筛选栏；输入框写在 `call` 块里 |
| `hub.data_table(caption)`、`hub.sort_header(text, field, sort, first, class_name)`、`hub.empty_row(columns, text, href, link)`、`hub.pagination(listing)` | 数据表 |

**状态标记的语气**（写错会直接报错）：

| `tone` | 用于 | 图标 | 样式 |
|---|---|---|---|
| `ok` | 正常、可用、已完成 | `check` | success |
| `waiting` | 待审核、待放行 | `clock` | warning |
| `running` | 灰度中、分批推荐中 | `refresh` | 默认蓝 |
| `attention` | 很久没有消息 | `timer` | warning |
| `partial` | 已完成但有失败 | `alert` | warning |
| `problem` | 不正常、已暂停 | `alert` | destructive |
| `stopped` | 已禁用、已断开、已吊销、已撤回 | `block` | secondary |
| `ended` | 已拒绝、已过期、已用完、已被取代 | `x` | secondary |
| `incomplete` | 还没装好 | `more` | outline |

红色只留给要处理的问题。角色用纯文字，不用徽章。

**数据表**：语义化 `<table>`，有 `<caption>`、`<th scope>`；首列是人能读懂的名字并链接到详情，整行可点（`data-row` / `data-row-link`）只是增强。每页 20 条，页脚保留「1–20 / 共 N」。空值显示「—」；空状态写原因和下一步。窄屏用 `.hub-col-wide` 减到 3 列左右（可排序的表头经 `sort_header` 的 `class_name` 传，表头与单元格要一起带），仍放不下就在框内横向滚动，不拆成卡片。

**排序**：查询参数 `sort`，值是字段名，倒序在前面加 `-`（如 `-created`）。取值是枚举白名单，非法值 422，绝不把参数拼进 SQL。换排序、换筛选都回到第 1 页。

**筛选栏**：第一行状态视图，第二行一个 GET 表单。`active` 是正在用的条件个数，不含状态视图。状态视图与排序用 `hidden` 一起带上。下拉加 `data-autosubmit`，按钮保留。视图上的数量不随其他筛选变化，`hint` 写「全部账号中的数量」。搜索框里没有放大镜图标，与效果图不同。窄屏由 `hub.js` 收成「筛选（2）」。

**危险操作**（第二期启用）：

| 级别 | 操作 | 方式 |
|---|---|---|
| 直接执行 | 通过、启用、暂停推荐、发重置邮件 | 点一下，出结果横幅 |
| 确认页 | 拒绝、禁用、强制下线、吊销邀请码 | 说明后果，再点一次 |
| 确认页 + 重新验证 | 修改角色、删除账号、转让所有者、断开服务器、放行、恢复、撤回 | 口令 + 验证码 |

- 确认页与提交同一地址：`GET` 显示，`POST` 执行，两者的权限校验相同，都登记到 `ROUTE_PERMISSIONS`。用 `api/confirm_page.py` 的 `ConfirmPage` + `render_confirm_page`，模板 `confirm.html`；更多输入框写在继承它的模板的 `confirm_fields` 块里。
- 验证失败回到确认页（4xx），`error` 写原因。入口按钮用描边，最后一步才用实底红色；按钮写具体动作，不写「确定」。
- 改发件服务器也要重新输入口令（第三期）。
- 第一期不改任何现有危险操作的行为，仍是弹层与 `<details>`。

**一次性内容**：只在生成它的那次响应里显示，等宽、点一下全选、有脚本时能复制；写明有效期、可用次数、丢了怎么办。明文不进地址、日志、审计。所有 HTML 响应统一带 `Cache-Control: no-store`（`note_cue/api/web_app.py` 的 `apply_security_headers`，已读代码核对）；第二、三期改到这两页时补上邀请码、重置链接各自的断言。

**操作结果横幅**：在页头下面，一页最多一条，不自动消失，下次跳转后不再出现。沿用 `?notice=` 白名单与 `_admin.html` 的 `NOTICES`。

**权限不足**：角色不够时入口、按钮、区块都不显示，服务端仍返回 403；角色够但被规则拦住时写出原因，不放灰按钮。错误页按角色给回去的链接是第二期的事，现在的「返回首页」经 `/` 跳到各自的首页。

## 5. 页面要点

完整线框见设计方案，这里只写不能漏的。

- **概览**：数字（用户、服务器、当前推荐版本、可用邀请码）、待处理、版本推荐、系统状态、最近操作 8 条。协管只有用户与可用邀请码两个数字、待处理、最多 5 个待审核账号。待处理每条直达已筛选好的列表；等待放行的版本只有所有者能处理，对管理员写「等所有者处理」；发件服务器没配置只对所有者显示。「待处理」标题后面显示条数，一条可能涉及几个账号或服务器。没有待处理时写「没有待处理的事项」；从未同步过发布页时写「启动后还没有检查过」。窄屏待处理排在数字前面。不放统计图。
  - 「当前推荐版本」是正在推荐给所有人的版本：先取分批推荐中的，没有时取最近推荐完成的，都没有写「—」。灰度中的还不算，只出现在「版本推荐」面板里。
  - 等待放行的版本有几个时合并成一条（「v0.4.0 等 3 个版本等待放行」），写最新的版本号，链接到版本列表；已暂停的同样合并。只有一个时直达那个版本。
  - 协管的待审核账号表格放在「待处理」面板里，不另起面板。
- **用户列表**：状态视图 + 搜索 + 角色下拉；排序有注册时间、最近登录、用户名，没登录过的排最后。去掉「有 N 个账号等待审核」的黄条。待审核行只放「通过」与「详情」，不放「拒绝」。主操作「生成邀请码」跳到邀请码页。点行内「通过」后回到列表，只保留是不是「待审核」视图，搜索、角色、排序、页码都不保留，留到第二期。
- **服务器列表**：只合并界面，`/nodes` 与 `/admin/nodes` 的地址、权限、查询条件都不合并。没有主操作。比效果图多一列「添加时间」，用来放默认排序的表头，窄屏去掉。状态筛选翻译成 SQL 后必须与 `node_status()` 一致。用户侧去掉大圆图标，满 3 台时不放接入按钮并写明原因。
- **详情页**（第二期）：面包屑 → 标题与状态 → 概要 → 关联信息 → 页尾危险操作。待审核账号不显示强制下线与修改角色。版本详情的「暂停推荐」放标题右侧，一步生效；跳过灰度写「已跳过」。
- **审计日志**（第三期）：时间到秒；动作分组；操作者为空时区分「未登录」「服务器」「系统」；默认全部时间。
- **系统设置**（第三期）：注册、发件服务器、版本灰度各一个地址；管理员只看得到注册，不提另外两项。
- **我的账号**（第三期）：四个标签与系统设置同款，地址不变。

## 6. 文件归属与接口（第一期）

路径省略 `src/note_cue_hub/`；写「共享」的在 `src/note_cue/`。**只改自己名下的文件**，要改别人的写进报告。

| 会话 | 文件 |
|---|---|
| **W0 地基**（已完成） | `templates/base.html` `_ui.html` `confirm.html` `admin/_admin.html`；`static/css/hub*.css`（`hub-overview.css` 除外）`static/js/hub.js`；`api/render.py` `app.py` `hub_security.py` `confirm_page.py`、`node_routes.py` 的首页跳转；`consts/web_consts.py`；`tools/icons/*` 与产物；本契约；`tests/hub/test_hub_shell.py` |
| **W1 概览** | `api/admin_overview_routes.py`、新 `service/overview_service.py`、`templates/admin/overview.html`、新 `static/css/hub-overview.css`、`dao/release_dao.py`、共享 `dao/invite_dao.py`（只加函数）、新 `tests/hub/test_overview.py` |
| **W2 用户列表** | `templates/admin/users.html`、`api/admin_user_routes.py`、共享 `dao/user_dao.py`（只加带默认值的字段）、新 `tests/hub/test_users_list.py` |
| **W3 服务器列表** | `templates/admin/nodes.html` `nodes/index.html` `nodes/_nodes.html`、`api/admin_node_routes.py`、`dao/node_dao.py`、`service/node_state.py`、`consts/node_consts.py`、`static/css/nodes.css`、新 `tests/hub/test_nodes_list.py` |

`test_admin_pages.py`、`test_admin_permissions.py`、`test_admin_releases.py`、`test_hub_foundation.py`、`test_hub_shell.py` 由协调者合并：各会话把新用例写进自己的文件，要改这几个里的断言时写进报告。W1 填好概览后，`test_hub_shell.py` 里对区块标题的断言仍要成立（标题与顺序不变）。

约定的签名（改之前先找协调者）：

```python
# W3 提供给 W1。先交这一个，W1 才能接上。dao/node_dao.py
async def count_by_status(session: AsyncSession, now: int) -> dict[NodeStatus, int]: ...
# 五个状态的键都在，没有的为 0。与 node_status() 用同一组样例断言一致，边界取恰好 NODE_STALE_MINUTES。

# W3 自用。sort 不传时保持现在的「新建的在前」
class NodeSort(StrEnum): ...        # name / -name / last_seen / -last_seen / created / -created
@dataclass(frozen=True, slots=True)
class NodeQuery:
    page: int
    size: int
    status: NodeStatus | None = None
    version: str = ""
    policy: UpdatePolicy | None = None
    keyword: str = ""               # 服务器名字或主人用户名，包含匹配，通配符要转义
    sort: NodeSort = NodeSort.CREATED_DESC
async def list_page(session: AsyncSession, query: NodeQuery, now: int) -> Page[Node]: ...

# W1。共享 dao/invite_dao.py，只加不改
@dataclass(frozen=True, slots=True)
class UsableInvites:
    count: int
    nearest_expiry: int | None      # 都不过期或一个都没有时为 None
async def summarize_usable(session: AsyncSession, now: int, *, created_by: int | None = None) -> UsableInvites: ...
# 协管传自己的 id，只数自己生成的；管理员以上不传。「可用」的条件与 count_usable_by_creator 共用一份。

# 收口时加的。共享 dao/audit_dao.py，只加不改。概览的「最近操作」用它，Service 里不写查询
async def list_recent(session: AsyncSession, limit: int) -> list[AuditLog]: ...
# 新的在前，不数总条数；limit 只能是 1 到 MAX_RECENT_LOGS_LIMIT（100），超出抛 ValueError。

# W2。共享 dao/user_dao.py，只加不改
class UserSort(StrEnum): ...        # created / -created / last_login / -last_login / username / -username
# UserQuery 末尾加 sort: UserSort = UserSort.CREATED_DESC；默认的结果与现在的 id 倒序相同。
# last_login 显式写 NULLS LAST：SQLite 与 PostgreSQL 的缺省顺序不同。末位再按 id 排，翻页才稳定。
```

- `NodeStatus` 现在定义在 `service/node_state.py`，DAO 不能依赖 Service：W3 把它移到 `consts/node_consts.py`，`node_state.py` 改为从那里导入，原来的导入路径继续可用。
- 列表地址（W1 的待办、侧栏都会链接过来）：`/admin/users?status=pending`，`/admin/nodes?status=unhealthy`、`?status=stale`；其余参数见第 4 节。
- `OverviewService` 由 `app_context.py` 统一构造，路由用 `context.overview`。
- 概览里待放行、已暂停的版本用现有的 `release_dao.list_by_states`。概览的权限点是 `user.view_meta`，各区块在 Service 里再按自己的权限点取数，没有权限的不查。

## 7. 测试与验收

- 先写失败的用例再实现。跑测试加 `-p no:cacheprovider`；全量由协调者跑。
- 每条新增的 `/admin` 路由登记到 `ROUTE_PERMISSIONS`；`admin_*_routes.py` 里不比较角色。
- 必跑：`tests/hub`，以及改了共享文件时的 `tests/test_web.py`、`test_icons.py`、`test_reduced_motion.py`、`test_settings_motion.py`、对应 DAO 的前台测试；`ruff check` 与 `ruff format --check`。
- 筛选、排序、计数要在 SQLite 与 PostgreSQL 上都对（测试库地址见 `tests/fakes.py` 的 `test_database_url`）。
- 浏览器走查：所有者、协管、普通用户；明暗、1440 与 390 宽、紧凑档、键盘、关掉脚本；没有 CSP 报错与控制台报错。自己起实例、用临时库与自己的端口，用完只关自己起的。
- hub 静态文件有 10 分钟浏览器缓存（`max-age=600`），走查改过的样式要强制刷新。

## 8. 分期

| 期 | 内容 |
|---|---|
| 一 | W0 外壳、概览框架、共用部件；W1 / W2 / W3 并行 |
| 二 | 用户详情、服务器详情（两种视角）、版本列表与详情、确认页接到真实操作、错误页按角色给链接 |
| 三 | 审计日志、系统设置、邀请码、我的账号；之后去掉 hub 对共享 `admin.css` 的引用与 `hub-ui.css` 的过渡段 |
| 四 | 窄屏、键盘、无脚本、明暗对比度逐页走查；README 截图 |

## 9. 待核对

- 「用户觉得后台奇怪」主要来自外壳与首页，是盘点时的推断，用户没有逐条说过。
- 惯例调研来自网页摘要，没有逐页核对原文。
- 对比度只按 token 色值算过主要组合（都高于 4.5:1），没有在真实页面上测，也没有测悬停与禁用态。
- 管理员角色的界面在第一期 W0 只由测试覆盖，没有在浏览器里登录看过。
