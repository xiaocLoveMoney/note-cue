# C 浮层完成报告（2026-12-23）

## 改动
- `static/js/compose.js`、`static/js/side-panel.js`：接入 `noteCueMotion`。
- 新增 `tests/test_overlay_motion.py`：只经 `noteCueMotion`、没有它时有直接收尾的分支、不拿 `hidden` / `data-minimized` 当状态。它只检查源码，不执行脚本，实际行为靠下面的浏览器走查。
- `compose.css`、`panel.css`、`panel.html`、`item_new.html` 没有改：没有新增过渡或关键帧。没写 `html:not([data-motion])` 兜底关键帧，缺 GSAP 时与原来一样直接出现、直接消失。

## 动效
- **写信窗打开 / 关闭**：`enter` 自下升起；`leave` 下沉淡出，`done` 里移除节点。关闭时焦点、背景解锁、「未保存」标记立即处理，不等动画；退场中的窗口设为 `inert`；再开时先 `settle` 上一个，页面上只有一个窗口。
- **最小化**：表单先下沉淡出（150ms），再换成标题条升起；还原：直接换回大窗并升起。`aria-expanded` 与按钮文字立即更新。没有做「大窗连续缩成标题条」：那要动宽高或把文字压扁，契约第 1 节第 4 条不允许动宽高。
- **窄屏全屏**：同一个 `enter`，位移也是 8px（契约上限），不是整屏滑入。
- **日程侧栏**：`from: 'right'` 滑入 / 滑出，`done` 里写 `hidden = true`；滑出中 `inert`。是否打开改用脚本里的变量记，`aria-expanded`、背景 `inert`、`localStorage` 立即更新。换页后保持打开的面板直接显示，不重播动画。
- 宽屏侧栏开合时，左侧内容的宽度仍是一次到位（关闭时晚约 150ms），没有做挤压过渡。

## 验证
- 测试 325 条全过：`test_overlay_motion` `test_reduced_motion` `test_motion_assets` `test_panel` `test_polish_pages` `test_manual_item` `test_web` `test_calendar_page` `test_icons`。新测试文件 `ruff check` / `ruff format --check` 无问题，两个脚本 `node --check` 通过。
- 浏览器（Orca，8134，临时库），脚本触发点击为主：
  - 1440 / 1024 / 390 宽各一遍。写信窗：开、最小化、还原、点标题条还原、最小化连点 5 次、最小化途中关闭、关闭后立刻再开；始终最多一个窗口，无残留节点。侧栏：连点 3 次、5 次、关闭按钮、Esc、翻月；最终状态与 `aria-expanded` 一致。动画结束后都没有内联样式。
  - 未保存确认：选「否」窗口保留，选「是」关闭（`window.confirm` 用替身回答，没有点真实对话框）。
  - 保存：空白标题返回 422，小窗保留并聚焦出错的栏；改正后保存成功，窗口关闭、提示条出现。
  - 1440 宽下模拟 reduce、屏蔽 `vendor/gsap/*`、屏蔽 `js/motion.js` 各重复一遍：全部瞬切，不留样式，功能相同。
  - 真实鼠标点最小化、真实按 Esc 关闭：只关写信窗，侧栏不受影响。
  - 走查中 CSP 违规、脚本报错、未处理的 Promise 均为零（监听在页面加载后挂上）。
- 截图看过四张：浅色 1440（窗口加侧栏）、深色 1440（标题条加侧栏）、浅色 390 写信窗、深色 390 侧栏，没有错位；所测宽度没有横向滚动。

## 没验证
- 实时流畅度与动画中间帧。
- 「浅色 / 深色各一遍」只做到截图：浅色 390 侧栏、深色下展开的写信窗、1024 宽的画面没有截图看。
- 适中 / 紧凑两档密度；真机触屏；彻底关掉 JS；保存时断网的分支。

## 需要配合
- 请和用户一起看两处观感：最小化的两段式过渡、窄屏 8px 的滑入。想要整屏滑入，需要 `motion.js` 增加位移选项并放宽契约第 3 节。
- 缺图标、缺 token：没有。
