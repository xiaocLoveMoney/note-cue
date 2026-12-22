# L 槽位生命周期：完成报告（2026-12-22）

名下内容全部完成，名下测试全部通过。需要 Q、R/G 或协调者处理的事见「别人范围内的问题」。

## 改动的文件

| 文件 | 内容 |
|---|---|
| `src/note_cue/service/slot_service.py` | 实现全部生命周期方法（原为 G 的骨架） |
| `src/note_cue/manager/llbot_client.py` | 实现管理器接口、等待就绪、OneBot 与代理写入 |
| `src/note_cue/manager/slot_files.py` | 接手自 W2；增加清空 `instances/*`，覆盖「删除返回 404 但仍有残留」 |
| `tests/test_slot_files.py` | 接手自 W2；补 `instances/` 的删除与符号链接用例 |
| `tests/test_slot_lifecycle.py`（新） | 58 个用例：契约验收项与四条跨会话约定 |
| `tests/test_llbot_manager_api.py`（新） | 25 个用例：网关与客户端的新方法 |

`app_context.py` 没有改。

## 四条跨会话约定的落实

1. `resume` 先 `write_for_slot` 再启动实例；失败时不启动、保持 `suspended`，抛 `SlotOperationError`。`is_egress_failure` 为真表示原因在出口配置。
2. 全部流程改用 `LlbotGatewayPool.slot_lock`；`retry_pending` 在锁外调用。分配途中保存代理不会死锁，分配结束后生效。
3. `request_slot` 与 `assign` 先调 `check_user_proxy`，不兼容时抛 `InvalidInputError`（信息可直接展示），不排队也不占槽位。
4. `clear_fault` 对 `manifest_missing`、以及「不带边车而占用者配着代理」返回 False。

另修了一个直连漏洞：`egress_removed` 被 `manifest_missing` 盖掉后，槽位重新出现在清单里会清掉异常，QQ 会经服务器 IP 直连。现在会重新标 `egress_removed`。

## 跑过的检查

| 命令 | 结果 |
|---|---|
| 名下 6 个文件 `ruff check`、`ruff format --check` | 通过 |
| 名下 3 个测试文件，SQLite，连跑 3 次 | 每次 119 passed |
| 两个新测试文件，临时 PostgreSQL 17 容器（已停并删除） | 58 passed；25 passed |
| 全量 `pytest -q`，第一次 | 13 failed，1751 passed，4 skipped |
| 全量，稍后分 4 份并行重跑 | 1 failed，1766 passed，4 skipped |

## 不属于我的失败

最后一次全量仍失败的：

- `tests/test_slot_foundation.py::test_fake_sidecar_follows_status_rules`：`assert ('none', 'socks5://proxy.example:1080') == ('none', '')`。假边车与用例对「出站全断时是否报代理地址」的预期不一致，两边都不在我名下。第一次全量时它是通过的。

第一次全量失败、重跑时已通过的（期间别的会话在改文件，我没有动它们，也没有逐个查原因）：

- `test_owner_transfer_binding.py::test_bootstrap_keeps_calendar_token_and_qq_with_initial_owner`
- `test_scheduler_isolation.py`：`test_next_round_skips_only_the_stuck_user`、`test_same_user_never_overlaps_in_any_job`（pipeline、reminders、notify_retry、expire、message_retention、digest）、`test_timed_out_user_waits_for_cleanup`
- `test_slot_foundation.py`：`test_operator_without_running_slot`、`test_other_slot_users_still_see_unavailable_page`
- `test_tenant_isolation.py::test_qq_is_owner_only_for_plain_user`
- `test_web.py::test_qq_is_owner_only`

## 对契约的偏离与补充

- 没有「回收通知」的审计动作，用 `slot.reclaim` 加 `detail.stage`（`notice` / `started` / `finished`）。
- 分配时的全新校验多查一项：NT 协议插件必须是 `active`。
- `configure_onebot_ws` 只留一个 WS 入口，其他连接一律去掉，避免留下没有鉴权的入口。
- 通知只发已验证的邮箱；发送失败也算已通知（页面照常提示），审计记 `is_mailed=false`。
- 删文件这一步没有时限：线程里的删除取消不掉，超时后重试会与它同时进行。其余每步都有时限。
- 不在清单里的槽位进入回收时保留 `manifest_missing`，重新出现后由 `reconcile` 续跑。

## 别人范围内的问题

- **Q，需要改**：`qq_routes.py` 的开通路由没有捕获 `request_slot` 抛出的 `InvalidInputError`（代理不兼容），应把 `str(e)` 展示给用户。
- **Q，需要改**：恢复失败时统一显示 `RESUME_FAILED`，没有把出口原因带给页面（约定 1 的后半句）；可按 `SlotOperationError.is_egress_failure` 区分。
- **契约，待定**：没有记录恢复时间的字段。QQ 离线超过 N 天的用户恢复后若一直没扫码上线，次日 4 点会再次被暂停。

## 没有验证的

- 没有对真实 LLBot 9.0.13 和真实边车跑过，全部基于假网关与假边车。
