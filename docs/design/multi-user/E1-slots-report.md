# E1 槽位部署工具：完成报告（2026-12-22）

## 改动

- 新建：`deploy/gen_slots.py`、`deploy/slot_watchdog.py`、`deploy/compose.slots.example.yaml`（`gen_slots.py --count 2` 的输出）、`tests/test_gen_slots.py`、`tests/test_slot_watchdog.py`、本报告。
- 修改：`docs/deploy.md` 末尾加第 7 节「槽位」；`.env.example` 加「槽位」一节（`SLOT_MANIFEST_PATH`，以及注释掉的 `APT_MIRROR`、`LLBOT_IMAGE`）。
- 没有改别人名下的文件，没有提交。

## 检查结果

- 名下测试：52 passed。包含用 G 的 `load_manifest` 加载生成清单的往返测试，以及脚本常量与 `slot_consts` 一致的测试。
- `ruff check`、`ruff format --check`：通过。
- 全量 pytest：按文件分 4 组并行跑，合计 654 passed、88 failed、4 skipped、584 errors。没有一个在本会话的文件里，清单见文末。

## Docker 实测

本机 Docker Desktop arm64、compose v5.4.0，项目名 `ncw-e1`，用临时目录，没有用仓库的 `data/`。

| 项 | 结果 |
|---|---|
| `docker compose config`：叠加 compose.yaml；再叠加 deploy、public 与 pg；`--no-egress` | 通过 |
| 2 个槽位启动，边车与 LLBot 都 healthy | 通过 |
| LLBot 全部进程 uid 1000，有效能力为空，没有 `ONEBOT_WS_TOKEN`，不发布端口 | 通过 |
| 未写 `egress.conf`：TCP 443、TCP 53 都是 `ECONNREFUSED`；插件照常启用；其他容器访问 `slot1-llbot:3080` 得到 200 | 通过 |
| 1 号写 `mode=direct` 后可出站，2 号仍断网 | 通过 |
| `docker restart` 边车：LLBot 只剩 `lo`，看门狗重启它后恢复出站，再跑一次无动作 | 通过 |
| 杀掉边车进程，由 Docker 重启策略拉起：LLBot 只剩 `lo`，看门狗恢复 | 通过 |
| 边车停着时跑看门狗：重启失败，LLBot 停下；边车恢复后下一轮拉起 | 通过 |
| 人工停掉的 LLBot 不被拉起 | 通过 |
| 命名卷（真实 Linux 属主）：边车能读 uid 1000 的 0600 `egress.conf`、能写 `status.json`；uid 1000 能删 `plugin-data/*` | 通过 |

测试用的容器、网络、卷、镜像已全部删除；`note-cue-llbot-1` 的启动时间没有变化。

## 与契约的偏离（都偏严）

1. 看门狗判定要重启时，边车若在运行但还没 healthy，就等下一轮。边车重启到防火墙装好之间有一小段空档，此时启动 LLBot 可能直接出网，违反硬约束 23。
2. 看门狗也会拉起「上次启动失败」（`State.Error` 非空）的 LLBot。契约规定边车不在时重启 LLBot，实测这会让 LLBot 停在启动失败状态；没有这一条，边车恢复后它不会再起来。
3. `data/llbot-slots/<N>/` 也设为 0700（契约只要求边车目录）。
4. `gen_slots.py` 拒绝覆盖不是自己生成的 compose 文件，以及读不懂的旧清单。

## 需要别的会话处理

- **`deploy/deploy.sh`（第三期）**：`up -d --remove-orphans` 没有带 `compose.slots.yaml`，每次自动部署都会删掉槽位容器（数据还在，QQ 掉线）。按脚本与 compose 的语义判断，没有实跑 `deploy.sh`。接入之前不要在自动部署的服务器上开放槽位，`docs/deploy.md` 7.2 已写明。
- ~~边车在 `no_config`、`invalid_config`、`proxy_unresolvable` 状态下不更新 `checked_at`，会被 `SIDECAR_STALE_SECONDS` 误判为停止运行。~~ 已在后续任务修复：所有状态都定期刷新，见 `proxy-slot.md` §3.2。
- `.gitignore` 没有忽略生成的 `deploy/compose.slots.yaml`，是否忽略由协调者决定。

## 没有验证

- x64 Linux 服务器、国内镜像源构建、systemd timer 与 cron 的实际运行。
- `mode=proxy` 在 uid 1000 的派生镜像下的行为（本次只测了断网与直连）。
- 真实 QQ 登录后，边车重启再恢复时能否自动重连。
- 边车被删除重建（容器 ID 变化）后，只靠看门狗恢复不了的可能性；这时应执行 `docker compose up -d`。

## 全量 pytest 失败清单

工作区里 G 等会话正在改代码，这是当时的快照。主要原因：`LlbotClient.__init__()` 参数不匹配（约 650 处）、`SystemSettingsService` 没有 `update_llbot_password`（13 处）、`Permission.SLOT_MANAGE` 的 `KeyError`（4 处）。

```
   1 ERROR tests/test_account_identity.py
  22 ERROR tests/test_account_pages.py
  30 ERROR tests/test_admin_rank_rules.py
  39 ERROR tests/test_admin_web.py
  37 ERROR tests/test_auth_flow.py
  12 ERROR tests/test_board_web.py
  15 ERROR tests/test_calendar_page.py
  12 ERROR tests/test_detail_settings_pages.py
   2 ERROR tests/test_egress_pinning.py
   7 ERROR tests/test_focus_pages.py
  20 ERROR tests/test_hardening.py
  15 ERROR tests/test_list_feedback_review.py
   1 ERROR tests/test_network_guard.py
 199 ERROR tests/test_permission_matrix.py
  35 ERROR tests/test_polish_pages.py
   4 ERROR tests/test_profile_settings.py
  11 ERROR tests/test_qq_device.py
  14 ERROR tests/test_qq_login.py
  21 ERROR tests/test_qq_wizard.py
  14 ERROR tests/test_quota.py
   7 ERROR tests/test_security_primitives.py
  30 ERROR tests/test_settings.py
  11 ERROR tests/test_tenant_isolation.py
   9 ERROR tests/test_triage_pages.py
  16 ERROR tests/test_web.py
   1 FAILED tests/test_account_identity.py
   2 FAILED tests/test_hardening.py
   3 FAILED tests/test_ingest_hardening.py
   1 FAILED tests/test_notify_hardening.py
   3 FAILED tests/test_owner_transfer_binding.py
   5 FAILED tests/test_permission_matrix.py
  38 FAILED tests/test_qq_device.py
  30 FAILED tests/test_qq_login.py
   2 FAILED tests/test_quota.py
   1 FAILED tests/test_settings.py
   1 FAILED tests/test_template_consts.py
   1 FAILED tests/test_web.py
```
