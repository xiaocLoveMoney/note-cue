# B5 报告：看板的合并与分开切换、按 QQ 筛选

2026-12-22。依据 `CONTRACT-P2-multi-qq.md` 与 `G5-report.md`。没有执行写 git 的命令，没有连接真实服务器或容器 `note-cue-llbot-1`。

**结论**：有两个以上 QQ 时，侧栏顶部出现切换器，工具栏出现多选筛选，事务标出来源；只有一个 QQ 时页面与以前一致。编号不属于自己的一律 404。账号上限没有动，仍是 1；多 QQ 的用例直接写库给同一用户两到三个槽位。

## 做了什么

- **切换器**：「全部 QQ」、每个 QQ 一行（备注名、脱敏号码、在线状态、待确认数）、「已停用」分组、「管理 QQ」。用 `<details>` 加链接，没有脚本也能用；脚本只负责点外面或按 Esc 收起。切换时留在当前页，保留状态、排序、搜索词，去掉页码与选中项。
- **筛选**：与切换器共用参数 `qq`，可勾多个；单独看某个 QQ 时不显示。
- **一致性**：列表、导航计数、右栏、分页、越界重定向、批量、撤销、反馈、详情返回、搜索、日历、群分级都带同一个选择。「选择全部符合条件的」按 QQ 重新计算，不碰看不见的事务。
- **来源标注**：合并视图列出全部来源；单独视图只写「也来自 …」，群名取该 QQ 收到的那条来源所在的群。详情页逐条来源消息标注。
- **推送、提醒、每日摘要**：仍覆盖全部 QQ。账号登录过两个以上 QQ 时，正文末尾多一行「来源 QQ」，同一事务只推一次。日历订阅不变。
- **侧栏状态**：接入两个以上时显示「2/3 个 QQ 在线」。
- **`seed_demo`**：每条消息都写来源；`--multi-qq` 写成两个在用、一个停用。
- **顺带修了两处样式**
  - 深色主题下拉框没有箭头（负责人交办）：`protokit/components.css` 用 `background` 简写把箭头图清掉了，改成 `background-color`。前台明暗两种主题都看过，箭头正常；管理后台用同一个文件，没有单独看。
  - 390 宽时聚焦板式的列表标题被挤成几个字宽，单 QQ 也有这个旧问题：`bulk.css` 盖掉了窄屏规则，已改为胶囊换到下一行。

新增文件：`api/qq_board.py`、`dao/qq_stats_dao.py`、`templates/_qq_board.html`、`css/qq-board.css`、`js/qq-menu.js`、`tests/test_qq_board.py`。

## 验收对照

用例都在 `tests/test_qq_board.py`，另有一条在 `test_board_web.py`。

| 契约条目 | 用例 |
|---|---|
| 归属的边界 | `test_item_seen_by_one_qq_only…`、`test_same_message_from_two_qqs…`、`test_items_merged_across_groups…`、`test_feedback_in_one_view…`、`test_offline_or_left_or_late_qq…`、`test_retired_qq…` |
| 批量忽略不碰其他 QQ | `test_select_all_matching_never_touches_other_qqs`（四个列表页）、`test_bulk_total_matches_the_page_total` |
| 多来源不重复计数 | `test_same_message_from_two_qqs…` |
| 翻页、反馈、返回保持选择 | `test_counts_paging_and_redirects…`、`test_every_board_link…`（两种板式）、`test_forms_on_the_page…` |
| 越权 404、参数校验 422 | `test_other_users_qq_is_404…`、`test_invalid_values_are_422…`、`test_leaked_internal_ids…` |
| 单 QQ 回归 | `test_single_qq_page_has_nothing_new`（两种板式）、`test_push_is_unchanged_with_a_single_qq` |

「掉线期间照样归属」「恢复后补漏」由采集决定，这里只验证看板按已记下的来源显示；采集部分归 I5。

## 测试

全部 `tests/test_*.py`（含别的会话正在写的用例，跑的时候他们仍在改文件，所以两种数据库的条数不同），每种数据库分 4 片并行，各片原样输出：

```
PostgreSQL（临时容器，镜像与 compose.yaml 一致，已删除）   SQLite
542 passed in 187.56s                              549 passed in 85.23s
435 passed in 157.89s                              444 passed in 78.04s
737 passed, 1 skipped in 239.39s                   732 passed, 4 skipped in 109.15s
1 failed, 496 passed in 133.14s                    1 failed, 486 passed in 69.03s
```

- 合计：PostgreSQL 2210 passed / 1 failed / 1 skipped；SQLite 2211 passed / 1 failed / 4 skipped。
- **唯一的失败不是看板的**：`test_tenant_isolation.py::test_qq_routes_without_slot_never_reach_others_slot`，两种数据库相同，`POST /qq/label` 期望 303、得到 422。路由属于 Q5，用例属于 Z5。
- `tests/hub`（SQLite）：345 passed，在改完 `_macros.html` 之后跑的。没有在 PostgreSQL 上跑，也没有跑 `tests/release`。
- 我改过的文件 `ruff check`、`ruff format --check` 通过。

## 走查

Orca 内置浏览器，独立端口、临时数据目录、两个 `mock_onebot_server` 进程。1360 与 390 宽都看了明暗两种主题，但不是每个页面都看全了四种组合：

- 看过的页面：今天、全部事务、收件箱（分诊板式）、详情、日历、群分级，以及只有一个 QQ 时的今天页。
- 键盘开合、Esc 收起并还原焦点、点选后保留 `status` 与 `sort`：正常；最后一页的浏览器控制台没有错误。
- 临时进程与数据目录已删除。

## 与契约不同、或契约没写明的

1. **在详情页切换 QQ 会回到来源列表**，不留在详情：换了 QQ 后这条事务未必还在那个视图里。设置、账号等不支持筛选的页面，切换后去「今天」。
2. **经过设置、QQ 接入等页面后，选择会回到「全部 QQ」**，因为选择只存在地址里。
3. **详情页不因 `qq` 而 404**：事务不来自所选 QQ 时照样能看，前提是事务和编号都是自己的。
4. **右栏「今日模型调用」总是整个账号的**，「已收消息」跟随筛选。
5. **群分级页**：按「现在在群里」筛，停用的 QQ 筛出来是空的；「近 7 天消息」「生成事务」是整个群的数，不按 QQ 拆。
6. **`RETURN_QUERY_KEYS` 没有改**：`qq` 可以有多个值，单独用 `return_qq` 字段带回，对所有去向都生效。
7. **推送标来源按「登录过两个以上 QQ」判断**，换过号的单 QQ 用户也会看到这一行。

## 没验证的

- 真实 QQ、真实邮箱与 Bark 里的显示效果。
- 事务很多时来源子查询的耗时；没有做压测。

## 留给后续会话

- **Z5 · README**：「邮件对接」写明字段顺序固定，现在多 QQ 时「摘要」之后多一个字段「来源 QQ」；自定义邮件模板可用变量 `item.qq_sources`。看板说明里补切换器。
- **Z5 · `test_tenant_isolation.py`**：没有新增路由，不用登记；若要在那里补 `qq` 参数的越权，可参照 `test_other_users_qq_is_404…`。
- **Q5**：侧栏「管理 QQ」链到 `/qq`；备注名改动后看板立即生效。
