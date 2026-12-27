# I5 报告：一号多 QQ 的采集与归属

2026-12-22。依据 `CONTRACT-P2-multi-qq.md` 与 `G5-report.md`。

**结论**：「采集、归属与去重」已实现，「归属的边界」里归采集的各行都有用例。两种数据库全量通过。每个账号的上限仍是 1，改动没有提交。

## 做了什么

- **来源**：新消息与新公告记到「收到它的 QQ ∪ 仍占着槽位且在群里的其他 QQ」。重复到达只补实际收到的那个，所以后来进群的 QQ 不会被算进以前的消息。
- **@我**：用该账号登录过的全部号码判断。被 @ 的 QQ 若在消息落库之后才第一次登录，它补漏时把那条未处理的消息改记为「@我」，并重新带上前情。
- **落库锁**（新增 `service/ingest_locks.py`）：同账号同群一把，由运行时工厂分给全部 QQ；取合并转发在锁外。同步群列表另用账号级的锁，避免两个 QQ 同时改相同的群时在 PostgreSQL 里互锁。
- **公告分工**（新增 `service/announcement_duty.py`）：每轮重新计算，由在线且在群里的、编号最小的 QQ 轮询。
- **补漏**：修了一个原来就有的漏洞。重连后先到的实时消息会把进度推过缺口，缺口超过一页时永久漏掉。现在补漏结束前实时消息不推进进度；中途失败的群保留进度，下次连上再补。
- **换号**（G5 列的两个已知缺口）：事件自带的 `self_id` 与登录账号不同时先暂缓，等确认登录后再记；重试队列里的消息始终记到收到它的号名下。
- **模拟服务端**：新增 `--mention-id`（各进程里 @ 同一个号）与 `--group`（可重复，限定所在的群）。缺省行为不变。

## 测试

全量在「HEAD 快照 + 我的文件 + L5 改过的 `conftest.py`」的独立副本里跑，因为别的会话正在改同一目录，期间整个包一度无法导入。不含 `tests/hub`、`tests/release`。原样输出：

```
SQLite（4 片）                              PostgreSQL（8 片，临时容器，镜像与 compose.yaml 一致，已删除）
368 passed in 132.33s                       181 passed in 79.32s
568 passed, 4 skipped in 105.04s            235 passed, 1 skipped in 74.48s
721 passed in 167.99s                       508 passed in 187.18s
415 passed in 121.79s                       273 passed in 113.98s
                                            187 passed in 88.68s
                                            336 passed in 85.58s
                                            213 passed in 83.38s
                                            142 passed in 44.18s
```

| | G5 交付时 | 现在 |
|---|---|---|
| SQLite | 2034 passed / 4 skipped | **2072 passed / 4 skipped** |
| PostgreSQL | 2037 passed / 1 skipped | **2075 passed / 1 skipped** |

- 多出 38 条：`test_multi_qq_ingest.py` 33 条、`test_mock_onebot_server.py` 4 条、`test_multi_tenant_e2e.py` 1 条（两个子进程同群，中途杀掉一个）。
- 改坏实现来检查用例：去掉补漏保护、去掉锁共用、来源只记收到的那个，分别有 1、2、7 条失败。
- 副本里会起 `python -m note_cue.main` 子进程的用例，子进程加载的是真实目录的代码。
- 真实目录（五个会话的在建改动都在内）只跑了 SQLite 全量：2207 passed、4 skipped、1 failed。失败的是 `test_tenant_isolation.py::test_qq_routes_without_slot_never_reach_others_slot`：Q5 新增的 `POST /qq/label` 返回 422，用例期望 303。这条在我的副本里通过，不是我的改动引起；路由属于 Q5，用例登记按约定由 Z5 统一合入。

### 验收对照

| 契约 | 用例（`test_multi_qq_ingest.py`） |
|---|---|
| 两种到达次序都只有一行、两个来源 | `test_shared_group_stores_one_row_with_both_sources`、`test_simultaneous_arrivals_store_one_row` |
| @QQ 2 而 QQ 1 先到 | `test_mention_of_any_own_qq_counts`、`test_mention_counts_while_that_qq_is_offline`、`test_mention_is_recovered_when_that_qq_logs_in_later` |
| 一个掉线或暂停，两边都有 | `test_offline_or_suspended_qq_still_counts_as_member` |
| 先后掉线再恢复，中间补齐 | `test_alternating_outages_leave_no_gap`、`test_live_message_during_reconnect_does_not_hide_the_gap`、`test_failed_backfill_is_retried_on_next_connect` |
| 各在各的群；异群同文合并 | `test_each_group_belongs_to_its_own_qq`、`test_same_notice_in_two_groups_becomes_one_item_of_both` |
| 退群、后来进群 | `test_leaving_keeps_old_sources_and_drops_new_ones`、`test_joining_later_does_not_claim_earlier_messages` |
| 退出登录、换号 | `test_retired_qq_keeps_history_only`、`test_events_of_a_new_qq_wait_for_login`、`test_retry_keeps_the_original_source` |
| 公告一人轮询、掉线换人 | `test_announcements_are_polled_by_one_qq_and_handed_over` |
| 来源不出账号 | `test_two_users_in_one_group_stay_apart`、`test_mark_at_me_is_limited_to_the_owner` |

「在 QQ 1 视图里确认，QQ 2 同步变化」属于看板，归 B5。

## 没验证的

- 真实 QQ 与 LLBot：两个 QQ 同群时 `message_id` 与公告编号是否相同；不相同的话去重不成立。按源码应当相同，见「追加」。
- LLBot 不断线换号时的真实表现，以及它的事件是否总带 `self_id`（OneBot 11 规定要带）。不带时按最近绑定的号处理，与以前相同。

## 与契约不同、或契约没写明的

1. **进群时间无从得知**：补漏取回一条谁都没存过的旧消息时，按落库那一刻的群成员记来源。QQ 2 若在两边都离线期间才进群，会被多记进进群前的消息。
2. **退出又重进的群**：下次刷新群列表之前，别的 QQ 收到的新消息不会归它；它自己收到的照常归它。
3. **「@我」包括已停用的号**，与 `list_self_ids` 一致。
4. **合并转发**：先收到的 QQ 展开失败时，只存占位符，后到的 QQ 不会补上内容。单个 QQ 时本来也是如此，没有改。

## 接口变化

- `parse_segments` 的第二个参数由单个号码改为号码集合（G5 已写明要改），调用方都在我名下。
- `IngestService` 新增可选参数 `locks`；`SyncService` 新增属性 `is_slot_online`，由 `TenantRegistry.start` 填入。登记处的方法签名没有变。
- 没有改 `app_context.py`。

## 留给其他会话

- **L5**：定时任务照旧调用 `runtime.sync.refresh_groups()`。它现在还会重新确认登录账号，没断线就换了号、或初始化没成功时会重走一遍流程，可能抛 `DuplicateQqError`，由 `for_each_running` 记日志即可。
- **Q5**：退出登录后调用 `unbind_slot`。若 OneBot 连接没断、`get_login_info` 仍返回旧号，定时刷新会把它重新绑上；真实行为要实测。
- **B5、A5**：没有新要求，来源仍从 `map_sources`、`map_item_qq_seqs` 取。
- 应 L5 的要求，`test_views_list_every_slot` 改用 `open_context(is_hosted_open=False)`。

## 追加：两个 QQ 同群时 `message_id` 是否相同

2026-12-22。起因是怀疑 `message_id` 由各实例本地编号，两个容器会不同。

**结论：读源码的结果是跨实例一致，所以没有改去重、表结构和迁移。** 仍需真实 QQ 确认。

### 依据

看的是实际部署的版本：LLBot 9.0.13（compose 固定的镜像）、`plugin-onebot11` 1.2.0（npmjs）、`plugin-nt-protocol` 1.1.9（CNB 制品库）。TypeScript 源码从包里的 sourcemap 还原，只读，没有运行插件。

| 问题 | 结论 | 出处 |
|---|---|---|
| `message_id` 怎么来 | 对「会话类型-群号-`msgSeq`-`msgRandom`」算 MD5，取前 4 字节作 int32。群消息的输入不含登录账号，也没有自增计数 | nt-protocol `src/store.ts` 的 `buildShortIdKey`、`createMsgShortId`；注释写明这几个字段「所有人一致」 |
| 实时与历史是否相同 | 两条路都经 `convertToRawMessage` 再到 `OB11Entities.message`，用同一个函数算编号 | nt-protocol `ntqqapi/dispatcher.ts`、`ntqqapi/api/msg.ts`；onebot11 `protocol/entities.ts` |
| `message_seq` 怎么来 | 群消息取消息头第 5 字段，注释写「所有人一致的群 msgSeq」。实时与历史都带 | nt-protocol `ntqqapi/proto/msg.ts`、`dispatcher.ts` |
| `message_seq` 会不会缺失或为 0 | 收到的群消息没有看到特意置 0 的路径；写明可能为 0 的只有自己发出的私聊文件。服务器会不会漏给，不确定 | nt-protocol `ntqqapi/api/msg.ts` |
| `msgRandom` 会不会不一致 | 由发送方生成，注释写「两端一致」。已知例外是群撤回推送里偶尔为 0，note-cue 不处理撤回 | nt-protocol `ntqqapi/proto/msg.ts`；onebot11 `adapter.ts` |
| 公告编号 | 腾讯公告接口返回的 `fid`，原样透传。同一条公告对两个账号是否给同一个 `fid`，源码里看不出 | onebot11 `GetGroupNotice.ts` |

- 用源码里原样的算法，换两个登录账号算同一条消息，结果相同（`188703071`）；换 `msgSeq` 后不同。
- nt-protocol 1.3.0 的算法没有变。
- 仓库样例里的 12 条消息都带 `message_seq`；没有查看真实数据库。

### 为什么不顺手改成按 `message_seq`

- `message_id` 相同要求 `msgSeq` 与 `msgRandom` 都相同。改按 `message_seq` 只在一种情况下有用：两边的 `msgRandom` 不同，而源码说它一致。
- 代价是新增唯一约束。已有数据里若有相同序号的不同消息，升级会失败或要丢行；没有真实数据能证明不会。

### 新增用例

`test_multi_qq_ingest.py` 加 4 条（共 37 条）：一个实时、一个从历史拉到同一条，两种次序；`message_seq` 缺失与为 0。没有加「`message_id` 不同、`message_seq` 相同」的用例，因为现在的做法会存成两行。

SQLite 与 PostgreSQL 各跑采集、多 QQ、迁移、端到端相关的 7 个文件，两边都是 37 + 76 = **113 passed**。只加了用例，没有改源码，所以没有重跑全量。

### 真实 QQ 上怎么确认

两个 QQ 在同一个群都在线，群里发几条消息，再让其中一个断线重连一次，然后在 note-cue 的数据库里查（只读，两种数据库通用）：

```sql
-- 有结果：同一条消息得到了不同的 message_id，去重不成立，改按 message_seq
SELECT user_id, group_id, message_seq, COUNT(*) FROM raw_message
WHERE NOT is_announcement AND message_seq > 0
GROUP BY user_id, group_id, message_seq HAVING COUNT(*) > 1;

-- 有结果：同一条公告得到了不同的编号
SELECT user_id, group_id, sent_at, COUNT(*) FROM raw_message
WHERE is_announcement
GROUP BY user_id, group_id, sent_at HAVING COUNT(*) > 1;
```

- 第一条没有结果还不够，要同时确认这些消息在 `raw_message_qq` 里都有两个来源，而且第二个 QQ 真的收到过。掉线的 QQ 也会被记为来源，所以要看它自己的 `user_qq_group.last_message_seq` 有没有推进。
- 公告平时只由一个 QQ 轮询，要让编号较小的那个掉线，等另一个接手轮询一次，再查第二条。同一秒发布的两条不同公告也会出现在结果里，要看一眼内容。

### 剩余风险

- 编号算法属于插件，不是 OneBot 标准。几个槽位的插件版本要一致；升级后若算法变了，补漏会把旧消息再存一次，单个 QQ 也一样。
- `message_id` 只有 32 位，同群两条不同的消息可能撞号，后一条会被当作重复丢掉。一个群存着 1 万条时，新消息撞上的概率约为四十万分之一。单个 QQ 时本来就如此，没有改。
