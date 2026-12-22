# A5 报告：管理端、配额、导出（含托管开关与 `gen_slots --node`）

2026-12-22。依据 `CONTRACT-P2-multi-qq.md`、`CONTRACT-P4.md` 第一段 F4、`G5-report.md`。

**结论**：名下各项已完成，两种数据库的测试全部通过。总闸 `ACCOUNT_SLOT_LIMIT_CAP` 仍是 1，每个账号默认仍只能接 1 个 QQ。改动没有提交。

## 做了什么

- **配额**：新增「可接入的 QQ 数量」，系统默认值在 `/admin/system`，按用户覆盖在用户详情页，范围 1–3，填 0 被拒。留空时系统默认按部署模式取（托管 1、节点 3），用户覆盖则跟随系统默认。调低后已占的槽位不动。`load_slot_limit` 的签名没变。
- **托管开关**：在 `/admin/system` 的「QQ 槽位」一节，权限 `system.settings`。值有变化才写审计（`system.settings_update`，`section=hosted_slots`）。节点模式下注明开关不起作用。沿用 `POST /admin/system`，**没有新增路由**。
- **槽位页**：手动分配改为和 `load_slot_limit` 比较，不看托管开关；在线状态按槽位取；一人占几个槽位时，标「第 N 个 QQ，共 M 个」。
- **用户列表与详情**：接了几个 QQ 的，列表显示「在线数/总数」（如 `1/3`）和每个槽位的状态，详情逐个列出。只有一个时与原来一致。不出 QQ 号与备注名。
- **导出版本 2**：新增 `qqs`（`seq`、`label`、`masked_id`）；`items[]` 与 `groups[]` 各加 `qq_seqs`。来源按每批 1000 条事务查询，避免超过数据库的绑定参数上限。
- **`gen_slots.py --node`**：数量大于 3 时拒绝，且不写任何文件；没给 `--count` 时默认 3。参数记进生成文件的文件头。不带 `--node` 时行为不变。
- **注销、删除、禁用**：`user_admin_service.py` 不用改，它调用的钩子已处理全部槽位。补了用例。
- `_admin.html` 改了一句「没有分配」的提示，负责人已同意由 A5 改。
- `app_context.py` 只改了 `QuotaAdminService` 与 `SlotAdminService` 的构造参数。

## 验收对应的用例

| 验收 | 用例 |
|---|---|
| 分配：到上限才拒绝；调低不影响已有的 | `test_admin_slots.py::test_assign_up_to_the_limit` |
| 配额：覆盖、系统默认、部署模式的优先级；0 与越界；总闸 | `test_quota.py` 的 `test_slot_limit_*`（4 条） |
| 注销与删除：三个槽位全部回收 | `test_admin_slots.py::test_deleting_an_account_reclaims_all_its_slots` |
| 禁用：一个失败，其余照常 | `test_admin_slots.py::test_disabling_suspends_the_rest_when_one_slot_fails` |
| 管理端不出 QQ 号与备注名；在线状态按槽位 | `test_admin_slots.py::test_pages_show_every_slot_of_a_user` |
| Token 与他人的 QQ 不进导出 | `test_account_export.py` |
| 托管开关：权限、CSRF、审计、手动分配不受影响、节点说明 | `test_admin_slots.py` 的 `test_hosted_switch_*`、`test_invalid_policy_leaves_hosted_switch_alone`、`test_manual_assign_ignores_hosted_switch`、`test_node_mode_marks_hosted_switch_as_ineffective` |
| `--node --count 4` 拒绝，不带不受限；上限常量两处一致 | `test_gen_slots.py` 的 `test_node_mode_*`、`test_constants_match_application` |

关闭开关后「申请被拒、排队不分配」属于 L5 的用例。

## 测试结果

**1. 隔离快照**（提交 `94029f4` 加 A5 的文件，不含其他会话的改动），5 片，各片原样输出：

```
SQLite                                       PostgreSQL（临时容器，镜像与 compose.yaml 一致）
452 passed in 126.59s                        452 passed in 166.82s
724 passed in 144.66s                        724 passed in 215.84s
244 passed, 4 skipped in 93.20s              248 passed in 128.88s
360 passed in 142.33s                        359 passed, 1 skipped in 165.68s
275 passed in 99.54s                         275 passed in 138.80s
```

合计 SQLite 2055 passed / 4 skipped，PostgreSQL 2058 passed / 1 skipped。`tests/hub` 与 `tests/release` 在 SQLite 上 747 passed。

**2. 真实目录**（含其他会话当时的在建改动），只跑 SQLite：2207 passed / 4 skipped / **1 failed**；`tests/hub` 与 `tests/release` 747 passed。失败的是：

- `test_tenant_isolation.py::test_qq_routes_without_slot_never_reach_others_slot`：测 `/qq` 路由，失败处是 `POST /qq/label` 期望 303、得到 422。这条路由属于 Q5 的在建改动，A5 没有改。

**3. 其他**：A5 的文件 `ruff check`、`ruff format --check` 通过。四个管理页用 Orca 浏览器生成了明暗主题、1280 与 390 宽共 16 张截图，页面都没有横向溢出；人工看了其中 6 张。看的是渲染后导出的静态页，没有在浏览器里提交表单，提交由用例覆盖。

## 改了断言的已有用例

- `test_quota.py::test_admin_updates_defaults_with_audit`：审计明细多了 `slot_limit_from`、`slot_limit_to`。
- `test_admin_slots.py::test_user_pages_show_slot_metadata`：替身从 `is_online` 换成 `is_slot_online`，另加单 QQ 回归断言。
- `test_admin_slots.py` 的 `SLOT_COUNT` 从 2 改为 3。

## 没验证的

- 其他会话合入后的 PostgreSQL 全量。
- 真实 QQ、真实 LLBot、真实节点上的 `gen_slots.py --node`。
- 五万条事务规模的导出耗时；分批只用每批 1 条验证过结果会合并。

## 留给后续

- **L5 / Z5**：`SlotService.slot_meta` 与 `qq_slot_dao.slot_meta_by_users` 已没有调用方，可以删除，两个文件都归 L5。
- **Z5**：
  - 总闸放开之前，管理员填 2 或 3 能保存，但生效值仍是 1。
  - 没有要加进 `test_permission_matrix.py`、`test_tenant_isolation.py` 的路由。
  - 升级说明要写：托管开关默认关，要开放申请就去 `/admin/system` 打开；导出格式变为版本 2。
  - 部署文档要写 `gen_slots.py --node`。
