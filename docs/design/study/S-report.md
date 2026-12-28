# S 完成报告：账号服务、同步服务、装配与调度

## 改了哪些文件
- 名下：`dao/study_dao.py`、`service/study_account_service.py`、`service/study_sync_service.py`、`manager/egress.py`（`standalone`）、`app_context.py`、`scheduler.py`（`study_sync`）、`tests/study_support.py`、`tests/test_study_{dao,account_service,sync_service}.py`、`tests/test_egress.py`、`tests/test_scheduler_isolation.py`。
- 契约没列、我新建的：`service/study_gateway.py`（打开平台客户端、限时、异常归类、加解密）、`service/study_task_merger.py`（作业 → 事务）。

## 跑了什么
| 内容 | 结果 |
|---|---|
| `test_study_{account_service,sync_service,dao}`，SQLite | 84 通过 |
| 同上，临时 PostgreSQL 18.7 容器（已停并删除） | 84 通过 |
| `test_egress`、`test_scheduler_isolation`，SQLite | 77 通过 |
| `test_{study_notify,notify_service,item_service,concurrent_updates}`，SQLite（在最后两处小改之前跑的） | 59 通过 |
| `test_{web,tenant_isolation,multi_tenant_e2e,live_behavior}`，SQLite（同上） | 55 通过、1 失败，见「要别人配合」 |
| `ruff check`、`ruff format --check`（自己的文件） | 通过 |

## 没验证的
- 没连真实平台；服务与 A 的真实客户端只在装配处接上，联动没有测试，用例都用假客户端。
- 没跑全量；没起服务看页面。

## 要别人配合
- **A**：学习通倒计时较粗（精度大于 1 分钟）时，`_is_countdown_matching` 通过后算「已确认」，我随即把 `checked_at` 更新为当前时刻，于是 `DETAIL_RECHECK_HOURS`（12 小时）的重读永远不会触发，小于倒计时精度的改期发现不了。建议粗倒计时对上时仍放进 `unverified_keys`（截止时间照样保留）。这是读代码得出的，没有写用例复现。
- **C**：`tests/test_web.py::test_shell_keeps_every_entry_and_works_without_scripts` 失败，侧栏多了 `/study/*` 两项，期望值要更新。

## 与契约不一致或契约没写明、我的取舍
- `StudyQr` 多一个 `is_account_mismatch`：扫的不是原来的账号时 `state=CANCELLED` 且它为真。C 的页面已经在用。
- 没读全、又一份作业都没有：账号记为「暂时连不上」并退避，不算首次同步成功，避免显示成「没有作业」。没读全但有作业的按正常处理。
- 同一次既退回又改期：只推「退回重做」，改期次数与原定时间照记。
- 退回时已过截止：事务保持已完成；之后延长到未来再恢复并推送。
- `return_count` 在平台变回待交时就加一，不论事务有没有恢复。
- 首次见到就已交的作业（不只绑定时）`submitted_at` 都为空，不计入「本周已交」。
- `list_open_upcoming` 里没有截止时间的只列已生成事务的。
- 作业撤销、解绑时改为已忽略的事务，`is_relevant` 一并置假，与人工忽略一致。
- 途中重新绑定：旧结果丢弃后立即用新绑定再同步一次。密码绑定成功会作废还没扫完的二维码。
- 平台客户端抛出的意外异常按「暂时读不了」处理并退避；日志只有错误类名，没有堆栈。
