# G 地基完成报告（第二期阶段一）

2026-12-22。契约「阶段一：G 地基」全部完成；实际接口、夹具、骨架归属、偏离与已知问题见 `CONTRACT-P2.md` 末尾「接口登记」，此处不重复。

## 文件

**新建**：`consts/slot_consts.py`、`dao/qq_slot_dao.py`、`manager/slot_manifest.py`、`manager/egress_sidecar.py`（骨架）、`service/slot_password_store.py`、`service/slot_gateways.py`、`service/slot_service.py`、`service/slot_admin_service.py`（骨架）、`service/slot_egress_service.py`（骨架）、`service/tenant_runtime.py`、`migrations/versions/e7b3c9d2a615_qq_slot.py`；测试 `fakes_llbot.py`、`fakes_sidecar.py`、`test_slot_manifest.py`、`test_slot_migration.py`、`test_llbot_gateway.py`、`test_slot_foundation.py`。

**修改**：`app_context.py`、`main.py`、`config.py`、`scheduler.py`、`model/orm.py`、`consts/auth_consts.py`、`consts/setting_consts.py`、`consts/llbot_consts.py`、`manager/llbot_client.py`、`service/system_settings_service.py`、`api/qq_routes.py`、`api/qq_device_routes.py`、`api/render.py`、`api/health_routes.py`；测试 `conftest.py`、`test_web.py`、`test_qq_login.py`、`test_qq_device.py`、`test_ingest_hardening.py`、`test_permission_matrix.py`、`test_migrate_sqlite_to_pg.py`（造数据的函数原来假定整数主键都有序列，`qq_slot.id` 没有）。

`app_context.py`、`scheduler.py`、`system_settings_service.py` 里另有 U 会话加的行，已保留。

## 验证

| 检查 | 结果 |
|---|---|
| 全量 pytest，SQLite（分 5 片并行） | 1407 passed，4 skipped（需要 PostgreSQL 的用例） |
| 全量 pytest，PostgreSQL 18.7（与 `compose.yaml` 同一镜像，6 片各用一个库） | 1409 passed，1 skipped，1 failed；失败的是 `test_migrate_sqlite_to_pg.py::test_copies_rows_foreign_keys_and_sequences`（原因见上），改后只重跑了该文件与三个迁移测试文件：13 passed，1 skipped |
| 迁移升级、降级、再升级 | 两种数据库都通过（`test_slot_migration.py`，带四个口令键的数据） |
| `ruff check`、`ruff format --check` | 通过 |
| 实启 `python -m note_cue.main`（临时目录与临时库，`SLOT_MANIFEST_PATH` 为空，接 `mock_onebot_server`） | 启动正常，0 号绑给 owner，`/healthz` 报 `onebot_connected: true`，消息入库 |
| 同上，清单含 2 个槽位 / 清单文件不存在 | 新增 2 个空闲槽位 / 拒绝启动并说明原因 |

临时容器已删除。全量包含当时工作区里 E1、W2、U 的文件，没有不属于 G 的失败。

## 没有验证的

- 没有连真实 LLBot：owner 的 QQ 页只用假 LLBot 验证过（`test_qq_*`、`test_web`）。
- 没有用浏览器打开页面。
- 没有用真实边车；假边车与 `proxy-slot.md` §3 的一致性靠对照文档。

# 阶段三：G 收尾

2026-12-22。契约「阶段三：G 收尾」、协调者追加的 10 项、R2 安全审阅的修复，以及 `QQ_PUSH_USER_ID` 留空的问题都已处理。除合并提交 `d6f45f4` 外没有提交，没有 push。

**需要真实 QQ 号的部分没有验证**，见文末。**迁移 head 现在是 `f4d2b8a7c130`**，不再是 `CONTRACT-P5.md` 第 17 行写的 `e7b3c9d2a615`（该文件按约定没有改）。

## 合并 `xiaocLoveMoney/multi-user-merge-main`（`d6f45f4`）

| 冲突处 | 怎么解决 |
|---|---|
| `api/group_routes.py` | 用 main 的筛选、排序、批量，加上配额检查；`GroupNotice` 移到 `consts/group_consts.py` 并加 `LIMIT_REACHED`；单个与批量路由都接住 `GroupLimitReachedError` |
| `templates/groups.html` | 用 main 的页头与批量表单，保留配额变量；`_group_quota.html` 的说明覆盖批量 |
| `service/dashboard_service.py` | 两条批量路径共用 `_set_tiers` 检查配额，超限时整批拒绝；没人用的 `group_dao.list_existing_ids` 删掉 |
| `consts/setting_consts.py` | 保留 `LEGACY_CALENDAR_TOKEN` 与 `SLOT_*`；已搬进槽位行的 `LLBOT_*` 键不恢复 |
| `main.py` | 同时保留 main 的 `proxy_headers=False` 与第二期的正常关闭流程 |
| 迁移 | 排成单链：`361ed094ab61 → e6b1c4d8f203 → c5e8a1d4f7b2 → e7b3c9d2a615 → f4d2b8a7c130` |
| 测试 | 新增 `test_quota.py::test_bulk_follow_over_limit_changes_nothing` 与「只有一个 head」的断言；假边车期望值按新状态规则更正 |

## 逐条结果

1. **`test_fake_sidecar_follows_status_rules`**：期望值已更正。
2. **Q 的两处**：代理与边车不兼容时，开通页显示原因并给出设置页入口；恢复失败且是出口原因时单独提示。
3. **不活跃起算时间**：取最近登录看板、QQ 最近在线、最近一次恢复三者中最晚的。新列 `qq_slot.resumed_at`，恢复后重新计满 N 天。
4. **E2 的两处**：owner 转让后立即重写双方的 `egress.conf`；启动时把已保存的代理同步到槽位，已是最新的不重写。
5. **M2 分片时的 8 条失败**：不是测试互相干扰，也不是时间敏感。从 `scheduler.py` 去掉 `in_flight.update(user_ids)` 这一行，恰好出现同样的 8 条失败。据此**推断**：M2 跑全量时，R 正在同一工作区改这个文件，还没加上这一行。当时的文件内容没有留存，不能直接证实。现在的代码上没有再出现，次数见下面的「验证」。
6. **GitGuardian 误判的字面量**：迁移和测试里改成两个并列的元组，用 `dict(zip(..., strict=True))` 组成映射，行为不变。
7. **文档**：roadmap 的第二、三期状态，README 的当前状态，`docs/deploy.md` 第 7 节（重启后的恢复、直连不能访问内网），设计 README 的三层说明与风险。README、`docs/deploy.md` 的部署部分由 D3 更新。
8. **真实组件联调**：见下。
9. **PostgreSQL 与迁移**：见「验证」。
10. **浏览器走查**：见下。
11. **R2 审阅**：中危 3 条全修，低危 7 条全修、L7 部分修，见 `R2-phase2-review.md`「处理结果」。
12. **`QQ_PUSH_USER_ID` 留空**（D3 发现）：已复现，`Settings` 报 `int_parsing`、拒绝启动。`config.py` 现在把空串与全空白当作未设置，非数字仍然报错。`tests/test_config.py` 4 条，其中一条直接加载 `.env.example`；修复前失败 3 条。

## 真实组件联调（第 8 项）

`gen_slots.py --count 2` 生成 2 个槽位，用派生 LLBot 镜像、边车、应用镜像和一个 SOCKS5 代理容器组成独立的 compose 项目。没有碰 `note-cue-llbot-1`。

| 步骤 | 结果 |
|---|---|
| 清单同步，空闲槽位的实例停止且 `autostart` 为 false | 通过 |
| 两个用户开通，都到「提交 Auth Token」 | 通过 |
| `status.json`：`direct`；配代理后 `active`；停掉代理后 `proxy_unreachable`，设置页有提示 | 通过 |
| 代理不通时断网 | 通过。经代理能取到 HTTP 响应，停掉代理后超时，没有回落直连。第一次的检查只看 TCP 能否连上，而连接会先被转到本机中继，不能说明问题，已改为看有没有收到响应 |
| 管理端槽位页、实例日志 | 通过。owner 能看，admin 看别人的返回 403 |
| 禁用后暂停，容器重启后仍停着；恢复 | 通过 |
| 正常槽位的容器重启 | 31 秒后由 note-cue 启动 |
| 回收后的数据目录 | 通过。先放进会话、设备文件、消息库、临时文件；回收后「必须删除」的全没了，`webui_token.txt`、`manager.json`、`state/` 都在，`egress.conf` 已删，边车为 `no_config` |
| 边车重启后页面提示出口异常 | 通过。重启 LLBot 后恢复 |
| R2 的 M1、M2、M3、L6、L8 | 通过，见 R2 报告 |

其中「LLBot 重启后恢复」第一次超时：本机在那时休眠了约 40 分钟，定时任务全部推迟；唤醒后自动恢复。之后在防休眠状态下重测通过。

## 浏览器走查（第 10 项与验收 R-1）

用 Orca 内置浏览器操作本地服务。LLBot 与边车是假件，消息来自两个 `mock_onebot_server` 进程。全部是真实点击与填写。

- 两个用户各自开通；收件箱里只有各自进程的事务。
- 管理端：停用、启用、分配、回收、重试回收、清除异常、日志。
- 排队显示位置，取消排队；回收后队首自动分到槽位，页面自动更新。
- 禁用、启用后仍是「已暂停」，点「恢复」后可用。
- `/admin/system` 与用户详情页的配额能显示、能保存，群分级页显示上限；不活跃天数低于 14 被拒，原值不变。
- 设置页网络标签的说明齐全。这次没有在浏览器里保存代理，保存与切换在真实组件联调里验证过。
- 390 像素宽下 11 个页面都没有横向溢出；宽表格在自己的容器里横向滚动。

## 验证

| 检查 | 结果 |
|---|---|
| 全量 pytest，SQLite，单进程连续三遍 | 三遍都是 1991 passed，4 skipped（240、231、234 秒）。之后只加了一条测试 `test_resume_shares_the_request_cooldown`，单独跑所在文件：40 passed |
| 全量 pytest，SQLite，按文件分 6 片并行（与上一项同时跑） | 1991 passed，4 skipped（需要 PostgreSQL 的用例） |
| 全量 pytest，PostgreSQL 18.7，6 片各用一个库 | 1990 passed，1 skipped。在第 12 项修复之前跑的；修复只动 `config.py` 的一个校验，不涉及数据库 |
| 迁移：用 main 自己的代码建到 `e6b1c4d8f203`，11 张表灌 55 行，升到头、降回、再升 | SQLite 与 PostgreSQL 都通过，原有数据没有丢失或改变；`alembic check` 无差异。4 个 LLBot 口令键升级时搬进 0 号槽位、降级时搬回，只有时间戳变了 |
| `ruff check .`、`ruff format --check src tests migrations deploy` | 通过 |
| `deploy/proxy-slot/verify.sh` | 223 passed，0 failed |

## 改过 `app_context.py` 的行

| 会话 | 改动 |
|---|---|
| G | 五个新字段及其构造、关闭顺序，去掉全局唯一的 QQ 流水线 |
| E2 | `user_settings.add_proxy_listener(slot_egress)` |
| M2 | `AccountDataService`、`UserAdminService` 传 `slot_hooks=slots`；`AdminStatsService` 传 `slots, tenants`；`SlotAdminService` 传 `gateways, settings.llbot_instance` |
| U | `quotas`、`quota_admin` |
| I（合并 main） | 批量服务的构造与字段 |
| L、R、Q，以及本次收尾 | 没有改 |

## 动过的 `deploy/` 文件

我先前说过不改 `deploy/`，修 L7 时还是改了：`gen_slots.py`、`compose.slots.example.yaml`、`proxy-slot/` 下的 `proxy-slot.sh`、`verify.sh`、`blocked-networks.txt`（只有注释）、`compose.proxy-slot.example.yaml`。D3 的文件没有动。已经生成过 `compose.slots.yaml` 的部署要重新生成一次，新的权限设置才生效。

## 没做完或没验证的

- **需要真实 QQ 号或 Auth Token 的**，卡在「提交 Auth Token」这一步：扫码登录、收真实消息、切换代理后 QQ 能否自己重连、登录后的内存、QQ 实际用的端口、快速登录恢复。清单见契约「真实环境验收」带 ★ 的步骤与「上线前需真号验证」。
- L7 的「每个槽位独立网络」没有做，方案与理由见 R2 报告。
- 没有实测重启 dockerd 或宿主机，只测了同时重启两个容器。
- 服务器上如有 fake-IP 模式（`198.18.0.0/15`）的透明代理，直连的槽位会断网，已写进 `docs/deploy.md`；目标服务器是否如此没有查。
- 真实联调用的是修 `QQ_PUSH_USER_ID` 之前的应用镜像。
