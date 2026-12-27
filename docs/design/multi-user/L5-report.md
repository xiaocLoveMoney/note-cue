# L5 报告：生命周期与出口（含节点总数上限与托管开关）

2026-12-22。依据 `CONTRACT-P2-multi-qq.md`、`G5-report.md`，以及 `CONTRACT-P4.md`「第一段验收 · F4」里属于 `slot_service` 的部分。

**结论**：名下内容全部完成，默认行为仍是每个账号 1 个 QQ。两种数据库全量各有 1 条失败，是同一条，在 Z5 名下，见「需要别人改的」。改动没有提交。

## 做了什么

### 槽位生命周期（`slot_service.py`、`qq_slot_dao.py`）

- **开通**：没开放申请时抛 `HostedSlotsClosedError`；已占满返回 `ALREADY_HAS_SLOT`，不排队。检查与排队在分配锁里做，不会留下永远等不到的记录。
- **占槽位**：在同一个事务里删排队记录，分配期间反复跑队列也只占一个。节点模式下在同一事务里再数一次总数，满 3 个就不分，管理员手动分配同样受限。
- **排队**：没开放时不分配，位置保留。排队期间上限被调低、已经占满的人会被移出队列。
- **完成分配或恢复时不再删排队记录**：那时还在队列里的，是用户在排下一个。
- **释放**：`release(user_id, ordinal)` 已实现，审计原因是新增的 `AccountReleaseReason.USER_REQUEST`。
- **回收完成时**把那个 QQ 标为不在任何群里，档案与历史保留。
- **禁用账号**：各槽位同时处理，任何一个出错都不影响其余的。
- **回收邮件**写明是哪个 QQ：备注名、脱敏号码、第几个位置。
- **节点模式**：启动同步清单时解绑 0 号，不建运行时，不连接它。
- **Auth Token**：分配完成后下发，`reconcile` 里重试。

### 出口（`slot_egress_service.py`、设置页）

- 换代理时先把全部槽位标为待同步，再逐个切换；哪个没生效就停哪个，中途退出由 `retry_pending` 补上。
- 转让 owner 时双方全部槽位同时重写。一个槽位正被占着时，其余的不等它。
- 设置页「网络」：有几个 QQ 时逐个列出出口状态；只有一个时走原来的分支。

### 其他

- 定时任务 `refresh_groups`：每 60 分钟刷新一次各 QQ 的群列表。
- 删除没有调用方的过渡函数：`SlotService.slot_meta`、`qq_slot_dao.slot_meta_by_users`、`qq_slot_dao.get_by_user`。
- `SlotEgressService.view_for_user` 换成 `views_for_user`，原来只有设置页在用。

## 测试

在真实目录里跑，当时其他会话的改动也在里面。不含 `tests/hub`、`tests/release`，下面是各片的原样输出。

```
SQLite（5 片）                                PostgreSQL（6 片，临时容器，镜像与 compose.yaml 一致）
432 passed in 67.29s                         352 passed in 136.14s
394 passed, 4 skipped in 86.43s              417 passed in 142.29s
414 passed in 88.39s                         604 passed, 1 skipped in 165.95s
1 failed, 306 passed in 89.11s               1 failed, 252 passed in 76.17s
661 passed in 121.94s                        323 passed in 122.10s
                                             262 passed in 88.92s
```

| | 通过 | 失败 | 跳过 |
|---|---|---|---|
| SQLite | 2207 | 1 | 4 |
| PostgreSQL | 2210 | 1 | 1 |

- `tests/hub`（SQLite）：345 passed，新增的原因取值不影响管理后台。
- `ruff check`、`ruff format --check` 通过。
- 新增 `test_multi_slot_lifecycle.py`、`test_node_mode.py`、`test_hosted_slots.py`。多 QQ 的用例在测试里显式调高总闸。

| 验收 | 用例 |
|---|---|
| 并发开通不超过上限 | `test_concurrent_requests_never_exceed_the_limit` |
| 分配中反复跑队列只占一个 | `test_one_request_takes_one_slot_while_provisioning` |
| 调低上限不影响已有的 | `test_lowered_limit_keeps_existing_slots` |
| 一个失败不影响另外两个 | `test_failed_provisioning_leaves_the_others_alone`、`test_proxy_reaches_every_slot_and_failures_stay_local`、`test_token_is_pushed_after_provisioning` |
| 注销、禁用覆盖全部 | `test_deleting_covers_all_even_if_one_fails`、`test_disabling_covers_all_even_if_one_fails` |
| 转让 owner 不漏槽位 | `test_transfer_rewrites_every_slot_of_both_sides` |
| 四个账号只有 3 个成功 | `test_total_limit_across_accounts` |
| 0 号解绑且不连接，owner 能开 1 号 | `test_legacy_slot_is_unbound_and_never_contacted` |
| 托管开关 | `test_hosted_slots.py` 全部；节点模式忽略开关在 `test_node_mode.py` |

## 需要别人改的

1. **Z5**：`test_tenant_isolation.py::test_qq_routes_without_slot_never_reach_others_slot`，就是上面唯一的失败。托管开关默认关，alice 申请不到，也就不在排队。遍历路由之前加一行 `await env.context.system_settings.set_hosted_slots_enabled(True)` 即可（没有试跑）。
2. **I5**：`test_multi_qq_foundation.py::test_views_list_every_slot` 要传 `is_hosted_open=False`，因为 `SlotEnv.open_context` 现在默认打开托管开关。已经改好，用例通过。

## 与契约或 G5 报告不同的地方

1. **Token 在分配完成之后才下发**，不是紧跟「全新状态」校验。它会在数据目录里留下文件，后面的步骤失败再重试时，就通不过「全新」校验，槽位只能回收。保存过 Token 的账号，会在完成分配的事务里先标待下发，中途退出也能补上。
2. **`release` 不限制位置**：契约写的是「可以主动释放第 2、3 个」，G5 的接口约定只排除 0 号与已在回收的。我按接口实现，第 1 个也能释放；要限制的话由页面决定。
3. **释放或回收会一并取消该账号的排队**，沿用原来的行为，免得刚收回的槽位又分给同一个人。
4. **节点总数靠进程内的分配锁**挡住并发。应用是单进程的；多个进程连同一个库时挡不住。
5. **节点模式改回普通模式后，0 号不会自动绑回 owner**，要写进升级说明。

## 没验证的

- 真实 QQ、真实 LLBot 与真实边车。全部用假件测试。
- `NODE_MODE=true` 的完整进程启动。只测了清单同步、建运行时、分配这几步。
- 设置页只看了 3 个 QQ 时的暗色主题，390 与 706 像素宽都没有横向溢出；亮色主题没有看到。

## 留给后续会话的

- **Z5**：放开总闸只需把 `ACCOUNT_SLOT_LIMIT_CAP` 改成 `MAX_ACCOUNT_SLOTS`。放开后，`test_slot_limit_resolution`、`test_views_list_every_slot` 里按 1 断言的几处要跟着改。
- **Z5**：换代理是逐个等边车生效的，每个最多 15 秒。三个边车都没响应时，保存代理的请求要等 45 秒左右。
