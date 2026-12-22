# Q QQ 接入页完成报告（第二期阶段二）

2026-12-22。`/qq` 改为按每个用户自己的槽位分支，`require_qq_access`、`QQ_OWNER_ONLY_REASON`、`is_qq_operator` 与 `_qq_unavailable.html` 已删除。5 个还在断言「只有初始 owner 能用」的旧用例已按协调者授权改写，全量通过。

## 文件

- **修改**：`api/qq_routes.py`、`api/qq_device_routes.py`、`service/qq_login_service.py`（`QqLoginView` 加 `is_llbot_responding`，区分「连不上」与「有回应但接口报错」）、`templates/qq.html`、`static/css/qq-wizard.css`。
- **新建**：`templates/_qq_slot.html`、`_qq_slot_notice.html`、`_qq_egress.html`、`tests/test_qq_slot_pages.py`；以及契约文件表里没有列出的 `consts/qq_slot_consts.py`、`static/js/qq-slot.js`（槽位状态轮询）。
- **删除**：`templates/_qq_unavailable.html`。
- `app_context.py` 没有改。`_qq_password_login.html` 没有改，里面的差异是用户原有的改动。`test_qq_login.py`、`test_qq_device.py` 的差异来自 G，`test_qq_wizard.py` 没有改动。

## 验证

| 检查 | 结果 |
|---|---|
| `pytest -q tests/test_qq_{slot_pages,login,device,wizard}.py` | 35 + 44 + 49 + 32 passed |
| Q 名下文件 `ruff check`、`ruff format --check` | 通过 |
| 全量 pytest（SQLite，分 5 片并行） | 1764 passed，4 skipped |

没有在 PostgreSQL 上跑。

改写的旧用例（授权的后续任务，安全含义保留）：

| 用例 | 现在守住的事 |
|---|---|
| `test_web.py::test_qq_without_slot_touches_no_slot` | 没有槽位：只见开通页，操作 303、轮询 409、口令路由 404，owner 的 LLBot 收不到请求；owner 照常用自己的 0 号槽位 |
| `test_tenant_isolation.py::test_qq_routes_without_slot_never_reach_others_slot` | 从路由表枚举全部 `/qq*`，没有槽位的用户走一遍，0 号槽位的行与 LLBot 都没被碰到；申请开通只会排队 |
| `test_owner_transfer_binding.py::test_bootstrap_keeps_calendar_token_and_qq_with_initial_owner` | 转让并重启后 0 号槽位仍归原账号，新 owner 碰不到 |
| `test_slot_foundation.py::test_operator_without_running_slot` | 没有运行时：开通页、409、跳转带 `no_runtime` |
| `test_slot_foundation.py::test_slot_user_only_operates_own_slot` | 有槽位的用户的请求只到自己的 LLBot，别人的与 0 号都收不到 |

边车状态文案用 E 的 `SIDECAR_STATE_HINTS`，Q 不另存；新状态 `proxy_address_blocked` 已由 `test_every_sidecar_state_has_a_chinese_text` 覆盖。

### 浏览器走查（Orca 内置浏览器）

临时库加假 LLBot，1100 px 与 390 px 两种宽度，页面都没有横向溢出。

- 用槽位替身打开并截图：开通、排队、准备中、暂停（含回收日期）、回收中、带异常、边车停更、LLBot 连不上、LLBot 未就绪、口令锁定、向导（填 Token、扫码、已登录、代理口令被拒）、0 号槽位（正常与连不上）。截图逐张看过大部分；「带异常」「暂停但未通知」和部分桌面宽度的截图只核对了分支与宽度，它们与看过的页面用同一段模板。
- 用真实 `SlotService` 与假边车点过：开通 → 准备中 → 自动刷新到填 Token；暂停 → 恢复 → 回到向导。
- 浅色主题只看了向导一页。

没有在浏览器里看的：

- 账号密码登录、设备类型列表：`fakes_llbot` 不模拟这两组接口。模板没有改，由 `test_qq_device.py` 覆盖。
- 「已分配但运行时不在」（`starting`，契约分支表之外的一种）：只有测试覆盖。
- 边车异常恢复后的自动刷新：只确认了 15 秒后页面重新加载。
- 没有连真实 LLBot 与真实边车。

## 对契约的偏离

1. `GET /qq/slot/status` 比契约多 `has_fault`、`is_running` 两个字段。分配失败时 `state` 仍是 `provisioning`，只看契约的三个字段，页面会一直停在「正在准备」。
2. 分支表之外多两种显示：「QQ 接入正在启动」（已分配、运行时不在）与「LLBot 还没有准备好」（LLBot 有回应但接口不可用）。后者不算边车异常。
3. 边车异常、LLBot 未就绪、槽位口令出问题时，每 15 秒整页刷新一次，不走状态轮询：这几种情况恢复时槽位状态不变。
4. 非 0 号槽位忽略 `?step=connect`，也不显示 `docker compose` 命令，因为那一步只有管理口令和运维操作。

## 别人范围内的问题

- `templates/auth/register.html` 与 `README.md` 里「下一版开放」的说法已改成现状（授权的后续任务）。`docs/roadmap.md` 第 33 行仍写第二期「代码未开始」，不在授权范围，没有改。
- `_qq_password_login.html` 写「全部账号合计 10 分钟最多 5 次」。频控现在按槽位隔离，「全部账号」实际是「你这个槽位里的全部账号」。该文件有用户未提交的改动，没有动。
- 恢复是同步执行的：`SlotService.resume` 完成后才返回，点「恢复」后浏览器会一直等到实例就绪或超时（就绪时限 30 秒，写边车配置另算 15 秒）。
