# D 日历与群分级：完成报告（2026-12-23）

## 改动
- `css/calendar.css`、`css/groups.css`、`js/groups.js`；用例加在 `tests/test_calendar_page.py`（2 处断言组）与 `tests/test_groups_bulk.py`。模板与 `js/calendar.js` 没有改。

## 动效
**日历**
- 翻周、切换视图（整页跳转）：`.cal-main` 整块淡入，今天的圆点同时从 0.96 放大到位。
- `live.js` 就地换内容：周视图的时间网格、日程视图的每一天从 0.6 补满，不从 0 开始。单条确认 / 忽略要等撤销时间过了才换内容，从 0 淡入会让整张日历突然闪一下。不逐格错峰。
- 事件卡：从触发块一侧的角缩放淡入（靠右的列原点在右上角），手机上的底部卡片上移 8px 淡入，时长缓动改为进场 token。
- 顺带修了一个旧问题：`card-in` 写在 `.event-card` 上时，收起的卡片加载时就把动画播掉了，再次打开不播；现在写在 `.cal-pop[open] >` 上，每次打开都播。
- 视图切换按钮、日程行、待确认卡片的悬停底色过渡对齐 token。日程行与待确认卡片带 `data-item`，没有写位移 / 透明度动画，留给 `flip`。
- 图标触发：悬停或聚焦日程标题时旗子动一次；悬停「未来四周」的下一件事时日历图标动一次。直接引用 `icons-motion.css` 的 `icon-flag-f`、`icon-calendar-h`，改名时用例会报错。

**群分级**
- 档位选中态：底色挪到 `::before`，用透明度加缩放过渡。保存后列表是整块新换的，`groups.js` 记下换之前的档位，给新旧两个按钮加一下 `is-arriving` / `is-leaving` 再去掉，过渡就从旧档播到新档。不提前改 `aria-pressed`。
- 行的悬停阴影、勾选底色过渡对齐 token；工具栏换成批量按钮时淡入，复用 A 在 `list.css` 的 `data-bulk-switched` 与 `bar-in`。
- 工具栏图标都是按钮 / 链接的直接子级，不用补触发规则。

## 没有做，及原因
- **额度条保持原样**：它是原生 `<progress>`，宽度由浏览器画；数值只在整页加载时变（侧栏不在 `data-live` 里），没有「变化」可以过渡。改成 `scaleX` 要换元素，还要预定义一批 class 传数值，不划算。
- **月视图不存在**：日历页只有周与日程两种视图，也没有「选中日期」。小月历在 `panel.html`，归 C。
- 卡片收起没有出场动画（`<details>` 关闭即隐藏）。

## 验证
- 最终版本：`test_calendar_page` `test_groups_bulk` `test_reduced_motion` `test_motion_assets` 85 条，`test_polish_pages` `test_quota` `test_template_consts` 89 条，`test_web` `test_board_web` `test_qq_board` 76 条，全过；所改测试文件 `ruff check` / `format --check` 无问题。
- Orca 浏览器，端口 8135、独立临时库：周视图、日程、群分级在 1440 宽的浅色与深色下各走一遍，日历另看了 390 宽浅色；控制台零报错，加载后监听与操作期间 CSP 违规为零。
- 起止状态：事件卡 0.96 / 0 → 无变换 / 1，连续快速开合 6 次后只剩 1 张打开；档位连点两次，最终档位正确，不留类名与内联样式；待确认的忽略、撤销、再确认数量都对。
- 模拟 reduce：日历加载、开卡片、图标悬停，群分级换档、勾选，动画数都是 0，功能不变。

## 没验证
- 实时流畅度；1024 宽、舒适与紧凑密度、群分级窄屏；关掉 JS 或屏蔽 `vendor/gsap/*`（这两页的动效不依赖 GSAP）。

## 需要配合
- **请协调者定夺：日历在宽屏下高度不对（旧问题，与动效无关）。** `calendar.html` 开头的 `<div data-live="notice">` 占掉了 `.content-fill` 唯一的弹性行，日历被撑到 1402px（可视区 820px）：网格自己不滚动、「未来四周」被裁掉，展开靠下的卡片时整页被带着滚、工具栏消失。属布局改动，我没有改。在 `calendar.css` 加这一条，浏览器里临时注入验证过，高度回到 820px、不再带着滚：
  `@media (min-width: 769px) { .content.content-fill:has(> .cal-frame) { grid-template-rows: auto minmax(0, 1fr); } }`（有公告条时要再多一行 `auto`，这种情况没试）。
- 旧问题：手机上滚动后，展开的块会从贴顶表头上沿露出一条边（`z-index` 高于表头）。
- A：`data-bulk-switched` 与 `bar-in` 若改名，`groups.css`、`groups.js` 要一起改（用例会报错）。

## 追加（2026-12-23）：日历高度、展开块层级、小图标粗细
上面「需要配合」的前两条已修好，只改了 `calendar.css` 与 `tests/test_calendar_page.py`，`calendar.html` 没动。
- **高度**：769px 以上，日历页的 `.content` 改为纵向 flex，`.cal-frame` 占满剩余高度，不数上面有几行。用例 `test_calendar_fills_what_is_left_below_the_bars`。
- 浏览器验证 16 种组合：1440 / 1024 宽 × 周 / 日程 × 无、公告条、提示条、两者都有（周视图高 900，日程高 600），`.content` 都不再溢出。
  - 1440：两种视图的网格都自己滚动，「未来四周」贴底完整显示。
  - 1024：日历本来就是上下排、在卡片里滚动的窄布局。周视图网格自己滚动，日程按内容全高、随卡片滚动，滚到底「未来四周」完整。
  - 周视图逐张展开全部卡片，工具栏都没有移动，卡片下沿都在可视区内。
- **390 宽不变**：改动前后比对内容区全部元素的位置与尺寸（周、日程，有无公告条，共 6 页），完全一致。
- **层级**：加一行 `.cal-event[open] { z-index: auto; }`，展开的块从表头下面滚过去，卡片仍在表头上面；390 与 1440 都验证过。宽屏现在网格真的会滚，不加这行也会露边。
- **图标粗细**：截止条 12px、日程时间 14px 的图标加 `--icon-stroke: 2`；其余是 18 / 20px，用缺省 1.75。浅色深色下核对过计算值。`admin.css` 第 45 行 `.admin-chip .icon`（16px）归 E，没有改。
- 测试：日历、群分级、reduced-motion、动效资源 87 条，另两组 89 条与 76 条，全过。控制台零报错。
