# 前端动效体系：开发契约

目标：给平台补一套有规范、可测试、可降级的动效，让「东西去哪了 / 从哪来」看得见，不增加操作延迟。图标从 Material Symbols 实心换成 Lucide 描边并带配套动画；编排类动效用自托管的 GSAP。

本文与 `docs/design/gmail/CONTRACT.md` 冲突时以本文为准（仅限图标与动效条款）；那份里的硬约束（CSP、无 JS 可用、隔离、输入校验、颜色、可访问、代码规约）继续有效。

## 1. 硬约束

1. **CSP 不变**：`script-src 'self'; style-src 'self'`。不能有 `<style>`、`style=`、内联 `<script>`、`on*=`、第三方资源；SVG 里也不能有 `<style>`。JS 通过 `element.style.x = …`（CSSOM）写样式是允许的，`setAttribute('style', …)` 不行。
2. **无 JS 可用**：所有功能靠链接和表单完成。GSAP 没加载、`motion.js` 没加载、JS 被禁用时，功能完全不变，只是没有编排动效。
3. **reduced-motion**：CSS 里每条 `transition` / `animation` 都要在 `@media (prefers-reduced-motion: reduce)` 里对**同一选择器**写 `none`（`tests/test_reduced_motion.py`，逐文件检查，选择器按字符串精确匹配）。JS 侧只在 `motion.js` 里判断一次，reduce 时直接落终态。
4. **只动 `transform` / `opacity`**，图标另可动 `stroke-dashoffset`。不动 `width` / `height` / `top` / `left` / `margin` 等布局属性（现有的侧栏宽度过渡除外）。
5. **动效不阻塞操作**：动画都可被打断，新操作到来时旧动画直接收到终态；键盘连按不排队等动画。退出动画不延后服务端提交，`live.js` 的暂存 / 撤销计时不变。
6. **单一入口**：只有 `static/js/motion.js` 可以出现 `gsap.` / `Flip.`，其余脚本一律调 `window.noteCueMotion`，并且先判断它存在。
7. **不留内联样式**：GSAP 动画结束后 `clearProps`；区块被 `live.js` 替换前先 `settle`。
8. **克制**：时长与缓动只用第 3 节的 token，不写死毫秒数和贝塞尔值。无限循环只允许用于：加载指示、轮询进行中、hub 的 `node-pulse`。
9. **不用 View Transitions**（整页快照会挡住点击，见 `app.js` 的注释）。
10. 代码规约照旧：不写魔法值，公开函数写文档注释，不吞异常，不留注释掉的旧代码。

## 2. 协作规则

- 所有人共用同一个工作区，分支 `feat/gmail-ui`。**只改自己名下的文件**（第 8 节）；要改别人的，写进完成报告。
- **同一工作区里还有别的会话在做代码清理与安全修复**，会改到同一批文件。改文件前重新读一遍当前内容，只做小范围替换，不整文件覆盖；看到不认识的改动不要回退，冲突处写进报告。
- **不执行任何 git 写操作**（add / commit / stash / checkout / restore / reset）。提交由协调者做。
- 不碰 `data/`、`.env`，不动已在运行的服务。自己起演示服务时用独立临时目录里的库和分配给你的端口，用完关掉（只关自己起的）。
- 测试只跑自己相关的文件，加 `-p no:cacheprovider`。全量由协调者跑。
- 浏览器走查用 Orca 内置浏览器（`orca-cli` skill）。
- 完成报告：改了哪些文件、跑了什么（附结果）、没验证的、需要别人配合的。不超过 40 行。

## 3. 动效规范

token 都在 `static/css/tokens.css`，已经存在，直接用：

| 层级 | 时长 | 缓动 | 用途 |
|---|---|---|---|
| 微交互 | `--duration-fast`（150ms） | `--ease-power2-out` | 悬停、按下、开关、图标按钮、行操作显现 |
| 进场 | `--duration-base`（250ms） | `--ease-power3-out` | 菜单、弹窗、提示条、写信窗、侧栏、批量栏 |
| 出场 | `--duration-fast` | `--ease-power2-in` | 同上，出场比进场快 |
| 布局位移 | `--duration-base` | `--ease-power2-in-out` | 行移除补位、撤销回位、侧栏开合挤压 |
| 图标 | 单次不超过 `--duration-reveal`（600ms） | 各图标自带 | 悬停 / 聚焦 / 操作成功时播一次 |

不做逐项错峰入场（整页入场用 `rise-in` 一次到位；`--stagger-base` 留着备用，目前没有调用方）。

位移幅度：进出场 4–8px，行移除右移 24px 以内，缩放 0.96–1。不用弹性过冲（`--ease-back-out` 只用于星标点亮这类单个小图标）。

GSAP 侧与 CSS 用同一套数值：`motion.js` 启动时从 `getComputedStyle(document.documentElement)` 读 `--duration-fast` / `--duration-base`，缓动用同名内置（`power2.out`、`power3.out`、`power2.in`、`power2.inOut`）。

## 4. 图标（Lucide）

来源：Lucide v1.87.0（ISC；其中 Feather 衍生部分 MIT），形状不改；动画取自「Icons in motion」的逐图标 CSS。

### 4.1 生成流程

开发期生成，不是运行时构建。产物入库，页面只引用产物。

- `tools/icons/icon_map.json`：平台图标名 → Lucide 名、动画来源、是否需要循环变体。
- `tools/icons/build_icons.py`：
  - `extract <data.json>`：从「Icons in motion」的 `data.json`（约 1MB，**不入库**）里取出 `icon_map.json` 用到的图标，写成 `tools/icons/lucide-subset.json`（形状 + 原始动画串 / 原型参数，入库）。
  - `build`：只读 `lucide-subset.json`，生成下面两份产物。同样输入必须得到逐字节相同的输出。
- 产物一 `templates/_icons.html`：宏签名 `icon(name, class='')` 与现有 50 个图标名**全部保留**。输出：

  ```html
  <svg class="icon icon-NAME {{ class }}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">…</svg>
  ```

  子元素按顺序带 `class="e1"`…`"eN"` 和 `pathLength="1"`（描边动画依赖）。描边粗细不写在标签上，由 CSS `.icon { stroke-width: var(--icon-stroke); }` 控制，`--icon-stroke` 定义在 `app-tokens.css`（初值 1.75）。
- 产物二 `static/css/icons-motion.css`：每个图标的 `@keyframes`（名字前缀 `icon-NAME-`）与触发规则，以及文件内对应的 reduced-motion 关闭块。原动画的 `infinite` 改成播放一次。

原始动画串的占位符：`@` 是作用域，`%` 是 keyframes 名前缀。生成的 32 种原型里平台只用到十来种，按「Icons in motion」页面里 `genAnim` 的逻辑用 Python 移植用到的那些即可。

### 4.2 触发方式

| 选择器 | 含义 |
|---|---|
| `:is(a, button, summary, label):is(:hover, :focus-visible) > .icon-NAME` | 悬停 / 键盘聚焦时播一次 |
| `.icon-NAME.is-playing` | JS 在操作成功时加，播完或被取消后移除（`noteCueMotion.playIcon`） |
| `.icon-NAME.icon-loop` | 循环，仅用于加载与进行中 |

图标不在交互元素的直接子级时（例如包了一层 `<span>`），由使用方在自己的 CSS 里补触发规则，或调 `playIcon`。

### 4.3 名称映射

同名直接对应的不列。改名的：

| 平台名 | Lucide 名 | 平台名 | Lucide 名 |
|---|---|---|---|
| `message` | `message-square` | `mark-read` | `mail-open` |
| `qr` | `qr-code` | `mark-unread` | `mail` |
| `refresh` | `refresh-cw` | `edit` | `pencil` |
| `alert` | `triangle-exclamation-point` | `more` | `ellipsis-vertical` |
| `snooze` | `alarm-clock` | `help` | `circle-question-mark` |
| `trash` | `trash-2` | `minimize` | `minus` |
| `expand` | `maximize-2` | `block` | `ban` |
| `calendar-month` | `calendar-days` | `tune` | `sliders-horizontal` |
| `clock` | 形状取 `clock-3`，动画用手写的 `clock`（指针转一圈，注意核对指针是第几个子元素） | `star-filled` | 形状同 `star`，加 class `icon-filled`（`fill: currentColor`） |

新增一个：`loader`（Lucide `loader-circle`，默认带 `icon-loop` 的用法）。以后要加图标，改 `icon_map.json` 后重新生成，不手改产物。

`mail`（平台里表示邮件）与 `mark-unread` 形状相同是可以的。

### 4.4 行内图标

`lists/_row.html` 用 `<symbol>` + `<use>`（一页几百行，省体积）。外部 CSS 选不到 `<use>` 内部元素，所以行内图标只做整体级动效（整枚缩放 / 弹入），不做笔画级动画。`<symbol>` 的内容与 `viewBox` 跟着换成 Lucide。

### 4.5 状态区分

描边图标没有「实心 / 空心」的天然区别。星标已标 = `icon-filled` 加强调色；未读 / 已读照旧另有加粗与读屏文字。不能只靠颜色区分。

### 4.6 许可

删 `static/fonts/MATERIAL-SYMBOLS-LICENSE.txt`，加 `static/vendor/LUCIDE-LICENSE.txt`（ISC 与 Feather MIT 全文）。

## 5. GSAP

- 自托管 `static/vendor/gsap/gsap.min.js`、`static/vendor/gsap/Flip.min.js` 与许可文本，取自 npm `gsap` 包的 `dist/`；版本号记在 `static/vendor/gsap/VERSION`。不用 CDN，不加别的插件。
- 只在登录后加载：`base.html` 的 `{% if is_logged_in %}` 里，顺序 `gsap.min.js` → `Flip.min.js` → `js/motion.js` → `js/live.js` …，都是 classic `defer`。登录 / 注册页和 hub 不加载 GSAP。
- 引入前先验证 CSP：在真实页面里跑一次 `Flip.from`，监听 `securitypolicyviolation`，控制台必须零违规。有违规就不用 Flip，在 `motion.js` 里自写 FLIP（先量位置、改 DOM、再量、用 `gsap.fromTo` 补差值），第 6 节的接口不变。

## 6. `static/js/motion.js`

暴露 `window.noteCueMotion`。`window.gsap` 不存在或用户要求减少动效时，每个入口都退化为同步执行：该调的回调立刻调，不留任何样式。

| 接口 | 行为 |
|---|---|
| `flip(scope, mutate, options?)` | 记录 `scope` 内带 `data-item` 的元素的位置 → 同步执行 `mutate()`（调用方在里面改 `hidden` 或换 DOM）→ 留下的元素滑到新位置，被隐藏的淡出并右移，新出现的淡入。`options.leave: false` 时离开的元素不做动画。返回前 `mutate` 一定已经执行。 |
| `enter(element, options?)` | 浮层进场。调用方先把元素显示出来再调。`options.from`：`'bottom'`（默认，上移淡入）、`'right'`。 |
| `leave(element, done, options?)` | 浮层出场，结束后调 `done()`（调用方在里面写 `hidden = true` 或移除节点）。被打断或降级时 `done` 也必须恰好调一次。 |
| `playIcon(svg)` | 加 `is-playing`，播完或被取消后移除（等动画的 `finished` 落定，另有 `--duration-reveal` 加余量的超时兜底，容器被隐藏或节点被移走时也不残留）；reduce 时什么都不做。不依赖 GSAP。 |
| `settle(scope?)` | 把 `scope`（默认整页）内进行中的动画推到终态并清掉内联样式；挂起的 `done` 立刻执行。 |

`live.js` 在 `swap()` 替换区块前调 `settle(region)`。同一元素上再次调 `enter` / `leave` / `flip` 时，先把上一段收到终态。

补充约定（P0 验收后加）：

- **可用标记**：GSAP 已加载且用户没有要求减少动效时，`motion.js` 在 `<html>` 上写 `data-motion`；偏好变化时同步增删。同一元素不能同时跑 CSS 动画和 GSAP，所以凡是由 `enter` / `leave` 接管的元素，它的 CSS 兜底关键帧要写在 `html:not([data-motion])` 之下（reduced-motion 块里的选择器同样带这个前缀）。
- **`flip` 的额外成员**：除 `[data-item]` 外，`scope` 内带 `data-flip="稳定的键"` 的元素（如分组标题）也一起滑到新位置。
- `leave` 进行期间元素的 `hidden` 仍是 `false`；调用方不要拿 `hidden` 当「是否正在显示」的唯一依据，自己记状态。
- `enter` 打断 `leave` 时，挂起的 `done` 会先执行。`done` 若会移除节点或关 `dialog`，调用方先 `settle(element)` 再显示。
- 页面在后台、或浏览器超过 500ms 不出帧时，动画直接落终态。
- **答复到得比动画快时**：`live.js` 收到成功答复后，若该区块的动画还没播完且没有别的操作在等，可以等动画播完再替换，上限取 `--duration-base`；有新操作入队、页面转入后台、没有 `data-motion` 时立即替换。失败回滚、门禁跳转、带错误提示的答复不延后。同一区块只挂最新一份答复。提交时机与撤销计时不受影响，只有这次替换及其 `note-cue:swapped` 会晚至多一个 `--duration-base`。

## 7. 各界面动效

「实现」一栏：CSS = 只写样式；GSAP = 经 `noteCueMotion`。

| 界面 | 动效 | 实现 |
|---|---|---|
| 列表行 | 悬停时操作图标淡入并左移 4px、时间淡出；星标点亮弹一下；未读变已读时底色与字重过渡 | CSS |
| 确认 / 忽略 / 延后 | 行右滑淡出，下方补位；撤销时原位滑回；连按可打断 | GSAP `flip` |
| 批量 | 批量栏与工具栏交叉淡入；批量移除整体补位，不逐行错峰 | CSS + `flip` |
| 提示条 / 撤销 | 自下滑入；消失时淡出下沉；撤销倒计时细进度条（宽度用 `transform: scaleX`） | `enter` / `leave`，CSS `toast-in` 作无 JS 兜底 |
| 阅读窗格 / 详情 | 切换事务时内容交叉淡入，不位移；纠错折叠展开 | CSS |
| 延后菜单、账号菜单、快捷设置 | 从触发点缩放淡入（`details[open]` 的内容） | CSS |
| 侧栏导航 | 当前项指示、导航图标悬停播一次、未读数变化时数字轻弹 | CSS |
| 顶部进度条 | 保留机制，写死的 `400ms ease` 换成 token | CSS |
| 主题切换 | 保留颜色渐变；日 / 月图标播一次 | CSS + `playIcon` |
| 写信窗 | 右下角升起；最小化收成标题条；关闭下沉淡出；窄屏全屏时自底部滑入 | `enter` / `leave` |
| 日程侧栏 | 自右滑入；窄屏为覆盖层 | `enter` / `leave` |
| 日历 | 日 / 周 / 月切换交叉淡入；事件卡 `card-in` 保留；弹层缩放淡入 | CSS |
| 群分级 | 档位切换选中态过渡；额度条数值过渡（`scaleX`） | CSS |
| 设置 | 标签页与分段控件选中态过渡；保存成功时对勾播一次 | CSS + `playIcon` |
| QQ 接入 / 管理 | 向导步骤切换淡入；轮询中用 `loader` 循环；状态徽标交叉淡入 | CSS |
| 登录 / 注册 / 二步验证 | 卡片 `rise-in`；出错时输入框轻晃一次；提交中按钮图标循环 | CSS |
| 空状态 | 对应图标入场播一次，不循环 | CSS |
| 快捷键帮助、确认弹窗 | `dialog` 缩放淡入，`::backdrop` 淡入 | CSS |
| hub | 经共享样式得到壳层动效与新图标；`node-pulse` 保留 | CSS |

现有关键帧 `rise-in`、`toast-in`、`pk-zoom-in`、`card-in` 保留，时长与缓动对齐第 3 节。

## 8. 文件归属

前台路径省略 `src/note_cue/api/`。

| 代号 | 范围 | 文件 | 端口 |
|---|---|---|---|
| **P0 基座** | 图标管线、GSAP 自托管、`motion.js`、接线、测试 | `tools/icons/*`、`templates/_icons.html`、`static/css/icons-motion.css`、`static/vendor/*`、`static/js/motion.js`、`static/css/tokens.css` `app-tokens.css`、`templates/base.html`（仅加载标签）、`templates/lists/_row.html`（仅 `<symbol>` 部分）、hub `templates/base.html`（仅加载标签）与 `SHARED_STATIC_FILES`、删 `static/fonts/MATERIAL-SYMBOLS-LICENSE.txt`、`docs/design/gmail/CONTRACT.md` 的图标条款；测试 `test_web.py` 的 `STATIC_ASSETS`、`tests/hub/test_hub_foundation.py`、新 `tests/test_icons.py` `tests/test_motion_assets.py` | 8131 |
| **A 列表** | 行、行操作、批量、提示条、详情 / 窗格、延后菜单、列表空状态 | `templates/lists/*`、`_snooze.html`、`_item_detail.html`、`css/list.css` `detail.css` `snooze.css` `front.css`、`js/live.js` `bulk.js` `snooze.js` | 8132 |
| **B 外壳** | 导航、菜单、主题、弹窗、快捷键帮助、进度条、`.icon` 基础样式 | `templates/base.html`（P0 之后）、`css/shell.css` `ui.css` `components.css` `keys.css`、`app.js`、`js/keys.js` `front.js` | 8133 |
| **C 浮层** | 写信窗、日程侧栏 | `css/compose.css` `panel.css`、`js/compose.js` `side-panel.js`、`templates/panel.html` `item_new.html` | 8134 |
| **D 日历与群** | 日历、群分级 | `templates/calendar.html` `groups*.html`、`css/calendar.css` `groups.css`、`js/calendar.js` `groups.js` | 8135 |
| **E 设置类与账号** | 设置、QQ、管理、登录、hub | `templates/settings.html` `qq.html` `_qq_*.html` `auth/*` `login.html` `account.html` `admin/*`、`css/settings.css` `qq-*.css` `admin.css` `auth.css`、`js/auth.js` `qq-*.js` `poll.js` `node-update.js`；hub `static/css/*` `static/js/*` 与其余模板 | 8136 |

P0 先做完，A–E 再同时开。`motion.js` 归 P0：A–E 发现接口不够用时写进报告，由协调者统一改，不各自加。

`tests/test_template_consts.py` 会读 `live.js` 与 `snooze.js` 里的常量名（`GATE_REASONS`、`NEIGHBOR_PARAMS`、`UNSNOOZE_TEXTS`、`MAX_DAYS`），改这两个文件时这些名字和值不动。

## 9. 测试

- `tests/test_reduced_motion.py`：自动覆盖 `static/css/` 下所有文件，包括生成的 `icons-motion.css`。
- `tests/test_icons.py`（P0 新增）：`build` 的输出与入库的 `_icons.html`、`icons-motion.css` 逐字节一致；`icon_map.json` 里每个名字都能渲染；`_icons.html` 不含 `<style` 与 `style=`。
- `tests/test_motion_assets.py`（P0 新增）：`static/` 下除 `js/motion.js` 与 `vendor/` 外的脚本不出现 `gsap.`、`Flip.`；`motion.js` 含 `prefers-reduced-motion` 判断；登录页不引用 `vendor/gsap`。
- `tests/test_web.py` 的 `STATIC_ASSETS` 加 `css/icons-motion.css`、`js/motion.js`、`vendor/gsap/gsap.min.js`、`vendor/gsap/Flip.min.js`。
- hub：`SHARED_STATIC_FILES` 加 `css/icons-motion.css`；`vendor/gsap/*` 在 hub 应为 404。

## 10. 验收

- 自己名下页面在 浅色 / 深色 × 三档密度 × 1440 / 1024 / 390 宽度下没有错位、溢出、横向滚动；图标清晰。
- 浏览器控制台零 CSP 违规、零报错。
- 模拟 `prefers-reduced-motion: reduce`：全部瞬切，功能不变。
- 关掉 JS、或屏蔽 `vendor/gsap/*` 请求：主流程可用，无报错。
- 列表（A）：收件箱连续按 `e` 处理 10 条不卡、不错位，8 秒内撤销能原位回来；200 行列表做一次行移除没有长任务。
- 自己名下测试全部通过，`ruff check` 与 `ruff format --check` 无问题。
