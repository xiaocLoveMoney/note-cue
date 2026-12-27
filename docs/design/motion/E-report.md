# E 设置类与账号完成报告（2026-12-23）

## 改动
- 前台样式：`settings.css`、`qq-board.css`、`qq-device.css`、`qq-wizard.css`、`admin.css`、`auth.css`；脚本：`auth.js`。
- 前台模板：`settings.html`、`qq.html`、`_qq_list.html`、`_qq_slot.html`、`_qq_password_login.html`、`admin/update.html`、`login.html`、`account.html`、`auth/{forgot,register,reset,setup,totp}.html`。
- hub：`static/css/nodes.css`、`templates/account.html`、`templates/auth/register.html`。新增 `tests/test_settings_motion.py`。

## 各界面
- **设置**：标签、分段控件、布局卡片的过渡全换成 token。保存成功的提示图标由三角感叹号改为 `check`，载入时播一次。
- **QQ 接入**：展开的步骤内容上移淡入，状态徽标淡入。正在校验、准备、启动、登录、回收的位置显示 `loader`，文案与 `role="status"` 不变。
- **管理页**：标签、筛选片、搜索框、展开箭头加过渡，徽标淡入，展开敏感操作时表单上移淡入。「正在更新」「请求已提交」改用 `loader`。
- **登录类**：卡片入场沿用 `components.css` 的 `rise-in`，没有另写。出错的输入框在卡片到位后晃一次（最大 4px），播完写 `data-shaken`，切到恢复码再切回不重播。提交中的按钮显示 `loader`。`forgot.html` 补上加载 `auth.js`。
- **hub**：向导卡片上移淡入，列表行与展开箭头加过渡，`node-pulse` 保留。
- **图标粗细**：按 B 的档位，16px 及更小用 2，偏大的用 1.5。

## 与任务写法不同的地方
- 保存对勾没有调用 `playIcon`：设置是整页提交后重定向，由服务端直接输出 `is-playing`，因此不需要 A 改 `live.js`。
- 徽标与步骤的变化都伴随整页刷新，做的是载入时淡入，不是新旧两枚交叉淡化；每次打开页面都会播。

## 验证
- 测试 1005 条全过：动效三个文件 52 条，前台相关 19 个文件 790 条，hub 相关 5 个文件 163 条。`ruff check` 与 `ruff format --check`（src、tests）无问题。
- Orca 浏览器，浅色与深色：设置、QQ 接入、管理、账号、登录、二步验证、更新页，hub 的登录、列表、向导、用户、版本、系统设置。控制台为空，探测到的 CSP 违规为零，没有空图标。
- hub 截过图（浅色、深色、向导、390 宽），存在本机临时目录，未入库。向导五步及等待超时、安装码过期、安装失败都看过。hub 上 `gsap.min.js`、`Flip.min.js` 均为 404。
- 模拟 reduce：设置、QQ、账号，hub 的登录（含出错）、列表、向导、管理页，运行中的动画数为 0。
- 主要页面在 1024 与 390 宽无横向溢出；前台 1024 宽再切三档密度，同样没有。
- 结束后除进度条原有的内联位移外，没有内联样式。更新页、QQ 槽位状态变化后自动刷新正常。

## 没验证
- 实时流畅度没看：后台标签页常不出帧，终态多是用 `finish()` 或连续截图推到的。
- 没在浏览器里打开：`auth/reset.html`、`auth/setup.html`、槽位的分配与回收弹窗、hub 的注册出错。前两页有「按钮带 `loader`」的测试。
- 部分页面只看了一种配色：注册出错只看浅色，找回口令只看深色，hub 的邀请码、审计、全部服务器、节点详情只看浅色。
- 更新页与前台管理页没有单独模拟 reduce，靠 `test_reduced_motion.py` 保证。

## 需要配合（都不阻塞）
- **B**：其余页面的提交按钮只有「正在处理…」，没有 `loader`；要全站统一，可在 `front.js` 的 `markBusy` 里做。
- **协调者**：QQ 页的成功提示（`_qq_notice.html`、`_qq_slot_notice.html`）仍用三角感叹号，建议也换成 `check`，本次没改。
