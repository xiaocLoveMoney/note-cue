# 第四期开发契约：自带服务器节点与管理后台分离

本文是第四期各会话的共同依据，来源是 `PLAN-P4-self-hosted-nodes.md` 与用户 2026-12-22 的两次更正：**管理后台与事务前台是两个独立应用**；**更新由节点自己拉取，管理后台不连接节点**。`CONTRACT.md`（硬约束 1–17）与 `CONTRACT-P2.md`（硬约束 18–26）继续有效；27–37 属于第五期契约 `CONTRACT-P5.md`，本文从 38 编起。计划与本文冲突时以本文为准。

**本期分两段**，各自通过全量测试、单独提交：

- **第一段（代码已完成）**：共享代码拆分、管理后台骨架与账号、清单格式与签名校验库、事务前台的节点模式（槽位上限、托管槽位开关）。
- **第二段（代码已完成，2026-12-22；没有上过真实服务器，见 `Z5-phase4b-report.md`）**：节点更新程序、安装脚本、发布流水线、节点登记与心跳接口、接入向导、「系统更新」页、灰度、端到端演练。

用词：

| 名称 | 含义 |
|---|---|
| **事务前台** | 现在的 note-cue（包 `note_cue`）：看板、事务、日历、QQ 接入。跑在每台节点上，也跑在管理员自己运营的多用户实例上 |
| **hub** | 管理后台（包 `note_cue_hub`）：账号、服务器清单、推荐版本与灰度。没有任何事务页面 |
| **节点** | 用户自己的服务器，上面跑一套节点模式的事务前台 |
| **更新程序** | 节点上以 root 定时运行的 `note-cue-node`（包 `note_cue_node`） |
| **发布页** | 公开 GitHub 仓库的 Release 页面，发布包、清单、签名、安装脚本都在这里 |

## 起草时的现状（2026-12-22 逐条核对；G4 开工时以代码为准）

- 第二、三期已提交（`35fc2b5`），前台迁移 head 是 `f4d2b8a7c130`。**本期前台不加迁移**；hub 有自己的迁移链。
- `api/security.py`、`api/client_ip.py` 只为取 `get_context` 而导入 `api/deps.py`，后者导入 `app_context`，于是连带加载全部业务代码。`user_admin_service` 导入 `slot_service`；`system_settings_service` 导入 `user_settings_service`。账号表与业务表同在 `model/orm.py`。所以 hub 不能直接 import 它们，要先做「共享代码」一节的拆分。
- `deploy.sh` 的版本号是提交哈希（`TAG_PATTERN`），在服务器上从源码构建；部署失败会自动恢复数据库与旧版本，SQLite 与 PostgreSQL 都支持。没有「主动回滚」的命令，只有 `docs/deploy.md` 8.4 的手工步骤。
- `gen_slots.py`、`slot_watchdog.py` 要求宿主机有 Python 3.10 及以上；项目本身要求 3.12。
- 前台容器以 uid 1000 运行，只挂载 `data/` 与只读的 `config/`。
- **0 号槽位在全新的数据目录上起不来**（原版 9.0.13 会反复崩溃，`llbot-instances.md` §11），而迁移会把它绑给 owner。新节点都是全新目录，所以节点不能用 0 号槽位。
- 全新部署要求 `.env` 里有 `OWNER_USERNAME`、`OWNER_EMAIL`、`DASHBOARD_PASSWORD`，没有「首次打开网页建管理员」的页面。
- `audit_log` 有 `client_ip` 列，传入 `request` 时会记来源地址。
- 仓库公开，MIT 许可。`linyuchen/llbot:9.0.13` 有 amd64 与 arm64 两个版本。

## 查证依据

「实测」指 2026-12-22 在本机跑过。

| 结论 | 依据 |
|---|---|
| OpenSSH 签名（`ssh-keygen -Y sign / -Y verify`）从 **8.1** 起有 | [8.1 发布说明](https://www.openssh.com/txt/release-8.1)；用法与 allowed signers 格式见 [ssh-keygen(1)](https://man.openbsd.org/ssh-keygen)。实测（10.5）：原文正确返回 0；改了内容或命名空间不符返回 255 |
| 发布页文件有固定网址，不必调用 GitHub API | [GitHub 文档](https://docs.github.com/en/repositories/releasing-projects-on-github/linking-to-releases)：`/releases/latest/download/<文件名>`。实测 302 到 `/releases/download/<标签>/<文件名>`，再 302 到 `release-assets.githubusercontent.com`。后一个域名以前换过，跳转白名单要做成常量 |
| systemd 定时器能加随机延迟；路径单元能监视文件出现 | [systemd.timer](https://www.freedesktop.org/software/systemd/man/latest/systemd.timer.html) 的 `RandomizedDelaySec`；[systemd.path](https://www.freedesktop.org/software/systemd/man/latest/systemd.path.html) 的 `PathExists`（启用时文件已存在也会触发）。Z5 在带 systemd 的容器里实测过，都会触发 |
| 更新程序可以打成单个可执行文件，且构建可复现 | 实测：固定时间戳写 zip、前面加解释器行，两次构建逐字节相同，`python3 -I` 可直接执行 |
| 多架构镜像用 GitHub 的原生 arm64 机器构建 | `ubuntu-24.04-arm` 对公开仓库[已正式可用](https://github.blog/changelog/2025-08-07-arm64-hosted-runners-for-public-repositories-are-now-generally-available/)且免费。`docker/build-push-action` 支持按摘要推送并输出 `digest`，见 [Docker 文档](https://docs.docker.com/build/ci/github-actions/multi-platform/) |
| compose 覆盖文件能去掉 0 号容器 | 实测：`profiles: !override`、`depends_on.llbot.required: false`、`build: !reset null` 合并后，`llbot` 不在启用的服务里，`app` 用指定镜像 |
| hub 的表可以放在独立的 metadata，外键指向账号表 | 实测 SQLAlchemy + SQLite：`ForeignKey(AppUser.id)` 传列对象可以跨 metadata 建表、关联查询。PostgreSQL 由 G4 验证 |

**不确定的**：国内服务器访问 `github.com`、`ghcr.io` 的速度与可用性；GHCR 匿名拉取的限额；Docker 官方软件源在国内的可用性。

## 硬约束（第四期新增）

38. **两个应用互不混合。**
    - `note_cue` 不得 import `note_cue_hub`、`note_cue_node`；前台不出现管理别的服务器、发布、灰度的入口。唯一例外是「系统更新」页，它只管本机。
    - `note_cue_hub` 只能 import「共享代码」一节列出的 `note_cue` 模块与 `note_cue_release`；用子进程加载 hub 入口后检查 `sys.modules`，出现清单外的 `note_cue.*` 即失败。
    - 前台镜像里没有 `note_cue_hub`。
39. **hub 不连接节点，也不保管能登录或控制节点的凭据。** 只有节点向 hub 发起请求。hub 不能触发更新、回滚、重启，不能改节点的更新方式。
40. **hub 不存节点地址与业务数据。** 域名、IP、QQ 号、日志都不收。可以存的字段以「数据模型」为准；节点接口的审计与日志不记来源地址，频控用到的来源只留在内存。节点请求限长、严格按结构校验，错误只收错误码，不收文字。
41. **装什么由签名决定。** 先验清单签名，再解析清单；镜像按摘要引用，文件按清单里的校验值核对。有一项不符就拒绝，且不改动正在运行的版本。
42. **信任根不经过 hub。** 安装脚本从发布页下载，验签公钥内嵌在安装脚本里；hub 任何接口都不下发脚本、公钥、镜像前缀或下载地址。
43. **防降级。** 清单带只增不减的发布序号并一并签名；节点记录成功安装过的最高序号，小于等于它的一律拒绝。回滚之后这个记录不降低。
44. **防扣住新版本。** 节点直接查发布页的最新签名清单；有比 hub 推荐更新的版本超过 `WITHHELD_NOTICE_DAYS` 天，或同样长时间查不到发布页，就在本机页面提示。
45. **越权一律 404。** 用户侧按 `(user_id, public_id)` 查节点，查不到不区分原因。管理端动作在 Service 层重新读操作者角色，对别人的节点还要求等级严格高于节点主人。
46. **令牌只存摘要。** 安装令牌一次性、短时有效，用带条件的 UPDATE 消耗；节点令牌长期有效，可轮换、可吊销。两种都不进日志与审计。节点上的令牌文件只有 root 可读，前台容器读不到。
47. **吊销立即生效。** 吊销或禁用用户与撤下节点令牌在同一事务里完成，之后该令牌的请求一律 401；节点上的现有版本继续运行。
48. **前台容器不能直接指挥 root。** 前台与更新程序只经两个目录交换文件：状态目录对容器只读；请求目录容器可写，更新程序把其中内容当作不可信输入。请求只有「检查」「同意安装某序号」「改更新方式」三种，不能要求回滚、重启，也不能指定下载地址。
49. **同一节点同一时刻只有一个改动操作**，用本机文件锁。
50. **频控**：生成安装命令、注册、心跳、同意更新、`/setup` 都有上限，数值见「常量」。
51. **每个改变状态的动作写审计**：hub 的节点、发布动作写 hub 的审计；同意更新、切换更新方式写节点本地的审计。
52. **签名私钥只在 GitHub Actions 的密钥配置里**，由用户本人放入。本期任何人（含 Claude 会话）不得触发发布流水线，不得推送标签或镜像到真实仓库。
53. **hub 宕机不影响节点使用。** 拿不到推荐版本时现有版本照常运行，并可在本机直接安装发布页的最新版本。
54. **两种数据库都支持**：轻量部署用 SQLite，重型部署用 PostgreSQL，前台、节点、hub 都一样，只靠数据库地址切换。迁移与测试两边都要过。
55. **向导文案用大白话。** 页面上不出现「公钥」「私钥」「令牌」「签名」「摘要」「容器」「镜像」「心跳」，用测试扫描向导模板。

## 结构

```
GitHub Actions ─ 三个镜像（amd64、arm64）──────────▶ 镜像仓库
               └ 发布包 + 清单 + 签名 + 安装脚本 ──▶ 发布页
                                 ▲            ▲              ▲
              读清单、验签        │            │ 取清单与包    │ 按摘要拉镜像
hub（compose 项目 note-cue-hub）─┘            │              │
  caddy ─▶ hub 网页 ─▶ hub 数据库             │              │
      ▲                                       │              │
      │ HTTPS：上报状态，取回推荐版本          │              │
节点 ─┴─ 更新程序（root，systemd 定时器）──────┴──────────────┘
           │  状态目录（容器只读）  ▲ 请求目录（容器可写，内容不可信）
           ▼                       │
         deploy.sh ─▶ caddy + 事务前台（NODE_MODE=true）+ 最多 3 个 QQ 槽位
```

四个 Python 包同在一个仓库：

| 包 | 内容 | 依赖 | 谁带着它 |
|---|---|---|---|
| `note_cue` | 事务前台与共享的账号代码 | 现有依赖 | 前台镜像、hub 镜像 |
| `note_cue_hub` | 管理后台 | 现有依赖，**不新增第三方包** | hub 镜像 |
| `note_cue_release` | 清单格式、签名校验、从发布页下载 | 只用标准库，**兼容 Python 3.10** | hub 镜像、更新程序、发布工具 |
| `note_cue_node`（第二段） | 更新程序 | 只用标准库与 `note_cue_release`，兼容 3.10 | 打成单文件 `note-cue-node`，随发布包下发 |

`note_cue_release` 单独成包，是为了让 hub、节点、发布工具用同一份校验代码。Python 3.10 没有 `StrEnum`，`datetime.fromisoformat` 也不认 `Z` 结尾，写这两个包时要避开。

## 共享代码：hub 怎样复用第一期

原则：不复制；能直接 import 的直接 import；只在耦合处拆分，拆出后**原位置重新导出**，现有导入路径与行为不变。拆分全部由 G4 在动工之初完成，单独验收。

### 直接共享，不改动

`clock.py`、`strict_json.py`；`consts/` 下的 `auth_consts` `web_consts` `time_consts` `setting_consts` `notify_consts` `egress_consts`；`manager/` 下的 `secret_box` `password_hasher` `legacy_scrypt` `mailer` `egress`；`dao/` 下的 `database` `dialect` `errors` `migration`（`upgrade_to_head` 已支持传入别的 ini）；`service/errors.py`。

### 需要拆分后共享

| 现状 | 拆分（G4） |
|---|---|
| `model/orm.py` 混着账号表与业务表 | 新 `model/account_orm.py`：`Base`、共用列类型、`AppUser` `InviteCode` `AuthToken` `AuditLog` `AppSetting`。`orm.py` 从它导入并保留业务表。`user_dao` `invite_dao` `auth_token_dao` `audit_dao` `app_setting_dao` 及共享服务改为从 `account_orm` 导入 |
| `api/security.py`、`api/client_ip.py` 依赖 `AppContext` | 新 `api/web_context.py`：协议 `WebContext`（`settings: WebSettings`、`session_factory`）与 `get_web_context(request)`。两个文件只用它，不再导入 `api/deps` |
| `api/render.py` 渲染时取事务计数与外观 | 新 `api/web_common.py`：状态码、`CsrfField`、`redirect`、`render_page`。`render_page` 只负责调用 `request.app.state.page_renderer`；前台的渲染逻辑留在 `render.py` 并登记为 renderer |
| `api/app.py` 的安全头、异常处理、会话中间件 | 新 `api/web_app.py`：`configure_web_app(app, context, *, cookie_name, renderer, templates)`，两边都调用 |
| `auth_routes.py`、`account_routes.py` | 改为只用 `web_common`、`security` 与协议 `AccountContext`（`auth` `totp` `account_data` `system_settings` `audit`），hub 直接挂载这两个 router |
| `account_data_service.py` 导出业务数据 | `DeleteRequest`、`DeleteResult` 与协议 `AccountDataPort`（`export`、`delete_account`）移到新 `service/account_ports.py`。hub 自己实现一份 |
| `user_admin_service.py` 依赖槽位与系统设置 | 协议 `SlotLifecycleHooks` 改名 `AccountLifecycleHooks`、`SlotReleaseReason` 改名 `AccountReleaseReason`（取值不变），都移到 `account_ports.py`，旧名保留为别名。`get_slot_policy` / `update_slot_policy` 移到新 `service/slot_policy_admin_service.py` |
| `system_settings_service.py` 混着 SMTP、注册与槽位策略 | 新 `service/core_system_settings.py`：`CoreSystemSettingsService`（SMTP、注册开关、`_resolve`、`_save`）。前台的 `SystemSettingsService` 继承它并加槽位部分。`SecretUpdate` `SmtpSettingsUpdate` `StoredSettings` `SecretReentryRequiredError` `require_reentry` 移到新 `service/setting_values.py` |
| `config.py` 单一 `Settings` | 新 `config_base.py`：`WebSettings(BaseSettings)`，含数据库、会话密钥、来源地址、`PUBLIC_BASE_URL`、SMTP、owner 初始账号等字段与校验。`Settings` 继承它，字段名与环境变量名不变 |
| `bootstrap_service.py` 里 owner 初始化混着画像、群配置 | owner 占位值覆盖、初始口令、`initial_owner_id` 三步移到新 `service/owner_bootstrap.py` |
| `AuditService`、`audit_dao` 的动作参数类型是 `AuditAction` | 放宽为 `StrEnum`，存取都用字符串 |

`auth_service.py`、`totp_service.py`、`invite_service.py`、`audit_service.py`、`user_admin_service.py` 拆完后成为共享模块。

### hub 自己写

- **管理端路由与模板**：第一期 `admin_routes.py`（1000 多行）把槽位、配额、公告、用户管理写在一起，拆分的代价高于重写路由层。hub 自己写用户、邀请码、审计、系统设置的路由和模板，**业务规则全部调用共享服务**，不重写等级判断、二次验证与审计。
- **权限点与审计动作**：`HubPermission`、`HubAuditAction`，不写进第一期的枚举，前台因此看不到它们。
- **外壳与文案**：`base.html`（导航不同）、`auth/register.html`、`account.html`（原文案提到 QQ 与事务）。其余账号模板、`_icons.html`、`_macros.html`、ProtoKit 静态资源直接用前台的：模板加载器先找 hub 目录，再按**白名单**找前台模板。白名单外的名字报找不到。
- **不做**：公告、出口代理、个人 SMTP、配额。

hub 的会话 Cookie 名为 `note_cue_hub_session`：Cookie 不区分端口，与前台同名会互相覆盖。账号表里的 `calendar_token_hash` 在 hub 一直为空，保留它是为了让账号模型只有一份。

hub 镜像里会带有 `note_cue` 的代码（公开仓库，不含密钥），但进程不加载业务模块，由硬约束 38 的测试保证。

## 权限

普通用户管理自己的服务器**不设权限点**：第一期的规则是「普通用户没有任何权限点，自己的数据靠 `user_id` 条件保护」，本期照旧。

| 权限点（`HubPermission`） | 值 | staff | admin | owner | 理由 |
|---|---|:-:|:-:|:-:|---|
| 查看全部节点 | `node.view_all` | | ✓ | ✓ | staff 的职责只是管用户 |
| 吊销别人的节点 | `node.revoke` | | ✓ | ✓ | 与 `user.delete` 同级；只能对等级严格低于自己的人 |
| 查看发布与灰度进度 | `release.view` | | ✓ | ✓ | |
| 暂停推荐 | `release.pause` | | ✓ | ✓ | 只会让更新停下，出事时要有更多人能按 |
| 放行、恢复、撤回，改灰度参数 | `release.manage` | | | ✓ | 决定所有自动更新的服务器跑哪个版本，影响面与 `system.smtp` 同类 |

- 放行、恢复、撤回、吊销、删除节点都要二次验证（共享的 `verify_reauth`）。改灰度参数时，打开「新版本自动开始灰度」或缩短观察小时数也要：两者都等于提前放行；关闭或加长不要求。
- 前台与管理后台要二次验证的路由都经 `note_cue.api.security.run_with_reauth`（逐个处理、查锁定、记失败、成功清零），不自己写；同一个应用共用一份失败计数。
- 用户管理、邀请码、审计、系统设置沿用第一期权限点。
- 前台新增 `Permission.SYSTEM_UPDATE = "system.update"`（第二段），只给 owner：节点上的 owner 就是服务器的主人。非节点模式下「系统更新」页一律 404。

## 数据模型

### hub 数据库

独立的数据库（`HUB_DATABASE_URL`，默认 `sqlite+aiosqlite:///data/hub.db`，也可用 PostgreSQL）。迁移目录 `hub_migrations/`，配置 `alembic_hub.ini`，版本表名 `hub_alembic_version`。

账号表 `app_user` `invite_code` `auth_token` `audit_log` `app_setting` 用共享模型，结构与前台一致。hub 自己的表用独立的 `HubBase`，避免混进前台的 metadata（前台的迁移一致性测试会因此报错）。不建跨 metadata 的 `relationship`，先插用户再插节点时显式 `flush`。

三张表在第一段一次建好，第二段才有写入。

**`node`**

| 列 | 类型 | 说明 |
|---|---|---|
| `id` | Integer PK 自增 | 只在内部用 |
| `public_id` | String(32) | 随机十六进制，出现在网址里；`uq_node_public_id` |
| `user_id` | FK `app_user.id` CASCADE | 主人 |
| `name` | String(32) | 用户起的名字 |
| `token_hash` | String(64) 可空 | 节点令牌的 SHA-256；`uq_node_token_hash`；未注册或已吊销为空 |
| `arch` | String(16)，默认 `""` | |
| `version` | String(32)，默认 `""` | 空串表示还没装好 |
| `sequence` / `highest_sequence` | Integer，默认 0 | 当前版本的序号 / 成功装过的最高序号 |
| `update_policy` | String(16)，默认 `manual` | 节点上报，hub 只显示 |
| `is_healthy` | Boolean，默认假 | |
| `slots_used` / `slots_total` | Integer 可空 | 只有数量 |
| `last_update_sequence` | Integer 可空 | 最近一次更新的目标序号 |
| `last_update_result` / `last_update_error` | String(16) / String(32)，默认 `""` | `UpdateResult` / `UpdateErrorCode` |
| `last_update_at` | BigInteger 可空 | |
| `offered_sequence` / `offered_at` | Integer / BigInteger 可空 | 灰度用：最近一次把哪个版本推荐给它 |
| `registered_at` / `last_seen_at` / `revoked_at` | BigInteger 可空 | |
| `gmt_create` / `gmt_modified` | BigInteger | |

索引 `(user_id, id)`、`(last_seen_at)`。

**`node_install_token`**：`id` PK；`node_id` FK CASCADE；`token_hash` String(64) 唯一；`expires_at`；`used_at` 可空；`gmt_create`。索引 `(node_id, id)`。

**`release`**：`sequence` Integer PK（不自增）；`version` String(32) 唯一；`min_sequence` Integer；`security_sequence` Integer；`install_sha256` String(64)；`notes` Text；`state` String(16)（`ReleaseState`）；`created_at`；`canary_started_at`、`rollout_started_at` 可空；`pause_reason` String(32) 默认 `""`；`gmt_create` / `gmt_modified`。

### 迁移

- `hub_migrations/versions/<rev>_hub_initial.py` 一次建好以上全部表。账号表的建表语句照当前 `account_orm.py` 写全，不调用前台的迁移脚本；插入 owner 占位行，做法同 `c5e8a1d4f7b2`。可升可降，两种数据库都要过。
- 用测试比对 hub 迁移结果与 `account_orm` + `HubBase` 的 metadata。以后改账号表要同时写两条迁移，漏了由这条测试发现。

## 常量、枚举与设置

`note_cue_release/consts.py`（第一段，R4）：

```python
MANIFEST_FORMAT = 1
SIGNATURE_NAMESPACE = "release@note-cue"; SIGNER_IDENTITY = "note-cue-release"
IMAGE_NAMES = ("note-cue", "llbot-slot", "proxy-slot", "caddy", "postgres"); ARCHITECTURES = ("amd64", "arm64")
FILE_NAMES = ("bundle.tar.gz", "install.sh")
MAX_MANIFEST_BYTES = 65536; MAX_SIGNATURE_BYTES = 4096; MAX_NOTES_LENGTH = 2000
MAX_BUNDLE_BYTES = 8 * 1024 * 1024; MAX_INSTALL_SCRIPT_BYTES = 512 * 1024
VERIFY_TIMEOUT_SECONDS = 10; DOWNLOAD_TIMEOUT_SECONDS = 60   # 从连接到读完正文的总时限
MAX_REDIRECTS = 3
REDIRECT_HOSTS = ("github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com")
```

`note_cue_hub/consts/node_consts.py`（第一段，G4）：

```python
class UpdatePolicy(StrEnum):   AUTO="auto" MANUAL="manual"
class UpdateResult(StrEnum):   SUCCEEDED="succeeded" FAILED="failed" ROLLED_BACK="rolled_back"
                               # failed：没改动任何东西就停下；rolled_back：改动后失败，已自动恢复
class UpdateErrorCode(StrEnum):
    SIGNATURE_INVALID MANIFEST_INVALID BUNDLE_INVALID DOWNGRADE_REFUSED VERSION_TOO_OLD ARCH_UNSUPPORTED
    DOWNLOAD_FAILED PULL_FAILED DISK_FULL BACKUP_FAILED MIGRATE_FAILED START_FAILED HEALTH_FAILED
    RESTORE_FAILED INTERRUPTED INTERNAL
MAX_NODES_PER_USER = 3; MAX_NODE_NAME_LENGTH = 32
NODE_TOKEN_BYTES = 32; INSTALL_TOKEN_TTL_MINUTES = 30
INSTALL_COMMAND_MAX_PER_HOUR = 10      # 每用户
REGISTER_MAX_PER_HOUR = 20             # 每来源
HEARTBEAT_MAX_PER_HOUR = 30            # 每令牌；正常约 6 次
INVALID_TOKEN_MAX_PER_HOUR = 60        # 每来源，挡猜测
HEARTBEAT_MAX_PER_SOURCE_PER_HOUR = 3600  # 每来源的总次数，查库之前就挡下；远高于同一出口下几十台正常节点
NODE_REQUEST_MAX_BYTES = 4096
NODE_STALE_MINUTES = 60                # 超过就显示「很久没有消息」
```

`note_cue_hub/consts/release_consts.py`（第一段，G4）：

```python
class ReleaseState(StrEnum):   AVAILABLE CANARY ROLLING PAUSED COMPLETED WITHDRAWN SUPERSEDED
class PauseReason(StrEnum):    MANUAL CANARY_FAILED ROLLOUT_FAILED
RELEASE_SYNC_MINUTES = 30; ROLLOUT_TICK_MINUTES = 1
ROLLOUT_CONCURRENCY = 3; ROLLOUT_MAX_FAILED_USERS = 3; OFFER_TIMEOUT_MINUTES = 120
```

`note_cue_node/consts.py`（第二段，N4）：

```python
CHECK_INTERVAL_MINUTES = 10; CHECK_JITTER_MINUTES = 3      # 写进 systemd 单元，用测试核对一致
LATEST_CHECK_HOURS = 24; WITHHELD_NOTICE_DAYS = 14
FORCED_CHECK_MINUTES = 5                                   # 网页「立即检查」触发的查询，两次至少间隔这么久
HISTORY_KEEP = 20; MIN_FREE_DISK_GB = 10
```

hub 的系统设置（`app_setting`，枚举 `HubSettingKey`，权限 `release.manage`；第二段才有页面）：

| 键 | 默认 | 说明 |
|---|---|---|
| `is_rollout_enabled` 新版本自动开始灰度 | 关 | 关闭时由 owner 逐个版本放行。流水线没验证过之前不应自动推荐 |
| `canary_hours` 灰度观察小时数 | 24 | 1–336 |

前台新增：

| 项 | 段 | 位置 | 默认 | 说明 |
|---|:-:|---|---|---|
| `HOSTED_SLOTS_ENABLED` | 一 | `SystemSettingKey` / `app_setting` | 关 | 「允许用户申请托管槽位」，在 `/admin/system` 改，权限 `system.settings` |
| `NODE_MODE` | 一 | `Settings.node_mode` | `false` | 节点模式；第二段 `deploy.sh` 也读它 |
| `NODE_SLOT_LIMIT = 3` | 一 | `consts/slot_consts.py` | | 节点模式的槽位上限 |
| `SETUP_CODE_HASH` | 二 | `Settings.setup_code_hash` | 空 | 首次建管理员用的开通码的 SHA-256 |

hub 的环境变量（写在 `.env.hub`）：`SESSION_SECRET`、`PUBLIC_BASE_URL`、`OWNER_*`、`DASHBOARD_PASSWORD`、`SMTP_*`、`CLIENT_IP_HEADER`、`TRUSTED_PROXY_CIDRS`、`WEB_*` 含义同第一期；新增 `HUB_DATABASE_URL`，第二段再加 `RELEASE_BASE_URL`（默认 `https://github.com/xiaocLoveMoney/note-cue/releases`）。

## 发布物

### 清单 `manifest.json`

UTF-8 JSON，不超过 `MAX_MANIFEST_BYTES`，未知键、重复键一律拒绝；以后加字段就升 `format`。

```json
{
  "format": 1,
  "version": "v1.4.0",
  "sequence": 12,
  "min_sequence": 5,
  "security_sequence": 11,
  "commit": "<40 位小写十六进制>",
  "created_at": "2027-01-10T08:00:00Z",
  "images": {
    "note-cue":   {"amd64": "sha256:<64 位>", "arm64": "sha256:<64 位>"},
    "llbot-slot": {"amd64": "…", "arm64": "…"},
    "proxy-slot": {"amd64": "…", "arm64": "…"},
    "caddy":      {"amd64": "…", "arm64": "…"},
    "postgres":   {"amd64": "…", "arm64": "…"}
  },
  "files": {
    "bundle.tar.gz": {"sha256": "<64 位>", "size": 123456},
    "install.sh":    {"sha256": "<64 位>", "size": 23456}
  },
  "notes": "给用户看的更新说明，纯文本"
}
```

- `version` 匹配 `^v(0|[1-9][0-9]{0,3})\.(0|[1-9][0-9]{0,3})\.(0|[1-9][0-9]{0,3})$`，**只用于显示**；一切新旧比较都用 `sequence`（1 到 10^6）。
- `min_sequence` 是最低可升级版本的序号，0 表示不限，必须小于 `sequence`。
- `security_sequence` 是到这一版为止最近一次安全更新的序号，0 表示没有。节点的 `sequence` 小于它，就显示「包含安全更新」。不用简单的真假标记，是因为用户可能一次跨过好几版，而安全更新在中间那版。
- 镜像名固定五个，**不带仓库前缀**；节点拼成 `<前缀>/<名>@<本机架构的摘要>`。前缀可配置，默认 `ghcr.io/xiaoclovemoney`；换镜像站不影响安全。
- `caddy`、`postgres` 不是构建的，是把 compose 文件里固定摘要的官方镜像复制到同一仓库，因为国内服务器通常访问不了 Docker Hub。

### 签名

- 签：`ssh-keygen -Y sign -f <私钥> -n release@note-cue manifest.json` → `manifest.json.sig`。
- 验：`ssh-keygen -Y verify -f <allowed_signers> -I note-cue-release -n release@note-cue -s manifest.json.sig < manifest.json`，退出码 0 才算通过。用列表参数调用，不经 shell。
- `deploy/node/allowed_signers` 每行：`note-cue-release namespaces="release@note-cue" ssh-ed25519 <base64>`。换签名密钥时先发一个用旧密钥签、文件里带两行的版本，再发用新密钥签的版本。

### 发布页上的文件

`manifest.json`、`manifest.json.sig`、`bundle.tar.gz`、`install.sh`、`allowed_signers`（供人工核对）。取用网址：`<RELEASE_BASE_URL>/download/<版本>/<文件>` 与 `<RELEASE_BASE_URL>/latest/download/<文件>`。

`bundle.tar.gz` 只有普通文件与目录：`compose.yaml`、`deploy/`、单文件的 `note-cue-node`、`allowed_signers`。不含源码与密钥。打包可复现。解包逐个成员检查，拒绝绝对路径、`..`、链接、设备文件，解压后不超过 64 MiB、500 个成员；不依赖 `tarfile` 的 `filter` 参数，3.10 的早期小版本没有它。

### 流水线 `.github/workflows/release.yml`（第二段）

- **只有 `workflow_dispatch`**，输入版本号、`min_sequence`、是否安全更新；`concurrency` 保证同时只有一个。
- 任务：`check`（在 `main` 上、CI 已通过、标签不存在；取上一版清单并验签，新序号 = 上一版 + 1，第一版为 1）→ `build`（三个镜像 × `ubuntu-24.04` / `ubuntu-24.04-arm`，按摘要推送，`provenance: false`）→ `mirror`（复制 caddy、postgres）→ `sign`（环境 `release`，要求人工批准；只有它能读 `RELEASE_SIGNING_KEY`；签完用仓库里的 `allowed_signers` 验一遍）→ `publish`。
- 上一版清单取不到时失败，不能当作第一版；第一版要显式勾选。
- 每个任务单独声明最小 `permissions`；第三方 action 固定到提交哈希；输入经环境变量传给脚本，不拼进 `run`。
- 撤回有问题的版本时，除了在 hub 点撤回，还要在发布页把它标成预发布，这样 `latest` 不再指向它。

放在第二段的理由：它要打包更新程序与安装脚本，第一段还没有这两样。

## 事务前台：节点模式与托管开关（第一段）

`NODE_MODE=true` 时：

- **每台最多 3 个槽位**，这是部署层面的上限，不管槽位归谁，三处校验：`gen_slots.py --node` 拒绝大于 3；启动时清单超过 3 个槽位抛 `ManifestError`；`SlotService` 占用槽位时在同一事务里再数一次。管理员自己的多用户实例不受限。
- **不用 0 号槽位**：`sync_manifest` 把 0 号行解绑（`user_id` 置空、`state=disabled`），不连它、不建运行时。owner 从 1–3 号开通。
- **槽位归属**：节点上的 3 个 QQ 都属于服务器主人这一个账号，每台服务器一个 LLBot Auth Token，由用户自己填、三个容器共用。「一个账号多个槽位」的数据模型改动与 Auth Token 的填写由 `CONTRACT-P2-multi-qq.md` 负责，**本契约不设计，第一段也不包含**；它落地之前，一个账号仍只能占一个槽位。
- **数据库**：轻量（SQLite，默认）与重型（PostgreSQL）都可用，不加限制。
- **忽略托管开关**：那个开关管的是管理员替别人托管，节点是用户自己的服务器。

`hosted_slots_enabled` 关闭且不是节点模式时：`request_slot` 抛 `HostedSlotsClosedError`，`/qq` 显示「这个站点暂不提供 QQ 托管」；`process_queue` 不分配，已排队的保留；`resume`、回收、0 号槽位、已分配的槽位、管理员在槽位页手动分配都不受影响。升级后默认是关，现有用户不掉线。

## 节点侧（第二段）

### 支持范围

Ubuntu 22.04、24.04 与 Debian 12、13，amd64 与 arm64，要求 systemd；其他系统由脚本用一句话说明并退出。磁盘剩余 10 GB、内存 1.8 GB（轻量）是估计值，演练时校准；重型部署的内存要求也在演练时定。

### 文件

| 路径 | 权限 | 内容 |
|---|---|---|
| `/usr/local/sbin/note-cue-node` | root 0755 | 更新程序，单文件，解释器行 `#!/usr/bin/env -S python3 -I` |
| `/etc/note-cue-node/config.json` | root 0600 | hub 地址、节点令牌、镜像前缀、发布页地址 |
| `/etc/note-cue-node/allowed_signers` | root 0644 | 验签公钥 |
| `/etc/systemd/system/note-cue-node.{service,timer,path}` | root 0644 | 定时检查；`path` 用 `PathExists` 监视请求文件 |
| `/etc/systemd/system/note-cue-slot-watchdog.{service,timer}` | root 0644 | QQ 断网检查；有没做完的操作时暂停 |
| `/var/lib/note-cue-node/state.json`、`lock` | root 0600 | 当前与最高序号、更新方式、进行中的步骤、最近 `HISTORY_KEEP` 次更新 |
| `/var/lib/note-cue-node/public/` | root 0755 | 状态目录，挂到容器 `/app/node/public`，只读 |
| `/var/lib/note-cue-node/requests/` | uid 1000，0700 | 请求目录，挂到容器 `/app/node/requests` |
| `/var/log/note-cue-node/` | root 0700 | 更新日志，只留在本机 |
| `/opt/note-cue/` | 部署目录 | 与现在的 `~/note-cue` 结构相同 |

挂目录而不是单个文件：文件用原子替换更新，只挂文件时容器会一直看着旧的那份。

### 命令行

都要 root，只供本机使用：

| 命令 | 作用 |
|---|---|
| `note-cue-node run` | 定时器与路径单元调用：处理请求、向 hub 上报、按需更新 |
| `note-cue-node check` | 立即检查，打印结果 |
| `note-cue-node update [--latest]` | 安装 hub 推荐的版本；`--latest` 改为发布页最新版本，用于 hub 长期不可用 |
| `note-cue-node rollback` | 回到上一个版本；先说明「更新之后产生的数据会丢失，且之后不能再装回这个版本，只能等更新的版本」，要求输入版本号确认 |
| `note-cue-node restart` | 重启前台 |
| `note-cue-node setup` | 继续没走完的安装：填域名、装前台、显示开通码 |
| `note-cue-node enroll <hub 地址>` | 重新登记，从标准输入读安装令牌 |
| `note-cue-node setup-code` | 重置开通码 |
| `note-cue-node doctor` | 本机自检 |

退出码：0 成功，64 用法错误，75 正忙，1 其他失败。

### `run` 的步骤

1. 取锁，拿不到就退出，等下一次。
2. 若 `state.json` 显示上次更新中断，先恢复（见下）。
3. 读请求文件：用目录描述符加 `O_NOFOLLOW` 打开，必须是普通文件且不超过 1 KB；严格解析；**无论是否合法都删除**，否则 `PathExists` 会反复触发。
4. 向 hub 上报并取回推荐版本。hub 不可用或返回 401 时记下原因，继续后面的步骤。
5. 每 `LATEST_CHECK_HOURS` 小时查一次发布页最新清单，验签通过才采信；用户点了「立即检查」就马上查，两次至少间隔 `FORCED_CHECK_MINUTES` 分钟。
6. 有可装的版本，且更新方式为 `auto` 或用户已同意**这个序号**，执行更新。
7. 写状态文件；更新结束后立即再上报一次。

### 更新的步骤

1. 取清单与签名 → 验签 → 解析 → 核对版本与序号同推荐的一致。
2. 防降级：`sequence` 必须大于 `highest_sequence`；`min_sequence` 不得大于当前 `sequence`；本机架构有镜像；磁盘够。
3. 下载发布包，核对大小与校验值，解到 `releases/<提交哈希>/`。
4. 运行 `deploy.sh --node <提交哈希>`：按摘要拉镜像、备份、迁移、切换、健康检查，失败自动恢复。
5. 成功后更新 `sequence` 与 `highest_sequence`，再替换更新程序自己：新文件先以 `--self-test` 运行通过，才原子替换，旧文件留作 `note-cue-node.previous`。
6. 第 4 步之前失败算 `failed`，自动方式下次会重试；第 4 步开始改动之后失败算 `rolled_back`，**同一序号不再自动重试**，等用户点「重试」或下一个版本。

中断恢复：`state.json` 在每一步之前落盘。断电或被杀之后，下次运行要么确认新版本健康并补完记录，要么恢复到旧版本，不能停在中间；记 `INTERRUPTED`。

### `deploy.sh` 的节点分支

- 新选项 `--node`；没有它时行为与现在相同，现有测试不改断言。
- 用 `deploy/compose.node.yaml` 代替 `compose.deploy.yaml`：`llbot` 用 `profiles: !override ["legacy-slot"]`；`app` 设 `build: !reset null`、`depends_on.llbot.required: false`、`NODE_MODE: "true"`，并挂上面两个目录；Caddy 与 PostgreSQL 的镜像取自清单。要求的 Docker Compose 最低版本由 N4 按当前文档核实，安装脚本检查。
- `build_images` 换成 `pull_images`：按摘要拉取，再打上本地标签；其余步骤共用。槽位镜像摘要没变时不改标签，QQ 不掉线。
- 新选项 `--rollback`：回到上一次成功部署前的版本；那次部署做过迁移就恢复对应备份。没有记录或备份已被清理时失败，不改动任何东西。复用现有的 `restore_database`。
- 节点模式下 `deploy.sh` 与 `db_guard.py` 改为要求 `SETUP_CODE_HASH`，不再要求 `OWNER_*` 与 `DASHBOARD_PASSWORD`。

### 安装脚本

hub 页面给出的命令（版本取当前推荐给新节点的那一版）：

```
curl -fsSL https://github.com/<仓库>/releases/download/<版本>/install.sh -o note-cue-install.sh \
  && echo "<校验值>  note-cue-install.sh" | sha256sum -c - \
  && sudo bash note-cue-install.sh https://<hub>
```

安装令牌**不写在命令里**，页面另给一个「安装码」，脚本提示时粘贴：写在命令行会留在 shell 历史和进程列表里。

脚本由构建工具从 `deploy/node/install.template.sh` 生成，内嵌版本、序号与 `allowed_signers`。步骤都可重复执行，每步打印「完成」或「失败：原因。下一步：……」：

1. 检查系统、架构、磁盘、内存、80 与 443 端口、systemd。
2. 缺什么装什么：`curl`、`python3`、OpenSSH 客户端（验签用）、Docker 与 compose 插件。
3. 取同一版本的清单、签名、发布包，验签、核对序号，装好更新程序与 systemd 单元。
4. 询问用轻量还是重型数据库，直接回车为轻量（「5 个人以内、内存 2 GB 选轻量」一类说明，数字随演练校准）。生成 `.env`（0600）：随机的 `SESSION_SECRET`，重型再加随机的数据库口令与 `DEPLOY_PG=true`。已有的 `.env` 不覆盖。
5. 向 hub 登记，换取节点令牌，立即上报一次。
6. 询问域名，显示要添加的解析记录，等解析生效，然后部署本版本；Caddy 自动申请证书。
7. 显示网址与**开通码**，再上报一次。

中途断开时，第 5 步之前重跑同一条命令，之后运行 `sudo note-cue-node setup`。登记响应丢失、令牌已用掉时，提示回网页重新生成安装码。

### 首次建管理员 `/setup`

只在 `NODE_MODE=true`、`SETUP_CODE_HASH` 非空、owner 还没有口令时可用，其余情况 404。填开通码、用户名、邮箱、口令；按来源频控，猜错 5 次锁 15 分钟。用一个带条件的 UPDATE 写入，页面随即失效。之后按第一期规则要求开启二步验证。没有开通码的话，谁先打开网址谁就成了管理员。

### 「系统更新」页 `/admin/update`

仅节点模式、仅 owner。读状态目录里的 `status.json`，写请求目录里的 `request.json`（先写临时文件再改名）。

| 展示 | 操作 |
|---|---|
| 当前版本、上次检查时间、上次更新结果与原因 | 「立即检查」 |
| 可用版本、更新说明（按纯文本转义）、「包含安全更新」标记 | 「同意更新」，二次验证 |
| 更新方式，默认手动 | 切换，改成自动要二次验证 |
| 正在更新时的步骤 | 无；更新中页面会短暂打不开，提前说明 |
| 上次更新失败且没能恢复 | 不显示安装表单；说明 QQ 断网不会自动重连，请运行 `doctor` |
| 提示：`有新版本 vX 已发布 N 天，但管理后台一直没有推荐`；`已经 N 天查不到新版本`；`管理后台不再认识这台服务器` | 说明在服务器上运行哪条命令 |
| 回滚与重启的命令 | 只显示命令，不提供按钮 |

状态文件超过 1 小时没更新时，提示「更新程序没有在运行」。文件缺失、超长、格式不对时显示同样的提示，不报 500。

## 主要流程（第二段）

### 登记、轮换、吊销

1. 用户点「生成安装命令」：生成安装令牌；同一节点以前没用过的作废。
2. 节点注册：一个事务里消耗令牌、写新的 `token_hash`（旧令牌随之失效）、`registered_at`，清空 `revoked_at`。
3. **轮换** = 重新生成安装码，在节点运行 `note-cue-node enroll`。新令牌登记成功后旧的才失效，中途放弃不影响现状。不做「由 hub 在响应里换发新令牌」：令牌若已泄露，拿着它的人会先换到新的。
4. **吊销**：`token_hash` 置空、写 `revoked_at`。禁用用户时由 `HubAccountHooks` 在同一事务里吊销其全部节点；删除用户与注销账号级联删除。重新启用用户后节点保持吊销，重新登记即可。

### 推荐哪个版本

`recommend(node, releases)` 是纯函数：在允许推荐给它的版本里，取序号最大且满足 `sequence > node.highest_sequence`、`min_sequence <= node.sequence` 的一个，没有就返回空。版本太旧的节点因此会先被推荐到中间版本，再到最新。

- `manual` 节点：`ROLLING`、`COMPLETED` 的版本都推荐。
- `auto` 节点：`COMPLETED` 的都推荐；`CANARY` 只给灰度节点；`ROLLING` 按批给。
- 新节点的安装命令用最近一个 `COMPLETED` 版本；没有时显示「还没有准备好可安装的版本，请联系管理员」。

### 灰度

**灰度只作用于 `auto` 节点。** `manual` 节点装不装、何时装由主人决定，不计入进度，但它们上报的失败计入失败数。

```
AVAILABLE ─自动灰度开着─▶ CANARY ─观察期满、无失败─▶ ROLLING ─auto 节点都有结果─▶ COMPLETED
    │                       │失败                      │失败涉及 3 个用户
    │owner 放行             ▼                          ▼
    └──────────────▶ ROLLING ◀──owner 恢复── PAUSED ◀──admin 暂停
任何未完成的状态 ─owner 撤回─▶ WITHDRAWN；COMPLETED 也能撤回；更新的版本进入 CANARY / ROLLING 时，较旧的未完成版本转 SUPERSEDED
```

- 灰度节点 = 初始 owner（`app_setting.initial_owner_id`）名下、`auto`、未吊销、最近一小时上报过的节点。默认是 `manual`，所以 **owner 至少要把自己的一台改成 `auto`**；一台都没有时停在 `CANARY`，页面写明原因，由 owner 决定是否放行。
- 观察期从最后一台灰度节点更新成功算起，期满时 `is_healthy` 都为真才算通过。
- 分批：名额按**用户**计。同时有「已推荐、还没有结果」的 `auto` 节点的用户不超过 `ROLLOUT_CONCURRENCY` 个，每个用户同一时刻最多 1 台，其余的等这一台有结果或超时；吊销或删除正在等结果的节点，名额让给别人，但主人要等到那次推荐超时才能再占（删除的只记在内存里，管理后台重启后失效）。超过 `OFFER_TIMEOUT_MINUTES` 没有结果就让出名额，不算失败。
- 失败按**用户**去重：节点上报的内容不可信，参与的人够多时，一个人的几台服务器不应能让发布暂停。暂停的门槛是 `min(ROLLOUT_MAX_FAILED_USERS, 本轮参与分批的 auto 节点的不同主人数)`，最少为 1（上图的「3 个用户」是上限）；参与的人不足 3 个时，全部失败就转 `PAUSED`，不进入 `COMPLETED`。`manual` 节点的失败计入失败数，但主人不计入参与人数。
- 撤回、暂停只影响之后的推荐，已更新的节点不会退回。

## 接入向导（第二段）

hub 页面 `/nodes/{public_id}/setup`，当前屏由事实推出（`wizard_step(node, token, now)`，纯函数），退出再进来回到同一屏，跳步会被带回。顶部显示「第 X 步，共 5 步」，底部有「卡住了？」。轮询返回 JSON。

**第 1 步　起个名字**

- 展示：名字输入框；需要准备的三样东西：一台装 Ubuntu 或 Debian 的服务器、一个域名、大约半小时。说明「服务器在国内的，域名要先备案，否则打不开」。
- 校验：名字 1–32 字；数量未超上限。失败：「名字要在 1 到 32 个字之间」「每人最多登记 3 台」。
- 进入下一步：保存成功。

**第 2 步　复制一条命令**

- 展示：「生成安装命令」；生成后显示命令与安装码，各带复制按钮，「30 分钟内有效，只能用一次」。图示：打开服务器的网页终端 → 粘贴命令 → 按提示粘贴安装码。说明「它会在你的服务器上装好需要的东西。本站拿不到你的服务器密码，也连不进你的服务器」，以及「命令里的下载地址应该以 `https://github.com/xiaocLoveMoney/note-cue/` 开头，不是的话不要运行」。
- 失败：「生成得太频繁了，请过一会儿再试」「还没有准备好可安装的版本，请联系管理员」。
- 进入下一步：点「我已经运行了」，或先收到登记。
- 卡住了：各云厂商怎么打开网页终端；粘贴不进去；提示权限不够。

**第 3 步　等服务器报到**

- 展示：「正在等你的服务器…」与已等待时间；列出终端会依次打印的几行供对照。
- 校验：每 3 秒看是否已收到第一次上报。
- 失败：超过 5 分钟，「还没有收到你的服务器的消息。请看终端最后一行：写着『失败』就照它说的做；还在滚动就再等等」；过期，「安装码过期了，请回上一步重新生成」。
- 进入下一步：`last_seen_at` 有值且晚于当前安装码。

**第 4 步　在终端里填域名**

- 展示：「服务器已经报到。接下来请回到终端，按提示填你的域名。」说明解析记录在哪里加、要在安全组放行 80 和 443 端口；终端关掉了就运行 `sudo note-cue-node setup`。
- 校验：等 `version` 非空。hub 不知道域名，也不检查它；域名格式、解析结果、证书都由节点本机检查，终端里的提示为：
  - 「域名格式不对，只写域名本身，不要带 https://」
  - 「还没有查到这个域名的记录。刚加的话通常要等几分钟，会自动重查」
  - 「域名现在指向 {地址}，不是这台服务器（{IP}）。开了 CDN 或加速的先关掉」
  - 「网站还打不开。请在安全组放行 80 和 443 端口；国内服务器请确认已经备案」
- hub 上收到安装失败时，按错误码显示一句话：下载类「多半是网络不稳定，请再运行一次」；`DISK_FULL`「服务器硬盘不够了，请清理出至少 10 GB」；核对类「收到的文件核对不通过，已经停止安装，请联系管理员」；启动类「没能正常启动，请再运行一次，仍不行就联系管理员」。
- 进入下一步：`version` 非空且 `is_healthy` 为真。

**第 5 步　创建你的账号**

- 展示：「打开终端里显示的网址，填开通码，设置你自己的用户名和密码，然后到『QQ 接入』扫码。这个账号只在你自己的服务器上，和本站的账号无关。」忘了开通码：`sudo note-cue-node setup-code`。
- 没有校验：hub 不知道也不应知道账号有没有建好。点「完成」回到服务器详情页。

**体检分两处**：hub 的详情页只显示最近一次上报的时间、版本、是否正常、上次更新结果，超过 1 小时没有消息时给出排查步骤；详细检查在本机 `sudo note-cue-node doctor`，依次检查更新程序是否在运行、能否访问 hub 与发布页、域名解析、证书、前台是否健康、磁盘、槽位数是否超过 3、有没有没做完的操作、QQ 断网检查是否在运行，逐项打印「正常」或「有问题：……请……」。

## 接口登记

标「一」的本次实现，标「二」的到第二段再写；第一段**不建第二段的空壳**，避免提交无用代码。改签名先找协调者。

### hub HTTP

| 路由 | 段 / 会话 | 要求 |
|---|---|---|
| 登录、注册、找回口令、二步验证、`/account*` | 一 G4 | 共享 router |
| `GET /healthz` | 一 G4 | 只返回 `{"status": "ok"}` |
| `GET /nodes` | 一 G4 | 自己的服务器列表；第一段只有空状态「接入功能还在准备中」 |
| `GET /` | 改版 W0 | 只跳转：有 `user.view_meta` 的去 `/admin`，其余去 `/nodes`；见 `docs/design/hub-admin/CONTRACT.md` |
| `GET /admin` | 改版 W0 | `user.view_meta`；概览，各区块再按自己的权限点显示 |
| `GET /admin/nodes` | 一 H4 | `node.view_all`；列表与分页，第一段为空 |
| `GET /admin/nodes/{public_id}` | 一 H4 | `node.view_all`；查不到 404；第一段只有登记信息，心跳、版本与吊销按钮由第二段补 |
| `/admin/users*`、`/admin/invites*`、`/admin/audit`、`/admin/system*` | 一 H4 | 沿用第一期权限点 |
| `POST /nodes`、`GET /nodes/{public_id}`、`…/setup`、`…/progress`（JSON，`no-store`） | 二 U4 | |
| `POST /nodes/{public_id}/command`、`/rename`、`/revoke`、`/delete` | 二 U4 | 后两个要二次验证 |
| `POST /admin/nodes/{public_id}/revoke` | 二 A4 | `node.revoke` |
| `/admin/releases*` | 二 A4 | `release.*` |
| `POST /api/node/register`、`POST /api/node/heartbeat` | 二 E4 | 不用 Cookie，不需要 CSRF |

**`POST /api/node/register`**：`{"token", "arch"}`，令牌匹配 `[A-Za-z0-9_-]{43}`。200 `{"node_token"}`；无效、过期、用过都是 403 `{"error": "token_invalid"}`；格式错 422；频控 429。

**`POST /api/node/heartbeat`**：请求头 `Authorization: Bearer <节点令牌>`。

| 请求字段 | 类型 |
|---|---|
| `protocol` | 固定 1 |
| `arch` | `amd64` / `arm64` |
| `version` | 版本号或空串 |
| `sequence` `highest_sequence` | 0–10^6 |
| `update_policy` | `UpdatePolicy` |
| `is_healthy` | 布尔 |
| `slots_total` `slots_used` | 0–999 或 null |
| `last_update` | `{"sequence", "result", "error_code", "finished_at"}` 或 null。`finished_at` 入库时收拢到不晚于收到的时刻；同一条结果重复上报时保留第一次记下的 |

200：`{"protocol": 1, "recommended": {"version", "sequence"} | null}`。令牌无效或已吊销都是 401，不区分；422、429 同上。

**节点接口放第二段的理由**：唯一的调用方是更新程序，字段要跟着它一起验证；先上线一个没人调用的公开接口，只增加攻击面和以后改协议的包袱。第一段把表与 DAO 建好，两边不会互相等待。

### 节点本机文件（第二段）

- `public/status.json`：`{"protocol": 1, "checked_at", "version", "sequence", "update_policy", "available": {"version", "sequence", "notes", "is_security", "created_at"} | null, "running_step": "" | "download" | "backup" | "migrate" | "start" | "health", "last_update": {…} | null, "notices": [{"code", "version", "days"}], "history": […]}`。不超过 64 KB。
- `requests/request.json`：`{"protocol": 1, "action": "check" | "approve" | "set_policy", "sequence": 整数或 null, "policy": "auto" | "manual" | null}`。`approve` 的序号必须等于 `status.json` 里正提供的那个。
- `python -m note_cue.tools.node_status`：输出 `{"slots_total", "slots_used"}`，供更新程序在容器里调用。加 `--with-health` 时多一项 `is_healthy`；旧版前台不认识这个参数，只输出前两项，更新程序这时另外检查一次网站，不当成不正常。

### Python 接口

```python
# ===== 第一段 =====
# note_cue_release/（R4；同步函数，hub 用 asyncio.to_thread 调用）
manifest.py:   @dataclass(frozen=True) class ReleaseManifest, ReleaseFile
               parse_manifest(raw: bytes) -> ReleaseManifest             # 抛 ManifestError
               dump_manifest(manifest: ReleaseManifest) -> bytes         # 输出稳定：键排序、末尾换行
               image_reference(manifest, name: str, arch: str, prefix: str) -> str
signature.py:  verify_signature(payload: bytes, signature: bytes, allowed_signers: str) -> None   # 抛 SignatureError
               sign_payload(payload: bytes, key_path: Path) -> bytes
               load_verified_manifest(raw: bytes, signature: bytes, allowed_signers: str) -> ReleaseManifest
errors.py:     class ReleaseError(Exception); ManifestError, SignatureError, SignatureToolError(ReleaseError)

# note_cue_hub/（G4）
model/orm.py:        HubBase, Node, NodeInstallToken, Release
dao/node_dao.py:     get_for_user(session, user_id, public_id) / list_for_user(session, user_id)
                     list_page(session, *, page, size) -> Page / count_all(session)
api/hub_security.py: require_hub_permission(permission)                              # Web 层
                     async load_hub_actor(session_factory, actor_id, permission) -> AppUser   # Service 层，抛 AdminForbiddenError
service/account_hooks.py:     class HubAccountHooks(AccountLifecycleHooks)           # 禁用用户时撤下其节点令牌
service/hub_account_data_service.py: 实现 AccountDataPort；导出账号资料与服务器清单

# 前台（F4）
SlotService.request_slot  新增抛 HostedSlotsClosedError
SystemSettingsService.is_hosted_slots_enabled() / set_hosted_slots_enabled(value, …)

# ===== 第二段 =====
note_cue_release/fetch.py（N4）:       fetch_file(url: str, *, max_bytes: int, opener=…) -> bytes   # 限跳转主机、大小、超时，只走 HTTPS
note_cue_release/bundle.py（N4）:      extract_bundle(path: Path, target: Path) -> None
note_cue_node/（N4）:                  cli.py runner.py updater.py hub_client.py state.py exchange.py doctor.py
note_cue_hub/service/node_enroll_service.py（E4）:  issue_token(user_id, public_id) -> InstallToken;  register(form) -> str
note_cue_hub/service/heartbeat_service.py（E4）:    handle(token: str, report: NodeReport) -> Recommendation | None
note_cue_hub/service/release_service.py（A4）:      sync();  latest_installable() -> Release | None;  pause / approve / resume / withdraw
note_cue_hub/service/recommend.py、rollout.py（A4，纯函数）:  recommend(node, releases, …);  plan_rollout(release, nodes, policy, now)
note_cue_hub/service/node_service.py、wizard.py（U4）
note_cue/service/node_setup_service.py、node_update_service.py（F5）
```

`HubAuditAction`：`node.create` `node.delete` `node.command_issue` `node.register` `node.revoke` `release.discover` `release.reject` `release.canary` `release.rollout` `release.pause` `release.resume` `release.approve` `release.withdraw` `rollout.policy_change`。`node.register` 不传 `request`，因此不记来源地址。

## 第一段：会话与文件归属

每个文件只归一个会话。G4 先单独完成，R4 不依赖它，可以同时开工；H4、F4 等 G4 完成；Z4 最后。

| 会话 | 依赖 | 文件 |
|---|---|---|
| **G4 地基** | 无 | 见下 |
| **R4 清单与签名** | 无 | `src/note_cue_release/{__init__,consts,errors,manifest,signature}.py`；`tests/release/*` |
| **H4 管理后台页面与部署** | G4 | `src/note_cue_hub/api/admin_{user,invite,audit,system,node}_routes.py`；`src/note_cue_hub/templates/admin/*`；`src/note_cue_hub/static/css/admin.css`；`deploy/hub/*`（`Dockerfile`、`compose.hub.yaml`、`Caddyfile`、`env.hub.example`）；`docs/hub-deploy.md`；`tests/hub/test_admin_*.py`、`tests/hub/test_hub_compose.py` |
| **F4 前台节点模式** | G4 | `src/note_cue/service/{slot_service,system_settings_service}.py`；`src/note_cue/dao/qq_slot_dao.py`；`src/note_cue/manager/slot_manifest.py`；`src/note_cue/consts/{slot_consts,setting_consts}.py`；`src/note_cue/{config,main}.py`；`src/note_cue/api/{qq_routes,admin_routes}.py`；`src/note_cue/api/templates/{qq,_qq_slot,_qq_slot_notice,admin/system}.html`；`deploy/gen_slots.py`；`.env.example`；`tests/test_node_mode.py`、`tests/test_hosted_slots.py`、`tests/test_gen_slots.py` 与受影响的 `tests/test_slot_*.py` |
| **Z4 收尾** | 全部 | 联调修复；`docs/design/multi-user/README.md`、`docs/roadmap.md`；审阅报告 `Z4-phase4a-review.md` |

`service/system_settings_service.py`、`config.py`、`admin_routes.py`、`setting_consts.py` 等由 G4 先拆分，完成后移交 F4；G4 完成之后不再改它们。

### G4 地基

**检查点 1：拆分共享代码。** 「需要拆分后共享」表的全部内容，涉及的 `src/note_cue` 文件都归 G4。验收：前台现有测试**不改断言**全部通过，SQLite 与 PostgreSQL 各跑一遍（只允许改 monkeypatch 的目标路径，逐条列出）。

**检查点 2：hub 骨架。**

- **能跑**：hub 能启动、迁移、建 owner；登录、注册（邀请码 + 待审批）、找回口令、二步验证、改口令、注销账号都可用；首页是空的「我的服务器」。
- **完整实现**：`src/note_cue_hub/` 下的 `main.py` `app_context.py` `config.py` `consts/*` `model/orm.py` `dao/node_dao.py` `api/{app,render,hub_security,node_routes}.py` `service/{account_hooks,hub_account_data_service}.py`；模板 `base.html` `account.html` `auth/register.html` `nodes/index.html`；`hub_migrations/`、`alembic_hub.ini`。
- **给 H4 留的位置**：五个 `admin_*_routes.py` 建成只有空 `APIRouter` 的文件并在 `app.py` 挂好，导航按权限显示入口；之后这些文件归 H4。
- **打包与 CI**：`pyproject.toml` 的包列表加 `note_cue_hub`、`note_cue_release`；根 `Dockerfile` 只复制并安装 `src/note_cue`（包列表里有不存在的目录时构建后端是否报错没有验证，由 G4 实测决定写法），构建后核对镜像里没有另外两个包；`ci.yml` 加一个 Python 3.10 任务，只跑 `tests/release`（该目录还不存在时由 R4 先建）。
- **测试支撑**：`tests/hub/conftest.py`（`hub_context`、`hub_web` 已登录 owner、`make_node(user)`）；`tests/hub/{test_boundary,test_hub_migration,test_hub_accounts,test_hub_foundation}.py`。前后台共用一个 PostgreSQL 测试库时，hub 夹具在**结束时**先删自己的表，否则前台夹具删 `app_user` 会被外键挡住。

`tests/release` 不使用根 `conftest.py` 里的夹具，且在 3.10 任务里用 `--confcutdir=tests/release` 避免加载它（它要求 3.12）。

### 第一段验收

**R4**
- 清单：示例能往返；每个字段的缺失、多余、重复、类型错、越界各一条；`min_sequence`、`security_sequence` 与 `sequence` 的关系；超长输入。
- 签名：正确通过；改一个字节、换命名空间、换密钥、换身份、空签名、超大输入全部抛 `SignatureError`；找不到 `ssh-keygen`、超时抛 `SignatureToolError`，不当作通过。多行公钥时新旧密钥都能通过。
- `load_verified_manifest` 在签名不对时不解析内容，用替身断言。
- 只用标准库，用测试扫描 import；3.10 与 3.12 都通过。

**H4**
- 权限矩阵：四种角色 × 每条管理路由，GET 与 POST 都测；等级规则、二次验证、自我操作保护与前台一致。
- 复用共享服务，路由里不出现角色比较；页面里没有槽位、配额、公告、QQ、事务的入口。
- `docker compose config` 能展开；hub 镜像能构建并启动（compose 项目名 `note-cue-hub-test`，独立端口，用完清理）；SQLite 与 PostgreSQL 两种配置都能起来。

**F4**
- 节点模式：清单 4 个槽位拒绝启动；四个账号并发开通只有 3 个成功（只为验证总数上限）；0 号解绑且不连接；owner 能开通 1 号；`gen_slots.py --node --count 4` 拒绝，不带 `--node` 不受限。
- 托管开关：关闭时普通用户开通被拒并看到说明，排队不分配；已有槽位、恢复、管理员手动分配照常；节点模式下忽略开关。
- 两种数据库都跑。

**Z4**
- 全量测试（SQLite、PostgreSQL）、ruff、shellcheck、actionlint；前台与 hub 同机同时登录互不影响；浏览器走查两个应用；逐条核对「安全要求清单」中标「一」的行。

## 第二段：会话划分

开工条件：第一段已上线并跑通；用户已配置签名密钥（见「需要用户本人做的」）。文件归属开工时按当时代码再核一遍。

| 会话 | 主要内容 |
|---|---|
| **N4 更新程序与安装** | `src/note_cue_node/*`；`note_cue_release/{fetch,bundle}.py`；`deploy/node/*`；`deploy/{deploy.sh,lib.sh,compose.sh,db_guard.py,compose.node.yaml}`；`docs/node.md` |
| **P4 发布流水线** | `.github/workflows/release.yml`；`tools/build_release.py`（发布包、单文件更新程序、`install.sh`、清单）；`docs/release.md` |
| **E4 登记与心跳** | hub 的 `node_enroll_service` `heartbeat_service`、节点接口路由、令牌相关 DAO |
| **F5 前台页面** | `/setup`、「系统更新」页、`tools/node_status.py`、`Permission.SYSTEM_UPDATE` |
| **U4 向导与详情页** | hub 的 `node_service` `wizard`、`nodes/*` 模板 |
| **A4 推荐与灰度** | hub 的 `release_service` `recommend` `rollout`、调度器、发布管理页 |
| **Z5 收尾** | 端到端演练、走查、安全审阅；**找一位没参与的人照着向导走一遍**，不得用自动化代替后宣称完成 |

第二段验收要点：

- N4：每个错误码至少一条；验签失败、降级、架构不符、包损坏时部署目录没有任何变化；恶意 tar 拒绝；**在每一步 `kill -9` 之后下次运行都能恢复**，两种数据库都测；请求文件为符号链接、管道、超大、非法 JSON 时被删除且不执行；安装脚本可重复执行、不覆盖已有 `.env`；日志与 `ps` 里没有令牌。
- P4：发布包两次构建逐字节相同；工作流只有 `workflow_dispatch`，只有 `sign` 引用签名密钥并绑定环境，action 固定到哈希，`run` 里不拼输入。
- E4：并发登记只有一个成功；吊销后 401；轮换中途放弃时旧令牌仍可用；响应与日志不含来源地址和令牌；超大、畸形正文；频控。
- F5：非节点模式与非 owner 一律 404；序号不符的同意被拒；状态文件缺失、损坏、过期都不报 500；`/setup` 并发只有一个成功，成功后 404。
- U4：别人的节点与不存在的节点响应相同；每屏的通过、失败、跳步、恢复；禁词扫描。
- A4：状态图每条边；没有 `auto` 灰度节点；`manual` 节点不占批次；同一用户多台失败只算一次；版本太旧先推荐中间版本；回滚过的版本不再推荐。

## 测试

- 硬约束 12 继续有效：不写像凭据的字面量。签名密钥、令牌、开通码一律运行时生成，放临时目录。清单样例里的摘要用重复字符生成。
- 单元测试不连外网、不起容器；网络隔离夹具沿用。`ssh-keygen` 用真的。
- 前台与 hub 的测试在同一次 `pytest` 里跑；`TEST_DATABASE_URL` 指向 PostgreSQL 时两边都用它。

### 端到端（第二段 Z5，本机 Docker）

脚本 `tests/e2e/node_e2e.sh`，不进 CI。

- **隔离**：compose 项目名前缀 `nc4e2e-`，自定义网段与端口，数据放 `mktemp -d`。脚本开头记录 `note-cue-llbot-1` 的容器 ID 与启动时间，结束时核对没有变化。清理只按项目标签，禁止 `docker system prune` 一类命令。
- **环境**：本地 `registry`；用一个本地 HTTPS 静态站点充当发布页；运行时生成签名密钥，做 `v0.0.1`、`v0.0.2` 与启动必失败的 `v0.0.3`。两个带 systemd 的节点容器（Debian 13 轻量、Ubuntu 22.04 重型），内有独立的 Docker 守护进程，**不挂宿主机的 Docker socket**。本机是 arm64，amd64 只用模拟验证架构选择。
- **场景**：安装 → 向导走完 → 手动同意更新 → 切成自动后灰度放量 → `v0.0.3` 自动恢复且发布暂停 → 本机回滚 → 篡改清单与发布包被拒 → 重放旧清单被拒 → 停掉 hub 后节点照常、`update --latest` 可用 → 吊销后收不到推荐、节点照常 → 重新登记恢复。

## 安全要求清单

| 要求 | 段 | 落点 |
|---|:-:|---|
| 越权：别人的节点 404；管理动作两层校验加等级规则 | 一、二 | 硬约束 45；H4、U4、A4 |
| 输入校验：名字、分页、清单、注册与心跳字段、请求文件、域名 | 一、二 | R4、H4；「接口登记」 |
| 排序走白名单，SQL 全部参数化 | 一、二 | 沿用第一期硬约束 13、15 |
| CSRF、XSS：表单带 token，更新说明按纯文本转义，不用 `\|safe` 与 `innerHTML` | 一、二 | 第一期 6、13 |
| 两个应用会话隔离：Cookie 名不同，`SESSION_SECRET` 各自独立；hub 的会话签名密钥另由 `SESSION_SECRET` 派生，误填成相同也不互认；「等验证码」的中间态核对 `account_key` | 一 | G4；`hub_session_secret`；`docs/hub-deploy.md` |
| 密钥不落代码、不进日志；令牌只存摘要 | 一、二 | 硬约束 46、52 |
| 禁用用户即吊销其节点 | 一、二 | 硬约束 47；`HubAccountHooks` |
| 频控与防重放 | 二 | 硬约束 43、46、50 |
| 命令注入：`subprocess` 用列表参数；容器给 root 的请求当不可信输入 | 一、二 | 硬约束 48；R4、N4 |
| 服务端请求伪造：hub 只访问配置的发布页，限跳转主机 | 二 | `fetch.py` |
| 供应链：镜像按摘要、action 按哈希、依赖锁定并扫描 | 一、二 | 「发布物」；`ci.yml` |
| 不吞异常、无魔法值、无回溯正则 | 一、二 | 各会话验收；「常量」 |

**第二段必须做到的**（来自 `R5-security-review.md`，第一段的代码只提供了校验函数，还没有调用方）：

1. 验签处统一捕获 `ReleaseError`，**任何一种都当作拒绝**。`SignatureToolError`（工具不可用）与签名不符是两个互不继承的异常，只拦一种会漏；对用户可以分开提示。
2. 防降级由更新程序实现（硬约束 43），`note_cue_release` 不做；不做的话，旧的合法清单可以重放。
3. `note_cue_release` 只在 `/usr/bin`、`/bin` 找 `ssh-keygen`，不看 `PATH`；更新程序调用的其他命令同样用绝对路径，systemd 单元里写死 `PATH`。
4. 节点总数上限靠进程内的锁，只在单进程下成立；改成多进程部署前，先换成数据库约束。

**hub 被攻破时**，攻击者能做到：看到用户资料与各节点版本；不推荐新版本（节点 14 天后提示）；推荐任意一个已签名、且比节点现有更新的版本。做不到：让节点装未签名的东西、降级、回滚、重启，或连进节点。

**要在用户文档里如实写明的限制**：

- **hub 被攻破后，它的页面可以显示一条假的安装命令。** 脚本与公钥放在发布页，挡住的是「命令没变、内容被换」，挡不住「命令本身被换」。所以页面提醒核对下载地址，`README.md` 与 `docs/node.md` 也公布同一条命令，供新用户对照。已经装好的节点不受影响。
- 能发布版本的人决定节点上跑什么代码。
- 用户对自己的服务器有完全控制权，槽位上限拦不住改代码的人；节点上报的内容也因此不可信。

## 已定事项

| # | 事项 | 决定 |
|---|---|---|
| 1 | 应用划分 | hub 与前台是两个独立应用：包、入口、数据库、迁移、模板、镜像都分开 |
| 2 | 更新方向 | 节点自己拉取；hub 不连接节点，不存地址与凭据；没有部署服务、对象存储、SSH 通道 |
| 3 | 节点槽位 | 上限 3，三处校验；管理员自己的多用户实例不受限 |
| 4 | 托管槽位 | 开关在前台，默认关；已分配的与 0 号不受影响 |
| 5 | 数据库 | 轻量 SQLite、重型 PostgreSQL，前台、节点、hub 都支持，测试两边都跑（用户 2026-12-22 定） |
| 6 | 更新方式 | 自动或手动，在节点本机选择，默认手动；hub 只显示（用户 2026-12-22 定） |
| 7 | 「系统更新」页 | 放在事务前台，只有节点管理员可见，只管本机（用户 2026-12-22 定） |
| 8 | 分段 | 先做第一段，上线跑通后再做第二段（用户 2026-12-22 定） |
| 9 | 签名与信任根 | OpenSSH 签名，最低 8.1；脚本与公钥来自发布页，不经 hub |
| 10 | 防降级、防扣住 | 签名的发布序号；节点直接查发布页，14 天提示 |
| 11 | 回滚与重启 | 更新失败自动恢复；事后回滚与重启只在本机命令行做 |
| 12 | 令牌 | 一次性安装令牌换长期节点令牌，hub 只存摘要，可轮换、吊销 |
| 13 | 灰度 | 只作用于 `auto` 节点，初始 owner 的节点先行 |
| 14 | 3 个 QQ 的含义 | 都属于服务器主人一个账号，每台服务器一个 LLBot Auth Token、三个容器共用（用户 2026-12-22 定）；实现见 `CONTRACT-P2-multi-qq.md`，不在本契约内 |

起草时补上的设计：

15. **新节点不用 0 号槽位**：它在全新目录上起不来。
16. **节点登记与心跳接口放第二段**，理由见「接口登记」；**发布流水线也放第二段**，因为它要打包的两样东西那时才有。
17. **安全更新用序号表示**，不用真假标记，理由见「清单」。
18. **安装令牌不写进命令行**，脚本提示时粘贴。
19. **轮换要在节点上运行一条命令**，不由 hub 自动换发。
20. **回滚后不能再装回同一版本**，是第 10 条防降级的直接结果，回滚前明确提示。
21. **节点管理员用开通码创建**。
22. **`update --latest`**：hub 长期不可用时，节点仍能更新。
23. **Caddy 与 PostgreSQL 镜像一并复制到发布仓库**。

## 待确认（需要用户决定）

目前没有。

## 需要用户本人做的（第二段开工前）

生成签名密钥；把私钥放进 GitHub 仓库的 `release` 环境并开启人工批准；把公钥提交到 `deploy/node/allowed_signers`。步骤由 P4 写进 `docs/release.md`。

## 没法在本机验证的

- 国内服务器访问 `github.com` 与 `ghcr.io` 是否稳定。镜像前缀与发布页地址都可配置，本期不另外提供镜像站。
- 真实云服务器的网页终端、安全组、系统镜像；国内网络下装 Docker。
- 真实域名解析、备案拦截、CA 签发证书。
- GitHub Actions 上的发布流水线：原生 arm64 构建、环境审批、签名密钥、GHCR 权限。只能用 actionlint 与本地脚本检查。
- 真机的内存与磁盘占用；真实 QQ 在节点更新后是否保持在线。
- 不熟悉服务器的人能不能独立走完向导。
