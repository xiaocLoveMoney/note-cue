# B 外壳完成报告（2026-12-23）

## 改动
- `css/shell.css`、`css/ui.css`、`css/components.css`、`app.js`、新增 `tests/test_shell_motion.py`。`keys.css`、`keys.js`、`front.js`、`base.html` 不用改。
- `templates/_macros.html`（不在 B 名下，协调者已同意）：`appearance_choices()` 的「浅色」「深色」各加一个 sun / moon 图标，hub 共用。没有现存测试断言这个宏的输出。

## 各界面
- **侧栏**：点导航后高亮立即移到新项（`app.js` 写 `data-nav-pending`，`aria-current` 不动），新页面出来时接上。悬停图标都是直接子级，不用补规则。宽度过渡按契约改为 base。
- **未读数**：没有用「新节点出现就播」的纯 CSS，那样每次换页、每次换区块都会弹。`app.js` 比对前后数字，真变了才加类；`live.js` 就地改数字时也会弹。
- **菜单**：`details[data-menu]` 里紧跟 `summary` 的内容缩放淡入，工具栏里从左上长出，其余从右上。延后菜单已排除，由 A 的 `snooze.css` 管。
- **快速设置**：右上缩放淡入。**抽屉**：进 base / power3-out，出 fast / power2-in，遮罩淡入。
- **弹窗**：全站 `dialog[open]` 与 `[popover]:popover-open` 用 `pk-zoom-in`，`::backdrop` 用 `pk-fade-in`，含 hub 确认框与管理页弹出表单。`pk-zoom-in` 之前已被清理掉，在 `ui.css` 重新定义；`.pk-dialog` 这个类已不存在。
- **进度条**：`400ms ease` 换成 token，机制不变。**主题**：切换后播对应的日 / 月图标，没有 `noteCueMotion` 时跳过。
- **控件**：裸 `ease` 全换成 token；`.pk-btn`、`.icon-btn`、新建按钮按下缩到 0.98。`rise-in` 改用 power3-out，并排除弹窗（原来会盖过弹窗自己的动画）。
- **图标粗细**：24px 用 1.5，18 / 20px 用缺省 1.75，14px 的徽章与小按钮用 2，48px 空状态用 1，实际线宽约 1.2–1.5px（空状态 2px）。三档密度下图标尺寸不变。`app-tokens.css` 不用改。

## 验证
- 相关 13 个测试文件 362 条全过；之后又跑了整个 `tests/hub` 加动效测试共 872 条，全过。最后补了一条手机菜单的起点规则，只重跑了三个动效测试文件，全过。新测试 `ruff check` / `format` 无问题。
- Orca 浏览器：11 个页面浅色、深色各过一遍，控制台为空（用故意触发的报错确认抓取有效），没有空图标和横向溢出。
- 菜单、快速设置、弹窗、抽屉、侧栏、进度条、未读数的起止状态正确；连点侧栏、连改数字、弹窗关了马上再开都不出错，不留内联样式（进度条的内联位移是原有机制）。
- 模拟 reduce：以上各项没有任何动画在跑，开合与切换照常。
- 390 宽：抽屉、账号菜单、快速设置正常。拦掉全部脚本后，登录、二步验证、账号菜单可用。

## 没验证
- 实时流畅度没看（后台标签页出帧慢，终态多是用 `finish()` 推到的）；hub 只跑了测试，没在浏览器里看。
- 三档密度只在收件箱看了；14px、48px 的图标只改了数值，没有逐个看过。

## 需要配合
- **P0**：图标播到一半时关掉快速设置，`is-playing` 会留在图标上（没收到 `animationcancel`），下次打开会多播一次。建议 `playIcon` 自己加超时清理。
- **A**：`list.css` 的 `.mail-pane-empty .icon`（48px）建议加 `--icon-stroke: 1`，现在线宽约 3.5px，偏粗。
- **D / E**：`calendar.css`（12、14px）与 `admin.css`（16px）的小图标可加 `--icon-stroke: 2`；`dialog` / `popover` 已有全站进场，不用再写。
