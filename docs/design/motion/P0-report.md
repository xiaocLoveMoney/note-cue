# P0 基座完成报告（2026-12-23）

## 改动
- 图标管线：新增 `tools/icons/`（`build_icons.py`、`icon_map.json`、`lucide-subset.json`、`_icons.template.html`）；生成 `templates/_icons.html`（50 个旧名 + `loader`）与 `static/css/icons-motion.css`。`badge` 宏写在模板源文件里。
- 接线：前台与 hub 的 `base.html`、`SHARED_STATIC_FILES`、`lists/_row.html` 的雪碧与 `_use`；`shell.css` 的 `.icon`（加描边粗细）与 `.icon-filled`；`app-tokens.css` 的 `--icon-stroke`。
- GSAP 3.15.1（npm 包 sha512 与 registry 一致）与 Flip 放在 `static/vendor/gsap/`；新增 `static/js/motion.js`、`static/vendor/LUCIDE-LICENSE.txt`；删 Material Symbols 许可。
- 不在 P0 名下、因清残留而改：`ui.css`（下拉箭头、对勾、横线）、`auth.css`（字段出错图标）里的内嵌 SVG 与文件头注释。
- `tokens.css`：`::view-transition-*` 已被清理会话删掉；它同时删了契约要用的 `--duration-reveal`、`--stagger-base`、`--ease-power3-out`、`--ease-power2-in`、`--ease-back-out`，已按原值补回，并由测试看住。
- 测试：新增 `test_icons.py`、`test_motion_assets.py`；更新 `test_web.py`、`hub/test_hub_foundation.py`。`gmail/CONTRACT.md` 改了图标、动效两条。

## 验证
- 指定的 7 个测试文件共 229 条全过（第二、三轮新增 3 条）；所改 Python 文件 `ruff check` / `ruff format --check` 无问题。
- 浏览器（Orca，1440 宽）：收件箱、外观设置、日历、详情、登录页的加载期 CSP 违规与控制台报错均为零，没有空图标；51 个图标在浅色、深色下各看过一遍。违规监听与控制台抓取都用故意触发的违规 / 报错验证过有效。
- 悬停导航图标：动画次数 1，总长 600ms。`playIcon` 播完自动去类，鼠标停在上面时也能重播。
- Flip 在 CSP 下零违规，保留 Flip。移除、撤销、连续 6 次打断、换节点、`leave: false`、`mutate` 抛错、`settle` 之后都不留内联样式；`done` 每次恰好一次。
- 模拟 reduce：图标无动画，各接口同步完成、不留样式。
- 第二轮（无头 Chrome，独立临时资料目录；Orca 浏览器没有屏蔽请求与关 JS 的命令），控制台与 CSP 均无报错：
  - `data-motion` 加载后写上，切到 reduce 去掉、切回再写上。
  - 分组标题带 `data-flip` 时，移除、撤销、整组隐藏、换节点、连续 6 次打断，标题与下面的行逐帧同步补位，不留 `style`；空的 `data-flip` 不受影响，键与事务编号相同也不串。
  - 屏蔽 `/static/vendor/gsap/*`：确认、忽略、撤销、星标、写信窗、详情可用；`flip` / `leave` 的回调同步各调一次。
  - 关掉 JS：确认、忽略、星标、延后菜单展开、详情、新建页可用（走表单与链接）。
  - 一组加到 200 多行再移除一行：同步部分 15–21ms，帧间隔最长 29ms，没有 50ms 以上的长任务。
- 第三轮（B 报的 `is-playing` 残留）：复现出两种情形——动画还没出第一帧容器就被隐藏（没有任何动画事件）、图标节点被移走（事件冒泡不到 `document`）。`playIcon` 改为等动画的 `finished` 落定，另有「`--duration-reveal` + 500ms」的超时兜底；`settle` 会清掉范围内的，`flip` 不打断行里正在播的图标。复测两种情形、关掉后立刻重开、中途重播、只剩超时，都不残留也不多播。`flip` 范围内没有成员时的 GSAP 控制台警告也一并去掉。
- 修了一处残留：Chrome 延迟写回 `style` 属性，播完偶尔剩下空的 `style=""`（不影响外观）。

## 没验证
- 流畅度只有无头 Chrome 的帧间隔数据，没有肉眼看过，也没在慢机器上测。第二轮时 A–E 还在改，`live.js` 尚未接 `flip`，接入后的主流程要由 A 再测。
- 没看 hub 页面、窄屏、其余密度、字段出错图标的实际样子。
- 10 种原型的移植只是人工对照源码，没有运行原页面脚本逐条比对（执行下载来的 JS 那一步被自动模式拦下）。

## GSAP 许可（https://gsap.com/standard-license，2025-05-30 版）
- 允许任何人在网站和 Web 应用里免费「使用、复制、展示、实现」，含商用与插件；禁止用于与 Webflow 竞争的无代码动画工具，不得去掉版权声明。
- 它是专有许可，不是开源许可，条文没有明写「再分发」。本项目是 MIT，随仓库和镜像分发属于合理理解而非明文授权，**请用户定夺**；许可全文与「不适用 MIT」的说明已放在 `GSAP-LICENSE.txt`。

## 接口说明与疑点（A–E 请看）
- 可用标记：GSAP 可用且没有要求减少动效时 `<html>` 上有 `data-motion`。由 `enter` / `leave` 接管的元素（如 `.snackbar` 的 `toast-in`），CSS 兜底动画要写在 `html:not([data-motion])` 之下，否则 `enter` 会从 CSS 动画的首帧量起，看起来不动。
- 脚本是 `defer`，标记可能比首次绘制晚十来毫秒（实测一次早 23ms、一次晚 11ms）。现在接管的浮层首屏都是隐藏的，不受影响；首屏就显示的元素不要用这套兜底。
- `enter` 打断 `leave` 时会先执行挂起的 `done`，再恢复调用方刚设的 `hidden`；`done` 若移除节点或关 `dialog`，调用方要先 `settle(element)` 再显示。
- `leave` 期间 `hidden` 仍是 false，`live.js` 里拿 `snackbar.hidden` 当状态的地方要留意。
- `flip` 的成员是 `[data-item]` 和 `[data-flip="键"]`，两种键分开算。`data-flip` 写在标题上，不要写在套着行的 `<section>` 上，否则行会动两遍；标题被隐藏时同样右滑淡出。
- **属性撞名**：`snooze.js` / `snooze.css` 早已用空的 `data-flip` 表示延后菜单朝上开。`flip` 忽略空值，目前不冲突；A 若方便，建议把那个改名。
- 没用 Flip 的 `absoluteOnLeave`（盖不过 `[hidden] { display: none !important }`），离开的行由 `motion.js` 自己定位；没用 `gsap.matchMedia()`（它会回滚动画，`done` 会丢），改用原生 `matchMedia`。
- 页面在后台、或浏览器不出帧超过 500ms 时直接落终态。
- 图标动画去掉了首尾停顿再压到 600ms；`loader` 自带 `icon-loop`，保留原来的 1 秒一圈。

## 需要配合
- 清理会话不要再把上面 5 个 token 当作没人用而删掉。README 若列第三方许可，请加上 Lucide 与 GSAP。
