# R 运行时与调度完成报告（第二期阶段二）

2026-12-22。契约里 R 名下的内容与 R-1 至 R-5 全部完成。G 移交的两个问题（退出时收尾不执行、OneBot 走系统代理）已修并配测试。

## 文件

**修改**：`service/tenant_runtime.py`、`scheduler.py`、`main.py`、`api/render.py`（只改 docstring，取值 G 已改好）、`manager/onebot_client.py`、`service/sync_service.py`、`tests/test_mock_onebot_server.py`、`tests/test_onebot_client.py`（不在契约的文件表里，加了 4 个用例）。
**新建**：`tests/test_tenant_runtime.py`、`tests/test_multi_tenant_e2e.py`、`tests/test_scheduler_isolation.py`、`tests/onebot_process.py`（起停 mock 子进程的共用工具，从 `test_mock_onebot_server.py` 挪出，改用 `allow_loopback_port`）。
**没有改**：`api/health_routes.py`、`tools/mock_onebot_server.py`（G、W2 的版本已满足要求）；`app_context.py`（一行未动）。

## 行为

- **不走代理**：`websockets.connect(proxy=None)`，已按 websockets 文档确认。用例把 `*_proxy` 环境变量指到不可达的 SOCKS 地址；临时去掉 `proxy=None` 后用例以 `ImportError` 失败，与 G 描述的现象一致。
- **监听重连**：`OneBotClient.run` 处理预期内的断线；预期外的异常由 `TenantRuntime._listen` 记堆栈、按退避重新开始。只有初始化成功过的连接断开后才把间隔退回 1 秒，token 不对时间隔会逐次加长，不再每秒重连。
- **退出**：`main.run` 期间自己接管 SIGINT / SIGTERM，uvicorn 重新触发的信号不再打断收尾。启动中途收到信号也会正常退出。未完成的请求最多等 5 秒。用例实启 `python -m note_cue.main` 后分别发两种信号，都看到 `note-cue stopped`，退出码 0（以前 SIGTERM 是 143）。
- **停止运行时**：先处理完已收到的消息（最多 3 秒）再取消；调用方中途被取消、收尾抛异常，都不会留下监听任务。`aclose` 同时停全部用户。
- **在线状态**：重连后要重新拿到登录信息才算在线。原来沿用上次连接的登录状态，QQ 已掉线也会刷新「最近在线时间」，影响不活跃判断。
- **调度**：按用户的任务（含 U 的 `message_retention`）与公告轮询共用 `run_tenant_job`，受并发上限与总时限约束。四个槽位任务已登记，id 为 `slot_queue`、`slot_reconcile`、`slot_inactivity`、`qq_presence`。
- **流水线允许轮次重叠**（契约没写）：间隔 20 秒而时限 300 秒，若同一时刻只许跑一轮，一个用户卡住会让所有人的后续轮次被跳过最多 5 分钟。现在下一轮照常执行，只跳过还没跑完的用户；并发上限对重叠的各轮合计生效。其余任务不重叠。

## 验证

| 检查 | 结果 |
|---|---|
| R 名下测试加 `test_onebot_client.py` | 54 passed，4 份同时跑，全部通过 |
| 14 个相关文件 `ruff check`、`ruff format --check` | 通过 |
| 全量 pytest，SQLite（73 个文件分 5 片并行，不是单条 `pytest -q`） | 1662 passed，4 skipped，5 failed |

5 个失败都不在 R 的文件里，断言的是「QQ 只对初始 owner 开放」的旧行为（旧页面文案，或 403 现在是 409），Q 放开后需要更新：

- `tests/test_tenant_isolation.py::test_qq_is_owner_only_for_plain_user`
- `tests/test_web.py::test_qq_is_owner_only`
- `tests/test_owner_transfer_binding.py::test_bootstrap_keeps_calendar_token_and_qq_with_initial_owner`
- `tests/test_slot_foundation.py::test_operator_without_running_slot`
- `tests/test_slot_foundation.py::test_other_slot_users_still_see_unavailable_page`

全量跑的时候其他会话还在改代码，结果只代表当时的工作区。

## 与契约的出入

- R-2「假网关 502 使 `start` 失败」：建运行时本身不访问 LLBot，502 不会让它失败。用例在建运行时里加了一次网关访问来制造这个失败。
- R-1「管理端在线状态」：断言的是管理端取数用的 `TenantRegistry`，没有打开管理端页面。

## 别人范围内的问题

- 退出时若有调度任务正在执行，APScheduler 会记一条带 `CancelledError` 堆栈的 ERROR，不影响收尾。

## 没有验证的

- 没有跑 PostgreSQL。
- 没有连真实 LLBot，没有在容器里执行 `docker stop`，没有用浏览器打开页面。
- 没有在真的设了 macOS 系统代理的环境下跑，只用环境变量模拟。

## 补充（同日，协调者追加的两件事）

**同一用户同一任务至多一个实例。** 按用户的任务原来就有保证，这次补了测试：

- 靠 `scheduler.for_each_active_user` 里每个任务一份的 `in_flight` 集合：触发时跳过还在跑或在排队的用户，判断与登记之间没有 `await`；超时的用户要等被取消的那次清理完才移出。流水线另有 `Pipeline` 自带的按用户锁。
- 公告轮询的定时触发由 APScheduler 的 `max_instances=1` 保证，但它可能与「连上后的首次轮询」同时跑。落库有去重，不会重复入库；这次在 `SyncService.poll_announcements` 加了锁，改为排队。
- 测试（`tests/test_scheduler_isolation.py`）：`test_same_user_never_overlaps_in_any_job`（六个按用户的任务各一遍）、`test_every_per_user_job_is_covered`（以后新增任务漏测会失败）、`test_next_round_skips_only_the_stuck_user`、`test_timed_out_user_waits_for_cleanup`、`test_overlapping_pipeline_rounds_push_once`、`test_announcement_polls_of_one_user_are_serialized`。在临时副本里去掉 `in_flight` 登记后，前述第一、三、四项失败；`push_once` 仍通过，因为流水线自己的锁也挡得住。

**仍可能重复推送的一种情况（不是并发引起，未改）**：总时限正好在发邮件时到，邮件在线程里照常发出，而推送记录停在「发送中」，10 分钟后补发任务会再发一次。进程在发信途中退出也是同样结果，属于原有的「至少一次」投递；要消除得改 `mailer.py` / `notify_service.py`。

**websockets 下限**改为 `>=15.0`：更新日志写明 15.0 起自动使用系统代理，并用 `proxy=None` 关闭；实测 14.2 传这个参数报 `TypeError`，15.0 正常。`requirements.lock` 是 17.4，已满足，没有改动。OneBot 客户端、mock、运行时与端到端测试另用 15.0 跑过，46 passed。

**重跑**：名下测试（含 `test_onebot_client.py`）64 passed；全量 SQLite（75 个文件分 6 片并行）1764 passed，4 skipped，0 failed，上文的 5 个失败已随 Q 的更新消失。
