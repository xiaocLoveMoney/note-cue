# Gmail 风格重构：开发契约

目标：界面的布局、配色、交互仿照 Gmail 网页版（日历页仿 Google Calendar）。不使用 Google / Gmail 的名称、logo 和商标，保留 note-cue 自己的标志。

本文与 `docs/design/v2/CONTRACT.md` 冲突时以本文为准；那份里的硬约束（CSP、无 JS 可用、分层、转义、跳转白名单、会话、动效）继续有效。

## 1. 硬约束

1. **CSP**：不能有 `<style>`、`style=`、内联 `<script>`、`on*=`、第三方资源。按数据定位只能用预定义 class。
2. **无 JS 可用**：所有功能靠链接和表单能完成，JS 只做增强。菜单用 `<details data-menu>`。
3. **隔离**：每条读写都带 `user_id`；别人的 id 与不存在一样返回 404。POST 都校验 CSRF。
4. **输入**：长度、范围、枚举都在服务端校验，非法值 422；跳转地址只由校验后的值拼出。
5. **动效**：每个 `transition` / `animation` 都要在 `@media (prefers-reduced-motion: reduce)` 里对同一选择器写 `none`（`tests/test_reduced_motion.py`）。时长、缓动、编排类动效（GSAP）与各界面的动效以 `docs/design/motion/CONTRACT.md` 为准。
6. **颜色**：页面样式只引用 token，不写死颜色；明暗主题都要好看，正文与背景对比度达到 WCAG AA。
7. **可访问**：图标按钮有 `aria-label` 和 `title`；焦点可见；开合状态写 `aria-expanded`；不能只靠颜色区分（未读另有加粗和读屏文字）。
8. **代码规约**：不写魔法值；公开函数写 docstring；不吞异常；测试里不出现像密钥的字面量（运行时用 `secrets` 生成）；不留注释掉的旧代码。
9. **旧功能不能丢**：旧模板上的每个入口、提示、空状态、错误说明都要在新界面里找得到。

## 2. 协作规则

- 所有人共用同一个工作区，分支 `feat/gmail-ui`。**只改自己名下的文件**；要改别人的，写进完成报告。
- **不执行任何 git 写操作**（add / commit / stash / checkout / restore / reset）。提交由协调者做。
- 不碰 `data/`、`.env`，不动已在运行的服务（8101、8102、8103 等端口）。自己起演示服务时用独立临时目录里的库和分配给你的端口，用完关掉。
- 测试只跑自己相关的文件，加 `-p no:cacheprovider`；可以拆开同时跑。全量由协调者跑。
- 别人的部分还没落地导致跑不起来时，先把自己的文件写完，在报告里写明哪些没验证，不要替别人改。
- 完成报告：改了哪些文件、跑了什么（附结果）、没验证的、需要别人配合的。不超过 40 行。

## 3. Token（`static/css/tokens.css` 与 `app-tokens.css`）

保留现有语义变量名和 `.pk-*` 类名，只换值和样式；`--brand-*`、`--chart-*` 与 `data-accent` 删除，用到的地方改用语义变量。

| 变量 | 浅色 | 深色 | 用途 |
|---|---|---|---|
| `--background` `--surface` | `#f6f8fc` | `#1f1f1f` | 页面底、侧栏、顶栏 |
| `--card` `--popover` | `#ffffff` | `#131314` / `#2a2b2d` | 内容大卡片 / 菜单与弹窗 |
| `--foreground` | `#1f1f1f` | `#e3e3e3` | 正文 |
| `--muted-foreground` | `#444746` | `#c4c7c5` | 次要文字、图标 |
| `--muted` `--secondary` `--accent` | `#eef1f6` | `#2d2f31` | 次要底、悬停 |
| `--border` | `#e1e3e8` | `#3c4043` | 分隔线 |
| `--input` | `#747775` | `#8e918f` | 输入框描边 |
| `--primary` / `--primary-foreground` | `#0b57d0` / `#ffffff` | `#a8c7fa` / `#062e6f` | 主按钮、链接 |
| `--destructive` | `#b3261e` | `#f2b8b5` | 危险、逾期 |
| `--success` / `--warning` / `--info` | `#146c2e` / `#8a5000` / `#0b57d0` | `#6dd58c` / `#ffb95c` / `#a8c7fa` | |
| `--nav-active-bg` / `--nav-active-fg` | `#d3e3fd` / `#001d35` | `#004a77` / `#c2e7ff` | 当前导航 |
| `--compose-bg` / `--compose-fg` | `#c2e7ff` / `#001d35` | `#004a77` / `#c2e7ff` | 新建按钮 |
| `--search-bg` | `#eaf1fb` | `#2d2f31` | 搜索框 |
| `--row-unread-bg` / `--row-read-bg` | `#ffffff` / `#f2f6fc` | `#131314` / `#1c1d1f` | 列表行 |
| `--row-selected-bg` | `#c2dbff` | `#1f3b61` | 勾选行 |
| `--row-control` | `#8a8d91` | `#787c80` | 行内勾选框与空心星标的描边 |
| `--row-snippet` | `#5f6368` | `#9aa0a6` | 行内摘要与分类文字 |
| `--row-divider` | `rgb(100 121 143 / 0.14)` | `rgb(227 227 227 / 0.09)` | 行分隔线 |
| `--row-current-bar` | `#0b57d0` | `#a8c7fa` | 键盘焦点行左侧竖条 |
| `--star` | `#f4b400` | `#fdd663` | 星标 |
| `--snackbar-bg` / `--snackbar-fg` / `--snackbar-action` | `#303030` / `#f2f2f2` / `#a8c7fa` | `#e3e3e3` / `#303030` / `#0b57d0` | 提示条 |

- `--row-control`、`--row-snippet` 只配已读、未读行底（对比度分别 ≥ 3:1、≥ 4.5:1）；勾选行与右侧打开的行底色较深，换回 `--input`、`--muted-foreground`。
- 圆角：大卡片 16px，按钮与导航胶囊全圆角，菜单 8px。阴影用 Material 两档：`--shadow-row`（行悬停）、`--shadow-menu`（菜单、弹窗）。
- `data-category`、`data-tone` 的用法不变，配色按 Gmail 标签的浅底深字调。
- 字体：`--font-sans` 为自托管 `Google Sans Flex` 的拉丁子集，后接系统中文字体；字重 400 / 500 / 700。正文 14px。
- 密度 `<html data-density>`：`default`（行高 40px）、`comfortable`（36px）、`compact`（28px），变量 `--row-height`；原有 `--space-row` `--space-gap` `--space-section` `--space-card` `--row-min-height` `--content-padding` 保留。`localStorage` 键不变，旧值 `spacious` 读作 `default`；缺省 `default`。触屏（`pointer: coarse`）行高至少 44px。
- 外壳尺寸：`--topbar-height: 64px` `--sidebar-width: 256px` `--sidebar-collapsed-width: 72px` `--side-strip-width: 56px` `--side-panel-width: 320px` `--quick-settings-width: 304px`。

图标：`_icons.html` 的 `icon(name, class='')` 接口和现有图标名全部保留，形状用 Lucide（ISC，描边 `stroke="currentColor"`），由 `tools/icons/build_icons.py` 生成，不手改；名称映射、生成流程与动画见 `docs/design/motion/CONTRACT.md` 第 4 节。新增：`menu` `star` `star-filled` `snooze` `mark-read` `mark-unread` `edit`（新建）`more`（三点）`help` `chevron-down` `minimize` `expand` `block`（忽略）`calendar-month` `timer` `trash` `plus` `tune`。

## 4. 外壳（事务前台的 `base.html`）

管理后台登录后的外壳不再与这里同构，也不引用 `shell.css`，以 `docs/design/hub-admin/CONTRACT.md` 为准；管理后台未登录的页面仍用下面的 `shell-bare`。

```
.shell
  header.topbar      [data-nav-toggle] 标志 | form.searchbar | .topbar-actions：QQ 状态、帮助、[data-quick-settings]、头像菜单
  .shell-body
    aside.sidebar    a.compose-btn[href=/items/new][data-compose-open]、nav.nav-primary[data-live=nav]、nav.nav-secondary
    main.content#main  内容；默认包在白色圆角卡片里，content-fill 铺满卡片自己管滚动
    aside.side-strip   图标链接 [data-panel-open="agenda"] → /panel
    aside.side-panel[data-side-panel][hidden]
  aside.quick-settings[hidden]   密度、主题、阅读窗格，底部「查看所有设置」；宽度 ≥ 1280px 时内容让出位置，更窄时浮在上面
  .snackbar[data-snackbar]       左下角
```

- 导航顺序：收件箱、已加星标、已延后、今天、日历、全部事务、已归档；分隔线；群分级、QQ 接入、设置；管理（有权限时）。
- 侧栏开合记在 `localStorage["note-cue-sidebar"]`（`expanded|collapsed`），由 `theme-init.js` 首屏前写到 `<html data-sidebar>`；收起后悬停临时展开。
- 宽度 ≤ 1024px 默认收起；≤ 768px 变抽屉，顶栏只留菜单、搜索、头像，新建按钮变右下角悬浮按钮。
- 块：`title` `styles` `scripts` `content` `content_class` 不变；新增 `side_strip`，不需要右侧图标条的页面覆盖为空。
- 有右侧图标条的页面：列表、搜索、详情、日历。
- 未登录页（`shell-bare`）：居中卡片，仿 Google 登录页。

## 5. 数据与规则

`notice_item` 新增：`read_at BIGINT NULL`、`snoozed_until BIGINT NULL`、`is_starred BOOL NOT NULL DEFAULT false`；`group_id` 改为可空，**空值即手动新建**。`bulk_batch_item` 新增 `previous_snoozed_until BIGINT NULL`。迁移 `down_revision = c1f6a9e3d724`；待确认的旧事务 `read_at` 留空，其余填 `gmt_modified`；用户设置 `ui_layout` 改名 `reading_pane`，值 `focus→none`、`triage→right`。可升可降；降级时手动事务的 `group_id` 填 0。

判定都定义在 `dao/item_dao.py`，列表、计数、批量「选择全部」共用：

- **未读**：`read_at IS NULL`，或 `snoozed_until <= now AND read_at < snoozed_until`。
- **延后中**：状态活跃且 `snoozed_until > now`。从收件箱、今天、它们的计数、QQ 切换器的待确认数里排除；日历、ICS、提醒（`list_due_soon`）、每日摘要不排除。
- **延后到点**：状态活跃且 `snoozed_until <= now` → `AgendaBucket.RESURFACED`（「延后到点」），排在所有分组之前。
- 确认、忽略、纠正字段会清空 `snoozed_until`；批量撤销时恢复。
- 改已读、星标、延后**不更新 `gmt_modified`**（批量撤销靠它判断有没有被改过）。
- 群里的更正、改期使事务变化时 `read_at` 置空。
- **自动标已读**：`GET /items/{id}`，以及列表地址明确带合法 `?item=` 时。标为未读后跳转地址不带 `item`。
- **手动事务**：状态 `confirmed`、`is_relevant`、`confidence=1`、已读；来源显示「手动新建」；不进 `list_by_fingerprint` / `list_merge_candidates` 的结果，不产生「已逾期未处理」，不进 few-shot；按 QQ 筛选时不出现；日历、ICS、提醒照常。
- `NavCounts.inbox` 是收件箱列表里的**未读数**；`today` 口径不变（但排除延后中）。

视图字段：`ItemView` 加 `is_unread` `is_snoozed` `is_resurfaced` `is_manual` `snooze_text`（如「明天 08:00」）`snippet`（摘要，单行）；`ListPage` 加 `range_start` `range_end`；`ItemDetail.view` 同口径。`DEFAULT_PAGE_SIZE` 改为 50。

## 6. 路由

| 路由 | 说明 |
|---|---|
| `GET /today /inbox /items /archive /starred /snoozed` | 统一渲染 `lists/list.html`；变量 `listing` `scope` `bulk` `ui` `detail`（仅 `reading_pane=right` 且带合法 `?item=` 时有值，否则 None）及原有筛选变量。`/starred` 按创建时间倒序，含所有状态；`/snoozed` 按到点时间升序。都分页、支持 `qq` |
| `POST /items/{id}/star` | `is_starred=true\|false` + 去向字段 |
| `POST /items/{id}/read` | `is_read=true\|false` + 去向字段 |
| `POST /items/{id}/snooze` | `preset=later_today\|tomorrow\|next_week\|custom\|none`；`custom` 时另带 `until`（`YYYY-MM-DDTHH:MM`，晚于现在、不超过 365 天）和可选的 `utc_offset`（设备比 UTC 早多少分钟，-720 到 840；没有时 `until` 按服务端时区解释）；`none` 取消延后；事务不活跃返回 422 |
| `POST /items/bulk` | 字段 `verdict` 改为 `action`：`relevant` `irrelevant` `read` `unread` `star` `unstar` `snooze`（另带 `preset` / `until`）。前两个走原有批次与撤销；其余不建批次，用 `bulk_notice` 提示结果 |
| `GET /items/new`、`POST /items/new` | 手动新建。字段 `title`（必填）`category` `urgency` `start_time` `deadline` `location` `action_required` `summary` + 去向字段；失败 422 重显表单并保留已填内容；按用户限频，超出 429。成功跳到 `/items/{id}` |
| `GET /panel?month=` | 侧边面板内容 `panel.html`（下一件事、14 天、月历）；可独立打开，`side-panel.js` 取其中的 `[data-panel-body]` 放进面板 |
| `POST /settings/reading-pane` | `reading_pane=none\|right` + `return_to` |
| `POST /settings/appearance` | `layout` 改为 `reading_pane` |

去向字段沿用 `_macros.return_fields`；`ReturnTo` `ListScope` `NavKey` 加 `starred` `snoozed`。`render_page` 给已登录页面注入 `snooze_options`（元素有 `preset` `label` `at_text`；已不适用的预设不列出）。预设时间按用户时区算：今天晚些 = 18:00，已过 17:00 则为 3 小时后，跨过午夜则不提供；明天 / 下周一 = 08:00。

详情页另有 `previous_href` `next_href`（来源列表里的上一条 / 下一条，没有为 None）。

## 7. 列表（`lists/list.html`）

- 工具栏：全选框带下拉（全部 / 无 / 已读 / 未读 / 已加星标 / 待确认 / 已确认）、刷新、更多；有勾选时换成 确认、忽略、标为已读 / 未读、延后、更多（星标）。右侧 `1–50 / 共 57` 与翻页箭头。
- 筛选做成 Gmail 分类标签样式：收件箱按紧急度，全部事务按状态；QQ 标签与排序也在这一带。
- 单行：`勾选 ☆ 来源（160–192px，随列表宽度）● 分类 标题 - 摘要…  时间（至少 96px，与摘要之间留白）`；分类是色点加浅色文字，「即时」「改期 N」是有颜色的字，都不带底色；未读加粗白底，已读常规字重灰底；悬停时时间换成 确认 / 忽略 / 已读未读 / 延后 四个图标。分组标题是一条紧凑标题行：分组名、日期（仅今天、明天）、条数；没有事务的分组不列。分组之间用留白分开，标题行不画线。
- 「今天」页在工具栏与列表之间有一条日概要条（`lists/_day_strip.html`、`css/day-strip.css`、`js/day-strip.js`，数据是 `ListPage.day_strip`），横向滚动，按 12 栅格算宽：今天占 9（几个数与「下一件」），明天露出 3（条数、最早时间），滚过去后明天占 9，逐条排出，事务多时更宽。窄于 44rem（手机、右侧分屏）改为 8 + 4，滚过去后明天占满。
  - 「已逾期」「今天」「延后到点」（为 0 时不显示）与列表分组同口径，「其中已确认」只数「今天」分组；「下一件」与明天的安排按时间落在哪天算，含延后到点的。
  - 滚动容器在 `data-live="days"` 外面，就地替换后滚动位置不变；行先收起、还没提交时，`day-strip.js` 听 `note-cue:swapped` 按列表现在的样子重数。
  - 两端的箭头是指向卡片的页内链接，没有脚本也能用；有脚本时只滚动、不改地址。
- 右侧分屏时列表收窄，行变两行；窄屏同样两行，来源前放彩色首字头像。
- 行标记：`<li class="mail-row" data-row data-bulk-row data-item data-status data-unread data-starred data-created data-vanish>`，行内链接 `a.mail-row-link[data-row-link]`。`data-unread` / `data-starred` 只在成立时出现。
- `live.js` 继续用 `data-live` 区块机制；新增 `data-live-form="state"`（星标 / 已读 / 延后）：先改界面再提交，失败回滚；延后要有「撤销」。
- `_snooze.html`：`snooze_menu(item_id, return_to, return_item=none)` 与 `bulk_snooze_menu()`，内容是 `snooze_options` 加自定义时间，用 `<details data-menu>`。

## 8. 快捷键（`js/keys.js`，全站唯一的单键处理处）

`J`/`K`/`↓`/`↑` 移动，`⏎`/`O` 打开，`U` 返回列表，`X` 勾选（Shift 连选），`* A/N/R/U/S/P/C` 选择，`Y` 确认，`E` 忽略，`S` 星标，`B` 延后，`Shift+I` / `Shift+U` 已读 / 未读，`C` 新建，`R` 纠正字段，`Z` 撤销，`/` 与 `⌘K` 搜索，`G` 再按 `I/S/B/T/C/A` 去收件箱 / 星标 / 延后 / 今天 / 日历 / 全部，`?` 快捷键表。有勾选时动作作用于勾选的。输入框聚焦、输入法组字、按着 ⌘/Ctrl/Alt 时不响应。

## 9. 文件归属

前台路径省略 `src/note_cue/api/`。

| 代号 | 文件 | 端口 |
|---|---|---|
| **A1 数据与列表后端** | `migrations/versions/` 新迁移、`src/note_cue/model/orm.py`、`dao/item_dao.py` `dao/bulk_dao.py`、`service/agenda.py` `dashboard_service.py` `bulk_service.py` `feedback_service.py` `item_service.py` `user_settings_service.py`、新 `service/item_state_service.py`、`consts/*`、`labels.py`、`item_routes.py` `render.py` `settings_routes.py`（外观部分）`deps.py`、`tools/seed_demo.py`；测试 `test_board_web` `test_bulk_actions` `test_bulk_migration` `test_list_feedback_review` `test_tenant_isolation` `test_agenda`，新 `test_item_state*.py` | 8121 |
| **A2 新建与面板后端** | 新 `service/manual_item_service.py`、`compose_routes.py`、`panel_routes.py`、`templates/item_new.html` `panel.html`（先做可用的基础版）、`app.py` 与 `app_context.py` 的注册、`forms.py`、`dao/feedback_dao.py`、`service/account_data_service.py` `mail_template_service.py` `notify_service.py`（仅手动事务的来源显示）；新 `test_manual_item*.py` `test_panel.py` | 8122 |
| **B1 设计系统** | `static/css/tokens.css` `ui.css` `app-tokens.css` `components.css`、`static/fonts/`、`templates/_icons.html`；删除 `static/protokit/`；`tests/test_reduced_motion.py` | 8123 |
| **B2 外壳** | `templates/base.html` `_macros.html` `_qq_board.html`、`css/shell.css` `front.css` `qq-board.css`、`app.js` `theme-init.js` `js/front.js`；hub `templates/base.html` `static/css/hub.css` `static/js/hub.js`、`SHARED_STATIC_FILES`（hub 部分现归 `docs/design/hub-admin/CONTRACT.md`）；测试 `test_web` `test_template_consts` `test_qq_board` | 8124 |
| **C 列表** | `templates/lists/*` `search.html` `_snooze.html`、`css/list.css`（取代 `focus.css` `triage.css` `bulk.css`）、`js/live.js` `bulk.js` `keys.js` `snooze.js`（删除 `triage.js`）；测试 `test_focus_pages` `test_triage_pages` 合并为 `test_list_pages.py`，`test_polish_pages` 的列表部分 | 8125 |
| **D 详情与新建** | `templates/_item_detail.html` `item_detail.html` `item_new.html`、`css/detail.css` `compose.css`、`js/compose.js`；`test_polish_pages` 其余、`test_detail_settings_pages` 的详情部分 | 8126 |
| **E 日历与面板** | `templates/calendar.html` `panel.html`、`css/calendar.css` `panel.css`、`js/calendar.js` `side-panel.js`；`test_calendar_page` | 8127 |
| **F 设置类** | `templates/settings.html` `groups*.html` `_group_quota.html` `qq.html` `_qq_*.html`（除 `_qq_board.html`）、`css/settings.css` `groups.css` `qq-*.css`（除 `qq-board.css`）、`js/groups.js` `qq-*.js` `poll.js`；对应测试 | 8128 |
| **G 账号与管理** | `templates/auth/*` `login.html` `account.html` `error.html` `admin/*`、`css/auth.css` `admin.css`、`js/node-update.js`；hub 其余模板、`admin.css` `nodes.css`、`node-wizard.js`（hub 部分现归 `docs/design/hub-admin/CONTRACT.md`）；对应测试 | 8129 |

阶段 1 同时开 A1、A2、B1、B2、C；看过收件箱效果后开 D、E、F、G。

A2 依赖 A1 的 `orm.py` 与 `consts`：常量放自己新建的 `consts/compose_consts.py`；`group_id` 按可空来写。

## 10. 验收

- 自己名下页面在 浅色 / 深色 × 三档密度 × 1440 / 1024 / 390 宽度下没有错位、溢出、横向滚动。
- 关掉 JS 主流程可用；键盘能走完全部操作。
- 自己名下测试全部通过，`ruff check` 与 `ruff format --check` 无问题。
- 旧选择器、旧文件没有残留引用。
