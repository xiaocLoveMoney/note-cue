# 第二期安全审阅报告（R2）

- 审阅范围：`06a90ea..ea3c76e` 的改动。文件与行号都按 `ea3c76e`。
- 审阅方式：读代码，并在独立的 git worktree 里写临时 pytest 验证（假 LLBot、假边车、SQLite）。没有起真实容器，没有连真实 QQ。
- 结论：**高 0 条、中 3 条、低 8 条**。没有发现普通用户能直接读到或操作别人 QQ、消息的路径。三条中危都出在容器重启或槽位清单变更之后，库里的状态与容器的实际状态不一致。

「已验证」指临时用例跑通、断言的是问题现象本身（10 条全部通过）；「仅读代码判断」指没有运行验证。用例没有放进仓库，每条给出了复现步骤。

| 编号 | 严重程度 | 问题 | 依据 |
|---|---|---|---|
| M1 | 中 | 槽位失去边车后，QQ 会经服务器 IP 直连：已暂停的槽位一直没人停，已分配的最多要等约 10 分钟 | 已验证（假 LLBot） |
| M2 | 中 | 暂停与禁用不持久：容器一重启，被停掉的 QQ 重新上线，页面仍显示「已暂停」 | 已验证（假 LLBot） |
| M3 | 中 | 没清理干净的槽位从清单去掉再加回，会变成「空闲」并可再次分配 | 已验证 |
| L1 | 低 | owner 转让后，原 owner 的内网代理许可仍然有效 | 已验证 |
| L2 | 低 | 恢复槽位没有冷却，失败的请求会排队反复启停实例 | 已验证 |
| L3 | 低 | 管理员回收分配失败的槽位后，槽位立刻又分给同一个人 | 已验证 |
| L4 | 低 | 失去边车的槽位回收后，前一个人的代理口令仍留在磁盘上 | 已验证 |
| L5 | 低 | 暂停过程中跑一次 `reconcile`，已暂停的槽位会留下一个运行时 | 已验证 |
| L6 | 低 | 管理端槽位表单不带预期占用者，过期页面可能回收到新占用者的槽位 | 仅读代码判断 |
| L7 | 低 | 各槽位、应用、数据库在同一个容器网络里，直连模式不拦内网地址 | 仅读代码判断 |
| L8 | 低 | 宿主机或 dockerd 重启时，LLBot 可能先于边车防火墙启动 | 仅读代码判断 |

## 高

无。

## 中

### M1 槽位失去边车后，QQ 经服务器 IP 直连（已验证）

- 位置：`src/note_cue/service/slot_service.py:960-969`（`_reconcile_slot`）、`:995-1001`（`_stop_unprotected`）；`src/note_cue/scheduler.py:137`；`src/note_cue/consts/slot_consts.py:138`
- 违反硬约束 23（出口失败时不回落到直连）。
- 前提：占用者配了出口代理；部署者重新生成了不带边车的槽位配置并重建容器。
- 原因：
  1. `egress_removed` 异常只在 `state == ASSIGNED` 时才停实例。`SUSPENDED` 的槽位带这个异常时直接返回，永远不停。
  2. 启动时只打标记。第一次 `reconcile` 由 10 分钟的 `IntervalTrigger` 触发，这段时间 `ASSIGNED` 槽位的实例一直在跑。
  3. 实例的 `autostart` 始终为 true，重建容器后会自动运行（`llbot-instances.md` 第 267 行，实测）。
- 复现：
  1. 用户 A 占 1 号槽位（带边车）并配了代理，然后把槽位暂停。
  2. 清单里 1 号改为不带边车，重启应用，并把假实例置为运行（模拟 autostart）。
  3. 连跑 3 次 `reconcile`。结果：槽位是 `SUSPENDED` + `egress_removed`，实例仍在运行，没有发出任何 `stop` 请求。
  4. 槽位是 `ASSIGNED` 时，同步清单并执行 `tenants.start_all()` 后，同样没有 `stop` 请求，要等 `reconcile`。
- 影响：QQ 用服务器 IP 登录，用户配代理要避免的正是这件事。实例带着已保存的登录会话，不需要用户操作。
- 建议：
  1. `_reconcile_slot` 对所有带 `egress_removed` 且有占用者的状态都停实例。
  2. 清单同步后立即跑一次 `reconcile`，不等定时器。
  3. 停机时一并把 `autostart` 设为 false（见 M2）。前两项只能缩短直连时间，这一项才能让容器启动时就不联网。

### M2 暂停与禁用不持久，容器重启后 QQ 重新上线（已验证）

- 位置：`src/note_cue/service/slot_service.py:496-533`（`suspend`）、`:849-871`（`_clean`，以 `autostart=True` 重建实例）、`:960-983`（`_reconcile_slot` 不处理 `SUSPENDED`）
- 原因：暂停只调用 `stop_instance`，没有改 `autostart`；之后也没有任何任务核对已暂停槽位的实例是否真的停着。
- 复现：
  1. 用户 A 占 1 号槽位，管理员禁用该账号。槽位变成 `SUSPENDED`，实例停止，但 `autostart` 仍为 true。
  2. 把假实例置为运行（模拟宿主机重启、重新部署、看门狗重启容器），重启应用。
  3. 各跑 3 次 `reconcile` 和 `run_inactivity`。结果：实例仍在运行，应用没有向它发出任何请求。
- 影响：被禁用的账号和长期不活跃账号的 QQ 重新在线，LLBot 继续在本地收消息、落库；页面与管理端都显示「已暂停」。应用不会消费这些消息。
- 建议：
  1. 暂停时先设 `autostart=false` 再停；恢复成功后设回 true。接口已有：`PATCH /api/manager/instances/<name>`（`llbot-instances.md` 第 81 行）。
  2. 回收完成后的空闲槽位同样设为 false。
  3. `reconcile` 对 `SUSPENDED` 槽位查一次实例状态，在运行就停掉。

### M3 没清理干净的槽位从清单去掉再加回，变成空闲（已验证）

- 位置：`src/note_cue/dao/qq_slot_dao.py:211-219`（`delete_unassigned`）、`:156-177`（`upsert_from_spec`）；`src/note_cue/service/slot_admin_service.py:418-424`（`_can_view_logs`）；`src/note_cue/service/slot_service.py:1133-1150`（`_verify_fresh`）
- 违反不变式 21（只有清理并校验通过的槽位才能再分配）。
- 原因：`delete_unassigned` 把「没有占用者且带异常」当作可删，而 `reclaim_failed` 正是「数据还没清掉」。行删掉后，这个信息就没了；再加回清单时按新槽位插入为 `FREE`。
- 复现：
  1. 用户 A 在 1 号槽位登录过 QQ，之后账号被删除，回收时 LLBot 连不上，槽位为 `RECLAIMING` + `reclaim_failed`、`user_id` 为空。
  2. 清单去掉 1 号并同步，返回 `removed == (1,)`。
  3. 清单加回 1 号并同步。结果：状态为 `FREE`，数据目录里 `qq-session-*.json`、消息库、日志都还在。
- 影响：
  - 残留里有登录会话时，`_verify_fresh` 能拦下分配，不会把 A 的 QQ 直接交给下一个人。
  - 残留里只有消息库和日志时拦不住。另一条用例里，数据目录只放旧消息库和日志，新用户仍分配成功，旧文件留在新用户的槽位里。
  - 状态变成 `FREE` 后，普通 admin 能打开该槽位的日志页，其中可能有 A 的 QQ 号和消息摘要。正常情况下，清理完成前只有 owner 能看。
- 建议：
  1. `delete_unassigned` 只删状态为 `FREE` / `DISABLED` 的行；`RECLAIMING`、`PROVISIONING` 一律保留并标 `manifest_missing`。
  2. 新加入清单的槽位先检查数据目录。目录里有协议数据时插入为 `RECLAIMING`，不要直接 `FREE`。
  3. 分配前的校验增加「消息库目录为空」。

## 低

### L1 owner 转让后，原 owner 的内网代理许可仍有效（已验证）

- 位置：`src/note_cue/service/user_admin_service.py:599-637`（`transfer_owner`）、`src/note_cue/service/slot_egress_service.py:306-314`（`_desired_config`）、`src/note_cue/manager/egress.py:465-468`（`for_user` 的缓存判断）
- 复现：owner 占 1 号槽位并保存内网代理 `socks5://10.0.0.9:1080`，再把 owner 转让给别人。原 owner 已是 admin，跑过 `reconcile` 后，`egress.conf` 里仍有 `allow_private=1`，边车仍为 `active`；`UserHttpClients.for_user` 返回的还是转让前的客户端。
- 影响：降级后仍能经内网代理出网，直到改代理、恢复槽位或（HTTP 客户端）重启应用。转让是 owner 主动做的，对象也是曾经的 owner，所以定为低。
- 建议：转让后对双方调用 `on_proxy_changed` 并 `invalidate` 客户端；客户端缓存的比较条件加上 `is_trusted`。

### L2 恢复槽位没有冷却（已验证）

- 位置：`src/note_cue/api/qq_routes.py:284-295`。`slot_request_limiter` 只用在开通（`:270`）。
- 复现：槽位已暂停，实例启动后一直不就绪；同一用户并发发 4 个恢复请求，4 个都失败，实例被启动 4 次。
- 影响：请求在槽位锁上排队，每个都要等满就绪超时，期间管理员的暂停、回收也要排队。只影响该用户自己的槽位，但会占用连接并反复拉起 QQ 进程。
- 建议：恢复与开通共用按用户的冷却；槽位锁已被占用时直接返回「正在恢复」。

### L3 回收分配失败的槽位后，立刻又分给同一个人（已验证）

- 位置：`src/note_cue/service/slot_service.py:535-548`（`reclaim`）、`:335-346`（`cancel_request`）、`:847`（回收后处理队列）
- 复现：A 开通时重启实例失败，槽位为 `provision_failed`；B 随后排队。管理员回收该槽位，完成后槽位又归 A，B 继续等。A 有槽位期间调用取消，返回 False。
- 影响：某个用户的配置一直导致失败时，只有一个槽位的部署会反复卡在同一个人身上，管理员的回收不起作用。
- 建议：管理员回收时一并删除占用者的排队记录，或把它移到队尾。

### L4 失去边车的槽位回收后，代理口令仍在磁盘上（已验证）

- 位置：`src/note_cue/service/slot_egress_service.py:191-193`（`clear_for_slot`）：库里的 `egress_dir` 已被清单同步清空，直接跳过删除
- 复现：A 配了代理；清单改为不带边车；删除 A，回收完成，槽位为 `FREE`；清单恢复边车。`egress.conf` 仍是 A 的 `mode=proxy` 配置。
- 影响：删除账号后，代理地址与口令仍以明文留在服务器上。下次分配会先重写配置，所以新用户不会用到它。
- 建议：清单同步发现边车被去掉时，删除旧目录里的 `egress.conf`；槽位重新带上边车且没有占用者时，再删一次（没有配置文件就是断网）。

### L5 暂停过程中跑 `reconcile`，会留下运行时（已验证）

- 位置：`src/note_cue/service/slot_service.py:979-983`
- 复现：`suspend` 已停掉运行时、正等实例停止，此时库里还是 `ASSIGNED`；`reconcile` 看到没有运行时就重新启动。暂停完成后，槽位为 `SUSPENDED`，运行时仍在。
- 影响：暂停状态下 `/qq` 的写操作仍可用，后台不断重连。回收时会清掉，不会带给下一个人。账号被禁用时不受影响，因为 `reconcile` 对禁用账号不启动运行时。
- 建议：启动运行时之前先取槽位锁并重读状态；锁已被占用就跳过，与分配、回收两个分支的做法一致。

### L6 管理端槽位表单不带预期占用者（仅读代码判断）

- 位置：`src/note_cue/api/admin_routes.py:969-987`，`POST /admin/slots/{slot_id}/reclaim` 只按槽位编号操作
- 时序：管理员打开列表时 1 号归 A；A 注销，1 号回收后分给 B；管理员在旧页面点「回收」，清掉的是 B 的数据。等级校验仍按 B 重新做，回收也要求二次验证，所以不是越权，是误操作，但删除的数据无法恢复。
- 建议：表单带上 `expected_user_id`，服务层在事务里核对，不一致就提示刷新。

### L7 容器之间没有网络隔离（仅读代码判断）

- 位置：`deploy/gen_slots.py:125-133`（边车只接 `default` 网络）、`deploy/proxy-slot/proxy-slot.sh` 的直连链
- 说明：所有槽位、应用、PostgreSQL 都在 compose 默认网络。`mode=direct` 时边车放行全部出站，不拦内网目的地址；不带边车的槽位也一样。
- 影响：前提是某个槽位的 LLBot 或 QQ 进程被攻破。之后它能连到其他槽位的 3080 / 3001、数据库端口和云服务器的元数据地址。这些服务大多有口令；还没设管理口令的新槽位例外，WebUI 可被抢先设置口令。
- 建议：
  1. 每个槽位用独立网络，只与应用相连。
  2. 直连模式同样拒绝受限网段，只放行回包与内置 DNS。
  3. 顺带加固：两类容器加 `no-new-privileges`；边车 `cap_drop: ALL` 后只加回需要的能力。

### L8 宿主机重启时 LLBot 可能先于防火墙启动（仅读代码判断）

- 位置：`deploy/gen_slots.py:136-142`（`depends_on` + `service_healthy`）、`deploy/proxy-slot/proxy-slot.sh:165`（放行 `ESTABLISHED`）
- 说明：`depends_on` 的健康条件由 compose 执行；宿主机或 dockerd 重启时，容器由重启策略拉起，不等健康检查。边车网络命名空间建好、防火墙还没装好时，LLBot 有可能已经发出连接。这些连接没有直连标记，防火墙装好后会按 `ESTABLISHED` 继续放行。
- 没有验证：这个窗口在真实环境里是否够 QQ 建立连接。`proxy-slot.md` 没有覆盖宿主机重启场景。
- 建议：先实测一次 dockerd 重启。如果确有窗口，让 LLBot 镜像的入口脚本等防火墙就位后再启动，或装好规则后清空已有的连接跟踪记录。

## 查过、没有发现问题的部分

- **越权**：`/qq`、`/qq/device`、密码登录各路由都只按当前登录用户取槽位；0 号槽位的口令路由另有检查。
- **分配并发**：领取空闲槽位与状态迁移用条件更新；重复的后台任务在锁内重新核对状态。没有发现槽位锁重入造成的死锁。
- **文件删除**：路径必须在数据根目录下，逐级打开目录，不跟随符号链接。
- **`egress.conf` 内容**：代理地址经解析、主机名字符集检查和百分号编码，换行与多余的键写不进去；非 owner 保存或恢复时写不出 `allow_private`。
- **出口失败**：代理密文解不开、边车无响应、配置写失败时都报错或断网，没有回落到直连。例外只有 M1 与 L8。
- **`status.json`**：所在目录没有挂给 LLBot 容器，LLBot 改不了。
- **管理端**：每个动作都在服务层重查权限与等级；回收的二次验证有失败锁定；查看日志写审计，不记日志内容。
- **配额**：配额键不在用户可改的设置里。
- **调度**：按用户执行的任务有并发上限与时限，单个用户拖不住其他人。
- **部署工具**：看门狗的命令以列表参数执行，不经过 shell，服务名与槽位编号严格对应；清单字段逐项校验，服务名不能指到 0 号容器。
- **页面**：第二期模板没有关闭自动转义，`qq-slot.js` 不拼接 HTML。
- **第一期已修项**：看过的代码里没有发现被第二期带回来的问题。没有逐条重跑第一期的复现用例。

已知边界（不计入发现）：DNS 查询不经代理（`proxy-slot.md` 5.6）；部署脚本的 `--remove-orphans` 会删槽位容器（`docs/deploy.md` 7.2）。

## 没有审到的范围

- 真实容器与真实 QQ：M1、M2 依赖的「容器重启后自动运行」取自 `llbot-instances.md` 的实测记录，本次没有重测；iptables 规则、边车重启、看门狗都只读了代码。
- LLBot、QQ 客户端、redsocks 与第三方依赖的内部实现和已知漏洞。
- PostgreSQL 下的并发行为：验证只用了 SQLite。
- 迁移脚本在真实旧数据上的升级与回退；只读了代码。
- 管理端与设置页模板只检查了转义，没有在浏览器里测；CSS 没看。
- 测试代码本身的覆盖质量。
- `ea3c76e` 之后的提交（含与 main 的合并）。

## 处理结果

G 于 2026-12-22 处理，改动未提交，在 `d6f45f4` 之后的工作区。三条中危全部修复，并在真实 LLBot 与边车容器上各验证一遍；八条低危修了七条，L7 修了两部分、留一部分。

新测试放到修复前的代码上跑，35 条按预期失败。只有 `test_unsynced_proxy_keeps_the_instance_stopped`、`test_missing_runtime_is_still_restored` 两条在旧代码上也通过，它们是防止改过头的。没写文件名的测试都在 `tests/test_slot_convergence.py`。

| 编号 | 结果 | 做法 | 测试 |
|---|---|---|---|
| M1 | 已修，真实容器验证 | `slot_service.py`：`egress_removed` 在任何状态下都停实例；启动时立即核对一次，不等定时器；实例的 `autostart` 一律关掉。真实验证：先去掉边车重建 LLBot（应用还在用旧清单，最坏的顺序），实例没有起来过；重启应用后标异常，一轮核对后仍停着；装回边车并由管理员清除异常后，仍走代理 | `test_slot_without_its_sidecar_is_stopped_at_startup`、`test_reconcile_alone_stops_a_suspended_slot_without_sidecar`、`test_running_instance_never_starts_before_its_sidecar_is_checked` |
| M2 | 已修，真实容器验证 | 槽位实例只由 note-cue 启动：分配、暂停、回收都关 `autostart`；新增 `converge_instances`，启动时和之后每分钟核对，该停的停、该起的起。没有采用「恢复后设回 true」：那样容器重启后仍会先于核对上线。代价是正常槽位的容器重启后最多约 1 分钟才恢复（实测 31 秒） | `test_suspension_survives_a_container_restart`、`test_converge_stops_what_should_not_run`、`test_provision_and_reclaim_leave_autostart_off`、`test_converge_leaves_legacy_and_unreachable_slots` |
| M3 | 已修，真实容器验证 | `delete_unassigned` 只删 `free` / `disabled`；没回收完的去掉再加回仍是 `reclaiming`；新槽位的数据目录里有用户数据时插入为 `reclaiming`；分配前多查一次数据目录 | `test_uncleaned_slot_stays_uncleaned_across_the_manifest`、`test_new_slot_with_leftover_messages_is_cleaned_first`、`test_provisioning_refuses_leftover_messages`；`test_slot_files.py::test_user_data_is_detected_until_wiped` |
| L1 | 已修 | 转让提交后立即重写双方的 `egress.conf` 并丢弃旧客户端；`UserHttpClients` 的缓存比较整份出口配置，含是否 owner | `test_slot_egress.py`：`test_owner_transfer_rewrites_both_slots_at_once`、`test_former_owner_loses_the_private_proxy`、`test_layer_one_follows_the_role` |
| L2 | 已修 | 恢复与开通共用按用户的冷却；槽位锁被占用时直接提示正忙 | `test_concurrent_resumes_start_the_instance_once`；`test_qq_slot_pages.py::test_resume_shares_the_request_cooldown` |
| L3 | 已修 | 回收时删掉占用者的排队记录，要重新申请 | `test_reclaimed_failure_goes_to_the_next_in_line` |
| L4 | 已修 | 清单同步发现边车被去掉时删旧 `egress.conf`；槽位重新带上边车时先写配置再启动 | `test_proxy_config_is_removed_with_the_sidecar`、`test_occupied_slot_gaining_a_sidecar_gets_its_config` |
| L5 | 已修 | 启动运行时之前取槽位锁并重读状态，锁被占用就跳过 | `test_reconcile_during_suspend_leaves_no_runtime` |
| L6 | 已修，真实页面验证 | 回收表单带 `expected_user_id`，占用者不符时什么都不改，提示刷新 | `test_reclaim_checks_the_expected_occupant`；`test_admin_slots.py::test_stale_page_cannot_reclaim_the_next_occupant` |
| L7 建议 2、3 | 已修 | 直连模式拒绝主动连受限网段；两类容器加 `no-new-privileges`；边车去掉全部能力后只加回 5 项 | `deploy/proxy-slot/verify.sh`（223 passed，0 failed）；`test_gen_slots.py` |
| L7 建议 1 | **没有修** | 见下 | — |
| L8 | 已修（换了做法） | 没有改镜像入口。`autostart` 关掉后，LLBot 先于防火墙起来时只有管理器在运行，QQ 实例要等 note-cue 确认边车状态正常、重写配置之后才启动。真实验证：边车与 LLBot 同时重启后实例是停止的，就位后由 note-cue 启动并走代理。没有实测重启 dockerd 或宿主机（本机有其他在用的容器） | `test_running_instance_never_starts_before_its_sidecar_is_checked` |

**L7 建议 1（每个槽位独立网络）为什么没做**：应用要同时接入每个槽位的网络，增减槽位就得重建应用容器、中断所有人；Docker 默认地址池也只够约 30 个网络，几十个槽位要另行规划网段。这与「加槽位不影响现有用户」的部署方式冲突。现在的状态：

- 带边车的槽位（生产中除 0 号外全部）在直连、代理、断网三种模式下，都不能主动连其他容器、宿主机内网和云元数据。
- 剩下的缺口是没有边车的 0 号槽位，以及 `--no-egress` 的测试槽位。0 号属于 owner。
- 以后要做，可以分成两个固定网络：应用同时接入，槽位边车只接槽位网络，数据库只接应用网络。加槽位时不用重建应用，被攻破的 0 号槽位也连不到数据库。

涉及的契约条目已同步：`CONTRACT-P2.md` 的清单同步规则、「实例只由 note-cue 启动」、「暂停与恢复」、启动顺序、路由表与「接口登记」第 10 小节；`proxy-slot.md` §2.1、§3、§6；`llbot-instances.md` §11.2。
