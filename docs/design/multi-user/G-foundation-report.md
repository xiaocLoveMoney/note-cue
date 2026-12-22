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
