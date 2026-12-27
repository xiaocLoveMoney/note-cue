# Q5 报告：QQ 接入页与 Auth Token（含原 F4 的页面说明）

2026-12-22。依据 `CONTRACT-P2-multi-qq.md`、`G5-report.md`、`CONTRACT-P4.md`。

**结论**：多 QQ 的接入页、Token 的加密保存与逐个下发、备注名、释放位置都已实现。总闸 `ACCOUNT_SLOT_LIMIT_CAP` 仍是 1，每个账号默认还是 1 个 QQ。全量测试只剩 1 条失败，在 Z5 的 `test_tenant_isolation.py`，要改的内容见「给 Z5」。改动没有提交。

## 做了什么

- **`/qq`**：能接几个 QQ（或已占着几个）时先列出各个位置，`/qq?slot=N` 是其中一个。只有一个位置时 `/qq` 直接是原来的向导，地址里不出现 `slot`。
- **`slot` 参数**：全部 QQ 路由都支持。别人的、不存在的位置一律 404，越界 422。有几个槽位却没指明时不执行：表单跳回并提示，轮询回 409。
- **Auth Token**：按账号加密存一份，逐个下发。失败的只标记那一个，由 `reconcile` 重试。页面只显示「已保存」，可更换、可删除。有 QQ 登录着时，更换要先勾选确认。
- **新增路由**：`POST /qq/token/clear`、`POST /qq/label`、`POST /qq/slot/release`（只能释放第 2、3 个位置，要勾选确认）。
- **退出登录**：对应的 QQ 档案标为已停用，历史保留。
- **原 F4 的说明**：托管关闭时显示「这个站点暂不提供 QQ 托管」，不给申请按钮，已接入的和已排队的保留。达到上限、节点总数上限也有说明。
- **LLBot 的提示**：显示前打码 QQ 号并截断。

新文件：`api/qq_slot_state.py`，模板 `_qq_{list,notice,token_form,accounts,risks}.html`，测试 `test_qq_tokens.py`、`test_qq_multi_pages.py`。

## 有意改变的行为

- LLBot 拒收新 Token 时，以前提示失败，现在提示「已保存，会自动重试」。
- 「恢复」按位置单独冷却，不再与「开通」共用。

## 测试

全量，在共享目录里跑（别的会话同时在改文件），原样输出：

```
SQLite                    1 failed, 2958 passed, 4 skipped in 339.46s
PostgreSQL（临时容器）      1 failed, 2961 passed, 1 skipped in 655.18s
```

两边是同一条：`test_tenant_isolation.py::test_qq_routes_without_slot_never_reach_others_slot`（Z5 的文件，新路由要在里面登记）。

更早一轮分片跑时，`test_gen_slots.py::test_symlinked_slot_directory_is_rejected`（A5）也失败过。原因是我的终端当时设了 `umask 077`，恢复成 022 后通过，不是代码问题。

`ruff check` 与 `ruff format --check`：我的 15 个 Python 文件全部通过。

| 契约里的验收 | 用例 |
|---|---|
| 越权 | `test_slot_isolation.py::test_other_users_position_is_404_everywhere`：A 带 `slot=2`、`slot=3` 与 B 的 `qq` 编号访问，全部 404，假网关零请求 |
| 隔离 | `test_qq_tokens.py::test_one_slot_failing_does_not_affect_the_others`；`test_qq_multi_pages.py::test_one_position_does_not_affect_the_others` |
| Token 搜不到明文 | `test_qq_tokens.py`：日志、审计、用户页面、导出、管理端页面 |
| 新位置自动填 Token | `test_qq_multi_pages.py::test_next_position_is_filled_with_the_saved_token`（走真实的分配流程） |
| 单 QQ 回归 | `test_qq_multi_pages.py::test_single_qq_page_has_no_positions`，加原有的向导、登录用例 |

**浏览器走查**（Orca 内置浏览器，临时应用加假 LLBot）：看了列表页、单个位置、单 QQ、新用户四种页面。每种都看过明暗两种主题，也都看过 390 像素宽，没有横向溢出。列表页停留 10 秒没有反复刷新。实际提交了一次释放，完成后列表正确更新。

## 没有验证

- 真实 LLBot：三个容器共用一个 Token 能否同时在线；退出后重新登录同一个号能否重新绑定；更换 Token 对在线 QQ 的影响。
- 浏览器里没有逐个看暂停、维护、重复登录、排队等状态，这些只有用例覆盖。假 LLBot 不提供设备类型，所以多 QQ 下的「选择登录设备」也没有在浏览器里看到真实内容。

## 留给其他会话

**给 Z5：`test_tenant_isolation.py`** 改三处。我在临时副本里改过，整个文件 12 条在 SQLite 上全部通过：

1. `QQ_STATUS_EXCEPTIONS` 加 `("POST", "/qq/label"): 422` 与 `("POST", "/qq/slot/release"): 422`（缺必填参数）。
2. `QQ_SLOT_ACTIONS` 加 `("POST", "/qq/token/clear")`（没有槽位也能提交）。
3. `test_qq_routes_without_slot_never_reach_others_slot` 开头加 `await env.context.system_settings.set_hosted_slots_enabled(True)`。托管开关默认关闭，不打开的话末尾「alice 在排队」的断言不成立。这一处来自托管开关，不是新路由引起的。

**给负责人**

- `static/app.js` 的 `initQqPolling` 已经没有页面使用，可以删。
- `QqLoginService.submit_auth_token` 与 `ReplaceConfirmationRequiredError` 页面已不用，但 L5 的 `test_slot_foundation.py:233` 还在调。要和那条用例、`test_qq_login.py:441` 一起删。
- 我格式化时通配符误带上了 B5 的 `api/qq_board.py`，可能重新折了一行，只影响格式。

**给 L5**

- 回收提醒邮件说会清除 Auth Token。槽位里的会清除，账号保存的那份仍在，建议改文案。
- 恢复成功后可以立即调一次 `push_to_slot`。现在暂停期间换的 Token 要等下一次 `reconcile` 才下发。

**已知限制**：还没有槽位的账号不能预存 Token，提交会跳回并提示。
