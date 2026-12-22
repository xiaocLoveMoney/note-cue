# 多用户化第二期开发契约：每人一个 LLBot 槽位与独立流水线

F 于 2026-12-21 起草，同日经协调者审定为定稿。范围与已定决策见同目录 `README.md` 的「已核实的事实」「出口代理能管到哪些流量」「第二期」三节；实测依据见 `llbot-instances.md`（V，尤其第 0、2、3、9、11 节）、`deploy/llbot-slot/`（V 的派生镜像）、`docs/design/multi-user/proxy-slot.md` 与 `deploy/proxy-slot/`（X 的边车原型与实测，`egress.conf` 格式以其 §3 为准）。

第一期 `CONTRACT.md` 的硬约束 1–17、角色与权限、接口约定、「接口登记」全部继续有效；本文只写第二期新增和变更的部分。文末「已定事项」记录起草时与代码或实测冲突、经协调者裁定的 12 个问题。

**第一期代码现状**（2026-12-21 第一期阶段二的 P、K、A、M、S 完成后逐条读代码核实；G 开工时以代码为准）：

- `IngestService(session_factory, user_id: int | None, profiles, follow_up_window_millis=0)`、`SyncService(ingest)`，`SyncService.poll_announcements()` 不带参数（`service/ingest_service.py`、`service/sync_service.py`）。
- `QqLoginService(client: LlbotClient, clock=time.monotonic)`、`QqDeviceService(client: LlbotClient)`、`QqPasswordLoginService(client: LlbotClient, limiter: SlidingWindowLimiter | None = None)`（`service/qq_*_service.py`）。三者都只收一个实例级 `LlbotClient`，`DefaultRuntimeFactory` 按槽位传入即可，构造函数不用改。`QqPasswordLoginService` 的缺省频控是每个对象自建的；每个运行时一个对象，所以频控自然按槽位隔离，这正是想要的（风控按 QQ 容器算）。
- QQ 的访问限制有两处（`api/qq_device_routes.py`、`api/qq_routes.py`），都按「初始 owner」判断（`qq_device_routes.is_qq_operator`：`user.id == context.operator_id`，不看当前角色；2026-12-21 安全审阅 M1 后改）：
  - `qq_device_routes.require_qq_access` 对其他用户抛 `PermissionDeniedError(QQ_OWNER_ONLY_REASON)`（403），挂在 `qq_device_routes.router` 与 `qq_routes.protected` 上；
  - `GET /qq`（`qq_routes.page_router`，只要求登录）对其他用户渲染 `_qq_unavailable.html`。
  - 实际路由：`GET /qq`、`GET /qq/status`、`POST /qq/token`、`/qq/password`、`/qq/password/clear`（LLBot 管理口令卡片）、`/qq/qrcode/refresh`、`/qq/quick-login`、`/qq/logout`，以及 `qq_device_routes` 的设备切换与口令登录系列。
  - 口令卡片调用 `context.system_settings.update_llbot_password / clear_llbot_password`；页面数据由 `qq_device_routes.load_qq_page` 汇总，读 `context.qq_device / qq_login / qq_password_login`。
- `AppContext.operator_id`（原 `owner_id`，2026-12-21 安全审阅 M1 后改名）：**初始 owner** 的用户 id，即部署者本人，记在 `app_setting.initial_owner_id`，首次启动写入、之后不变，转让 owner 不改变它；该账号删除后为 None。环境变量个人项、`CALENDAR_TOKEN`、第一期 QQ 接入都归它（`service/bootstrap_service.py`、`app_context.py`）。
- `QQPrivateNotifier(send: Callable[[int, str], Awaitable[None]], qq_user_id: int, operator_id: int | None)`：`message.user_id != operator_id` 时跳过（`manager/notifier.py`）。它在 `app_context.build_notifiers(settings, sync, user_settings, http_clients, egress, operator_id)` 里用 `sync.send_private_message` 构造，只在 `qq_push_enabled` 且配了 `qq_push_user_id` 时注册。`NotifyMessage.user_id` 已有。
- `DashboardService.nav_counts(user_id) -> NavCounts`，异步（`service/dashboard_service.py`）。`render_page` 里 `onebot_connected = user.is_owner and app_context.sync.is_connected`（`api/render.py`）；`/healthz` 取 `context.sync.is_connected`（`api/health_routes.py`）；调度器里 `context.sync.poll_announcements` 是全局一个任务（`scheduler.py`）。
- `UserAdminService(session_factory, hasher, audit, totp, system_settings)`（`service/user_admin_service.py`）：
  - `disable(actor, target_user_id, request=None)` / `enable(...)` 经 `_change_status` 在一个事务里改状态。
  - `delete_user(actor, target_user_id, reauth, request=None)` 先 `_verify_reauth`，再在**同一个会话**里 `_load_outranked_target` → 写审计 → `user_dao.delete_user` → 提交。owner 不能被删（DAO 兜底，抛 `AdminStateConflictError`）。
  - `update_system_settings(actor, is_registration_open, request=None)` 只管注册开关（权限 `system.settings`）；系统 SMTP 与发件人另由 `update_system_smtp(actor, smtp, mail_from_name, request=None)` 保存，权限 `system.smtp`，只有 owner（2026-12-21 安全审阅 M2 后拆分）。
- `AccountDataService(session_factory, hasher, audit, profiles, totp)`：`delete_account(actor, form, request=None) -> DeleteResult`（`service/account_data_service.py`）。依次校验：账号存在、不是 owner（否则 `OWNER_FORBIDDEN`）、当前口令、TOTP；然后在一个会话里写审计并删除。
- 第 1 层出口（P、S 的实现，`manager/egress.py`、`manager/llm_client.py`、`manager/notifier.py`）：
  - `UserHttpClients(profile_provider=user_settings.get_egress_profile, policy)` 的 `for_user(user_id)` **每次调用都重读** `EgressProfile(proxy_url, is_trusted)`，代理地址变了就换新客户端、旧的延迟关闭；`invalidate(user_id)` 只是提前丢弃。
  - `UserLlmClients(get_llm_config, http_clients.for_user, egress, is_trusted)` 与 `BarkNotifier(get_bark_config, http_clients.for_user, egress, is_trusted)` 都接收 `for_user` 这个函数（`HttpClientProvider`），每次请求现取。
  - 所以第 1 层不依赖任何通知也会跟上代理变化。第 2、3 层与它共用同一个数据源 `UserSettingsService.get_egress_profile(user_id).proxy_url`，不另存代理。
- `UserSettingsService.update_proxy(user_id, raw) -> str`（返回脱敏地址；内部 `parse_proxy_url` + `egress.check_proxy(config, is_trusted=…)`）、`clear_proxy(user_id) -> None`（`service/user_settings_service.py`）。`settings_routes.save_proxy / clear_proxy` 在调用后各有一行 `await context.http_clients.invalidate(user.id)`。
- 会话最长有效期 `consts/web_consts.SESSION_MAX_AGE_SECONDS = 7 * 24 * 3600`；时间常量在 `consts/time_consts.py`（`MILLIS_PER_SECOND`、`MILLIS_PER_DAY`）。
- 过渡代码已删除：`service/settings_service.py` 兼容层与 `ReloadingLlmClient` 都已不存在（第一期收尾会话 T），本文不引用它们。

## 硬约束（第二期新增，编号接第一期）

18. **不挂 Docker socket**：note-cue 只经两条路操作槽位：LLBot 的 HTTP 接口（管理器 `/api/manager/*` 与实例 `/i/default/api/*`），以及共享挂载的数据目录（`data/llbot-slots/<编号>/`、`data/proxy-slots/<编号>/`）。不调用 `docker`，不改 compose。加减槽位只能由部署者重新生成 compose 覆盖文件和槽位清单。
19. **槽位文件操作的路径安全**：
    - note-cue 只删改清单里登记的目录，而且这些目录必须落在配置的根目录（`SLOT_DATA_ROOT`、`EGRESS_DATA_ROOT`）之下。
    - 槽位里的 LLBot 与 note-cue 同为 uid 1000，可以在自己的数据目录里放符号链接，所以删除一律不跟随符号链接：用 `shutil.rmtree` 时先断言 `shutil.rmtree.avoids_symlink_attacks` 为真，否则拒绝执行；顶层条目是符号链接的，只删链接本身。
    - 删除前把路径 `resolve()` 后确认仍在该槽位目录内。
    - 读 `webui_token.txt`、`status.json` 有大小上限。
20. **槽位密钥**：
    - 每个槽位的 WebUI 口令和 OneBot token 都由 note-cue 用 `secrets` 生成，用**系统级** `SecretBox`（不是 `for_user`）加密存进 `qq_slot` 行。
    - 明文不进日志、页面、审计 `detail`。用户和管理员都拿不到槽位口令。
    - OneBot token 每次分配都重新生成，经插件配置接口写入。槽位的 compose 环境变量里**不设** `ONEBOT_WS_TOKEN`（`llbot-instances.md` §11.3）。
21. **分配的不变式**：
    - 一个用户最多占一个槽位（`qq_slot.user_id` 唯一）。
    - 只有 `state = free` 且 `fault` 为空的槽位能分给别人。
    - 回收没有通过「回到全新状态」的校验，不得标为 `free`。
    - 分配、回收、状态切换一律用带条件的 UPDATE（`WHERE state = :expected`），并发下不会把一个槽位分给两个人。
    - 进程内每个槽位另有一把 `asyncio.Lock`，串行化对同一个槽位的 LLBot 操作。
22. **运行时隔离**：
    - 每个用户的 `OneBotClient` 只连自己槽位的 WS；`IngestService` 落库用的 `user_id` 来自槽位绑定，不来自 OneBot 事件内容。
    - 一个运行时的监听任务、同步、流水线抛出的异常，只记该用户的日志，不得传播到 registry、调度器或其他运行时。
    - 按用户的调度任务有并发上限（`TENANT_JOB_CONCURRENCY`）。
23. **出口代理三层一致，不回落直连**：
    - 用户保存或清除代理时，三层一起更新：note-cue 的 HTTP 客户端；不带边车的槽位（实际只有 0 号）写 `builtin:proxy`；带边车的槽位写 `egress.conf`。带边车的槽位不写 `builtin:proxy`，第 3 层已经覆盖容器内全部 TCP。
    - **用户配了代理，而第三层写入失败或在时限内没有生效时，停掉该槽位的实例**（QQ 下线，不会经服务器 IP 直连），并标记 `is_proxy_sync_pending`，由 `reconcile` 重试，成功后再启动。
    - 清除代理时写显式的 `mode=direct`。写入失败时边车维持原来的代理，不会泄露 IP，只在页面提示「未同步」。
24. **日志里不出 QQ 账号信息**：
    - LLBot 实例日志（`get_instance_logs`）只在管理端槽位页按需拉取查看，不写进 note-cue 的日志（里面有 QQ 号、昵称、消息摘要）。
    - note-cue 自己记 QQ 号一律用 `mask_id`。
    - 代理地址只记 `mask_proxy_url` 的结果。
25. **管理端只出元数据**：槽位页和用户元数据只出槽位编号、状态、异常类别、是否带边车、占用者的用户名 / 昵称、QQ 是否在线、最近在线时间、分配 / 暂停时间。不出 QQ 号、QQ 昵称、群、Auth Token 状态的细节、代理地址。
26. **测试**：
    - 不起真实 LLBot 或边车容器。LLBot 用 `tests/fakes_llbot.py` 的假网关；边车用假的状态写入器；OneBot 用 `mock_onebot_server`，可以在子进程里起，端口经夹具登记进网络隔离白名单。
    - 真实环境验收单独列在最后，由协调者安排。
    - 硬约束 12（不写像凭据的字面量）继续有效。

## 槽位模型

### 槽位是什么

一个槽位就是 compose 里静态预置的一组服务，由 `deploy/gen_slots.py` 生成（E）：

| 组成 | 新生成的槽位 N（N ≥ 1） | 0 号槽位（owner 现有的） |
|---|---|---|
| LLBot 容器 | 服务 `slotN-llbot`，派生镜像 `deploy/llbot-slot/`（9.0.13 + 预装插件，`--plugin-dir`，关掉了核心更新检查），`user: "1000:1000"`，环境变量只有 `WEBUI_PORT=3080`、`NTQQ_MODE=direct`、`ONEBOT_WS_HOST=0.0.0.0`、`ONEBOT_WS_PORT=3001`，不发布端口 | 现有 `llbot` 服务，原版镜像、`--plugin` 安装，`ONEBOT_WS_TOKEN=${ONEBOT_TOKEN}`，不改动 |
| 数据目录 | `./data/llbot-slots/N/`，属主 1000:1000 | `./data/llbot` |
| 边车 | 服务 `slotN-egress`（`deploy/proxy-slot/`），LLBot `network_mode: service:slotN-egress`，边车带网络别名 `slotN-llbot` | 无 |
| 边车配置目录 | `./data/proxy-slots/N/`（`egress.conf` 由 note-cue 写，`status.json` 由边车写），属主 1000:1000 | 无 |
| note-cue 访问地址 | `http://slotN-llbot:3080`、`ws://slotN-llbot:3001` | `LLBOT_WEBUI_URL`、`ONEBOT_WS_URL` |
| 可回收 | 是 | **否**，永远不回收 |

- `gen_slots.py` 默认给**每个**新槽位都配边车（「已定事项」第 1 条）。`has_egress` 只在 0 号槽位、以及用 `--no-egress` 生成的测试槽位上为假。
- 边车的 `egress.conf` 不存在时出站全部拒绝（`proxy-slot.md` §1、§3.1）。所以空闲槽位不写这个文件，处于断网状态；分配时才写入 `mode=direct` 或 `mode=proxy`。

### 槽位清单（`gen_slots.py` 生成，note-cue 启动时读）

路径来自配置 `SLOT_MANIFEST_PATH`，默认空串。为空时只有 0 号槽位，用于开发、演示与单用户部署。文件是 JSON，不含任何密钥：

```json
{
  "version": 1,
  "slots": [
    {"id": 1, "service": "slot1-llbot", "webui_url": "http://slot1-llbot:3080",
     "onebot_ws_url": "ws://slot1-llbot:3001", "data_dir": "data/llbot-slots/1", "egress_dir": "data/proxy-slots/1"}
  ]
}
```

- `id` 取 1–`MAX_SLOT_ID`，不得重复；**清单里不得出现 0**，0 号槽位由环境变量合成（`legacy_slot_spec(settings)`）。
- `service` 必须匹配 `^[a-z0-9][a-z0-9-]{0,62}$`。`webui_url` 只能是 `http`，`onebot_ws_url` 只能是 `ws`，两者的主机都等于 `service`。
- `data_dir` 必须是 `SLOT_DATA_ROOT/<id>`；`egress_dir` 为 `null`（不带边车）或 `EGRESS_DATA_ROOT/<id>`。两者都是相对 note-cue 工作目录的相对路径，不含 `..`。
- `reclaimable` 可省略，默认 `true`。
- 整个文件不合法时**启动失败**并报出第一处错误。不能当作空清单处理，否则会把已分配的槽位都标成异常。
- 配置了路径但文件不存在，同样启动失败。

### 清单同步规则（`SlotService.sync_manifest`，启动时调用一次）

| 情况 | 处理 |
|---|---|
| 清单里有、库里没有 | 插入，`state = free` |
| 清单里有、库里有 | 更新 `service_name`、地址、目录、`has_egress`、`is_reclaimable`；`fault = manifest_missing` 的清掉异常，状态不变：没回收完的仍是 `reclaiming`，继续回收 |
| 清单里有、库里没有，但数据目录里已有用户数据（`plugin-data/`、`temp/` 下有文件） | 插入为 `reclaiming`，由 `reconcile` 清理并校验通过后才变成 `free` |
| 库里有、清单里没有，状态是 `free` / `disabled` 且没有占用者 | 删除该行 |
| 库里有、清单里没有，其余情况（有占用者，或 `provisioning`、`reclaiming` 没做完，不论 `user_id` 是否为空） | 设 `fault = manifest_missing`，记 WARNING 日志和审计 `slot.fault`，不自动处理 |
| 有占用者的槽位 `has_egress` 由真变假，且占用者配了代理 | 设 `fault = egress_removed`；`assigned`、`suspended` 等各状态都停掉实例。装回边车后仍由管理员「清除异常」，清除时先重写边车配置再启动 |
| 槽位失去边车 | 删除旧边车目录里的 `egress.conf`（里面有代理口令） |
| 有占用者的槽位重新带上边车 | 标 `is_proxy_sync_pending`，先写好边车配置再启动实例 |
| 0 号槽位 | 每次启动用环境变量刷新它的地址；迁移已建好这一行，同步时不会删除 |

## 数据模型

### 新表

**`qq_slot`**（系统表，不按用户隔离；按 `user_id` 查的函数照样带条件）

| 列 | 类型 | 说明 |
|---|---|---|
| `id` | Integer PK，不自增 | 槽位编号，0 = owner 原有的 llbot |
| `service_name` | String(64) | compose 服务名（日志与管理端展示用） |
| `webui_url` / `onebot_ws_url` | String(255) | 来自清单；0 号来自环境变量 |
| `data_dir` | String(255) | LLBot 数据目录，相对 note-cue 工作目录 |
| `egress_dir` | String(255) 可空 | 边车配置目录；空表示不带边车 |
| `has_egress` | Boolean | |
| `is_reclaimable` | Boolean | 0 号为假 |
| `state` | String(32) | `SlotState` |
| `fault` | String(32) 可空 | `SlotFault`；非空即「异常」：不参与分配，不建运行时 |
| `fault_step` | String(32)，默认 `""` | 出错的步骤（`SlotStep`），只放枚举值，不放异常文本 |
| `user_id` | FK `app_user.id` SET NULL，可空，**唯一**（`uq_qq_slot_user`） | 占用者 |
| `assigned_at` / `suspended_at` / `resumed_at` / `reclaim_warned_at` / `qq_last_online_at` | BigInteger 可空 | `resumed_at` 是最近一次恢复的时刻，由迁移 `f4d2b8a7c130` 加上，回收时清空 |
| `webui_password_cipher` | Text 可空 | WebUI 口令密文（系统级 `SecretBox`） |
| `webui_password_origin` | String(32)，默认 `""` | `WebuiPasswordSource` 的 `dashboard` / `generated` |
| `rejected_stored_fingerprint` / `rejected_file_fingerprint` | String(64)，默认 `""` | 被拒口令指纹（沿用现有 HMAC 算法） |
| `onebot_token_cipher` | Text 可空 | OneBot token 密文；0 号为空（用环境变量 `ONEBOT_TOKEN`） |
| `is_proxy_sync_pending` | Boolean，默认假 | 代理没同步到槽位，待 `reconcile` 重试 |
| `gmt_create` / `gmt_modified` | BigInteger | |

索引 `(state, id)`。

**`qq_slot_request`**（排队）：`user_id` PK（FK CASCADE）、`requested_at` BigInteger、`gmt_create`；索引 `(requested_at, user_id)`。排队位置 = 比自己早（`requested_at` 更小，相同时 `user_id` 更小）的条数 + 1。

### 迁移（接在 `c5e8a1d4f7b2` 之后，可升可降，SQLite / PostgreSQL 都能跑）

1. 建两张表。
2. 插入 0 号槽位：
   - `id=0`、`service_name="llbot"`，地址和目录先写空串（启动时由环境变量刷新）；`has_egress=false`、`is_reclaimable=false`、`state=assigned`。
   - `user_id` 取 `app_setting.initial_owner_id` 记下的初始 owner（不是当前 `role='owner'` 的那一行：转让 owner 不带走 QQ 接入），该账号已不存在时为空、`state=disabled`；`assigned_at` 取迁移时刻。
3. 把 `app_setting` 里的 `llbot_webui_password`、`llbot_webui_password_origin`、`llbot_rejected_stored_fingerprint`、`llbot_rejected_file_fingerprint` 原样搬进 0 号行的对应列。密文是系统级 `SecretBox` 加密的，不用解密，可以直接搬。搬完从 `app_setting` 删除。
4. 降级：把这四个值搬回 `app_setting`，删两张表。

之后的 `f4d2b8a7c130`（接在 `e7b3c9d2a615` 之后，当前 head）只给 `qq_slot` 加 `resumed_at`，降级时删掉。

### 配置与常量

`config.Settings` 新增：

| 字段 | 默认 | 说明 |
|---|---|---|
| `slot_manifest_path` | `""` | 环境变量 `SLOT_MANIFEST_PATH`，例如 `data/llbot-slots/slots.json` |
| `slot_data_root` | `data/llbot-slots` | 清单里 `data_dir` 必须在它之下 |
| `egress_data_root` | `data/proxy-slots` | 清单里 `egress_dir` 必须在它之下 |

`llbot_instance` 保留（0 号槽位的实例名）；新槽位的实例名固定为 `default`。

`consts/slot_consts.py`（新，G）：

```python
class SlotState(StrEnum):  FREE="free" PROVISIONING="provisioning" ASSIGNED="assigned"
                           SUSPENDED="suspended" RECLAIMING="reclaiming" DISABLED="disabled"
class SlotFault(StrEnum):  MANIFEST_MISSING PROVISION_FAILED RECLAIM_FAILED EGRESS_REMOVED
class SlotStep(StrEnum):   LOGOUT DELETE_INSTANCE WIPE_FILES CREATE_INSTANCE WAIT_READY VERIFY_FRESH
                           WRITE_EGRESS EGRESS_APPLY CONFIGURE_ONEBOT SET_PROXY START_INSTANCE STOP_INSTANCE
class SlotReleaseReason(StrEnum): ACCOUNT_DELETED USER_DELETED ADMIN INACTIVE
class SlotRequestOutcome(StrEnum): ASSIGNED QUEUED ALREADY_HAS_SLOT
class SidecarMode(StrEnum): DIRECT="direct" PROXY="proxy"
class SidecarState(StrEnum):   # 与 deploy/proxy-slot/proxy-slot.sh 写入 status.json 的 state 一一对应
    STARTING DIRECT ACTIVE PROXY_UNREACHABLE PROXY_AUTH_FAILED PROXY_PROTOCOL_ERROR
    PROXY_UNRESOLVABLE PROXY_ADDRESS_BLOCKED INVALID_CONFIG NO_CONFIG RELAY_ERROR FIREWALL_ERROR
LEGACY_SLOT_ID = 0
MAX_SLOT_ID = 999
SLOT_INSTANCE_NAME = "default"
SLOT_ONEBOT_WS_HOST = "0.0.0.0"; SLOT_ONEBOT_WS_PORT = 3001
SLOT_ONEBOT_TOKEN_BYTES = 32           # WebUI 口令沿用 llbot_consts.WEBUI_PASSWORD_BYTES
SLOT_READY_TIMEOUT_SECONDS = 30
SLOT_STOP_TIMEOUT_SECONDS = 40         # 管理器 stop 最多等 25 秒，HTTP 超时要比它长
EGRESS_APPLY_TIMEOUT_SECONDS = 15      # 边车每 2 秒轮询一次配置（proxy-slot.md §8.3 建议 15 秒）
EGRESS_STATUS_POLL_SECONDS = 1
SIDECAR_STALE_SECONDS = 60             # status.json 的 checked_at 超过这么久没更新，视为边车不在运行
EGRESS_DIR_MODE = 0o700; EGRESS_CONFIG_MODE = 0o600
DEFAULT_SLOT_IDLE_DAYS = 30; DEFAULT_SLOT_RECLAIM_DAYS = 30; MAX_SLOT_DAYS = 365   # 0 表示关闭
SLOT_IDLE_SESSION_FACTOR = 2
MIN_SLOT_IDLE_DAYS = math.ceil(SLOT_IDLE_SESSION_FACTOR * SESSION_MAX_AGE_SECONDS * MILLIS_PER_SECOND / MILLIS_PER_DAY)
                                       # 由 web_consts / time_consts 推出，现在是 14；不写死数字
SLOT_RECLAIM_NOTICE_DAYS = 3           # 回收前几天发通知邮件
TENANT_JOB_CONCURRENCY = 4
TENANT_JOB_TIMEOUT_SECONDS = 300      # 单个用户的单个调度任务的总时限（第一期安全审阅 L6）
QQ_PRESENCE_MINUTES = 5; SLOT_QUEUE_MINUTES = 1; SLOT_RECONCILE_MINUTES = 10; SLOT_INACTIVITY_HOUR = 4
SLOT_REQUEST_COOLDOWN_SECONDS = 10
MAX_SIDECAR_STATUS_BYTES = 4096; MAX_EGRESS_CONFIG_BYTES = 4096   # 后者与边车的上限一致
MANIFEST_VERSION = 1
```

另外几处常量与设置项：

- `consts/auth_consts.py`：
  - 新权限点 `Permission.SLOT_MANAGE = "slot.manage"`，归 admin 及以上（加进 `_ADMIN_PERMISSIONS`）。
  - 新审计动作 `slot.assign`、`slot.reclaim`、`slot.suspend`、`slot.resume`、`slot.disable`、`slot.enable`、`slot.fault`、`slot.fault_clear`、`slot.logs_view`（「已定事项」第 14 条）。系统自动执行的动作，`actor` 为空。
- `consts/setting_consts.py`：
  - 新系统键 `SystemSettingKey.SLOT_IDLE_DAYS = "slot_idle_days"`（N）、`SLOT_RECLAIM_DAYS = "slot_reclaim_days"`（M）。
  - 删除四个 `LLBOT_*` 键和 `LLBOT_SETTING_KEYS`。

## 状态机

```
free ──分配──▶ provisioning ──成功──▶ assigned ◀──恢复── suspended
 ▲                 │失败                 │  │                ▲
 │                 ▼                     │  └──不活跃 / 禁用──┘
 │      provisioning + fault             │                    │
 │                                       ▼                    ▼
 └──校验通过── reclaiming ◀──回收（注销 / 删除 / 管理员 / 超过 M 天）
                   │失败
                   ▼
           reclaiming + fault=reclaim_failed（不可分配，管理员「重试回收」）
free ⇄ disabled（管理员停用 / 启用，只在空闲时）
```

### 分配（`provision`，后台任务）

触发：用户点「开通」后有空闲槽位，或排队轮到他，或管理员手动分配。

1. 带条件的 UPDATE 占住槽位：`user_id = :uid, state = provisioning, assigned_at = now`，条件是 `state = free AND fault IS NULL AND user_id IS NULL`。失败就换下一个空闲槽位。
2. 用户配了代理时，只挑 `has_egress` 的槽位；挑不到就继续排队。
3. 生成新的 OneBot token 加密存库。WebUI 口令为空时生成一个，否则沿用。
4. **带边车的槽位先写边车配置**：用户的代理写 `mode=proxy` 加 `proxy=<地址>`，没配写 `mode=direct`。按「出口代理三层」的「判断生效」等待：「就绪」与「已生效，代理不可用」都继续往下走（后者边车断网，不会泄露，页面提示用户修代理）；写入失败或超时按分配失败处理。
5. 关掉实例的 `autostart`，`restart_instance(default)` → `wait_instance_ready`。这一步在边车配置生效后执行，所以实例启动后第一个出站包就按新配置走。
6. 校验全新（启动实例之前先查数据目录，`plugin-data/`、`temp/` 下有文件就不通过）：`hasToken` 为假，快速登录列表为空；不满足说明上一次回收有问题，标 `fault = provision_failed`。
7. 写 OneBot WS：`configure_onebot_ws(SLOT_ONEBOT_WS_HOST, SLOT_ONEBOT_WS_PORT, token)` → `restart_instance` → `wait_instance_ready`。
8. 仅当 `has_egress` 为假（只有 `--no-egress` 生成的测试槽位会走到这一步）时写 `builtin:proxy`；带边车的槽位跳过。
9. `state = assigned`，从排队表删除该用户，记审计 `slot.assign`，`registry.start(user_id)`。

任何一步失败：`fault = provision_failed`、`fault_step = <步骤>`，保留 `user_id`，页面显示「槽位准备失败，请联系管理员」，管理员可以「重试」或「回收」。

### 回收（`reclaim`，后台任务）

照 `llbot-instances.md` §11.2：

1. `state = reclaiming`（带条件的 UPDATE）；`registry.stop(user_id)`。
2. 尽力 `logout`，失败只记日志。
3. `DELETE /api/manager/instances/default`，404 也算成功。
4. 删除槽位数据目录里的 `plugin-data/*`、`temp/*`、`logs/llbot-*.log`，清空 `logs/webui_access.log`。保留 `webui_token.txt`、`manager.json`、`state/`、`plugins/`。路径安全见硬约束 19。
5. 带边车的槽位：删除 `egress.conf`，槽位断网。
6. `POST /api/manager/instances {"name":"default","autostart":false,"start":true}`，然后 `wait_instance_ready`。
7. 校验：`hasToken` 为假、`quick-login-list` 的列表为空、nt-protocol 插件 `active`。
8. `stop_instance(default)`：空闲槽位只留管理器（约 44 MiB），分配时再启动。
9. 清空 `user_id`、`onebot_token_cipher`、`assigned_at`、`suspended_at`、`resumed_at`、`reclaim_warned_at`、`qq_last_online_at`、`is_proxy_sync_pending`；`state = free`、`fault = NULL`。记审计 `slot.reclaim`，然后 `process_queue()`。

任何一步失败：`fault = reclaim_failed`、`fault_step = <步骤>`，状态停在 `reclaiming`。槽位不会再分配，管理员可以「重试回收」。

`user_id` 在第 9 步才清空。用户被删除时外键会先把它置空，这不影响回收，审计里有当时的名字快照。

**触发点**：

| 时机 | 调用方 | 做法 |
|---|---|---|
| 用户自助注销 | `AccountDataService.delete_account` | 口令与 TOTP 都校验通过之后、打开删除事务之前，`slot_hooks.release_for_user(actor.id, reason=ACCOUNT_DELETED)` |
| 管理员删除用户 | `UserAdminService.delete_user` | 现在的写法是在一个会话里先查目标再删除。M2 改成两段：先开一个只读会话 `_load_outranked_target` 做完权限检查；通过后 `release_for_user(target_user_id, reason=USER_DELETED)`；再开原来那个「写审计 + 删除」的事务（里面照旧重新查一次目标）。目的是只在所有检查都通过后才释放槽位，并且在删除用户数据之前先停掉运行时，避免运行时往已删除用户名下写数据 |
| 管理员手动回收 | `SlotAdminService.reclaim` | 要求操作者重新输入口令（开了 TOTP 的加验证码）；表单带页面上看到的占用者 `expected_user_id`，与库里不一致就什么都不做并提示刷新 |
| 长期不活跃 | `SlotService.run_inactivity` | 见下 |
| 用户被删后留下的「已分配、无占用者」槽位 | `SlotService.reconcile` | 自动回收 |

`release_for_user` 本身只同步做「排队记录删除，槽位标 `reclaiming`，停运行时」，真正的回收放进后台任务。`reclaim` 也会删掉占用者的排队记录：分配失败的槽位回收后不会立刻又分给同一个人。`reconcile` 负责续跑进程重启时中断的 `provisioning`、`reclaiming`（没有 `fault` 的）。0 号槽位调 `release_for_user` 时只停运行时、停实例并标 `disabled`，不删文件（「已定事项」第 3 条）；管理端槽位页对这种状态的 0 号槽位显示「原占用者已删除，需人工处理」。

### 实例只由 note-cue 启动

1 号及以后的槽位，实例的 `autostart` 一律为 false（分配、暂停、回收、定期核对都会关掉它）：容器、dockerd 或宿主机重启后，LLBot 只起管理器，不会自己登录 QQ。0 号槽位不受影响。

`SlotService.converge_instances()` 在启动时跑一次，之后每 `SLOT_CONVERGE_MINUTES`（1）分钟跑一次，逐个核对实例：

- 不该运行的停掉：`free`、`disabled`、`suspended`，以及带任何异常的槽位。
- 该运行而停着的启动：`assigned`、没有异常、占用者 `active`、没有待同步的代理；带边车的还要边车状态没过期，并先重写一次边车配置再启动。
- 跳过 0 号、槽位锁被占用的、分配或回收正在进行的（后者由 `reconcile` 续跑）。

代价：槽位容器重启后，QQ 最多约 1 分钟才重新上线。

### 暂停与恢复（不活跃策略）

系统设置 N = `slot_idle_days`、M = `slot_reclaim_days`，在管理端「系统设置」里改，0 表示关闭对应的一步。N 不为 0 时取值范围是 `MIN_SLOT_IDLE_DAYS`–`MAX_SLOT_DAYS`：「没登录看板」按 `last_login_at` 判断，会话最长 7 天，一直在用的人至少每 7 天登录一次；下限取会话有效期的两倍，正常使用的人不会被误判。Web 表单与 Service 两处都校验。库里已存的值低于下限时（例如以后会话有效期调长了），读取时按下限算并记 WARNING。M 的范围是 0–`MAX_SLOT_DAYS`。`run_inactivity(now)` 每天 `SLOT_INACTIVITY_HOUR` 点跑一次，0 号与不可回收的槽位跳过：

- `assigned` 的槽位，**最后活跃时间**早于 `now - N 天` 即**暂停**。最后活跃时间取占用者 `last_login_at`、`qq_last_online_at`、`resumed_at` 三者中最晚的，都没有就按 `assigned_at` 算。所以只要还在登录看板或 QQ 还在线就不会暂停；恢复后重新计满 N 天。

  暂停的做法：`registry.stop` → `stop_instance(default)` → `state = suspended`、`suspended_at = now`，记审计 `slot.suspend`。数据目录不动。
- `suspended` 的槽位：
  - 到 `suspended_at + (M - SLOT_RECLAIM_NOTICE_DAYS) 天`、且还没通知过时，用系统 SMTP 发「X 天后将回收 QQ 槽位」邮件（模板常量），写 `reclaim_warned_at`；没配系统 SMTP 就只写审计。
  - 到 `suspended_at + M 天`就回收（`INACTIVE`）。
  - `reclaim_warned_at` 为空时（例如 M 改小了）先发通知，再顺延 `SLOT_RECLAIM_NOTICE_DAYS` 天。
- **恢复**：用户在 `/qq` 点「恢复」→ 写边车配置并等到生效 → `start_instance(default)` → `wait_instance_ready` → `state = assigned`、`resumed_at = now`、清空 `suspended_at` 与 `reclaim_warned_at` → `registry.start`，记审计 `slot.resume`。
- **账号被禁用**：`UserAdminService.disable` 的 `_change_status` 提交成功后调 `slot_hooks.on_user_disabled(target_user_id)`（`enable` 不挂钩子），做法同暂停；之后同样受 M 天回收约束（「已定事项」第 8 条）。重新启用后不自动恢复，由用户自己点「恢复」。

### QQ 在线时间

`registry.record_presence()` 每 `QQ_PRESENCE_MINUTES` 分钟跑一次：对 OneBot 已连上的运行时，把 `qq_last_online_at` 更新为当前时间。是否在线由 registry 在内存里判断，不入库。

## 出口代理三层

用户在设置页保存或清除代理（S 的 `update_proxy` / `clear_proxy`，第二期归 E）之后，`UserSettingsService` 调用已登记的监听器 `ProxyChangeListener.on_proxy_changed(user_id)`；`SlotEgressService.apply_for_user(user_id)` 实现它：

| 层 | 范围 | 做法 |
|---|---|---|
| 1 | note-cue 替用户发的请求（模型、Bark） | 不用额外动作：`UserHttpClients.for_user` 每次调用都重读代理、变了就换客户端。监听器仍调一次 `http_clients.invalidate(user_id)` 提前丢弃旧客户端（从设置路由挪进监听器） |
| 2 | 槽位里插件经 `ctx.http` 发的请求 | **只对 `has_egress` 为假的槽位**（实际只有 0 号）：用户有 `assigned` 或 `suspended` 的槽位时，`LlbotClient.set_proxy(url)`。`builtin:proxy` 只认 `http://`、`https://`、`socks5://`、`socks://`，所以 `socks5h://` 改写成 `socks5://`；清除时写空串。实例停着就只标 `is_proxy_sync_pending`，下次启动时补写 |
| 3 | 整个容器的出站 TCP（含 QQ 协议连接） | 带边车的槽位：原子写 `egress.conf`，然后等 `status.json` 生效（同分配的第 4 步）；清除代理时写 `mode=direct` |

- 写入失败按硬约束 23 处理。`reconcile` 对 `is_proxy_sync_pending` 的槽位重试，成功后清掉标记，实例是因此停掉的就重新启动。
- 带边车的槽位不写 `builtin:proxy`，直接按 `qq_slot.has_egress` 判断，没有开关常量（「已定事项」第 6 条）。第 3 层已经覆盖容器内全部 TCP，包括插件经 `ctx.http` 发的请求。
- 第 2、3 层写入的代理地址都取自 `user_settings.get_egress_profile(user_id).proxy_url`，与第 1 层同源；地址已在保存时经 `check_proxy` 校验，非 owner 的代理主机不能指向受限网段，这条约束对三层一样有效。
- owner 转让提交后，立即对转让双方调 `SlotEgressService.on_role_changed(user_id)`：重写各自槽位的 `egress.conf` 并丢弃旧的 HTTP 客户端，原 owner 的 `allow_private=1` 不会留到下次写配置。
- 启动时后台跑一次 `SlotEgressService.sync_saved()`：把已保存的代理同步到槽位，文件已是最新的不重写。
- **`egress.conf` 的格式以 `proxy-slot.md` §3.1 为准**，本节只摘要，有出入时以那一节为准：
  - 三态：`mode=direct` 显式直连；`mode=proxy` 加一行 `proxy=<URL>` 强制走代理；其余一切情况（文件缺失、内容非法、未知键、重复键、`mode` 缺失或未知、代理主机名解析失败、代理主机解析到受限网段）一律断网。直连只能显式写出，不是缺省，也不是出错时的回落。
  - 可选键 `allow_private=1`：只能与 `mode=proxy` 一起出现，其他值或重复都是非法配置。**note-cue 只在占用者是 owner（`EgressProfile.is_trusted`）时写它**。没有这个键时，边车每次解析代理主机都按与 `EgressPolicy` 相同的受限网段检查全部地址，任何一个受限就断网，状态为 `proxy_address_blocked`（防 DNS 重绑定，`proxy-slot.md` §3.1）。
  - 切换出口只改这个文件，**不重启 LLBot 容器、不重新登录 QQ**；边车每 2 秒比对文件摘要，切换时现有连接会被断开，由 LLBot 自己重连（`proxy-slot.md` §4）。所以第 3 层的更新只写文件，不调用 LLBot 的重启接口。
  - 文件 UTF-8，最多 4096 字节；按第一个 `=` 拆分；除换行、回车、制表符外不得含控制字符；`mode=direct` 时不得出现 `proxy`。
  - `proxy` 的格式：`<scheme>://[<user>:<password>@]<host>:<port>[/]`。
    - `scheme` 只能是 `http`、`socks5`、`socks5h`（`socks5h` 与 `socks5` 行为相同，因为透明重定向只拿得到目标 IP）。
    - `user` 与 `password` 按 RFC 3986 百分号编码（除 `A-Za-z0-9._~-` 外都编码）；要么都不写，要么都非空；解码后各不超过 255 字节。
    - `host` 只能是 IPv4 或字符集 `A-Za-z0-9.-` 的主机名，最长 253；不支持 IPv6。
    - `port` 必填，1–65535；不允许路径、查询串、片段。
  - 第一期 `parse_proxy_url` 比边车宽：允许只有用户名没有口令，也接受 IPv6 主机，以及含下划线或非 ASCII 字符的主机名。E 新增 `egress_sidecar.check_sidecar_compatible(config: ProxyConfig) -> None`（不兼容时抛 `SidecarConfigError`）。用户「有槽位或在排队」时，保存代理先过这个检查，不兼容就拒绝保存，提示语写成常量；没有槽位的用户只受第一期规则约束。
- **写入要求**（`proxy-slot.md` §3、§8.2）：
  - 在同目录写临时文件，`os.fchmod(0o600)` 后 `fsync`，再 `os.replace` 到 `egress.conf`。写之前确认 `egress.conf` 不是符号链接。
  - 目录属主 uid 1000、权限 `0700`，由 `gen_slots.py` 预建；边车以 root 运行并保留 `DAC_OVERRIDE`，能读 `0600` 的文件，也能在该目录写 `status.json`。
  - 写之前不另做连通测试：第 1 层保存时已经用 `egress.check_proxy` 按同一个代理测过一次。
- **判断生效**（`proxy-slot.md` §3.2、§8.3）：每秒读一次 `status.json`，最多等 `EGRESS_APPLY_TIMEOUT_SECONDS`。
  - `config_sha256` 等于刚写入内容的 SHA-256，才算边车已读到新文件。
  - 已读到且 `state` 为 `direct`（写的是 direct）或 `active`（写的是 proxy），记为「就绪」。
  - 已读到但 `state` 是 `proxy_auth_failed`、`proxy_unreachable`、`proxy_protocol_error`、`proxy_unresolvable`、`proxy_address_blocked`、`relay_error`，记为「已生效，代理不可用」。这时边车是断网的，不会泄露服务器 IP，所以分配流程照常继续；页面把 `detail` 转成中文提示，状态值与提示语对照表写成常量。
  - `invalid_config` 说明 note-cue 生成的内容有错，按写入失败处理（硬约束 23），并记 ERROR 日志（不带文件内容）。
  - 超时仍没读到新文件，同样按写入失败处理。
  - `status.json` 的 `since`、`checked_at` 是 Unix **秒**；note-cue 换算成毫秒再存或展示。读取有大小上限，字段按 `SidecarState` 白名单解析，未知值显示为「未知」。
- **边车是否还在运行**：边车在所有状态下（含 `no_config`、`invalid_config` 等断网状态）都默认每 10 秒刷新一次 `checked_at`，所以它超过 `SIDECAR_STALE_SECONDS` 没有更新，就说明边车停了，与 `state` 无关。如果边车的 `checked_at` 正常而 LLBot 连不上，多半是边车重启过、LLBot 只剩 `lo`（见下一小节）。两种情况都在槽位页和该用户的 QQ 页提示「出口边车异常，等待运维处理」，不自动处理。
- **页面文案**：
  - 设置页「网络」标签（E）说明三层各管什么。槽位带边车时显示边车状态（`direct` / `active` / 各类错误的中文说明），并说明「切换代理时 QQ 会断开重连」。
  - 0 号槽位（不带边车）写明「QQ 连接不走代理，只有模型、Bark 与 LLBot 插件请求经代理」。
  - 用户填的是 `http://` 代理时，保存后提示「HTTP 代理通常只允许连 443 端口，QQ 连接可能连不上，建议使用 SOCKS5」。**只提示，不拒绝保存**（`proxy-slot.md` §5.3：能不能 CONNECT 到非 443 端口，取决于代理自己的端口白名单；tinyproxy 与 squid 的默认配置都只放 443）。
  - 带边车的槽位要说明代理覆盖不到的部分（`proxy-slot.md` §5.6、§6）：
    - 「域名解析（DNS）不经代理，由服务器所在网络完成：QQ 看到的来源仍是代理 IP，但服务器使用的 DNS 服务商能看到解析了哪些域名。」
    - 「配了代理后，以及出口异常断网时，UDP 与 IPv6 连接一律被拦截；目前 QQ 协议只用 TCP，不受影响。」
    - 这两句写成模板常量，E 负责。README「风险」一节同样补上这两条，由 G 阶段三收尾时改 README（本文不改 README，见「阶段三」）。

### 边车重启后的恢复

`proxy-slot.md` §6 实测：边车容器重启（崩溃后被重启策略拉起，或 `docker restart`）会重建网络命名空间，已在运行的 LLBot 留在旧命名空间里，只剩 `lo`，入站和出站都断；必须重启 LLBot 容器才能恢复。这个方向不会泄露 IP，但该用户的 QQ 不可用。

**做法：compose 依赖与宿主机看门狗两者都要，看门狗为主。** 理由：

- `depends_on: {slotN-egress: {condition: service_healthy, restart: true}}` 只在经 compose 操作时生效（`docker compose restart` / `up`）。由 Docker 重启策略自动拉起的边车，不会连带重启 LLBot（X 的报告原文：「`depends_on.restart: true` 只覆盖经 compose 操作的重启」）。所以它保留在生成的 compose 里，但不能单靠它。
- 让 LLBot 在健康检查失败时自动重启也行不通：Docker 本身不会因为「不健康」重启容器，要靠 autoheal 一类的容器，而它需要挂 Docker socket，违反硬约束 18。
- note-cue 不挂 Docker socket，做不了重启。所以恢复只能放在宿主机侧，用一个看门狗定时比对两个容器的启动时间。

看门狗的约定（E 实现，部署接线放第三期）：

- 新文件 `deploy/slot_watchdog.py`：只用标准库，经 `subprocess` 列表参数调用 `docker compose ps -q` 与 `docker inspect`，不拼 shell 字符串。
- 读 `gen_slots.py` 生成的槽位清单，对每个带边车的槽位比较两个容器的 `State.StartedAt`。边车晚于 LLBot（或 LLBot 在运行而边车不在），就 `docker compose restart slotN-llbot`，并向 stdout 打一行日志（只有服务名和时间）。
- 参数：`--manifest`、`--project-dir`、`--compose-file`（可多次）、`--dry-run`。
- `docs/deploy.md` 的槽位一节给出 systemd timer 与 cron 两种接法（每分钟一次）；把它装进 `deploy/deploy.sh` 属于第三期。
- 测试只测「给定两个启动时间与运行状态，判断是否要重启」的纯函数，以及 `--dry-run` 下组出的命令行；不调用真实 docker。

## 接口约定

### Manager

**`manager/llbot_client.py`**（G 拆分，L 补实现）。按 `llbot-instances.md` §9 拆成容器级网关与实例级客户端：

```python
class LlbotGateway:            # 容器级：口令候选、被拒指纹、锁定倒计时、互斥锁都在这里（全容器共用一份）
    def __init__(self, base_url: str, store: WebuiPasswordStore, password_file: WebuiPasswordFile | None,
                 client: httpx.AsyncClient | None = None, clock: Clock = now_millis) -> None
    async def call_root(self, method: str, path: str, *, json: Any = None, timeout: float | None = None) -> Any
    async def call_instance(self, instance: str, method: str, path: str, *, json: Any = None,
                            params: Mapping[str, str] | None = None, timeout: float | None = None) -> Any
    async def password_status(self) -> WebuiPasswordStatus
    async def list_instances(self) -> list[LlbotInstanceInfo]
    async def create_instance(self, name: str, *, autostart: bool = True, start: bool = True) -> LlbotInstanceInfo
    async def start_instance(self, name: str) -> LlbotInstanceInfo
    async def stop_instance(self, name: str) -> LlbotInstanceInfo          # 超时 SLOT_STOP_TIMEOUT_SECONDS
    async def restart_instance(self, name: str) -> LlbotInstanceInfo
    async def delete_instance(self, name: str) -> None                      # 404 抛 LlbotInstanceNotFoundError
    async def wait_instance_ready(self, name: str, timeout_seconds: float) -> dict[str, Any]
    async def close(self) -> None

class LlbotClient:             # 实例级：现有公开方法签名全部不变
    def __init__(self, gateway: LlbotGateway, instance: str = DEFAULT_LLBOT_INSTANCE) -> None
    async def password_status(self) -> WebuiPasswordStatus                  # 委托给网关
    async def find_plugin_id(self, package_name: str) -> str
    async def enable_plugin(self, plugin_id: str, *, trust: bool = True) -> dict[str, Any]
    async def configure_onebot_ws(self, host: str, port: int, token: str) -> None   # ifRev 冲突时重读重试一次
    async def set_proxy(self, proxy_url: str) -> None                       # 空串清除
```

- 新增 `LlbotInstanceInfo`、`LlbotInstancePhase`，以及异常 `LlbotInstanceNotFoundError`、`LlbotInstanceExistsError`、`LlbotInstanceBusyError`、`LlbotInstanceUnavailableError(phase)`、`LlbotPluginNotReadyError`、`LlbotConfigConflictError(current_rev)`，全部继承 `LlbotError`，定义见 V 的 §9.2。
- 「插件未就绪」的 404 文案提成 `llbot_consts` 常量。
- `create_instance` 前先在本地校验实例名正则。

**`manager/slot_manifest.py`**（G，完整实现）：

```python
@dataclass(frozen=True, slots=True)
class SlotSpec:
    id: int; service_name: str; webui_url: str; onebot_ws_url: str
    data_dir: Path; egress_dir: Path | None; is_reclaimable: bool = True
    @property
    def has_egress(self) -> bool
class ManifestError(Exception)                       # str(e) 指出第一处错误
def load_manifest(path: Path, *, data_root: Path, egress_root: Path) -> list[SlotSpec]
def legacy_slot_spec(settings: Settings) -> SlotSpec   # 0 号：来自 LLBOT_WEBUI_URL / ONEBOT_WS_URL，data_dir 取口令文件所在目录，不可回收
```

**`manager/slot_files.py`**（L）：

```python
class SlotFilesError(Exception)
@dataclass(frozen=True, slots=True)
class WipeReport: removed: int; truncated: int
def wipe_user_data(data_dir: Path, *, data_root: Path) -> WipeReport    # 阻塞，调用方 asyncio.to_thread
def webui_password_file(data_dir: Path) -> Path                          # data_dir / "webui_token.txt"
```

**`manager/egress_sidecar.py`**（E）：

```python
@dataclass(frozen=True, slots=True)
class SidecarConfig: mode: SidecarMode; proxy_url: str = field(default="", repr=False)
@dataclass(frozen=True, slots=True)
class SidecarStatus: state: SidecarState | None; mode: str; detail: str; proxy_masked: str; config_sha256: str
                     since_millis: int; checked_at_millis: int          # status.json 里是秒，读入时换算
    def is_stale(self, now_millis: int) -> bool                        # checked_at 超过 SIDECAR_STALE_SECONDS
    def is_ready(self, mode: SidecarMode) -> bool                      # direct 对 direct、active 对 proxy
class SidecarConfigError(Exception)
def check_sidecar_compatible(config: ProxyConfig) -> None              # 按 proxy-slot.md §3.1 校验，不兼容抛 SidecarConfigError
def render_config(config: SidecarConfig) -> bytes                       # 校验后生成，账号口令百分号编码；不兼容、超长抛 SidecarConfigError
def write_config(egress_dir: Path, config: SidecarConfig) -> str        # 原子写，0600，返回 SHA-256 十六进制
def remove_config(egress_dir: Path) -> None
def read_status(egress_dir: Path) -> SidecarStatus | None
async def wait_applied(egress_dir: Path, config_sha256: str, timeout_seconds: float) -> SidecarStatus  # sha 相等且 state 不是 starting 即返回；超时抛 TimeoutError
```

### DAO（`dao/qq_slot_dao.py`，G）

都不提交，由 Service 提交。带条件的更新返回 `bool`。

- **查询**：
  - `get_slot(s, slot_id)`、`get_by_user(s, user_id)`、`list_slots(s)`（按 id 升序）；
  - `list_runnable(s)`：`state = assigned`、`fault IS NULL`、占用者 `active`，返回 `(slot, user_id)`；
  - `list_by_state(s, states)`、`list_sync_pending(s)`。
- **清单同步**：`upsert_from_spec(s, spec, now)`、`delete_unassigned(s, slot_id) -> bool`。
- **状态迁移**：
  - `claim_free(s, slot_id, user_id, now) -> bool`；
  - `transition(s, slot_id, *, from_states, to_state, now, user_id=…, clear_fault=False) -> bool`（用户相关字段的处理见函数 docstring）；
  - `set_fault(s, slot_id, fault, step, now)`、`clear_fault(s, slot_id, now) -> bool`。
- **单字段更新**：
  - `set_onebot_token(s, slot_id, cipher, now)`；
  - `touch_online(s, slot_ids, now)`、`set_proxy_sync_pending(s, slot_id, is_pending, now)`；
  - `set_suspended(s, slot_id, now)`、`set_reclaim_warned(s, slot_id, now)`；
  - `reset_after_reclaim(s, slot_id, now) -> bool`。
- **WebUI 口令**：
  - `get_webui_password(s, slot_id) -> (cipher, origin, rejected_stored, rejected_file)`；
  - `save_generated_webui_password(s, slot_id, cipher, now) -> bool`（已有密文时不覆盖）；
  - `set_webui_password(s, slot_id, cipher, origin, now)`、`clear_webui_password(s, slot_id, now)`、`save_rejections(s, slot_id, stored, file, now)`。
- **排队**：
  - `enqueue_request(s, user_id, now) -> bool`（已在队列里返回 False）、`delete_request(s, user_id) -> bool`；
  - `queue_position(s, user_id) -> int | None`、`queue_length(s)`；
  - `list_queue(s, limit)`（管理端）、`next_requests(s, limit)`。
- **管理端**：`slot_meta_by_users(s, user_ids) -> dict[int, SlotMetaRow]`。

### Service

**`service/slot_password_store.py`**（G）：`SlotPasswordStore(session_factory, box, slot_id, fingerprint_secret)` 实现 `WebuiPasswordStore` 协议，存储改到 `qq_slot` 行。另提供 `update_password(plain)`、`clear_password()`，给 0 号槽位的「LLBot 管理口令」卡片用。`SystemSettingsService` 里与 LLBot 口令有关的方法全部删除，搬到这里；第二期 `system_settings_service.py` 归 G。

**`service/slot_gateways.py`**（G）：`LlbotGatewayPool(session_factory, box, settings, client=None)`：

- `for_slot(slot_id) -> LlbotGateway`：按 id 缓存。地址变化时重建；关闭旧网关前确认不在使用中，可以借鉴 `UserHttpClients` 的延迟关闭。
- `client_for(slot_id) -> LlbotClient`、`invalidate(slot_id)`、`aclose()`。
- 0 号槽位的口令文件取 `settings.llbot_webui_password_file`，新槽位取 `<data_dir>/webui_token.txt`。
- 测试经 `client` 注入假传输层。

**`service/slot_service.py`**（G 骨架，L 实现）。同一文件里定义给账号服务用的钩子协议，`SlotService` 实现它：

```python
class SlotLifecycleHooks(Protocol):
    async def release_for_user(self, user_id: int, *, reason: SlotReleaseReason) -> None
    async def on_user_disabled(self, user_id: int) -> None
```

`UserAdminService` 与 `AccountDataService` 的构造函数各加一个关键字参数 `slot_hooks: SlotLifecycleHooks | None = None`（M2 改，为空时跳过，现有测试不受影响）。G 在 `build_context` 里把 `slots` 的构造挪到这两个服务之前；M2 改这两行构造时传入 `slot_hooks=slots`。


```python
class SlotService:
    def __init__(self, session_factory, settings, box: SecretBox, gateways: LlbotGatewayPool,
                 egress: SlotEgressService, registry: TenantRegistry, audit: AuditService,
                 system_settings: SystemSettingsService, clock: Clock = now_millis) -> None
    async def sync_manifest(self, specs: Sequence[SlotSpec]) -> ManifestSyncReport
    async def view_for_user(self, user_id: int) -> UserSlotView        # 状态、排队位置/总数、是否带边车、是否异常、是否 0 号
    async def request_slot(self, user_id: int) -> SlotRequestOutcome   # 开通；有空闲就分配（后台），否则排队
    async def cancel_request(self, user_id: int) -> bool
    async def resume(self, user_id: int) -> None
    async def release_for_user(self, user_id: int, *, reason: SlotReleaseReason) -> None
    async def on_user_disabled(self, user_id: int) -> None
    async def process_queue(self) -> int                                 # 调度：按排队顺序分配
    async def run_inactivity(self) -> InactivityReport                   # 调度：每天一次
    async def reconcile(self) -> None                                    # 调度：续跑中断的、回收无主的、重试代理同步
    async def suspend(self, slot_id: int) -> None
    async def reclaim(self, slot_id: int, *, reason: SlotReleaseReason) -> None   # 排进后台
    async def assign(self, slot_id: int, user_id: int) -> None           # 管理员手动分配（SlotAdminService 调用）
    async def set_disabled(self, slot_id: int, *, is_disabled: bool) -> bool
    async def clear_fault(self, slot_id: int) -> bool
    async def retry(self, slot_id: int) -> None                          # 按 fault 重试分配或回收
    async def slot_meta(self, user_ids: Collection[int]) -> dict[int, UserSlotMeta]
    async def wait_idle(self) -> None                                    # 测试与关闭时等后台任务结束
    async def aclose(self) -> None
```

- 后台任务由 `SlotService` 持有，用 `asyncio.Task` 集合加完成回调移除，不散养。
- `UserSlotView`、`UserSlotMeta`（`has_slot`、`slot_id`、`state`、`fault`、`qq_last_online_at`；在线与否由调用方从 registry 取）、`ManifestSyncReport`、`InactivityReport` 都是 `frozen` 的 dataclass。

**`service/slot_admin_service.py`**（G 骨架，M2 实现）：管理端动作，在 Service 层再校验一次权限（第一期硬约束 4），用 `load_actor(..., Permission.SLOT_MANAGE)`。

```python
class SlotAdminService:
    def __init__(self, session_factory, slots: SlotService, registry: TenantRegistry, audit: AuditService,
                 hasher: PasswordHasher, totp: TotpService, gateways: LlbotGatewayPool, legacy_instance: str) -> None
    # 槽位有占用者时，assign（看目标用户）、reclaim、clear_fault、retry 要求他就是操作者本人或等级严格低于操作者，
    # 否则抛 AdminForbiddenError（403）；没有这个槽位抛 AdminTargetNotFoundError（404）。见「已定事项」第 13 条
    async def overview(self, actor: AdminActor) -> SlotAdminOverview      # 槽位行 + 排队列表（只有元数据）
    async def find_target(self, actor, username: str) -> int              # 按用户名找分配目标；没有抛 SlotTargetError
    async def assign(self, actor, slot_id: int, target_user_id: int, request=None) -> None   # 目标须 active，且没有槽位
                                                                           # SlotService 拒绝时抛 SlotAssignRejectedError，消息直接展示
    async def reclaim(self, actor, slot_id: int, reauth: Reauth, request=None) -> None
    async def disable(self, actor, slot_id: int, request=None) -> None   # 只能 free → disabled
    async def enable(self, actor, slot_id: int, request=None) -> None
    async def clear_fault(self, actor, slot_id: int, request=None) -> None   # 两种情况拒绝，见「已定事项」第 15 条
    async def retry(self, actor, slot_id: int, request=None) -> None
    async def instance_logs(self, actor, slot_id: int, request=None) -> list[str]   # 只在页面上显示，内容不写日志、不进审计；
                                                                           # 谁能看、记什么审计见「已定事项」第 14 条
```

**`service/slot_egress_service.py`**（G 骨架，E 实现）：

```python
class ProxyChangeListener(Protocol):
    async def on_proxy_changed(self, user_id: int) -> None
class SlotEgressService:     # 实现 ProxyChangeListener
    def __init__(self, session_factory, user_settings: UserSettingsService, gateways: LlbotGatewayPool,
                 http_clients: UserHttpClients) -> None
    async def on_proxy_changed(self, user_id: int) -> None               # 三层一起；失败按硬约束 23
    async def write_for_slot(self, slot_id: int, user_id: int) -> SidecarStatus | None   # 分配时调用（第 4 步）
    async def apply_builtin_proxy(self, slot_id: int, user_id: int) -> None              # 分配第 8 步、reconcile
    async def sidecar_status(self, user_id: int) -> SidecarStatus | None # 设置页、QQ 页展示
    async def retry_pending(self) -> int                                  # reconcile 调用
```

`UserSettingsService` 新增 `add_proxy_listener(listener: ProxyChangeListener) -> None`，在 `build_context` 里登记。`update_proxy` / `clear_proxy` 提交之后逐个调用监听器，监听器抛出的异常只记日志。此时设置已保存，返回值里带「槽位同步失败」的标记给页面提示。`settings_routes.save_proxy / clear_proxy` 里那两行 `await context.http_clients.invalidate(user.id)` 删掉，挪进监听器。

**`service/tenant_runtime.py`**（G 做出能用的最小版本，R 完善）：

```python
class NoRuntimeError(ServiceError)         # 当前用户没有运行中的槽位
@dataclass(slots=True)
class TenantRuntime:
    user_id: int; slot_id: int
    llbot: LlbotClient; onebot: OneBotClient
    ingest: IngestService; sync: SyncService
    qq_login: QqLoginService; qq_device: QqDeviceService; qq_password_login: QqPasswordLoginService
    @property
    def is_connected(self) -> bool                         # OneBot 已连上且拿到登录信息
    async def start(self) -> None                          # 建监听任务 onebot.run(ingest.ingest_event, sync.on_connected)
    async def stop(self) -> None                           # 停监听、ingest.close()；不关网关（网关归池子）
class RuntimeFactory(Protocol):
    async def build(self, user_id: int, slot_id: int) -> TenantRuntime
class DefaultRuntimeFactory:                               # 解密 OneBot token，从池子取 LlbotClient，按用户建各服务
    def __init__(self, session_factory, settings, box, gateways: LlbotGatewayPool, profiles: ProfileService,
                 follow_up_window_millis: int) -> None
class TenantRegistry:
    def __init__(self, session_factory, factory: RuntimeFactory, *, max_concurrency: int = TENANT_JOB_CONCURRENCY) -> None
    async def start_all(self) -> int                       # 所有可运行的（list_runnable）；单个失败只记日志
    async def start(self, user_id: int) -> TenantRuntime | None   # 已在运行就先停再起；没有可运行的槽位返回 None
    async def stop(self, user_id: int) -> None
    def get(self, user_id: int) -> TenantRuntime | None
    def require(self, user_id: int) -> TenantRuntime       # 抛 NoRuntimeError
    def is_online(self, user_id: int) -> bool
    def online_user_ids(self) -> frozenset[int]
    async def for_each_running(self, func: Callable[[TenantRuntime], Awaitable[object]], *, job_name: str) -> None
    async def record_presence(self) -> int
    async def send_private_message(self, user_id: int, qq_user_id: int, text: str) -> None   # QQPrivateNotifier 用
    async def aclose(self) -> None
```

### `AppContext` 与启动

**`AppContext`**（G）：

- 删除 `ingest`、`sync`、`qq_login`、`qq_device`、`qq_password_login`。
- 新增 `gateways: LlbotGatewayPool`、`tenants: TenantRegistry`、`slots: SlotService`、`slot_admin: SlotAdminService`、`slot_egress: SlotEgressService`。

**`build_context`**：

```python
def build_context(settings, completer=None, notifiers=None, llbot_http_client=None, *,
                  operator_id=None, runtime_factory: RuntimeFactory | None = None) -> AppContext
```

- `runtime_factory` 缺省用 `DefaultRuntimeFactory`。
- `build_notifiers` 的参数 `sync: SyncService` 换成 `tenants: TenantRegistry`；`QQPrivateNotifier` 的发送函数改为 `functools.partial(tenants.send_private_message, operator_id)`（签名正好是 `(qq_user_id, text)`），构造参数与「只发初始 owner」的判断都不变（「已定事项」第 12 条）。初始 owner 没有运行中的槽位时，`send_private_message` 抛 `NoRuntimeError`，按推送失败处理，由 `notify_retry` 重试。

**`main.run`**（G 最小版，R 完善）的启动顺序：

1. `upgrade_to_head`
2. `bootstrap`
3. `build_context`
4. `specs = [legacy_slot_spec(settings), *load_manifest(...)]`
5. `await slots.sync_manifest(specs)`
6. `slots.start_background_converge()`：后台核对各槽位实例，不该运行的立即停掉
7. `await tenants.start_all()`
8. `slots.start_background_sync()`：后台跑一次 `reconcile`，再同步已保存的代理
9. 启动调度器，开始提供 Web 服务

关闭顺序：`tenants.aclose()` → `slots.aclose()` → `context.close()`。

**`scheduler.py`**（R）：

- `for_each_active_user` 改为并发执行，上限 `TENANT_JOB_CONCURRENCY`（`asyncio.Semaphore` 加 `gather(return_exceptions=False)`）。每个用户的任务各自 `try/except Exception` 记日志，异常不外泄。每个用户的任务另设总时限（`asyncio.timeout`，常量 `TENANT_JOB_TIMEOUT_SECONDS`），超时只记该用户的日志。这两条同时解决第一期安全审阅 L6（`R-phase1-review.md`：调度逐个用户串行，一个用户指向慢速服务器的 Bark 或模型地址会拖住所有人），第一期不另改。
- 公告轮询改成 `tenants.for_each_running(lambda rt: rt.sync.poll_announcements(), job_name="poll_announcements")`。
- 新任务：

| 任务 | 触发 |
|---|---|
| `slots.process_queue` | 每 `SLOT_QUEUE_MINUTES` 分钟 |
| `slots.reconcile` | 每 `SLOT_RECONCILE_MINUTES` 分钟 |
| `slots.converge_instances` | 每 `SLOT_CONVERGE_MINUTES` 分钟 |
| `slots.run_inactivity` | 每天 `SLOT_INACTIVITY_HOUR` 点，宽限同摘要 |
| `tenants.record_presence` | 每 `QQ_PRESENCE_MINUTES` 分钟 |

**`api/render.py`**（R）：`onebot_connected` 改为 `context.tenants.is_online(user.id)`，对所有用户都有意义。

**`api/health_routes.py`**（R）：`onebot_connected` 取 owner 运行时；不输出其他用户的任何信息。

## 路由与模板

| 路由 | 模板 | 归属 | 要求 |
|---|---|---|---|
| `GET /qq` | `qq.html`、新 `_qq_slot.html` | Q | 登录即可。按 `slots.view_for_user` 分支（见下表）；有运行中的槽位时显示现有向导 |
| `POST /qq/slot/request` | — | Q | 登录，账号 active；`CooldownLimiter(SLOT_REQUEST_COOLDOWN_SECONDS)` 按用户冷却 |
| `POST /qq/slot/cancel` | — | Q | 取消排队 |
| `POST /qq/slot/resume` | — | Q | 只有 `suspended` 可用；与开通共用按用户的冷却；槽位正忙时直接提示，不排队；出口原因导致的失败单独提示 |
| `GET /qq/slot/status` | JSON | Q | `{"state", "queue_position", "queue_length"}`，`Cache-Control: no-store`；分配、恢复过程中供页面轮询 |
| `GET /qq/status`、`POST /qq/token`、`/qq/qrcode/refresh`、`/qq/quick-login`、`/qq/logout`、`qq_device_routes` 的全部路由 | 不变 | Q | 删除 `require_qq_access` 与 `QQ_OWNER_ONLY_REASON`，换成依赖 `require_tenant_runtime(user) -> TenantRuntime`（`context.tenants.require(user.id)`）。没有运行时：POST 跳回 `/qq` 并带提示，轮询返回 409 JSON。`load_qq_page` 改为接收 `TenantRuntime` |
| `POST /qq/password`、`/qq/password/clear`（LLBot 管理口令卡片） | — | Q | 只在当前用户占的是 0 号槽位时可用，否则 404；由 `context.system_settings.*_llbot_password` 改为 0 号的 `SlotPasswordStore.update_password / clear_password` |
| `GET /admin/slots` | `admin/slots.html` | M2 | `slot.manage`；槽位表 + 排队表 |
| `POST /admin/slots/{id}/assign`（字段 `username`）、`reclaim`（字段 `password`、`expected_user_id` 与可选 `code`）、`disable`、`enable`、`clear-fault`、`retry` | — | M2 | `slot.manage`；每个动作写审计 |
| `GET /admin/slots/{id}/logs` | `admin/slot_logs.html` | M2 | `slot.manage`；只显示，不落日志 |
| `/admin/users`、`/admin/users/{id}` | 现有 | M2 | 加列：是否有槽位、槽位状态、QQ 是否在线、最近在线时间 |
| `/admin/system` | 现有 | M2 | 加 N、M 两个整数字段：N 为 0 或 `MIN_SLOT_IDLE_DAYS`–`MAX_SLOT_DAYS`，M 为 0–`MAX_SLOT_DAYS`。`update_system_settings` 的签名不动，另加 `UserAdminService.update_slot_policy(actor, idle_days, reclaim_days, request=None)`（权限 `system.settings`，Service 层再校验一次范围，审计 `system.settings_update`，detail 记两个数值）；读写落在 G 给 `SystemSettingsService` 加的 `get_slot_policy() / set_slot_policy(idle_days, reclaim_days)` |
| `/settings?tab=network` | `settings.html` | E | 三层说明、边车状态、DNS 与 UDP / IPv6 说明、HTTP 代理提示、与边车不兼容时的拒绝提示（文案见「出口代理三层」的「页面文案」） |

**`/qq` 页面分支**（Q）：

| 用户的槽位状态 | 页面内容 |
|---|---|
| 没有槽位、没排队 | 说明（QQ 会话保存在服务器上、风控风险、需要自备 Auth Token）+「开通」按钮 |
| 排队中 | 「排在第 X 位，共 Y 人」+「取消排队」 |
| `provisioning` | 「正在准备你的 QQ 槽位」，轮询 `/qq/slot/status` |
| `assigned` 且运行时在 | 现有向导。0 号槽位多一张「LLBot 管理口令」卡片；其他槽位遇到 `WEBUI_PASSWORD_*` 或 `WEBUI_LOCKED` 阶段时显示「槽位维护中，请联系管理员」，不让用户填口令 |
| `suspended` | 「因长期未使用已暂停，数据保留」+「恢复」按钮；收到回收通知后另显示回收日期 |
| `reclaiming`，或 `fault` 非空 | 「槽位维护中，请联系管理员」 |
| `assigned`，但边车 `is_stale`，或边车正常而 LLBot 连不上 | 「出口边车异常，等待运维处理」（见「边车重启后的恢复」） |

每个分支都显示代理说明：带边车的槽位给出边车状态；0 号槽位写明「QQ 连接不走代理」。

## 阶段与文件归属

每个会话只改自己名下的文件，其余只读；要动别人的文件找协调者。第一期的「`app_context.py` 里构造自己服务的那几行可以直接改」这条规则继续适用于 L、R、Q、M2、E。

### 阶段一：G 地基（单独进行，完成后其他会话才开工）

- **常量与配置**：`consts/slot_consts.py`（新）、`consts/auth_consts.py`（`SLOT_MANAGE` 与审计动作）、`consts/setting_consts.py`（N、M 两个键，删除 `LLBOT_*`）、`consts/llbot_consts.py`（实例相关常量与枚举）、`config.py`（三个新字段）。
- **数据层**：`model/orm.py`（两张新表）、新迁移脚本、`dao/qq_slot_dao.py`（新，完整实现）。
- **Manager**：
  - `manager/llbot_client.py`：拆成网关与客户端，现有行为不变，现有测试照常通过；新方法先 `raise NotImplementedError`。
  - `manager/slot_manifest.py`：新，完整实现。
- **Service**：
  - 完整实现：`service/slot_password_store.py`、`service/slot_gateways.py`（新）。
  - `service/system_settings_service.py`：删除 LLBot 口令相关方法，新增 `get_slot_policy() -> SlotPolicy`（低于下限按下限算）与 `set_slot_policy(idle_days, reclaim_days)`（越界抛 `InvalidInputError`）。
  - 骨架：`service/slot_service.py`、`slot_admin_service.py`、`slot_egress_service.py`（新）。
  - **最小可用版**：`service/tenant_runtime.py`。能为 0 号槽位的 owner 建运行时并启停，`require` / `get` / `is_online` 可用。
- **应用入口**：`app_context.py`、`main.py`（最小启动顺序）。
- **路由的机械替换**：`api/qq_routes.py`、`api/qq_device_routes.py` 里的 `context.qq_login / qq_device / qq_password_login / system_settings.*llbot*` 换成 `tenants.require(user.id).…` 与 `SlotPasswordStore`，**owner 限制先保留**。`render.py`、`health_routes.py` 只改成从 registry 取在线状态。保证 G 交付时 owner 的 QQ 页照常可用。
- **测试基础设施**：
  - `tests/fakes_llbot.py`（新）：假 LLBot 网关，`httpx.MockTransport` 实现。范围包括：口令 unset / wrong / 锁定；实例的增删、启停、`phase`；`/auth-token/status`；插件列表、`schema`、`config` 带 `ifRev`；快速登录列表；`logout`。一个假对象对应一个槽位的数据目录，提交 Auth Token 时会在 `plugin-data/` 下写文件，便于断言回收删干净；按主机名分发多个槽位。
  - `tests/fakes_sidecar.py`（新）：读 `egress.conf`、按 `proxy-slot.md` §3 的规则写 `status.json` 的假边车（时间用秒），可设定为「不响应」「代理不通」「口令被拒」「`checked_at` 停止更新」。
  - `tests/conftest.py`：
    - 新夹具 `slot_env(count)`：建好临时清单、数据目录、边车目录、假网关传输层，返回 `SlotSpec` 列表与 `build_context` 需要的参数。
    - 新夹具 `make_slot_user`：建用户并直接分配好槽位（绕过 provision，用于不测生命周期的用例）。
    - 新夹具 `allow_loopback_port`：把子进程监听的端口登记进 `NetworkGuard`。
    - `web` 夹具改为带上 0 号槽位与假网关。
- **测试**：新 `tests/test_slot_manifest.py`（合法与各类非法清单、路径越界、0 号出现在清单里被拒）、`tests/test_slot_migration.py`（带数据升降级，四个口令键的搬移）、`tests/test_llbot_gateway.py`（现有口令与锁定行为在网关上不变，两个槽位的锁定互不影响）。`test_qq_*`、`test_network_guard` 在 G 交付时保持通过。
- G 交付时在本文末尾补「接口登记」。

### 阶段二：并行

| 会话 | 文件 |
|---|---|
| **L 槽位生命周期** | `service/slot_service.py` `manager/slot_files.py`（新）；`manager/llbot_client.py` 里新增方法的实现；测试 `test_slot_lifecycle.py` `test_slot_files.py` `test_llbot_manager_api.py`（新） |
| **R 运行时与调度** | `service/tenant_runtime.py` `scheduler.py` `main.py` `api/render.py` `api/health_routes.py` `manager/onebot_client.py` `service/sync_service.py`（只在需要时，如按运行时停止时清理状态）`tools/mock_onebot_server.py`（加 `--self-id`、`--tag`：给事件里的文本和消息 id 加前缀，两个进程的数据可以区分）；测试 `test_tenant_runtime.py` `test_multi_tenant_e2e.py` `test_scheduler_isolation.py`（新） |
| **Q QQ 接入页** | `api/qq_routes.py` `api/qq_device_routes.py` `service/qq_login_service.py` `qq_device_service.py` `qq_password_login_service.py`；模板 `qq.html` `_qq_*.html` `_qq_slot.html`（新）、删除 `_qq_unavailable.html`；`css/qq.css`（如有）；测试 `test_qq_login` `test_qq_device` `test_qq_wizard` `test_qq_slot_pages.py`（新） |
| **M2 管理端** | `service/slot_admin_service.py` `user_admin_service.py`（列表与详情加字段，`delete_user` / `disable` 里的槽位钩子）`account_data_service.py`（只加 `delete_account` 的槽位钩子）`admin_stats_service.py` `api/admin_routes.py`；模板 `admin/slots.html` `admin/slot_logs.html`（新）、`admin/users.html` `admin/user_detail.html` `admin/system.html`；`css/admin.css`；测试 `test_admin_slots.py`（新）、`test_admin_*` 里与用户元数据相关的 |
| **E 出口与部署** | `service/slot_egress_service.py` `user_settings_service.py`（监听器、IPv6 代理限制）`api/settings_routes.py`（网络标签、删掉直接调用 `invalidate` 的那两行）`manager/egress_sidecar.py`（新）；模板 `settings.html` 的网络标签；`deploy/gen_slots.py` `deploy/slot_watchdog.py`（新）及其生成的 `deploy/compose.slots.example.yaml`（示例输出）；`.env.example` 的槽位一节；`docs/deploy.md` 的槽位一节（与 D 的内容合并，不改 D 写的其他节）；测试 `test_slot_egress.py` `test_egress_sidecar.py` `test_gen_slots.py` `test_slot_watchdog.py`（新） |

**`deploy/gen_slots.py`**（E）：

- 用法：`python deploy/gen_slots.py [--count N] [--start 1] [--no-egress] [--output deploy/compose.slots.yaml] [--manifest data/llbot-slots/slots.json]`；`--count` 缺省为常量 `DEFAULT_SLOT_COUNT = 10`（容量依据见「已定事项」第 11 条）。
- 生成两样东西：
  - **compose 覆盖文件**：每个槽位一组服务，写法照「槽位是什么」那张表，镜像用 `deploy/llbot-slot/` 的构建结果，边车用 `deploy/proxy-slot/`。不发布端口，不设 `ONEBOT_WS_TOKEN`，LLBot 设 `user: "1000:1000"`、`cap_drop: [NET_RAW]`（防 AF_PACKET 绕过，`proxy-slot.md` §6）、`depends_on: {slotN-egress: {condition: service_healthy, restart: true}}`；只有边车 `cap_add: [NET_ADMIN]`；边车构建传 `APT_MIRROR`。
  - **槽位清单**。
- 创建 `data/llbot-slots/<N>/`、`data/proxy-slots/<N>/`，后者 `chmod 0700`。不预先写 `egress.conf`：新槽位首次启动处于断网状态，派生镜像已预装插件，不需要出网（是否真的不需要，列入「上线前需真号验证」）。当前用户不是 uid 1000 时，打印需要执行的 `chown -R 1000:1000` 命令，不自己提权。
- 输出确定，重复运行结果相同。已存在的清单里有、这次不生成的槽位，打印警告，提示 note-cue 启动后会把有人占用的标成异常。
- 只用标准库，不读写任何密钥。

阶段二里别人的部分还没改完时，自己名下的测试可能因此失败。完成标准与第一期相同：自己名下的测试全部通过；跑一次全量，把不在自己文件里的失败原样列进报告。

### 阶段三：G 收尾

- 全量 `pytest -q` 通过；`ruff check` 与 `ruff format --check` 通过；设 `TEST_DATABASE_URL` 用 PostgreSQL 再跑一遍全量。
- 新 `tests/test_slot_isolation.py`：两个用户各占一个槽位，用户 A 的会话逐个访问 `/qq*` 的所有路由，只影响 A 的假网关，B 的假网关收不到任何请求。普通用户访问 `/admin/slots*` 一律 403。
- 用 `mock_onebot_server` 两个进程加本地服务走一遍浏览器流程（见验收 R-1）。
- 汇总各会话报告里改过 `app_context.py` 的行。
- README「出口代理能管到哪些流量」一节更正「三层都写」的表述：带边车的槽位只写第 3 层，0 号槽位只写第 1、2 层。
- README「风险」一节补两条：DNS 不经代理，DNS 服务商能看到解析了哪些域名；配了代理或出口异常时 UDP 与 IPv6 被拦。另加一条：边车重启会让该槽位断网，靠宿主机看门狗恢复。

## 各会话任务与验收

**G 地基**：见阶段一。验收：

- G 名下的新测试通过；现有 `test_qq_*`、`test_network_guard`、`test_migration`、`test_multi_user_migration` 通过。
- `create_app` 能启动；`SLOT_MANIFEST_PATH` 为空时行为与第一期一致，owner 的 QQ 页照常可用。
- 「接口登记」已补全。

**L 槽位生命周期**：新测试覆盖以下几组，用假网关、假边车、临时目录。

- **分配**：空闲槽位分配成功的完整顺序（先写边车配置并等到生效，再启动实例；token 写入后才进入 `assigned`）；两个用户并发开通同一个最后的空闲槽位，只有一个成功、另一个排队；配了代理的用户不会分到不带边车的槽位。
- **排队**：没有空闲槽位时进队列，位置正确；回收完成后队首自动分配；取消排队后位置前移。
- **暂停与恢复**：登录、QQ 在线、恢复三者中最晚的一次也超过 N 天才暂停（实例被停、数据目录不动），任一项在 N 天内都不暂停；恢复后实例启动、运行时重建，重新计满 N 天；禁用账号等同暂停。
- **容器重启**：暂停、禁用、空闲、回收中、有异常的槽位，容器重启后实例不运行；正常槽位由定期核对启动。
- **回收**：完整流程删干净，按 `llbot-instances.md` §11.2 的「必须删除的路径」逐项断言，「必须保留的路径」也逐项断言；回收后实例是停止的；M 天到期前发通知（无系统 SMTP 时只写审计），到期回收。
- **回收失败**：分别让删除实例、删文件、重建、校验（`hasToken` 仍为真）失败，槽位都停在 `reclaiming` + `reclaim_failed`，`fault_step` 正确，不会分给排队的人；重试成功后才变成 `free`。
- **路径安全**：数据目录里放指向目录外的符号链接，回收后目录外的文件完好；清单里的目录越界被拒。
- **清单同步**：新增、删除空闲、已分配的标异常、重新出现后异常清除；没回收完的去掉再加回，仍要回收完才空闲。
- **0 号槽位**：永远不进入分配池，不会被暂停或回收。
- **进程重启**：`provisioning`、`reclaiming` 中途「重启」（重建服务对象）后，`reconcile` 能续跑完成。

**R 运行时与调度**：

- **R-1 两个用户各自的 QQ**：起两个 `mock_onebot_server` 子进程（不同端口、不同 `--self-id` 与 `--tag`、各自的 token），用 `slot_env(2)` 把两个用户的槽位分别指向它们。断言：
  - 两个运行时各自连上；
  - A 的原始消息、事务、推送（用假推送渠道记录）只包含 A 那个进程的数据，B 同理，`dedup_key` 相同也互不影响；
  - 管理端在线状态正确。
- **R-2 故障隔离**：
  - A 的 mock 进程被杀、重连期间，B 照常收消息并出事务；
  - 让 A 的 `IngestService` 落库抛异常、A 的流水线抛异常，B 不受影响，调度器继续跑；
  - A 的运行时 `start` 失败（假网关 502）不影响 `start_all` 起 B。
- **R-3 并发上限与时限**：按用户的调度任务同时执行的数量不超过 `TENANT_JOB_CONCURRENCY`（用计数的假任务断言）；一个用户的任务卡住（假任务一直等待）时，到 `TENANT_JOB_TIMEOUT_SECONDS`（测试里调小）被取消，其他用户的任务照常完成（第一期安全审阅 L6）。
- **R-4 启停**：注销、删除、禁用、暂停后运行时被停掉，不再连 WS；恢复、分配后运行时被建起；`aclose` 后没有残留任务。
- **R-5 在线记录**：`record_presence` 只更新已连上的运行时对应的槽位。

**Q QQ 接入页**：

- 新测试覆盖页面分支表的每一行，以及开通、取消、恢复三个动作。
- 普通用户在自己的槽位上走完 Auth Token、扫码、快速登录、登出（假网关），请求只发到自己槽位的假网关。
- 没有槽位的用户调用 `/qq/*` 操作得到跳转或 409，不会碰到任何槽位。
- 非 0 号槽位看不到「LLBot 管理口令」卡片，直接 POST 对应路由得 404。
- 开通有冷却。

**M2 管理端**：

- 新测试覆盖：槽位页的权限（staff 403、admin 可用）；每个动作写审计；手动分配的目标校验（非 active、已有槽位都被拒）；回收缺口令被拒；`disable` 只对 `free` 有效。
- 用户列表与详情出现四个新字段，且响应里不出现 QQ 号、代理地址、口令。
- 删除用户与自助注销都会触发回收，且只在权限、二次验证、口令校验全部通过后触发（校验失败时槽位不动）；禁用触发暂停，启用不触发任何槽位动作。
- N、M 的保存、校验与审计：N 填 1 到 `MIN_SLOT_IDLE_DAYS - 1` 被拒、0 与下限可保存；测试里的下限从常量取，不写数字。
- 实例日志页只在页面上出现，`caplog` 里没有日志内容。
- 等级规则（「已定事项」第 13 条）：admin 对 owner 或同级 admin 占用的槽位回收、重试、清除异常，或把槽位分配给他们，一律 403，槽位不动；对自己的和等级更低的可以。
- 日志的可见范围（第 14 条）：admin 看别人占用槽位的日志得 403，页面上没有入口；owner 可以看；每次查看都有 `slot.logs_view` 审计，里面没有日志内容。
- 清除异常的限制（第 15 条）：`manifest_missing` 拒绝；占用者配着代理而槽位不带边车时拒绝；其余可以清。
- 手动分配被 `SlotService` 拒绝（目标的代理与边车不兼容）时，页面显示原因。

**E 出口与部署**：

- **代理三层的写入**：保存代理后，第 1 层客户端换新（假传输层断言经代理）。带边车的槽位：`egress.conf` 内容正确、权限 0600、原子写入（写到一半中断不会留下半个文件），假网关**收不到**任何 `builtin:proxy` 请求。0 号槽位（不带边车）：假网关收到 `builtin:proxy` 配置，`socks5h` 被改写成 `socks5`，且不写任何边车文件。
- **代理三层的清除**：清除后第 1 层回到直连客户端；带边车的槽位 `egress.conf` 写成 `mode=direct`；0 号槽位 `builtin:proxy` 写空串。
- **第 3 层失败**：写入失败或假边车不响应时，实例被停掉并标 `is_proxy_sync_pending`；`reconcile` 成功后实例重新启动、标记清除；清除代理时写入失败，原来的代理配置保持不变。
- **槽位状态与页面**：用户没有槽位时只更新第 1 层；暂停中的槽位只标待同步；0 号槽位的页面有「QQ 连接不走代理」说明。
- **兼容性检查**：有槽位或在排队的用户填 IPv6 主机、只有用户名没有口令、主机名含下划线或非 ASCII 字符时拒绝保存；没有槽位的用户照第一期规则。`render_config` 的输出能通过一份按 `proxy-slot.md` §3.1 写的解析器（测试内实现），口令里的 `@ : / % " \` 和空格正确编码。
- **HTTP 代理提示**：保存 `http://` 代理后页面出现「建议使用 SOCKS5」提示，保存成功；`socks5://` 不出现。
- **状态解析**：`status.json` 的每个 `state` 都有对应中文提示；`invalid_config` 按写入失败处理；`checked_at` 过期时 `is_stale` 为真；超大或非 JSON 的 `status.json` 不抛未处理异常。
- **看门狗**：边车晚于 LLBot 启动、LLBot 在运行而边车不在，这两种情况判为要重启，其余不重启；`--dry-run` 组出的命令行是列表参数，不经 shell。
- **安全**：日志与页面里不出现代理口令；`egress.conf` 是符号链接时拒绝写入。
- **`gen_slots.py`**：输出可以被 `docker compose config` 解析（测试里只做 YAML 结构断言，不调 docker）；没有端口发布；没有 `ONEBOT_WS_TOKEN`；`user` 是 `1000:1000`；清单能被 `load_manifest` 读出；重复运行输出相同。

### 真实环境验收（阶段三，协调者安排；★ 表示需要真实 QQ 号或 Auth Token，只能由用户本人完成）

前提：本机或服务器有 Docker；构建 `deploy/llbot-slot/`、`deploy/proxy-slot/` 两个镜像；`python deploy/gen_slots.py --count 2` 生成覆盖文件与清单；`.env` 配 `SLOT_MANIFEST_PATH`；`docker compose -f compose.yaml -f deploy/compose.slots.yaml --profile llbot up -d`。

1. `docker compose ps`：两个边车健康，两个 LLBot 在运行；`docker stats` 记下空闲槽位的内存（预期约 44 MiB；note-cue 启动后会停掉空闲槽位的实例）。
2. note-cue 启动日志显示清单同步了 2 个槽位，管理端槽位页显示 1、2 号空闲，0 号属于 owner。
3. 建两个测试账号 A、B，各自在 `/qq` 点「开通」，分别分到 1、2 号。两个页面都停在「提交 Auth Token」；`status.json` 显示 `direct`。
4. ★ A 提交真实 Auth Token：A 的页面进入校验或扫码，B 的页面刷新后仍是「提交 Auth Token」（`hasToken` 为假）。
5. ★ A 用手机 QQ 扫码登录：A 显示在线，B 不变；管理端显示 A 的 QQ 在线。
6. ★ 在 A 所在的群里发一条测试通知：A 的收件箱出现事务，B 没有。`docker stats` 记下已登录槽位的内存，回填 `llbot-instances.md` §11.5 的估算表。
7. ★（需要一个可用的 SOCKS5 代理）只验证第 3 层：A 在设置页填代理，`status.json` 变成 `active`；A 的 QQ 断线重连后仍然在线；在宿主机上对 A 槽位边车的网络命名空间抓包，出站只连代理地址。经 1 号槽位的插件配置接口确认 `builtin:proxy` 仍为空（带边车的槽位不写第 2 层）。A 清除代理后，状态变成 `direct`，QQ 重新连上。
8. 管理员回收 B（输入口令）：B 的页面回到「开通」；2 号槽位数据目录里 `plugin-data/` 为空；槽位页显示空闲。再让 B 开通一次，页面回到「提交 Auth Token」（`hasToken` 为假）。
9. 在验收库里把 A 的 `last_login_at` 改到 N 天之前（N 有下限 `MIN_SLOT_IDLE_DAYS`，不能临时调小），再手动触发一次 `run_inactivity`：A 的槽位被暂停，实例停止；点「恢复」后实例启动，★ 快速登录可以恢复在线。
10. 重启 note-cue 容器：运行时全部重建，A 自动重新连上；槽位状态不变。
11. `docker restart slot1-egress`（模拟边车被重启）：A 的 QQ 页出现「出口边车异常」；运行一次 `deploy/slot_watchdog.py` 后 `slot1-llbot` 被重启，★ A 的 QQ 自动或经快速登录恢复在线。

### 上线前需真号验证（★，只能由用户本人完成；结论回填 `proxy-slot.md` 与本文）

1. QQ 协议实际连哪些目的端口：真实登录时在边车网络命名空间里抓一次出站目的端口。只用 443，HTTP 代理就可用；用到其他端口，就把 HTTP 代理的提示改成更强的警告。
2. 切换出口（direct ↔ proxy、换代理）时现有连接被断开，QQ 能否自己重连，是否需要重新扫码或快速登录。
3. 槽位首次在断网状态（没有 `egress.conf`）下启动：派生镜像预装的插件能否正常加载，是否还会尝试访问 npm；拿到网络后，有缺失的插件 LLBot 是否会自动重试安装（`proxy-slot.md` §8.7）。
4. 已登录、带边车的槽位的实际内存，回填容量估算。
5. 用户实际用的 HTTP 代理与 redsocks 的认证是否兼容（`proxy-slot.md` §5.2：gost 的 HTTP 代理与 redsocks 组合认证失败，原因未查）。

## 环境

```bash
.venv/bin/pytest -q
.venv/bin/ruff check src tests migrations && .venv/bin/ruff format --check src tests migrations
.venv/bin/python -m note_cue.tools.mock_onebot_server --port 3101 --self-id 800000101 --tag a   # R 加参数后
python deploy/gen_slots.py --count 2 --output /tmp/compose.slots.yaml --manifest /tmp/slots.json
```

不要提交、不要推送，提交由协调者统一做。

## 已定事项

起草时与代码或实测冲突的 12 个问题，2026-12-21 由协调者裁定如下，正文已按此写。

1. **新槽位全部带边车**。X 的边车有显式 `mode=direct`，没配代理的用户也能直连，所有槽位结构统一，不需要「换槽位」流程。`gen_slots.py` 默认给每个槽位配边车（每个多 4.5–8.7 MiB，`proxy-slot.md` §5.8），`--no-egress` 只供测试；生产中 `has_egress` 为假的只有 0 号槽位。
2. **0 号槽位第二期不换镜像**，仍是原版 9.0.13 + `--plugin`。它在全新数据目录下会崩溃（V §0 第 3 条），也就是 owner 换服务器或丢了 `data/llbot` 时起不来；迁移办法写进第三期的部署文档。
3. **0 号槽位随人走**。0 号归初始 owner（`AppContext.operator_id`），owner 转让后仍归原 owner（降为 admin）。它的占用者被删除或注销时，只 `logout`、停实例、标 `disabled`，不删文件，由管理端槽位页提示人工处理。0 号永不回收。
4. **`gen_slots.py` 一律按设计生成**：派生镜像、`user: "1000:1000"`、不设 `ONEBOT_WS_TOKEN`、目录按编号命名（`data/llbot-slots/<编号>/`、`data/proxy-slots/<编号>/`）。X 的示例 compose 用的是原版镜像、root 运行、`slotN` 目录，不作为生成依据。边车防火墙按中继 uid 61080 区分流量，与 LLBot 的 uid 无关；换成派生镜像、uid 1000 后的行为在真实环境验收第 1、3、7 步确认。
5. **HTTP 代理只提示、不拒绝**。能否 CONNECT 到非 443 端口取决于代理方的端口白名单，默认多半只放 443。用户填 HTTP 代理时提示「QQ 连接可能连不上，建议用 SOCKS5」；第 3 层照写 `mode=proxy`，连不上就断网，不回落直连。QQ 实际用的端口列入「上线前需真号验证」第 1 条。
6. **带边车的槽位不写 `builtin:proxy`**，只有不带边车的槽位（生产中只有 0 号）写。第 3 层已经覆盖容器内全部 TCP，不为未验证的「代理套代理」留一条路径；直接按 `has_egress` 判断，不设开关常量。README 里「三层都写」的表述由 G 在阶段三同步更正。
7. **不活跃从最近登录看板（`app_user.last_login_at`）、QQ 最近在线、最近一次恢复三者中最晚的算起**（2026-12-22 由协调者改定，原来是任一项超过 N 天就暂停）。N 不为 0 时下限是会话最长有效期的两倍（`MIN_SLOT_IDLE_DAYS`，由 `SESSION_MAX_AGE_SECONDS` 推出，现在是 14 天），Web 表单与 Service 两处校验，不写死数字。
8. **禁用账号等同暂停**：停运行时、停实例、保留数据，同样受 M 天回收约束。重新启用后不自动恢复，由用户自己在 `/qq` 点「恢复」。
9. **LLBot 口令统一迁进 `qq_slot`**。迁移直接搬 0 号的四个 `app_setting` 键（密文同属系统级 `SecretBox`，不用解密）。`WebuiPasswordStore` 协议不变，实现换成 `SlotPasswordStore`，`LlbotClient` 的候选、被拒、锁定逻辑原样保留，口令文件路径按槽位配置。0 号与新槽位的差别只剩口令文件路径，以及页面上是否显示口令卡片。
10. **空闲槽位停掉实例**。回收校验通过后 `stop_instance`，空闲槽位只剩管理器（约 44 MiB，实测），分配时再启动。首次部署时新槽位的实例会先自己起来一次（镜像自带的 `autostart`），note-cue 同步清单后立即停掉并关掉 `autostart`。
11. **`gen_slots.py --count` 默认 10**。容量依据：30 个已提交 Token 的槽位约 4.6 GiB（V §11.5），另加边车（每个 4.5–8.7 MiB）、note-cue 与数据库；README 风险一节建议先放 5 到 10 人。
12. **QQ 私聊推送第二期仍只发给初始 owner**（环境变量开启），经 registry 找初始 owner（`operator_id`）的运行时发送。

以下三条由协调者于 2026-12-22 裁定（M2 提出）：

13. **槽位动作也守等级规则**。`reclaim`、`retry`、`clear_fault` 的占用者，以及 `assign` 的目标用户，必须是操作者本人或等级严格低于操作者，否则 403。没有占用者的槽位不受限。等级在 Service 层重新从库里读操作者与占用者后判断，不只靠路由。
14. **别人的实例日志只有 owner 能看**。日志里有 QQ 号、昵称、消息摘要，属于用户内容，而任何角色都只能看别人的账号元数据；owner 是部署者，本来就能接触文件。其他有 `slot.manage` 的角色只能看自己占用的槽位和无人占用的槽位，否则 403，页面上不显示入口。占用者被删后还没清理完的槽位（`user_id` 为空，但状态不是 `free` / `disabled`，或是 0 号）里仍是原占用者的内容，按「别人占用」处理。每次查看写审计 `slot.logs_view`（操作者、槽位、占用者），不记日志内容。
15. **清除异常的限制**。槽位不带边车而占用者仍配着代理时，`clear_fault` 拒绝，提示先让用户清除代理或换到带边车的槽位（否则 QQ 会经服务器 IP 直连，违反硬约束 23）。`manifest_missing` 不能手动清除，只由清单同步清掉。其余异常可以清。判断放在 Service 层。

## 接口登记

G 于 2026-12-22 填写。阶段二以本节为准；与上文冲突时以本节为准，偏离的理由见第 7 小节。

### 1. 过渡状态：哪些是骨架、归谁

骨架方法一律 `raise NotImplementedError`，签名、类型、docstring 已定；要改签名先找协调者。

| 文件 | 已实现 | 待实现 | 归属 |
|---|---|---|---|
| `service/slot_service.py` | `sync_manifest`、`wait_idle`、`aclose`；内部的 `_spawn(work, name)`（后台任务统一走它）与 `_mark_fault(session, slot, fault, now)`（标异常并写审计，不提交） | 其余全部方法 | L |
| `manager/llbot_client.py` | `LlbotGateway.call_root`、`call_instance`、`password_status`、`close`；`LlbotClient` 原有方法 | 网关：`list_instances`、`create_instance`、`start_instance`、`stop_instance`、`restart_instance`、`delete_instance`、`get_instance_logs`、`wait_instance_ready`；客户端：`find_plugin_id`、`enable_plugin`、`configure_onebot_ws`、`set_proxy` | L |
| `service/slot_egress_service.py` | 构造函数 | 全部方法 | E |
| `manager/egress_sidecar.py` | 数据类、`SidecarStatus.is_stale / is_ready` | 六个模块级函数 | E |
| `service/slot_admin_service.py` | 构造函数、`SlotAdminRow`、`SlotAdminOverview` | 全部方法 | M2 |
| `service/tenant_runtime.py` | 全部方法可用 | 监听任务崩溃后的处理、并发与停止的边界情况 | R |
| `scheduler.py` | 公告轮询已改走 `tenants.for_each_running` | 四个新任务、`for_each_active_user` 并发与时限 | R |
| `api/qq_routes.py`、`api/qq_device_routes.py` | 已改用 `TenantRuntimeDep` 与 0 号的 `SlotPasswordStore` | 去掉 `require_qq_access`（初始 owner 限制原样保留着）、槽位分支与新路由 | Q |

G **没有**做、留给各会话接线的：

- E：`UserSettingsService.add_proxy_listener` 还不存在，加好后在 `build_context` 里登记 `slot_egress`；`settings_routes` 仍直接调用 `http_clients.invalidate`，两处一起换。
- M2：`UserAdminService` / `AccountDataService` 的 `slot_hooks` 参数还不存在；`slots` 已在这两行之前构造，加参数后传 `slot_hooks=slots`。
- R：调度里还没有任何槽位任务。骨架会抛 `NotImplementedError`，L 完成之前登记进去只会产生错误日志。

### 2. `AppContext` 与启动

- `build_context(settings, completer=None, notifiers=None, llbot_http_client=None, *, operator_id=None, runtime_factory=None)`。
- 字段：`gateways`、`tenants`、`slots`、`slot_admin`、`slot_egress`；`ingest`、`sync`、`qq_login`、`qq_device`、`qq_password_login` 已删除。
- 关闭只需 `await context.close()`：`closers` 的顺序已是 `tenants.aclose` → `slots.aclose` → `gateways.aclose` → 其余。
- `main.load_slot_specs(settings) -> list[SlotSpec]`：0 号加清单；`SLOT_MANIFEST_PATH` 为空时只有 0 号，配了而读不到或不合法时抛 `ManifestError`，拒绝启动。

### 3. Manager 与 DAO

- `slot_manifest`：`SlotSpec`、`ManifestError`、`load_manifest(path, *, data_root, egress_root)`、`legacy_slot_spec(settings)`，同契约。比正文更严的校验：未知键、重复的编号或服务名、服务名 `llbot`、地址不带端口或带路径 / 查询串 / 账号，一律拒绝；`data_dir`、`egress_dir` 必须正好是 `<根>/<编号>`。
- `llbot_client` 的新异常都继承 `LlbotRequestError`（因此也是 `LlbotError`），带 `status_code` 与 `message`；`LlbotInstanceUnavailableError.phase`、`LlbotConfigConflictError.current_rev`。原有的 `except LlbotRequestError` 会接住它们，要分别处理时把具体的写在前面。
- `LlbotGateway.get_instance_logs(name) -> list[str]`：契约原来没有，`SlotAdminService.instance_logs` 需要。
- `WebuiPasswordFile(path, *, should_follow_symlinks=True)`：非 0 号槽位传 `False`，只读普通文件。
- `qq_slot_dao` 同契约，另有：
  - `list_runnable(s, user_id=None)`；`insert_legacy_slot(s, spec, user_id, now) -> bool`；`list_queue` 返回 `list[SlotQueueRow]`。
  - `claim_free` 直接置 `provisioning`，不接受 0 号与带异常的槽位，用户已有槽位时返回 `False`。
  - `transition` 的 `user_id` 是附加条件（占用者必须是他），不改占用者。
  - `reset_after_reclaim` 只在 `reclaiming` 时生效，清掉占用者与全部用户相关字段；WebUI 口令属于槽位，保留。
  - `next_requests` 跳过非 active 的账号，`queue_position` 仍把他们计入位置。

### 4. Service

- `SlotPasswordStore(session_factory, box, slot_id, fingerprint_secret)`；槽位不存在抛 `SlotNotFoundError`。取用一律经 `context.gateways.password_store(slot_id)`。
- `LlbotGatewayPool`：`for_slot`、`client_for`、`invalidate`、`aclose` 都是**协程**（要读库取地址）；`password_store(slot_id)` 不是。口令每次调用现取，改口令后不用 `invalidate`；`invalidate` 会一并丢掉内存里的锁定倒计时，不要用它绕过锁定。
- `SystemSettingsService.get_slot_policy() -> SlotPolicy(idle_days, reclaim_days)`、`set_slot_policy(idle_days, reclaim_days)`（越界抛 `InvalidInputError`）。
- `SlotEgressService.clear_for_slot(slot_id)`：契约原来没有，回收第 5 步（删 `egress.conf` 并确认边车断网）由 L 调用。
- `TenantRegistry.require` 抛的 `NoRuntimeError` 同时是 `ServiceError` 与 `OneBotConnectionError`，所以 QQ 私聊推送在没有运行时的时候按推送失败重试。槽位行里的 OneBot token 解不开时，`start` 抛 `RuntimeConfigError`；`start_all` 只记日志、继续下一个。
- 0 号槽位的地址、实例名、OneBot token 始终取环境变量，不取 `qq_slot` 行。

### 5. 路由

`qq_device_routes.TenantRuntimeDep`（`require_tenant_runtime`）给路由注入当前用户的 `TenantRuntime`；没有运行时，`GET` 返回 409 JSON，其余 303 到 `/qq`。它目前依赖 `require_qq_access`，Q 改成 `get_current_user` 即放开。

### 6. 测试夹具

```python
async def test_x(slot_env, make_slot_user):
    env = slot_env(2)                                   # 1、2 号空闲；has_egress=False 不带边车；onebot_ws_urls={1: "ws://127.0.0.1:端口"}
    context = await env.open_context(operator_id=None)  # 已同步清单、没启动运行时；再调一次等于重启进程
    user = await make_slot_user(context, 1, username="alice", start=True)   # 直接占槽位；onebot_token= 可指定
    env.llbot[1].requests                               # 假 LLBot：requests / failures / is_down / lock_now() / plain / instances
    env.sidecars[1].step()                              # 假边车：手动走一步，或 async with env.sidecars[1].run():
```

- 假 LLBot 可模拟：`failures[("POST", 路径)] = (状态码, 提示)`、`startup_not_ready_calls`、`token_survives_wipe`、`sign_in(uin)`。提交 Token 会在 `data_dir/plugin-data/` 写文件。
- 假边车可模拟：`is_responding = False`（卡住，`checked_at` 停更）、`proxy_state = SidecarState.PROXY_UNREACHABLE` 等。`proxy_unresolvable` 等断网状态报 `mode=none`（同 `proxy-slot.md` §3.2）。
- `tests.fakes_sidecar.StubSlotEgress`：`SlotEgressService` 的替身，只记 `calls`，设 `error` 可让写入失败；L 在 E 完成之前用它，不必等。
- `tests.fakes_llbot.bind_legacy_slot(context, user_id)`：自己 `build_context` 的测试用它绑定并启动 0 号。
- `web`：owner 占着 0 号且运行时在，但 LLBot **连不上**（`test_network_guard` 依赖这一点）；要能用的假 LLBot 用 `slot_env`。
- 自动生效的 `offline_onebot`：OneBot 地址不是放行过的本机端口时，客户端空转、不连接。连子进程前先 `allow_loopback_port(port)`。
- `session_factory` 建好的库带一行没有占用者的 0 号槽位。

### 7. 自行定夺的偏离

1. **`sync_manifest` 由 G 实现**：启动必须用它。库里没有 0 号行时补插并绑给初始 owner；行已存在就不再改绑。
2. **迁移绑定 0 号的规则**：`initial_owner_id` 有记录就用它，对应账号已不存在时槽位为 `disabled`、不转给当前 owner；没有这条记录（空库或从单用户版直接升级）时绑给当前 owner。
3. **`egress_sidecar.py` 由 G 建骨架**：`SlotEgressService` 的签名与假边车要用它的类型。
4. **`web` 夹具不接假网关**：理由见第 6 小节。
5. **新槽位的口令文件不跟随符号链接**：槽位容器能写自己的数据目录，跟随链接会把别的槽位的口令摘要发给它（硬约束 19）。

### 8. 已知问题（第一期就有，G 未改）

- **R**：进程收到 SIGTERM（`docker stop`）时，uvicorn 退出后重新触发该信号，进程随即结束，`context.close()` 不执行；收到 SIGINT 时 `context.close()` 被取消，同样没走完。实测两种情况都没有 `note-cue stopped` 日志。
- **R**：`websockets.connect` 默认读取系统代理。macOS 设了系统 SOCKS 代理而没有 `python-socks` 时抛 `ImportError`，监听任务退出且不重试，日志为 `onebot listener crashed`。OneBot 是内网地址，`manager/onebot_client.py` 应显式不走代理。

### 9. 出口与槽位锁（E2 于 2026-12-22 登记，协调者已同意）

- `LlbotGatewayPool.slot_lock(slot_id) -> asyncio.Lock`：每个槽位一把，**不可重入**。
  - `SlotService` 在分配、暂停、恢复、回收全程持有，并在持锁时调用 `SlotEgressService` 的 `write_for_slot`、`clear_for_slot`、`apply_builtin_proxy`；这三个内部不取锁。
  - `on_proxy_changed`、`retry_pending` 自己取锁，所以 `reconcile` 调 `retry_pending` 时不得持锁。
- `write_for_slot(slot_id, user_id)` 总是读最新的代理设置，成功后清掉 `is_proxy_sync_pending`。恢复暂停的槽位时同样要在 `start_instance` 之前调用；抛 `SidecarConfigError` 或 `TimeoutError` 就不启动、保持 `suspended`。
- `SlotEgressService.check_user_proxy(user_id)`：用户已保存的代理不能用于槽位时抛 `SidecarConfigError`，`str(e)` 可直接展示。开通与管理员手动分配之前调用。
- `SlotEgressService.view_for_user(user_id) -> SlotEgressView | None`、`describe_sidecar(status, now)`、`SIDECAR_STATE_HINTS`：边车状态的中文说明，设置页与 QQ 页共用。
- `UserSettingsService.update_proxy` 仍返回脱敏地址，不带「同步失败」标记；页面按 `SlotEgressView.is_sync_pending` 提示。用户有槽位或在排队而地址与边车不兼容时抛 `SidecarConfigError`。
- `get_egress_profile`：配了代理而密文解不开时抛 `InvalidProxyError`，不再当作没配代理。
- `egress.conf` 的可选键 `allow_private=1`：只在代理的主人是 owner（`is_trusted`）时写；格式以 `proxy-slot.md` §3 为准。

### 10. 阶段三新增（G 于 2026-12-22 登记）

- 迁移 head 是 `f4d2b8a7c130`（`qq_slot.resumed_at`）；`qq_slot_dao.set_resumed`；`upsert_from_spec(..., new_state=)`；`delete_unassigned` 只删 `free` / `disabled`。
- `SlotService`：`converge_instances()`、`start_background_converge()`、`start_background_sync()`、`on_owner_transferred(...)`；`reclaim(..., expected_user_id=...)`，占用者不符抛 `SlotOccupantChangedError`（`InvalidInputError` 的子类）；槽位锁被占用时 `resume` 抛 `SlotBusyError`；`SlotOperationError.is_egress_failure` 区分出口原因。
- `SlotEgressService`：`on_role_changed(user_id)`、`sync_saved()`，两者自己取槽位锁，调用方不得持锁。
- `LlbotGateway.set_instance_autostart(name, *, is_enabled)`；`egress_sidecar.read_config`；`slot_files.has_user_data(data_dir, *, data_root)`。
- `UserHttpClients.for_user` 的缓存按整份出口配置（含是否 owner）比较，身份变了就换客户端。
- 开通时 `request_slot` 抛的 `InvalidInputError`（代理与边车不兼容）由路由接住，页面显示原因并给出设置页入口。
- 边车的直连模式同样拦截受限网段（内网、其他容器、云元数据），只放行回包；边车只留 5 项能力，两类容器都加 `no-new-privileges`。见 `proxy-slot.md` §2.1、§6。
