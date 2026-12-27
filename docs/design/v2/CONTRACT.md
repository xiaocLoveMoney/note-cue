# 看板 v2 开发契约

设计稿在本目录（`1-today-focus.png` … `6-groups.png`）。图里的日期和个别错字是生成模型随手填的，只看布局和风格；文案以代码里的正确中文为准。

## 硬约束

1. **CSP**：`style-src 'self'; script-src 'self'`。页面里不能有 `<style>`、`style=` 属性、内联 `<script>`、`on*=` 事件属性、任何第三方资源。需要按数据定位或定高的地方（日历块、柱状图）只能用预定义的 CSS class（如 `.bar-h-0` … `.bar-h-10`），进度条用 `<progress>`。`tests/test_web.py::test_pages_follow_strict_csp` 会检查。
2. **无 JS 可用**：所有功能靠链接和表单就能完成；JS 只做增强（键盘、聚焦、主题切换）。
3. **分层**：`api/`（路由）→ `service/` → `dao/`，方向不能反。SQL 一律参数化。
4. **颜色**：只用 ProtoKit token（`static/protokit/`，不要改）和 `static/css/app-tokens.css` 里的变量，不写死颜色。明暗两套主题都要好看。
5. **转义**：模板自动转义，不用 `|safe`。群号、QQ 号只显示尾号（`| mask_id`）。
6. **跳转**：反馈后的去向只能是 `ReturnTo` 枚举值；不要把用户输入拼进跳转地址。
7. **代码规约**：不写魔法值（提成常量）；公开函数写 docstring；不吞异常；测试里不写像密钥的字面量（运行时用 `secrets` 生成）。
8. 板式（聚焦 / 分诊）与主题（浅 / 深）互相独立：每种板式都要在两种主题下检查。
9. **会话**：会话带版本号（`app_setting.session_version`，会话里是 `SESSION_VERSION_KEY`），登出时递增，旧 Cookie 和升级前没有版本号的 Cookie 一律按未登录处理。登录态统一用 `api/security.py` 的 `is_session_valid`（`require_login` 与 `render_page` 都用它）；模板里用 `render_page` 给出的 `is_session_valid`，不要自己读 `request.session`。
10. **请求体上限**：`MAX_REQUEST_BODY_BYTES`（1 MB），超出返回 413，带安全响应头。
11. **动效**：样式里的 `transition` / `animation` 都要在 `@media (prefers-reduced-motion: reduce)` 里对同一选择器关掉，`tests/test_reduced_motion.py` 逐个样式文件检查。

## 路由与模板

| 路由 | 模板 | 主要变量 |
|---|---|---|
| `/today` `/inbox` `/items` `/archive` | 聚焦板式 `lists/focus.html`；分诊板式 `lists/triage.html` | `listing` `scope`；聚焦另有 `rail` `stats`；分诊另有 `detail`；收件箱有 `urgency` `urgencies` `inbox_sort` `inbox_sorts`（`?sort=` 取 `InboxSortField`：`urgency` 默认按时间分组，`deadline` `created` 平铺排序，与 `/items` 一样不分组；非法值 422）；全部事务有 `status` `sort` `statuses` `sorts`。`/items` `/archive` 页码超过总页数时 303 到最后一页。聚焦板式右栏月历用 `?month=YYYY-MM` 翻月（年份同日历页 `MIN_CALENDAR_YEAR`–`MAX_CALENDAR_YEAR`，非法值回落本月、不报错），翻月链接用 `page_url` 保留其他参数 |
| `/items/{id}?from=` | `item_detail.html`（内容在 `_item_detail.html`） | `detail` `calendar_sync`（`CalendarSyncState`，宽版右栏「日历」卡片）`back_href` `back_label`（`from` 取 `ReturnTo` 中有列表地址的值，含 `search`；缺省或非法回 `/`、文字「返回」）。列表、搜索、日历、右栏里链到详情页都带 `?from=` |
| `/calendar?view=&date=` | `calendar.html` | `calendar` `views` |
| `/search?q=` | `search.html` | `listing` `keyword` |
| `/groups` | `groups.html` | `groups`（`GroupView` 列表）`tiers` |
| `/settings?tab=` | `settings.html` | `tab` `tabs` `ui` `layouts` `homes` 及原有变量 |
| `POST /items/{id}/feedback` | — | 表单字段 `verdict`、`return_to`（`ReturnTo`）；`return_to=calendar` 时可另带 `return_view`（`CalendarView`）和 `return_date`（ISO 日期，同 `/calendar` 的 `date`），回到 `/calendar?view=…&date=…`，非法值 422。回到列表页时可另带 `return_status`（`ItemStatus`）`return_sort`（`ItemSortField`）`return_page`（1–`MAX_PAGE_NUMBER`）`return_urgency`（`Urgency`）`return_sort` 按去向各自的白名单校验（`RETURN_SORT_FIELDS`：全部事务 `ItemSortField`、收件箱 `InboxSortField`）`return_item`（事务 id，分诊选中项），按去向只取 `RETURN_QUERY_KEYS` 里的那几个（`return_item` 只对四个列表页），校验后重新拼接，非法值 422。模板用 `_macros.return_fields` 生成这些字段 |
| `POST /settings/appearance` | — | 表单字段 `layout`、`default_home`、`calendar_show_ignored` |

每个页面都有 `ui`（`UiPreferences`）、`nav_counts`、`nav`、`onebot_connected`、`request`。分诊板式用 `?item=<id>` 指定右栏展开哪条，缺省是列表第一条；不在列表里或不合法（非数字、0、负数、超大）都按没有选中处理，不报错。

`nav_counts` 用 COUNT 统计（不载入事务）：`today` = 已逾期 + 锚点不晚于今天的活跃事务，`inbox` = 已逾期 + 待确认。传了快照的页面直接用快照里的计数。

## 数据结构

都在 `src/note_cue/service/` 下，字段含义见各自的 docstring：

- `agenda.py`：`ItemView`（`item` `anchor_at` `is_deadline_anchor` `bucket` `time_text` `relative_text` `tone` `group_label` `is_overdue` `is_confirmed_expired`——已过期且人工确认过相关）、`AgendaSection`（`bucket` `views`）、`DayCell`（`day` `weekday_text` `is_today` `is_current_month` `categories` `count`）、`DetailDay`（`day` `weekday_text` `is_today` `is_anchor` `is_previous`：详情页周条的一天，`is_previous` 是改期前原定时间所在日，与现在时间相同的原定时间不算）、`MonthView`（`title` `weeks` `is_current` `previous_key` `next_key`——上一月 / 下一月的 `month` 参数值，超出年份范围为 None）、`RailView`（`next_view` `next_countdown` `week` `timeline` `month`）。
- `dashboard_service.py`：`ListPage`（`scope` `sections` `total` `page` `page_count` `is_truncated` `is_agenda`——今天 / 收件箱，显示周条与列表 / 日历切换 `is_grouped`——实际按时间分组（收件箱改了排序时为假） `views` `find()`；分组页被截断时 `total` 是真实总数、`views` 只含最紧迫的前若干条）、`BoardSnapshot`（`now` `views` `total` `counts` `is_truncated` `nav_counts()`；`DashboardService.snapshot(statuses=…, urgency=…)` 按时间紧迫度载入前 `MAX_AGENDA_ITEMS` 条活跃事务加已逾期）、`ItemDetail`（`item` `feedbacks` `notifications` `group_names` `is_confirmed` `is_ignored`——决定是否显示「确认」「忽略」按钮，`view`——与列表同口径的 `ItemView`，详情页用它的 `relative_text` `tone` `is_deadline_anchor` `is_overdue`；`week`——锚点所在周（无锚点取本周）周一到周日 7 个 `DetailDay`）、`GroupView`（`group` `daily_counts` `bar_levels` `message_total` `item_count`）、`DashboardStats`、`NavCounts`。
- `calendar_service.py`：`CalendarService.sync_state(item, is_feed_configured=…)` → `CalendarSyncState`（`synced` `no_feed` `no_time` `ignored` `expired` `unconfirmed`）。会不会导出由 `item_dao.calendar_export_condition` 判定，ICS 导出（`list_calendar_items`）与详情页卡片共用这一个条件；页面上不输出订阅地址和 token。
- `calendar_view_service.py`：`CalendarPage`（`view` `today` `days` `views` `pending` `previous_day` `next_day`）。
- `model/orm.py::NoticeItem` 新增 `previous_start_at`、`previous_deadline_at`（最近一次改期前的时间，可空；旧数据为空，此时只显示「改期 N」）。

「已逾期」分组里的事务状态是 `expired`（自动过期且从未有过反馈），`view.is_overdue` 为真；对它点「忽略」会变成 `ignored` 并从分组里消失；点「确认」记一条相关反馈、状态保持 `expired`，从分组里消失进归档，列表与详情在状态胶囊旁显示「已确认相关」。

反馈：确认 / 忽略用带条件的 UPDATE 写状态，并发时最终状态与最后一条反馈一致；状态没变（如对已确认的再点确认）不写反馈。已确认的事务不显示「确认」按钮，已忽略的不显示「忽略」按钮。过期扫描同样是条件 UPDATE，只动活跃事务。

## 模板工具

- `_macros.html`（导入要 `with context`）：`csrf_field` `category_pill` `time_chip` `reschedule_pill` `reschedule_compare`（开始、截止分别比较，只输出变了的那项）`urgency_mark` `feedback_button` `return_fields` `day_dots` `pager` `empty_state`。
- `_icons.html`：`icon(name)`、`badge(value)`。可用图标名见文件里的 `ICON_PATHS`。
- 过滤器：`label` `kind_label` `sort_label` `inbox_sort_label`（收件箱排序，`created` 叫「创建时间」） `sync_label`（ICS 同步情况） `bucket_label` `scope_label` `layout_label` `home_label` `badge_variant` `mask_id` `display_time`（`2026-12-18 14:00`）`moment`（`今天 14:00` / `12月18日 14:00`）`clock`（`14:00`）`short_time`（`12-18 14:00`）`input_time`。
- 全局函数：`page_url(request, key=value, …)` 返回当前地址并替换查询参数（值为 `none` 表示去掉），`csrf_token(request)`。全局变量：`form_limits`（`password` `search` `title` `location` `action`，输入框 `maxlength` 一律用它，与服务端校验同一组常量；`tests/test_template_consts.py` 检查模板里不写死数字）、`MICRO_USD_PER_USD`（微美元换算，模板里不写死 `1000000`）；页面变量 `return_query(return_to)` 给出反馈表单要带回列表页的查询参数（`return_fields` 宏内部用）。
- `base.html` 的块：`title` `styles` `scripts` `content` `content_class`（填 ` content-fill` 让内容区铺满整屏、自己管滚动）。

## 样式

- `css/app-tokens.css`：带 `data-category="meeting|deadline|exam|activity|schedule_change|notice|other"` 的元素可用 `var(--cat-color)` `var(--cat-bg)`；带 `data-tone="danger|accent|info|muted"` 的可用 `var(--tone-color)` `var(--tone-bg)`；另有 `--primary-soft` `--primary-softer` `--sidebar-width` `--rail-width`。
- `css/shell.css`：外壳（侧边栏、`.content`、`.kbd`、`.icon-btn`）。
- `css/components.css`：`.page-header` `.page-title` `.page-subtitle` `.page-actions` `.section-title` `.pill` `.chip` `.dot` `.day-dots` `.urgency-mark` `.reschedule-compare` `.bars` `.bar-h-N` `.empty-state` `.pager` `.split` `.stack` `.field-list` `.source-list` `.form-grid` `.form-field` `.form-actions` 等。
- `<html>` 上有 `data-layout="focus|triage"`、`data-theme="light|dark"`、`data-theme-pref="light|dark|system"`、`data-accent`、`data-density="compact|comfortable|spacious"`。
- **排列密度**（紧凑 / 适中 / 宽敞，默认适中）：存在浏览器 `localStorage` 的 `note-cue-density`，`theme-init.js` 首屏前写到 `<html data-density>`，非法或缺失时为 `comfortable`；无 JS 时按适中显示。`css/app-tokens.css` 按档给出四个间距 token，页面样式里的行距、间距一律用它们，不写死：
  - `--space-row`：列表行、表格行的上下内边距；
  - `--space-gap`：同一块内元素之间的间距；
  - `--space-section`：分组 / 卡片之间的间距；
  - `--space-card`：卡片内边距；
  - 另有 `--row-min-height`（可点击行的最小高度，紧凑档 32px）和随密度变化的 `--content-padding`。
- **切换入口**：任何带 `data-density-choice="compact|comfortable|spacious"` 的按钮都由 `app.js` 事件委托处理（切换、记住、给当前档加 `aria-pressed="true"`），不用自己写脚本。侧栏底部已有一组（`.density-switch`）；设置页「外观」标签里的三段式由 D 写标记，用 `<button type="button" data-density-choice="…">` 即可。CSS 里可用 `[data-density="compact"] [data-density-choice="compact"]` 这类选择器在 JS 运行前就高亮当前档。

## 文件归属

每个会话只改自己名下的文件，其余只读。需要改别人的或共用的文件，用 `ask` 找协调者。

| 会话 | 文件 |
|---|---|
| F 地基收尾 | `tests/test_web.py` `tests/test_settings.py` `tests/test_agenda.py` `tests/test_board_web.py` `src/note_cue/tools/seed_demo.py`，以及共用后端与外壳（`consts/` `dao/` `service/agenda.py` `service/dashboard_service.py` `service/settings_service.py` `api/render.py` `api/item_routes.py` `api/dashboard_routes.py` `api/deps.py` `templates/base.html` `_macros.html` `_icons.html` `css/app-tokens.css` `css/shell.css` `css/components.css` `app.js` `theme-init.js`） |
| A 聚焦列表 | `templates/lists/focus.html` `lists/_rail.html` `search.html` `css/focus.css` `tests/test_focus_pages.py` |
| B 分诊板式 | `templates/lists/triage.html` `lists/_triage_pane.html` `css/triage.css` `js/triage.js` `tests/test_triage_pages.py` |
| C 日历 | `service/calendar_view_service.py` `api/calendar_page_routes.py` `templates/calendar.html` `css/calendar.css` `js/calendar.js` `tests/test_calendar_page.py` |
| D 详情 / 设置 / 群分级 | `templates/_item_detail.html` `item_detail.html` `settings.html` `groups.html` `login.html` `qq.html` `error.html` `css/detail.css` `css/settings.css` `css/groups.css` `js/appearance.js` `tests/test_detail_settings_pages.py` |

`_item_detail.html` 由 D 负责，B 的右栏直接 `include` 它（已传入 `detail` 和 `return_to`），B 只管右栏的容器、滚动和底部操作条的位置。

## 迁移

- `d4a7e2c9f613`：`notification_log.item_id` 建索引 `idx_notification_log_item`（接在 `b2c8d5f1a934` 之后，可升可降）。

## 环境

```bash
python3.12 -m venv .venv
.venv/bin/pip install -q -r requirements.lock -r requirements-dev.lock && .venv/bin/pip install -q --no-deps -e .
.venv/bin/pytest -q
.venv/bin/ruff check src tests migrations && .venv/bin/ruff format --check src tests migrations
```

## 详情页宽版右栏

顺序：「这条和你相关吗？」→「本周」（`.detail-card.detail-week-card`，周条 `data-placement="card"`）→「推送记录」→「日历」（`.detail-card.detail-calendar`）。时间块里另有一份 `data-placement="inline"` 的周条，宽屏隐藏、`max-width: 1100px` 收成一列时显示（同时隐藏「本周」卡片），所以窄屏周条仍在时间块下面。分诊右栏（单列）只有时间块里那份（`data-placement="pane"`），没有「本周」「日历」卡片。

