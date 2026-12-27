# 签名发布、镜像站切换与接管旧服务器：开发契约

本文供四个实现会话并行开工：**A = 发布与旧通道退役，B = 管理后台的发布地址，C = 部署脚本与外部入口，D = 接管命令与安装脚本**。节点协议、清单与签名以 `docs/design/multi-user/CONTRACT-P4.md` 为准，镜像站以 `docs/design/hub-ops/CONTRACT.md` 为准；与本文冲突的地方以本文为准，改动点见 §3.3。

目录：1 目标 · 2 用词 · 3 威胁模型与硬约束 · 4 现状核实 · 5 常量与配置 · 6 第一部分：签名发布 · 7 第二部分：改走镜像站 · 8 第三部分：外部入口与部署脚本 · 9 第三部分：接管命令 · 10 安装脚本 · 11 数据库与迁移 · 12 文件归属 · 13 各会话验收 · 14 演练 · 15 上线顺序与操作手册 · 16 回退 · 17 需用户本人操作 · 18 待用户决定 · 19 待核对

## 1. 目标与范围

**做**

1. 启用签名发布，发出第一个正式版本，镜像站随之开始同步。
2. 安装命令、发布文件与镜像默认走 `notice.xiaoclab.top`。管理后台「自己去哪读」与「给节点用哪个地址」分成两组设置，在网页上可改。
3. 新增接管能力：把南京服务器上的单用户版部署原机转换为多用户节点。数据留在原机，对外地址、证书、nginx 不变。
4. 停用 `ci.yml` 经 SSH 更新旧服务器的通道。

**不做**

- 不改心跳协议、清单格式、签名算法。管理后台不经接口下发地址；已装好的节点换地址要重新登记（§7.5）。
- 不支持接管 PostgreSQL、已是多用户、或自定义目录结构的旧部署。遇到就拒绝，不动任何东西。
- 不保留 QQ 登录态：接管后重新填 Auth Token 并扫码一次（用户已同意）。
- 不启用节点自带的 Caddy，不改 EdgeOne 与 nginx 的任何配置。
- 不升级、不安装、不重启南京服务器上的 Docker 或任何系统软件。

**用户已定，不再讨论**：改代码加接管能力、原机转换；重新扫码可接受；入口保留现有 EdgeOne → nginx；签名私钥由用户本人生成，不经任何 agent；迁移由主 agent 经 `ssh nanjing` 执行。

## 2. 用词

| 名称 | 含义 |
|---|---|
| **hub** | 管理后台，`https://notice.xiaoclab.top`，在美国服务器上 |
| **镜像站** | 同一域名下的 `/releases/*` 与 `/v2/*` |
| **旧部署** | 南京服务器 `/home/ubuntu/note-cue`，单用户版，提交 `86c4313e…`（即 `origin/main`） |
| **部署目录** | 节点固定的 `/opt/note-cue` |
| **更新程序** | `note-cue-node`，root 运行 |
| **接管** | 把旧部署变成节点的一次性操作：`note-cue-node adopt` |
| **撤回接管** | `note-cue-node adopt --undo`，回到旧部署原样运行 |
| **外部入口** | 节点前面用本机已有的反向代理，不用自带 Caddy；开关 `DEPLOY_EXTERNAL_PROXY=true` |
| **接管备份** | `/var/lib/note-cue-node/adopt-backup/<UTC 时间>/` |
| **主 agent** | 与用户对话、连服务器操作的会话。A～D 都不连任何服务器 |

标注：「已核实」= 读过代码或上机只读查看；「实测」= 本机跑过；「推断」= 没有验证，见 §19。

## 3. 威胁模型与硬约束

### 3.1 威胁模型

| 风险 | 对策 |
|---|---|
| 镜像站或 EdgeOne 被改内容 | 清单先验签；发布包按清单的 SHA-256 核对；镜像按摘要拉取。三项都不放宽 |
| hub 被攻破，显示假的安装命令 | 命令与公开文档逐字对照。**切到镜像站后，下载地址与 hub 同域名，光看域名认不出假命令**，所以文档要求首次安装另到 GitHub 发布页核对 `install.sh` 的校验值 |
| hub 与镜像站同时扣住新版本 | 节点「查发布页」的独立性变弱（P4 硬约束 44）。接受：两者同一运营者。能访问 GitHub 的节点可把地址改回 GitHub |
| 绕过 EdgeOne 直连源站伪造 `EO-Connecting-IP` | nginx 校验回源头，不符返回 403；预检会实测 |
| 应用端口暴露，绕过 nginx | 只发布 `127.0.0.1:8000`；接管前后各查一次端口绑定 |
| 旧目录归普通用户，root 执行其中的脚本 | 移到 `/opt` 后，除 `data/` 外全部改为 root 所有 |
| 旧 CI 私钥仍能登录服务器 | 接管前删 GitHub Secrets，接管后删 `authorized_keys` 里的 CI 公钥 |
| 半途失败导致生产停机 | 每步先落盘阶段再动手；失败自动撤回；撤回可重复执行 |
| 同机其他服务被误伤 | N7～N9 |
| 演练用的生产副本向外发邮件、推送 | 演练网络没有外网出口，不启动 LLBot |

### 3.2 硬约束

- **N1** 版本信任根是 GitHub Actions 的签名。镜像站只能搬运、不能重新构建。任何跳过验签、接受未签名内容或按标签拉镜像的设计都不允许。
- **N2** 敏感数据不进代码、日志、命令输出，展示脱敏。`.env`、nginx 配置只允许列键名或打码后查看。测试里不得出现形似真实凭据的字面量，需要时在运行期生成。
- **N3** 用户输入一律校验；SQL 参数化；不吞异常；禁止魔法值。CSP 保持 `script-src 'self'; style-src 'self'`。
- **N4** 签名私钥只由主 agent 在用户本机经手一次（用户 2026-12-27 同意）：生成后直接从文件送进 GitHub 环境 secret，不显示、不进对话、不进日志、不进仓库。实现会话与其他 agent 不得读取、打印或查看 `~/note-cue-release-key/` 的内容。
- **N5** 不得改动美国服务器上另一个项目 v2-hub 的任何东西。
- **N6** 合并到 `main` 必须用普通合并提交，不得压缩或变基：hub 的自动部署会核对提交祖先关系。**该合并提交里必须已经没有 `ci.yml` 的 `deploy` 任务**，否则会立即把旧服务器升级成多用户版。
- **N7** 南京是共用服务器（GitLab、frps、本机镜像仓库、其他站点共用同一个 nginx）。**不得改动本项目以外的任何容器、网络、镜像、nginx 站点、端口、systemd 单元。** 禁止：重启 Docker 或 nginx、`docker system prune`、不带标签过滤的 `prune`、`apt` 安装或升级、改 `/etc/docker/daemon.json`、改防火墙。
- **N8** 接管与撤回只能写下表的位置。代码里集中定义成常量，测试核对。
- **N9** 所有按容器、网络做的删除都必须带标签过滤 `com.docker.compose.project=note-cue`（演练是 `note-cue-rehearsal`），不按名字前缀匹配。
- **N10** 接管期间不得同时存在两个登录同一 QQ 的 LLBot：旧容器删掉之后才能启动新槽位。

| 接管可写的位置 | 用途 |
|---|---|
| `/home/ubuntu/note-cue` | 移走；撤回时移回 |
| `/opt/note-cue` | 新的部署目录 |
| `/etc/note-cue-node`、`/var/lib/note-cue-node`、`/var/log/note-cue-node` | 配置、状态、备份、日志 |
| `/usr/local/sbin/note-cue-node*` | 更新程序 |
| `/etc/systemd/system/note-cue-node.{service,timer,path}`、`note-cue-slot-watchdog.{service,timer}` | 五个单元 |
| Docker：项目 `note-cue` 的容器与网络；镜像标签 `note-cue:*`、`note-cue/*`、`note-cue-adopt:*` 及发布清单引用的镜像；演练时另有项目 `note-cue-rehearsal` | 接管与演练 |

### 3.3 对已有契约的改动

| 原条款 | 改为 |
|---|---|
| P4 硬约束 42：hub 不下发镜像前缀或下载地址 | 仍不经**接口**下发。页面上的安装命令带这两个地址；它们不是信任根，内容仍由内嵌公钥验签 |
| P4 硬约束 43：最高序号只增不减 | 唯一例外：`adopt --undo` 成功后设为「接管版本的序号 − 1」，以便再次接管同一版。更新的版本仍拒绝降级 |
| hub-ops §1：安装命令不指向镜像站 | 本期切换 |

## 4. 现状核实

### 4.1 代码（已核实）

| 事实 | 位置 |
|---|---|
| `origin/main`（`86c4313e…`）完全包含在 `feat/gmail-ui` 里（领先 117 个提交） | `git merge-base` |
| 验签公钥仍是占位说明，全是 `#` 行 | `deploy/node/allowed_signers` |
| 发布只能从 `main` 触发；要求该提交在 `main` 上的 `ci.yml` **整体**成功，所以旧的 `deploy` 任务失败会挡住发布 | `.github/workflows/release.yml:71,75-80` |
| `IMAGE_PREFIX` 既用于推送，又写进安装脚本；发布页地址写死为 GitHub | `release.yml:43,264-265` |
| 匿名拉取检查用同一个 `IMAGE_PREFIX`，必须保持指向 ghcr | `release.yml:268-280` |
| 私钥取自环境 `release` 的 `RELEASE_SIGNING_KEY` | `release.yml:294,309` |
| 推送到 `main` 会经 SSH 更新旧服务器，目录是登录用户的 `~/note-cue` | `.github/workflows/ci.yml:95-144` |
| hub 用随镜像打包的公钥验签；镜像站读 `/opt/note-cue-hub/current/deploy/node/allowed_signers` | `src/note_cue_hub/service/release_source.py:11`；`docs/mirror.md` |
| 没有公钥时，镜像站输出「还没有发布用的公钥，不同步」并正常退出 | `src/note_cue_mirror/sync.py:73-75` |
| hub 只有一个 `RELEASE_BASE_URL`，启动时固定，同时用于读发布页与拼安装命令 | `src/note_cue_hub/config.py:29`；`app_context.py:77,104` |
| 没有推荐完成的版本就生成不了安装命令 | `service/release_service.py:218-220`；`service/node_service.py:216-234` |
| 下载只允许跳转到 GitHub 域名或**请求地址自己的主机**，走镜像站不用改白名单 | `src/note_cue_release/fetch.py:140` |
| 节点部署强制 `DEPLOY_PUBLIC=true` | `deploy/node/steps.sh:80` |
| 安装脚本：80、443 被占用就失败；系统只收 Ubuntu 22.04/24.04、Debian 12/13 | `deploy/node/install.template.sh:104-110,159-167` |
| 首次安装要求域名直接解析到本机，CDN 后面必然失败 | `src/note_cue_node/setup.py:229-244` |
| `doctor` 把 CDN 地址当成「不是这台服务器」 | `src/note_cue_node/doctor.py:177-185` |
| `/opt/note-cue` 在安装脚本与看门狗单元里写死 | `install.template.sh:20`；`deploy/node/note-cue-slot-watchdog.service` |
| **自动回退缺陷**：旧部署没有 `compose.node.yaml`，回退时它被删掉，但 `build_compose` 仍引用它，compose 报错，网站停住 | `deploy/deploy.sh:344-350,447-450`；`deploy/lib.sh:82` |
| 节点模式不核对 `OWNER_*`，直接升级单用户库可能得到占位账号 | `deploy/db_guard.py:126,214` |
| 单用户库升级时看板口令搬给 owner，不要求改口令 | `migrations/versions/c5e8a1d4f7b2_multi_user.py:394-406` |
| 该迁移的上一版是 `e6b1c4d8f203`，正是 `origin/main` 的 head | 同上 `:38-39` |
| 节点模式启动时解绑 0 号槽位 | `src/note_cue/service/slot_service.py:333-334` |
| 第一次登录的 QQ 号会填进升级留下的无号码档案，历史归它 | `src/note_cue/dao/user_qq_dao.py:72-115` |
| owner 已有口令时 `/setup` 自动关闭 | `src/note_cue/service/node_setup_service.py:82-92` |
| 写 `.env` 的函数不收 `@` 与 `+`，写不了邮箱 | `src/note_cue_node/env_file.py:12` |

### 4.2 实测

2026-12-27，Docker Compose 5.4.0，只运行 `config`：

- `compose.yaml` + `compose.node.yaml` + 槽位文件（不带 `compose.public.yaml`）时，`caddy` 会成为一个**没有 profile、会被启动的服务**（`compose.node.yaml:36-38`）。
- 再叠加 §8.2 的 `compose.external.yaml` 后，`caddy` 不再启用；`app` 仍发布 `127.0.0.1:8000`；来源地址三项与固定网段生效。
- `https://notice.xiaoclab.top/releases/latest/download/manifest.json` 返回 404，`/v2/` 返回 200：镜像站在线，还没有版本。
- 仓库 Actions Secrets 里有 `DEPLOY_HOST`、`DEPLOY_KNOWN_HOSTS`、`DEPLOY_PORT`、`DEPLOY_SSH_KEY`、`DEPLOY_USER`；没有查到环境与发布页版本。默认分支是 `main`，允许普通合并。

### 4.3 南京服务器（2026-12-27 上机只读核实）

| 项 | 事实 | 对设计的影响 |
|---|---|---|
| 登录 | `ssh nanjing`，账号 `ubuntu`，免密 sudo | 操作手册按此写 |
| 系统 | **Ubuntu 26.04 LTS** x86_64，4 核 | **安装脚本现在不支持 26.04，必须加上** |
| 内存 | 共 3718 MB，**可用约 919 MB** | 只建 **1 个**槽位，不用默认的 3 个；演练限 512 MB |
| 硬盘 | 根分区剩 46 GB | 够 |
| Docker | 29.1.3，Compose 2.40.3 | 满足 ≥ 25.0 / ≥ 2.24.4 |
| 同机服务 | GitLab、frps、`127.0.0.1:5000` 镜像仓库、`127.0.0.1:8787` 等；nginx 1.28.3 占 80/443 | N7 |
| 旧部署 | `/home/ubuntu/note-cue`，属主 `ubuntu`；有 `.env`、`.env.save`、`compose.yaml`、`deploy/compose.deploy.yaml`、空的 `config/`、`data/`、`releases/` 下三个版本 | 移动整个目录 |
| `.env` 键名 | `DASHBOARD_PASSWORD` `SESSION_SECRET` `CALENDAR_TOKEN` `ONEBOT_TOKEN` `TIMEZONE` | 其余由接管写入；没有 `DATABASE_URL`，即默认 SQLite |
| 容器 | `note-cue-app-1`（`127.0.0.1:8000`）、`note-cue-llbot-1`（`127.0.0.1:3001`、`:3080`） | 接管时删除两个容器 |
| 网络 | `note-cue_default`，`172.29.254.0/24`，网关 `.1` | 外部入口沿用同一网段 |
| 数据 | SQLite `data/note_cue.db` 2.5 MB + `-wal` 4.1 MB；`data/` 共约 88 MB；没有命名卷 | 停机备份只要几秒 |
| nginx | `/etc/nginx/sites-available/note-cue`：443 校验不过返回 403，80 固定返回 403，`proxy_pass http://127.0.0.1:8000`，传 `Host`；`EO-Connecting-IP` 按默认行为透传 | 不改 |
| 出网 | `notice.xiaoclab.top` 约 1～1.5 秒；`github.com` 超时；`ghcr.io` 能握手，速度未测 | **必须走镜像站** |
| 定时任务 | 没有本项目的 cron 或 systemd 单元 | 无冲突 |

## 5. 常量与配置

### 5.1 地址

| 名称 | 值 |
|---|---|
| 上游发布页 | `https://github.com/xiaocLoveMoney/note-cue/releases` |
| 上游镜像前缀 | `ghcr.io/xiaoclovemoney` |
| 镜像站发布页 | `https://notice.xiaoclab.top/releases` |
| 镜像站镜像前缀 | `notice.xiaoclab.top/xiaoclovemoney` |

### 5.2 hub 设置（B）

存 `app_setting` 表，**不需要迁移**。取值顺序：网页保存的非空值 → `.env.hub` → 代码默认值。

| 键（`HubSettingKey`） | `.env.hub` 兜底 | 代码默认值 | 含义 |
|---|---|---|---|
| `release_source_url` | `RELEASE_BASE_URL`（已有） | 上游发布页 | hub 自己去哪读清单 |
| `node_release_base_url` | `NODE_RELEASE_BASE_URL`（新） | 镜像站发布页 | 写进安装命令、重新登记命令 |
| `node_image_prefix` | `NODE_IMAGE_PREFIX`（新） | 镜像站镜像前缀 | 同上 |

代码常量：`DEFAULT_NODE_RELEASE_BASE_URL`、`DEFAULT_NODE_IMAGE_PREFIX`，放 `note_cue_hub/config.py`。

### 5.3 节点 `.env`

| 键 | 谁读 | 说明 |
|---|---|---|
| `DEPLOY_EXTERNAL_PROXY` | `deploy/lib.sh`、`doctor` | 新增，`true` / `false`，默认 `false` |
| `DEPLOY_PUBLIC` | 已有 | 节点上两者**必须恰好一个为 `true`** |

### 5.4 更新程序（D，`note_cue_node/consts.py`）

| 常量 | 值 |
|---|---|
| `EXIT_ADOPT_REFUSED` | `3`：预检没过，什么都没改 |
| `EXIT_ADOPT_RESTORED` | `4`：接管失败，旧部署已恢复运行 |
| `EXIT_ADOPT_RESTORE_FAILED` | `5`：接管失败，旧部署没能恢复，网站可能打不开 |
| `ADOPT_PROJECT_NAME` | `note-cue` |
| `ADOPT_NETWORK_NAME` | `note-cue_default` |
| `ADOPT_SOURCE_SERVICES` | `app`、`llbot` |
| `ADOPT_IMAGE_REPOSITORY` | `note-cue-adopt`：给旧应用镜像加的保留标签 |
| `ADOPT_SLOT_COUNT` | `1` |
| `SINGLE_USER_REVISION` | `e6b1c4d8f203` |
| `ADOPT_FILE_NAME` | `adopt.json`，在 `/var/lib/note-cue-node/` |
| `ADOPT_BACKUP_DIR_NAME` | `adopt-backup` |
| `REHEARSAL_DIR_NAME` | `adopt-rehearsal` |
| `REHEARSAL_PROJECT_NAME` | `note-cue-rehearsal` |
| `REHEARSAL_SUBNET` / `REHEARSAL_APP_IP` | `172.29.253.0/24` / `172.29.253.2` |
| `REHEARSAL_MEMORY_LIMIT` | `512m` |
| `MIN_AVAILABLE_MEMORY_MB` | `600`，取 `/proc/meminfo` 的 `MemAvailable` |
| `ADOPT_IMAGE_RESERVE_GB` | `5` |
| `IMAGE_PULL_TIMEOUT_SECONDS` | `1800`，每个镜像 |
| `STOP_TIMEOUT_SECONDS` | `60` |
| `OLD_SITE_WAIT_SECONDS` | `180` |
| `ORIGIN_REFUSED_STATUS` | `403` |
| `LOCAL_SITE_URL` | `http://127.0.0.1:8000/login` |

现有退出码 0 / 1 / 64 / 75 含义不变。`DEFAULT_RELEASE_BASE_URL`、`DEFAULT_IMAGE_PREFIX`（`consts.py:162-163`）**不改**：安装命令总会显式传地址。

## 6. 第一部分：启用签名发布（A，部分由用户操作）

### 6.1 生成密钥（主 agent，在用户本机）

```bash
mkdir -m 700 -p ~/note-cue-release-key
ssh-keygen -q -t ed25519 -N '' -C note-cue-release -f ~/note-cue-release-key/release
awk '{print "note-cue-release namespaces=\"release@note-cue\" " $1 " " $2}' ~/note-cue-release-key/release.pub
```

- 只允许显示第三条的输出（公钥）。私钥文件 `release` 不得 `cat`、不得出现在任何命令输出里。
- 私钥留在 `~/note-cue-release-key/release`（目录 0700、文件 0600）作为备份，由用户自行转存到密码管理器。**丢了就没法再给已装的服务器发更新。**
- 已存在同名文件时不覆盖，停下来问用户。

### 6.2 建环境、放私钥（主 agent，用 `gh`）

1. 建环境 `release`：审批人是仓库所有者本人，不勾 Prevent self-review；部署分支只允许 `main`。
2. 私钥从文件经标准输入写进该环境的 secret `RELEASE_SIGNING_KEY`（`gh secret set RELEASE_SIGNING_KEY --env release < 文件`）。**不放仓库级 Secrets。**
3. 核对：环境的保护规则与分支策略符合上面两条；secret 列表里有这个名字。

流水线不需要别的 secret；推镜像用自带的 `GITHUB_TOKEN`。

### 6.3 公钥入库

主 agent 用 6.1 的公钥行替换 `deploy/node/allowed_signers` 的占位内容，行尾不加注释，推送到 `feat/gmail-ui`。hub 自动部署完成后，hub 与镜像站都有了公钥。这个文件不属于任何实现会话。

### 6.4 `release.yml` 的改动

顶层 `env` 改为：

```yaml
env:
  # 推送与匿名拉取检查用
  IMAGE_PREFIX: ghcr.io/xiaoclovemoney
  # 写进安装脚本的默认值；页面给出的命令会显式覆盖
  NODE_IMAGE_PREFIX: notice.xiaoclab.top/xiaoclovemoney
  NODE_RELEASE_BASE_URL: https://notice.xiaoclab.top/releases
```

- `Build release files` 一步：`--image-prefix "$NODE_IMAGE_PREFIX"`、`--release-base-url "$NODE_RELEASE_BASE_URL"`。
- 推送、复制、匿名检查继续用 `IMAGE_PREFIX`。签名、清单内容、`tools/build_release.py` 的参数都不变。

### 6.5 `ci.yml` 的改动

- 整个删除 `deploy` 任务（`:95-144`）。其余任务不动。
- 删除 `tests/test_deploy_script.py` 里的 `test_workflow_uploads_the_whole_deploy_directory`，改为断言 `ci.yml` 的 `jobs` 里没有 `deploy`，且全文不出现 `DEPLOY_SSH_KEY`。
- `deploy/deploy.sh` 不带 `--node` 的用法**保留**：自己从源码部署的人还在用。

### 6.6 镜像站怎样开始工作

不改镜像站代码。公钥部署到美国服务器、发布页有第一个正式版本之后，下一次定时同步（每 30 分钟）会存入文件、复制镜像，齐全后才切 `latest`。等不及就在美国服务器运行 `sudo systemctl start note-cue-mirror-sync.service`。

### 6.7 验收

1. `release` 流水线五个阶段全绿，`sign` 停下来等过人工批准。
2. 发布页有 `manifest.json`、`manifest.json.sig`、`install.sh`、`bundle.tar.gz`。
3. `https://notice.xiaoclab.top/releases/latest/download/manifest.json` 返回 200，内容与 GitHub 上的逐字节相同，用公钥验签通过。
4. 经镜像站按清单摘要能取到 `note-cue`、`llbot-slot`、`proxy-slot` 三个镜像的 amd64 版。
5. 管理后台「版本发布」页显示该版本。

## 7. 第二部分：安装与更新改走镜像站（B）

### 7.1 服务接口

新文件 `src/note_cue_hub/service/release_address_service.py`：

```python
@dataclass(frozen=True, slots=True)
class ReleaseAddresses:
    source_url: str
    node_release_base_url: str
    node_image_prefix: str


class ReleaseAddressService:
    def __init__(self, session_factory, audit, hasher, totp, settings: HubSettings) -> None: ...
    async def load(self, session: AsyncSession) -> ReleaseAddresses: ...
    async def update(
        self, actor: AdminActor, form: ReleaseAddresses, reauth: Reauth, request: Request | None = None
    ) -> None: ...
```

- `load`：数据库里的值不合法时用兜底值，并记 WARNING，只写键名。
- `update`：需要 `HubPermission.RELEASE_MANAGE`；**任何改动都要二次验证**；三项一起保存，某项为空串表示恢复兜底值；写审计 `HubAuditAction.RELEASE_ADDRESS_CHANGE = "release.address_change"`，明细是三个新值。地址不是秘密，可以完整记录。
- `ReleaseSource.load_latest` 改为 `load_latest(base_url: str)`；`LoadManifest = Callable[[str], ReleaseManifest]`。`ReleaseService.sync` 每次先取 `source_url` 再下载，改完设置下次同步就生效，不用重启。
- `NodeService` 去掉 `release_base_url` 参数，改收 `ReleaseAddressService`。`download_prefix` 属性改为 `async def load_download_prefix(self) -> str`。

### 7.2 校验

| 项 | 规则 |
|---|---|
| 两个网址 | `normalize_url`，只收 `https`，最长 512；再整体匹配 `^https://[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?(:[0-9]{1,5})?(/[A-Za-z0-9._/-]*)?$`（与安装脚本的 `URL_PATTERN` 相同，由测试核对） |
| 镜像前缀 | 新增公开函数 `note_cue_release.manifest.is_image_prefix(value: str) -> bool`，`image_reference` 改用它；不接受末尾斜杠 |

`.env.hub` 里的值用同样的规则，不合格就拒绝启动。

### 7.3 页面

`/admin/system` 在「版本灰度」卡片之后加「发布地址」卡片，只有 `RELEASE_MANAGE` 可见。

- 表单 `POST /admin/system/release-address`，字段 `release_source_url`、`node_release_base_url`、`node_image_prefix`、`reauth_code`、`totp_code`，带 CSRF。口令框一直显示。
- 每个输入框的占位文字是当前兜底值，旁边标「网页设置」或「默认值」。
- 出错时留在原页，保留填过的内容，不回显口令与验证码。复用 `run_sensitive_action` 与现有灰度表单的写法。
- 提示文字：「改了只影响之后生成的命令。已经装好的服务器要重新登记才会换地址。」
- `templates/admin/_admin.html` 的审计名称表加一行：`'release.address_change': '修改发布地址'`。

### 7.4 命令格式（四个会话共用，逐字一致）

安装：

```bash
curl -fsSL https://notice.xiaoclab.top/releases/download/<版本>/install.sh -o note-cue-install.sh \
  && echo "<校验值>  note-cue-install.sh" | sha256sum -c - \
  && sudo bash note-cue-install.sh https://<管理后台网址> \
  --release-base-url https://notice.xiaoclab.top/releases \
  --image-prefix notice.xiaoclab.top/xiaoclovemoney
```

重新登记：

```bash
sudo note-cue-node enroll https://<管理后台网址> --release-base-url <节点发布页> --image-prefix <节点镜像前缀>
```

- 页面生成的是一行；文档里按上面折行，折行处都是「反斜杠、换行、两个空格」，现有测试的替换规则因此照旧可用。
- 每一段继续用 `shlex.quote`。
- `install_command(release, addresses, hub_url)`、`enroll_command(addresses, hub_url)`。
- `NodeCommand` 增加 `adopt: str`：安装命令后面加 ` --adopt ~/note-cue`；没有可装版本时为空串。
- 向导第 2 步在 `node.version` 为空且 `command.adopt` 非空时，多一个折叠块「这台服务器上已经在用 notice·cue？」，显示这条命令，并写明「先在命令末尾加 `--check` 运行一次，只检查，不改动」。P4 硬约束 55 的禁用词照旧。
- 向导「运行之前看一眼」补一句：「第一次安装，请再到 GitHub 发布页核对一次校验值。」

### 7.5 已有节点

更换地址用重新登记命令。hub 不经心跳下发地址。南京是第一台节点，没有存量。

### 7.6 上线时的设置

代码默认值已经让节点走镜像站，不需要额外操作。hub 的 `release_source_url` 先保持 GitHub；§6.7 验收通过后，在网页上改为镜像站发布页。这样 hub 只会看到镜像站已经备齐的版本，不会推荐节点还拉不到的版本。

## 8. 第三部分：外部入口与部署脚本（C）

### 8.1 信任链

```
浏览器 → EdgeOne（写入 EO-Connecting-IP 与回源头）
      → 宿主机 nginx 443（回源头不符返回 403；清掉 X-Origin-Auth；透传 Host 与 EO-Connecting-IP）
      → 127.0.0.1:8000 → docker 端口映射 → app（对端 = 172.29.254.1）
```

三个安全前提，缺一个就不接管：

1. 应用只绑定 `127.0.0.1:8000`。
2. nginx 拒绝没有回源头的请求。
3. 应用只在对端是 `172.29.254.1` 时才读 `EO-Connecting-IP`。

### 8.2 新文件 `deploy/compose.external.yaml`

```yaml
services:
  app:
    environment:
      WEB_HTTPS_ONLY: "true"
      CLIENT_IP_HEADER: EO-Connecting-IP
      TRUSTED_PROXY_CIDRS: 172.29.254.1/32
  # compose.node.yaml 给它写了镜像但没写 profile；外部入口不用它，没有服务启用这个 profile
  caddy:
    profiles: !override ["external-off"]
networks:
  default:
    ipam:
      config:
        - subnet: 172.29.254.0/24
          gateway: 172.29.254.1
```

端口沿用 `compose.yaml` 的 `127.0.0.1:8000:8000`，不重复写。三项取值与 `compose.deploy.yaml` 一致，由测试核对。这个文件会随发布包下发，不用改打包规则。

### 8.3 脚本改动

| 位置 | 改动 |
|---|---|
| `lib.sh` 常量 | `EXTERNAL_COMPOSE="deploy/compose.external.yaml"` |
| `load_options` | 读 `DEPLOY_EXTERNAL_PROXY` 到 `HAS_EXTERNAL` |
| `build_compose` | `HAS_EXTERNAL=true` 时，在 `NODE_COMPOSE` **之后**、槽位文件之前加入；**文件不存在就失败**，不能悄悄跳过 |
| 服务器分支（不带 `--node`） | `HAS_EXTERNAL=true` 时拒绝：「DEPLOY_EXTERNAL_PROXY 只用于节点」 |
| `setup_node` | `DEPLOYED_PATHS` 加 `EXTERNAL_COMPOSE` |
| `check_node_options` | 要求 `HAS_PUBLIC` 与 `HAS_EXTERNAL` 恰好一个为 `true`；都没有时沿用现有提示，都有时提示「DEPLOY_PUBLIC 与 DEPLOY_EXTERNAL_PROXY 只能开一个」 |
| `check_required_variables` | 外部入口时要求 `NOTE_CUE_DOMAIN` 与 `WEB_HTTPS_ONLY` |
| `pull_release_image` | `caddy` 仅在 `HAS_PUBLIC=true` 时拉取 |
| `print_plan` | 加一行 `external=<true/false>` |
| 健康检查 | 不改：`HAS_PUBLIC=false` 时已经会查 `127.0.0.1:8000/login`（`deploy.sh:384-388`） |

### 8.4 修复自动回退缺陷

原因是用节点模式直接覆盖一个非节点部署，回退时缺文件。**改为从入口拒绝，让这种现场不会产生**：

- `steps.sh` 新增 `refuse_legacy_deployment`。`action=deploy` 时，在 `pull_images` 之前、`refuse_pending_journal` 之后调用。
- 条件：项目 `note-cue` 有 `app` 或 `llbot` 容器（含已停止，不含一次性容器），且部署目录没有 `deploy/compose.node.yaml`。
- 动作：不改任何东西，失败；错误码 `internal`；文字：「这台服务器上有不是节点方式部署的 note-cue，请用 note-cue-node adopt 接管」。
- 正常更新、第一次安装、`--rollback`、`--recover` 都不受影响。

**终态约定**：`deploy.sh --node` 的自动回退只有两种结果，回到上一个**节点**版本，或第一次安装放弃（数据库已恢复，`app` 容器已删除，`failed`）。从旧部署过来的恢复全部由 `adopt` 负责（§9.6）。

### 8.5 `db_guard.py`

`check --node` 且数据库是 `single_user` 状态时，另外要求：

1. `OWNER_USERNAME`、`OWNER_EMAIL` 通过现有的 `owner_problems`。
2. 库里有看板口令哈希，或 `DASHBOARD_PASSWORD` 非空。

不满足就按现有方式列出并失败。全新节点的检查不变。

## 9. 第三部分：接管命令（D）

### 9.1 用法

```
note-cue-node adopt --check     --from <目录> --domain <域名> [地址参数]
note-cue-node adopt --rehearse  --from <目录> --domain <域名> --owner-username <名> --owner-email <邮箱>
                                --version <v> --sequence <n> [地址参数]
note-cue-node adopt             --from <目录> --domain <域名> --owner-username <名> --owner-email <邮箱>
                                --version <v> --sequence <n>
note-cue-node adopt --status
note-cue-node adopt --undo      [--confirm <域名>]
note-cue-node adopt --finish    [--confirm <域名>]
```

- 地址参数是 `--release-base-url`、`--image-prefix`。没有 `config.json` 时 `--check`、`--rehearse` 必须带；有就用配置里的。
- 六种用法互斥；缺参数或多参数返回 64。没给的 `--domain`、`--owner-*` 在终端上询问；没有终端就返回 64，不空等。
- `--undo`、`--finish` 要核对域名：终端上询问，或用 `--confirm`。不一致就不动，返回 1。
- 除 `--status` 外都持有操作锁（正忙返回 75）。
- 代码放 `adopt.py`（步骤）、`adopt_checks.py`（预检）、`adopt_rehearsal.py`（演练）、`adopt_state.py`（`adopt.json`）。`cli.py` 只解析与分发。

| 退出码 | 含义 | 网站 |
|---|---|---|
| 0 | 完成 | 正常 |
| 3 | 预检没过 | 旧部署照常运行 |
| 4 | 失败，已恢复旧部署 | 旧部署在运行 |
| 5 | 失败，且没能恢复 | 可能打不开；再运行 `adopt --undo` |
| 1 / 64 / 75 | 其他失败 / 用法 / 正忙 | 没有开始改动 |

输出逐行 `检查名：通过` 或 `检查名：没过：<原因>`；日志写 `/var/log/note-cue-node/node.log`。都不得含 `.env` 的值、邮箱、安装码。

### 9.2 预检

全部只读，一次跑完再汇总。任意一项没过返回 3。

| # | 检查 | 通过条件 |
|---|---|---|
| 1 | 系统 | 有 systemd；架构在清单支持范围内；Docker ≥ 25.0；Compose ≥ 2.24.4；Docker 正在运行 |
| 2 | 旧目录 | 绝对路径；自身与 `.env`、`compose.yaml`、`deploy`、`data`、`releases`、`config` 都存在且不是符号链接；`data` 属主 uid 1000 |
| 3 | 旧部署形态 | 有 `deploy/compose.deploy.yaml`；没有 `deploy/compose.node.yaml`、`deploy/compose.slots.yaml`、`.deploy-journal` |
| 4 | 目标目录 | `/opt/note-cue` 不存在；旧目录的上级与 `/opt` 在同一文件系统，且旧目录不是挂载点 |
| 5 | 容器 | 项目 `note-cue` 恰好有 `app`、`llbot` 各一个，都在运行；标签 `com.docker.compose.project.working_dir` 等于旧目录；`app` 镜像是 `note-cue:<7–40 位哈希>` 且 `releases/<哈希>` 存在 |
| 6 | 端口 | `app` 只发布 `127.0.0.1:8000`；`llbot` 只发布在 `127.0.0.1` |
| 7 | 网络 | `note-cue_default` 的网段是 `172.29.254.0/24`、网关 `.1`；里面没有别的项目的容器 |
| 8 | `.env` 取值 | `SESSION_SECRET` ≥ 16 位；`DASHBOARD_PASSWORD`、`CALENDAR_TOKEN` 为空或 ≥ 16 位。只报键名 |
| 9 | `.env` 冲突 | 没有 `DEPLOY_PG=true`、`PROXY_SLOT_IMAGE`、`LLBOT_SLOT_IMAGE`、`COMPOSE_PROJECT_NAME`；`DATABASE_URL` 没有或等于 `sqlite+aiosqlite:///data/note_cue.db` |
| 10 | 数据库 | 只读打开 `data/note_cue.db`：`alembic_version` 等于 `SINGLE_USER_REVISION`；没有 `app_user` 表；`PRAGMA quick_check` 为 `ok` |
| 11 | 口令 | 库里 `dashboard_password_hash` 以 `scrypt$` 开头，或 `DASHBOARD_PASSWORD` 非空 |
| 12 | 源站校验 | 直连 `127.0.0.1:443`，SNI 与 `Host` 用给定域名，不带回源头，**必须返回 403**。只有这一项不校验证书 |
| 13 | 公网 | `https://<域名>/healthz` 正常，证书按系统校验 |
| 14 | 内存 | `MemAvailable` ≥ 600 MB |
| 15 | 硬盘 | `/opt`、`/var/lib`、Docker 数据目录所在分区，剩余 ≥ 10 GB + 备份大小 + 5 GB |
| 16 | 发布页与 hub | 能从节点发布页取到清单并验签；hub `/healthz` 正常 |
| 17 | 输入 | 域名、用户名、邮箱格式合格（给了才查） |

### 9.3 `adopt.json`

root 所有、0600、原子写、严格键集。不改 `state.json` 的格式。

| 键 | 含义 |
|---|---|
| `format` | `1` |
| `stage` | 见 §9.4 |
| `source_dir`、`source_uid`、`source_gid` | 旧目录与属主 |
| `old_tag` | 旧应用版本哈希 |
| `backup_dir` | 接管备份的绝对路径 |
| `domain`、`version`、`sequence` | 目标 |
| `started_at`、`finished_at` | 毫秒时间戳，没有时为 0 |

### 9.4 步骤

`stage` 在动手**之前**写入，表示「可能已经做到这一步」。

| 顺序 | stage | 做什么 |
|---|---|---|
| 1 | 不写 | 重跑全部预检。没有 `config.json` 时失败（还没登记）。记录同机其他容器与 `/etc/nginx` 文件的基线（§9.7） |
| 2 | 不写 | 取目标版本的清单并验签；按摘要拉取 `note-cue`、`llbot-slot`、`proxy-slot`，用 `docker pull <前缀>/<名>@sha256:…`；再查一次硬盘。**到这里旧网站一直在运行**，失败返回 1 |
| 3 | `stopping` | 忽略 `SIGHUP`；`SIGINT`、`SIGTERM` 转为失败处理。给旧应用镜像加标签 `note-cue-adopt:<old_tag>`。按标签停止并删除项目 `note-cue` 的容器，再删网络 `note-cue_default`。**停机从这里开始** |
| 4 | `backing_up` | 备份（§9.5），校验通过后写 `SHA256SUMS`，最后写 `COMPLETE` |
| 5 | `moving` | `rename(旧目录, /opt/note-cue)`；除 `data/` 外全部改为 `root:root`，不跟随符号链接；`.env`、`.env.save` 设 0600，目录 0755 |
| 6 | `configuring` | 改 `.env`（下表）；运行发布包里的 `gen_slots.py --node --count 1`；`data/llbot-slots`、`data/proxy-slots` 属主改为 uid 1000 |
| 7 | `installing` | `Runner.install(target)`，走与正常安装相同的验签、备份、迁移、启动、健康检查 |
| 8 | `verifying` | §9.7 的本机检查 |
| 9 | `done` | 启用三个定时与路径单元，上报一次，打印下一步 |

`.env` 只改这些键，其余原样保留：

| 键 | 值 |
|---|---|
| `NODE_MODE`、`WEB_HTTPS_ONLY`、`DEPLOY_EXTERNAL_PROXY` | `true` |
| `DEPLOY_PUBLIC` | `false` |
| `SLOT_MANIFEST_PATH` | `data/llbot-slots/slots.json` |
| `NOTE_CUE_DOMAIN` / `PUBLIC_BASE_URL` | `<域名>` / `https://<域名>` |
| `OWNER_USERNAME` / `OWNER_EMAIL` | 用户给定 |
| `SETUP_CODE_HASH` | 随机开通码的哈希；明文直接丢弃，不显示。owner 已有口令，用不到它 |

- `set_env_values` 的字符白名单改为 `[A-Za-z0-9._:/@+-]*`。
- `gen_slots.py` 取自已验签并解开的发布包。第 2 步除了清单，还要按 `Updater` 的规则下载并核对发布包，解到只有 root 能读的临时目录，供第 6 步用；第 7 步照常由 `Updater` 重新下载核对，不另开捷径。
- 第 3 步之后写终端失败（连接断开）只记日志，不算失败。
- 任何一步异常：自动执行 §9.6，成功返回 4，失败返回 5。

**再次运行 `adopt`**

| 现有 stage | 行为 |
|---|---|
| 没有文件，或 `undone` | 正常开始 |
| `stopping` ～ `verifying`（上次被杀或断电） | 先自动撤回，返回 4 或 5。不接着往下做；确认旧站正常后再运行一次 |
| `undoing` | 继续撤回 |
| `done` | 打印「已经接管完成」，返回 0 |

断电重启后旧容器已删除，不会自己起来，要人工再运行一次。停机窗口内主 agent 必须全程看着。

### 9.5 接管备份

`/var/lib/note-cue-node/adopt-backup/<UTC 时间>/`，root 所有，目录 0700、文件 0600。在旧容器全部停掉之后制作。

| 内容 | 说明 |
|---|---|
| `data/note_cue.db` 及 `-wal`、`-shm` | 原样复制；另打开一份副本跑 `PRAGMA integrity_check`，不动这份 |
| `data/llbot/` | QQ 登录态与 `webui_token.txt` |
| `.env`、`.env.save`、`compose.yaml`、`deploy/`、`config/` | 原样，另记权限与属主 |
| `releases/<old_tag>/` | 旧版本源码 |
| `SHA256SUMS`、`COMPLETE` | 没有 `COMPLETE` 的备份不能用来恢复 |

不含 `data/records`、`data/backups`：接管与新版本都不改它们。备份里有全部密钥与 QQ 登录态，与 `.env` 同等敏感。

### 9.6 撤回

自动失败处理与 `--undo` 用同一段代码。每步可重复执行，先看现状再动手。

1. stage 写 `undoing`。停用三个单元（没启用过就跳过）。
2. 按标签停止并删除项目 `note-cue` 的容器与网络 `note-cue_default`。**停不掉就返回 5，不碰数据库。**
3. `/opt/note-cue` 存在且旧目录不存在时：
   1. 备份有 `COMPLETE` 时，核对 `SHA256SUMS`；不符返回 5。
   2. 把现在的 `data/note_cue.db*`、`data/llbot-slots`、`data/proxy-slots` 移到备份目录的 `after-adopt/`（里面已有同名文件说明上次移过，不再覆盖）；从备份**复制**数据库文件回去，先写临时名再改名，属主 uid 1000。
   3. 用备份替换 `.env`、`.env.save`、`compose.yaml`、`deploy/`、`config/`；`releases/<old_tag>` 已被清理时从备份放回；删除 `releases/<新版本>` 与 `.deploy-*`。
   4. 除 `data/` 外的属主改回记录的 uid、gid，再 `rename` 回旧目录。
   5. 备份没有 `COMPLETE` 说明还没走到移动那一步；此时若目录已被移动，属于异常，返回 5。
4. 旧目录与 `/opt/note-cue` 同时存在时（例如旧 CI 又建了一个空目录）：旧目录里没有 `.env` 与 `data` 才把它改名为 `<旧目录>.stray-<UTC 时间>`，否则返回 5。
5. 应用镜像不在时，用 `note-cue-adopt:<old_tag>` 重新打上 `note-cue:<old_tag>`。
6. 在旧目录运行：`NOTE_CUE_TAG=<old_tag> docker compose -f compose.yaml -f deploy/compose.deploy.yaml --profile llbot up -d --no-build --pull never`。
7. 180 秒内等 `127.0.0.1:8000/login` 返回 200，否则返回 5。
8. 重置 `state.json`：没有当前版本、没有进行中的操作；最高序号设为「接管版本序号 − 1」（最小 0）。保留 `config.json`，再次接管不用重新登记。
9. stage 写 `undone`。

**终态**：目录、配置、数据库都回到停机那一刻，旧版本在运行。`after-adopt/` 留着新版本产生的数据。

- 接管后产生的数据在旧版本里看不到。
- QQ 若已在新槽位登录过，旧登录态可能失效，撤回后也许要在旧看板重新扫码。
- `done` 之后随时可以 `--undo`，直到运行 `--finish`。中间更新过版本也可以，恢复的始终是接管前的数据库。
- `note-cue-node rollback` 在接管后第一次更新之前不可用（没有上一个节点版本），提示文字要指向 `adopt --undo`。

`--finish`：只在 `done` 时可用。删除接管备份、`note-cue-adopt:<old_tag>` 标签与 `adopt.json`。之后不能再撤回。

### 9.7 接管后的检查

自动执行，前五项不过就撤回：

1. 项目里只有 `app`、`slot1-egress`、`slot1-llbot` 三个容器，都在运行；没有 `llbot`、`caddy`。
2. `app` 只发布 `127.0.0.1:8000`；另两个不发布端口。
3. `127.0.0.1:8000/login` 返回 200。
4. 直连 nginx 不带回源头仍返回 403。
5. 数据库 `app_user` 有且只有一个 owner，用户名等于给定值，口令哈希非空。
6. 公网 `https://<域名>/healthz` 在 120 秒内正常。没过只**警告**并打印撤回命令：可能是公网一时不通。
7. 与基线相比，其他项目的容器都在运行且 ID 没变，`/etc/nginx` 下文件的哈希没变。没过只**警告**并列出：可能是别人同时在操作。哈希与路径可以打印，文件内容不行。

### 9.8 `setup`、`doctor` 与更新

| 命令 | 外部入口时 |
|---|---|
| `setup` | 没装好时拒绝，提示用 `adopt`；已装好时行为不变 |
| `doctor`「域名」 | 只要求有解析记录，不比较 IP；仍访问 `/healthz` |
| `doctor`「网址与证书」 | 提示改为「请检查本机的反向代理与 CDN」，不再提放行 80/443 |
| `doctor` 新增「应用端口」 | 只绑定 `127.0.0.1` 才正常 |
| 后续更新 | 与普通节点完全相同 |

## 10. 安装脚本（D，`install.template.sh`）

```
sudo bash note-cue-install.sh <hub 网址> [--release-base-url <网址>] [--image-prefix <前缀>]
     [--adopt <旧目录> [--check | --rehearse] [--domain <d>] [--owner-username <u>] [--owner-email <e>]]
```

- 五个占位符不变。常量 `RELEASE_BASE_URL`、`IMAGE_PREFIX` 改名为 `DEFAULT_RELEASE_BASE_URL`、`DEFAULT_IMAGE_PREFIX`，参数覆盖它们。网址用 `URL_PATTERN`，前缀用与 `is_image_prefix` 相同的规则；不合格返回 64。
- 支持的系统加 **`ubuntu 26.04`**。只有已经装好 Docker 时才接受；没有 Docker 就提示先自行安装（Docker 官方源对 26.04 的支持没有核对过）。
- 外部入口的节点再次运行安装脚本时（`/opt/note-cue/.env` 里 `DEPLOY_EXTERNAL_PROXY=true`），跳过 `check_ports`。
- **不带 `--adopt`**，但发现项目 `note-cue` 的容器工作目录不是 `/opt/note-cue` 时，在改动之前失败，并打印实际目录与 `--adopt` 的用法。

`--adopt` 时的差异：

| 步骤 | 行为 |
|---|---|
| 1 检查服务器 | 不查端口。`/opt/note-cue` 必须不存在；例外是 `adopt.json` 的阶段不是 `undone`，这时跳过后面的步骤，直接调用 `note-cue-node adopt`，由它按 §9.4「再次运行」处理 |
| 2 软件 | **不运行 `apt`，不启动也不启用 Docker**，只检查 `curl`、`python3`、`ssh-keygen`、CA 证书、Docker 与 Compose 版本；缺了就失败并说明 |
| 3 下载核对 | 不变。`create_directories` 不建 `/opt/note-cue` 下的任何东西。安装更新程序与单元文件，不启用 |
| `--check` / `--rehearse` | 在这里调用对应的 `adopt` 命令，然后以它的退出码结束。不登记，不需要安装码 |
| 4 基本设置 | 跳过 |
| 5 登记 | 先跑 `adopt --check`，通过后才读安装码，免得浪费。已登记就跳过。**不启用定时器** |
| 6 | 调用 `note-cue-node adopt …`，再以它的退出码结束（不用 `exec`，否则临时目录不会清理） |
| 7 | 由 `adopt` 打印：新的登录用户名、「口令用原来的看板口令」、「第一次请登录原来的 QQ 号」 |

安装码从标准输入读一行，可以经 `ssh` 管道送入，不出现在命令行。

## 11. 数据库与迁移

- 前台与 hub **都不新增迁移**。接管只运行现有的 `alembic upgrade head`，起点必须是 `e6b1c4d8f203`。
- 单用户 → 多用户一步到位，不先部署一次多用户服务器模式。多一步就多一次停机，且中间状态还要另写接管规则。

| 数据 | 结果 |
|---|---|
| 事务、群消息、群分级、反馈、用量、推送记录 | 全部归 owner |
| 看板口令 | 成为 owner 口令，不要求修改；登录时多填用户名 |
| 看板上保存的密钥 | `SESSION_SECRET` 不变，照常可用 |
| 已有登录会话 | 全部失效，要重新登录并开启二步验证 |
| 日历订阅 | 地址继续可用 |
| QQ 登录 | 0 号槽位停用，在 1 号槽位重新填 Auth Token 并扫码。**不得把 `data/llbot` 复制到 `data/llbot-slots/1`** |
| QQ 历史 | 归第一个登录的号码，所以**第一次必须登录原来的 QQ** |
| 停机期间的群消息 | 登录后自动补，上限一天、每群 1000 条 |

## 12. 文件归属

一个文件只属于一个会话。要改别人的文件时，写进交付说明，由主 agent 转交。

| 会话 | 独占文件 |
|---|---|
| **A** | `.github/workflows/release.yml` `.github/workflows/ci.yml`；`README.md` `docs/release.md` `docs/mirror.md` `docs/roadmap.md`；`tests/test_release_workflow.py` `tests/test_deploy_script.py` |
| **B** | `src/note_cue_hub/` 下 `config.py` `app_context.py` `consts/setting_consts.py` `consts/auth_consts.py` `service/release_address_service.py`（新）`service/release_source.py` `service/release_service.py` `service/node_service.py` `api/node_routes.py` `api/admin_system_routes.py` `templates/admin/system.html` `templates/admin/_admin.html` `templates/nodes/step_command.html`；`src/note_cue_release/manifest.py`；`deploy/hub/env.hub.example`；`docs/hub-deploy.md`；`tests/hub/` 全部；`tests/release/` 全部 |
| **C** | `deploy/lib.sh` `deploy/deploy.sh` `deploy/db_guard.py` `deploy/compose.external.yaml`（新）`deploy/node/steps.sh`；`docs/deploy.md`；`tests/test_deploy_node.py` `tests/fakes_node_docker.py` `tests/test_db_guard.py` `tests/test_client_ip.py` `tests/test_deploy_external.py`（新） |
| **D** | `src/note_cue_node/` 全部；`deploy/node/install.template.sh` `deploy/compose.rehearsal.yaml`（新）；`docs/node.md` `docs/adopt.md`（新）；`tests/node/` 全部 `tests/test_node_install.py` `tests/e2e/` 全部 |
| 主 agent | `deploy/node/allowed_signers`、本文 |
| 谁都不改 | `deploy/compose.node.yaml` `deploy/compose.public.yaml` `deploy/compose.deploy.yaml` `deploy/compose.job.yaml` `compose.yaml` `deploy/gen_slots.py` `deploy/node/*.service` `*.timer` `*.path`、`deploy/hub/` 其余、`deploy/mirror/`、`src/note_cue_mirror/`、`src/note_cue/`、`migrations/`、`tools/build_release.py` |

**依赖与合并顺序**

- 四个会话同时开工，接口以本文为准。合并顺序 C → D → B → A，合并时跑全量测试。
- D 依赖 C 的 `DEPLOY_EXTERNAL_PROXY` 与 §8.4。D 的单元测试用假的 `Deployment`；端到端演练要等 C 合并。
- `tests/hub/test_install_command_docs.py`（B）核对 `README.md`、`docs/release.md`（A）与 `docs/node.md`（D）。**三方都合并前它会失败**，各自在交付说明里写明即可，不要去改别人的文件。
- 文档正则要求每份文档里以 `curl -fsSL …/install.sh` 开头的代码块**只有一个**：接管命令写成「在上面的命令末尾加 `--adopt …`」。

## 13. 各会话验收

通用：不降低现有测试的断言；`ruff`、`shellcheck` 通过；全量测试 SQLite 与 PostgreSQL 都通过；交付说明列出没有验证的部分。不提交、不推送，由主 agent 验收后处理。

### A

- 断言 `IMAGE_PREFIX` 仍是 ghcr，两个 `NODE_*` 等于 §5.1 的镜像站取值；`package` 任务打包用后者、匿名检查用前者。
- 断言 `ci.yml` 没有 `deploy` 任务，也不引用 `DEPLOY_*` secret；`test`、`audit`、`test-postgres` 都还在。
- 文档：`README.md` 删「push 到 main 自动部署」一段与相关 Secrets；安装命令换成 §7.4，核对说明改为镜像站地址加「首次安装到 GitHub 核对校验值」；支持的系统加 Ubuntu 26.04。`docs/release.md` 删「包括部署到服务器的那一步」，补「hub 部署公钥」与「镜像站同步」两步。`docs/mirror.md` 删顶部「还没切换」的说明。

### B

- 三项取值顺序各一例：网页值、环境变量、默认值；清空后恢复兜底；库里存了坏值时用兜底并记日志。
- 不合格的网址与前缀逐例拒绝：`http`、带账号、带查询串、末尾斜杠的前缀、大写前缀、超长、含空格与引号。
- 非 owner 看不到卡片，直接提交返回 403；没有二次验证不保存；CSRF 缺失被拒；审计有记录。
- 改 `source_url` 后，下一次 `sync` 用新地址，不需要重启。
- 安装、重新登记、接管三条命令逐字断言，并经 `shlex.split` 还原。
- 向导禁用词测试继续通过；接管折叠块只在没装好的服务器上出现。
- `tests/hub/test_boundary.py` 不改也能通过。
- `docs/hub-deploy.md` §9 与 `env.hub.example` 写明三项设置及网页优先。

### C

- 真实 `docker compose config`：外部入口启用的服务只有 `app` 与槽位；端口、三项环境变量、网段与 §8.2 一致；与 `compose.deploy.yaml` 的取值相同。
- `DEPLOY_PUBLIC` 与 `DEPLOY_EXTERNAL_PROXY` 四种组合的结果；服务器模式开外部入口被拒绝；缺 `compose.external.yaml` 时失败而不是跳过。
- 外部入口不拉 `caddy`；普通节点行为不变。
- **回退缺陷的复现测试**：部署目录是旧部署形态且有旧容器时，`--node` 失败；断言没有停容器、没有备份、没有改文件、没有调用 `compose up`。
- 外部入口的更新失败后自动回到上一个外部入口版本；断电后 `--recover` 的结果正确。
- `db_guard`：单用户库缺 owner 用户名、缺邮箱、没有任何口令，三种都拒绝；补齐后通过；全新节点不受影响。
- `docs/deploy.md`：§7.4 删「一键安装与自动更新还没有做」；第 9 节补外部入口；第 8 节指向 `docs/adopt.md`。

### D

- 预检 17 项每项至少一例没过，断言 `--check` 返回 3，且文件系统与假 Docker 都没有变化。
- 步骤 3～8 逐个注入失败、逐个注入「被杀后重跑」，断言最终文件内容、属主、数据库字节与旧容器启动参数都等于接管前。
- 备份校验不符、停不掉容器、旧站起不来，三种都返回 5，且不覆盖备份。
- 第 3 步之前任何失败都不停旧容器。
- 假 Docker 断言：没有任何不带项目标签的删除、`prune`、`restart`；LLBot 旧容器先删、新槽位后启动。
- N8 的写入位置白名单测试。
- 输出与日志里没有 `.env` 的任何取值、邮箱、安装码；凭据在运行期生成。
- `--undo` 之后能再次接管同一版本，且仍拒绝更旧的版本。
- 安装脚本：参数解析、26.04 有无 Docker 两种情况、`--adopt` 不调用 `apt` 与 `systemctl enable`、发现别处的旧部署时拒绝。
- `SINGLE_USER_REVISION` 等于多用户迁移的 `down_revision`，由测试核对。
- 端到端新增阶段 `adopt`：基础镜像 `ubuntu:26.04`，按 `origin/main` 的 `deploy.sh` 装好旧版，造数据，前面放一个校验回源头的 nginx，另起一个无关的 compose 项目；依次跑检查、接管、撤回、再接管、更新到下一版、更新失败回退；另跑步骤 4、6、7 断电。结束时断言无关项目没变。
- `docs/adopt.md`：给使用者的说明；`docs/node.md`：外部入口、接管、命令、系统列表，删「没有镜像站」。

## 14. 演练

两层，都过了才动生产。

**第一层：本机端到端**，见 §13 D 的 `adopt` 阶段。它验证移动目录、断电、撤回这些不能在生产机上试的动作。

**第二层：南京服务器上用生产数据副本**，由 `adopt --rehearse` 执行。它验证真实数据能否升级、真实网络能否拉镜像、内存够不够。

| 项 | 规定 |
|---|---|
| 目录 | `/var/lib/note-cue-node/adopt-rehearsal/`，root 0700 |
| compose 项目 | `note-cue-rehearsal`，用独立的 `deploy/compose.rehearsal.yaml`，不叠加生产的任何文件 |
| 服务 | 只有 `app`。**没有 LLBot，没有槽位**：同一个 QQ 两处在线会把生产踢下线 |
| 网络 | 独立网络 `172.29.253.0/24`，`internal: true`。**没有外网出口**，副本不会发邮件、推送或调用模型 |
| 端口 | **不占宿主机端口**，应用固定在 `172.29.253.2:8000`；浏览器查看用 `ssh -L 18000:172.29.253.2:8000 nanjing` |
| 内存 | `mem_limit` 与 `memswap_limit` 都是 512 MB；开始前 `MemAvailable` 不足 600 MB 就拒绝 |
| 重启策略 | `no` |
| 挂载 | 全部取自演练目录：`data/`、`config/`（只读），以及空的 `node/public`（只读）、`node/requests`，对应容器里的 `/app/node/…` |

步骤：

1. 跑预检；另查 `172.29.253.0/24` 没有被任何网络或路由占用。
2. 用 SQLite 在线备份接口（`sqlite3` 的 `backup()`）从运行中的库做一致副本；复制 `.env`（0600）与 `config/`。生产不停。
3. 验签清单，按摘要拉三个镜像，记下每个的耗时。这一步同时为正式接管预热。
4. 按 §9.4 的表改副本的 `.env`，但 `PUBLIC_BASE_URL=http://127.0.0.1:18000`、`WEB_HTTPS_ONLY=false`、不写 `SLOT_MANIFEST_PATH`。
5. 记录迁移前行数；在没有网络的一次性容器里跑 `alembic upgrade head`；记录迁移后行数与耗时。
6. 启动应用，在容器里查 `/healthz` 与 `/login`；记内存峰值。
7. 停止并删除演练的容器与网络。加 `--keep` 时保留，供人工登录核对，之后用 `adopt --rehearse --clean` 清理。`--clean` 同时删除副本目录。

通过条件：

- 迁移成功；`raw_message`、`notice_item`、`item_source`、`feedback`、`llm_usage`、`notification_log` 的行数不减少。
- 有且只有一个 owner，用户名正确，口令哈希非空。
- 应用健康，内存没有触顶。
- 生产容器的 ID 与启动时间没变，`https://note.xiaoclab.top/healthz` 全程正常。

行数减少或任何一项没过，就停下来查原因，不得接管。报告只含行数、耗时、结论，写到 `/var/lib/note-cue-node/adopt-rehearsal.json`。

## 15. 上线顺序与操作手册

「需确认」= 主 agent 动手前先得到用户同意。

| 步 | 谁 | 动作 | 过关条件 |
|---|---|---|---|
| 1 | 主 agent | §6.1、§6.2 | 环境 `release` 有审批人与 `RELEASE_SIGNING_KEY` |
| 2 | A～D | 开发、合并、第一层演练 | §13 全过 |
| 3 | 主 agent（需确认） | 公钥入库，推送 `feat/gmail-ui`，hub 自动部署 | hub 正常；镜像站日志不再是「还没有发布用的公钥」 |
| 4 | 主 agent（需确认） | **删除仓库 Secrets `DEPLOY_*` 五项** | `gh secret list` 里没有 |
| 5 | 主 agent（需确认） | 核对待合并内容里 `ci.yml` 没有 `deploy` 任务，再用**普通合并提交**合并到 `main` | `ci` 全绿；南京仍是 `86c4313e…` |
| 6 | 主 agent 触发，用户批准签名 | 发布 `v1.0.0`，勾「第一次发布」。`package` 会因镜像私有失败，把五个包改为 Public 后重跑失败的任务 | §6.7 第 1、2 项 |
| 7 | 主 agent | 等镜像站同步 | §6.7 第 3、4 项 |
| 8 | 用户 | 后台「系统设置」把 hub 的发布页改为镜像站；「版本发布」放行并推荐完成 | 能生成安装命令 |
| 9 | 主 agent | 南京 `--check`，再 `--rehearse` | §14 第二层全过 |
| 10 | 用户 | 定停机时间；给出用户名、邮箱；在后台新建服务器，生成命令与安装码 | — |
| 11 | 主 agent（需确认） | 接管 | 退出码 0，§9.7 全过 |
| 12 | 用户 | 登录、开二步验证、填 Auth Token、扫**原来的 QQ** | 见 §15.3 |
| 13 | 主 agent（需确认） | 删除南京 `authorized_keys` 里的 CI 公钥 | 只删那一行，先备份；`ssh nanjing` 仍能登录 |
| 14 | 用户 | 观察期后同意运行 `adopt --finish` | — |

第 4 步放在第 5 步之前，是双保险：即使 `ci.yml` 漏改，也连不上旧服务器。

### 15.1 主 agent 执行前的只读复查

```bash
ssh nanjing 'docker ps --format "{{.Names}}\t{{.Image}}\t{{.Ports}}\t{{.Status}}"'
ssh nanjing 'stat -c "%d %U %a %n" /home/ubuntu /opt /var/lib /home/ubuntu/note-cue; df -h /opt /var/lib; free -m; swapon --show'
ssh nanjing 'cut -d= -f1 /home/ubuntu/note-cue/.env | grep -v "^#"'
ssh nanjing 'docker network ls -q | xargs docker network inspect -f "{{.Name}} {{range .IPAM.Config}}{{.Subnet}}{{end}}"; ip route'
ssh nanjing 'python3 --version; sudo sqlite3 -version 2>/dev/null; docker version -f "{{.Server.Version}}"; docker compose version --short'
ssh nanjing 'curl -sk -o /dev/null -w "%{http_code}\n" --resolve note.xiaoclab.top:443:127.0.0.1 https://note.xiaoclab.top/login'
curl -s -o /dev/null -w "%{http_code}\n" https://note.xiaoclab.top/healthz
```

最后两条应是 `403` 与 `200`。不要用 `cat`、`docker inspect` 全文或 `nginx -T`：会打印密钥。

### 15.2 命令

先把后台给出的安装命令拆成下载、核对两段在南京执行，脚本放 `/home/ubuntu/note-cue-install.sh`。下文 `<公共参数>` 是：

```
https://notice.xiaoclab.top --release-base-url https://notice.xiaoclab.top/releases
--image-prefix notice.xiaoclab.top/xiaoclovemoney --adopt /home/ubuntu/note-cue --domain note.xiaoclab.top
```

```bash
# 只检查
ssh nanjing 'sudo bash note-cue-install.sh <公共参数> --check'
# 用副本演练，生产不停
ssh nanjing 'sudo bash note-cue-install.sh <公共参数> --rehearse --owner-username <用户名> --owner-email <邮箱>'
# 接管；安装码从标准输入送入，不写进命令
ssh -o ServerAliveInterval=30 nanjing 'sudo bash note-cue-install.sh <公共参数> --owner-username <用户名> --owner-email <邮箱>'
# 连接断了：重新连上看进度，不要直接再跑接管
ssh nanjing 'sudo note-cue-node adopt --status'
```

- 停机从「停止旧容器」到「新版本健康」。镜像已在演练时拉好，剩下的是备份、下载不到 8 MB 的发布包、迁移与启动；实际时长以演练记录为准。
- 退出码 3：什么都没变，按提示处理。4：旧站已恢复，读日志查原因，**不要马上重试**。5：立即运行 `adopt --undo --confirm note.xiaoclab.top`；仍是 5 就按 §16.2 人工恢复并告诉用户。

### 15.3 上线后核对

1. 用新用户名加原看板口令能登录；事务、群分级、设置都在。
2. 「管理 → 审计日志」里的登录来源是用户真实的公网 IP，不是 `172.29.254.1`。
3. 手机流量与电脑各登录一次，来源是两个不同的 IP。
4. 原来的 QQ 登录后，历史群消息仍归它名下；能收到新的群消息。
5. 日历客户端能刷新；邮件或 Bark 测试能收到。
6. 管理后台显示该服务器已装好、健康、1 个槽位；`sudo note-cue-node doctor` 全部正常。
7. GitLab 与其他站点能打开；`free -m` 可用内存没有明显低于接管前。

## 16. 回退

### 16.1 分阶段

| 出问题的时候 | 怎么退 |
|---|---|
| 发布流水线失败 | 不影响任何服务器；拒绝批准，或把版本标为预发布 |
| 镜像站没同步 | 旧部署不受影响；不进入第 8 步 |
| hub 新设置有问题 | 网页清空即恢复兜底；hub 部署失败由现有流程自动恢复 |
| 接管失败 | 自动撤回（退出码 4） |
| 接管成功后想退 | `sudo note-cue-node adopt --undo`，接管后产生的数据在旧版本里看不到 |
| 接管后某次更新失败 | 现有自动回退，回到上一个节点版本 |
| 合并到 `main` 后想退 | 只还原代码。旧通道不恢复：旧代码会被部署到新数据库上 |

### 16.2 `--undo` 也失败时的人工恢复

按 §9.6 的 2～7 步手工做，每一步先看现状。两条底线：

1. 不覆盖、不删除 `/var/lib/note-cue-node/adopt-backup/`。
2. 数据库没有恢复到备份之前，不启动旧版本：旧代码不能用新结构的库。

只允许操作项目 `note-cue` 的容器与网络。

## 17. 需用户本人操作的

1. 把 `~/note-cue-release-key/release` 转存到密码管理器（主 agent 生成并上传，§6.1、§6.2）。
2. 同意删除仓库 Secrets `DEPLOY_*`（主 agent 执行）。
3. 在 GitHub 上批准第一次发布的签名任务；镜像包改公开由主 agent 尝试，接口不支持时由用户在网页上改。
4. 后台改发布地址、放行版本、新建服务器并生成安装码（要口令与二步验证）。
5. 给出 owner 用户名（以后不能改）与邮箱，定停机时间。
6. 接管后登录、开二步验证、填 Auth Token、用原来的 QQ 扫码。

## 18. 待用户决定

| # | 问题 | 推荐 |
|---|---|---|
| 1 | 南京可用内存约 919 MB，建几个 QQ 槽位？ | **1 个**，与现在一样只登一个 QQ。每个空闲槽位约占 80–110 MB，登录后估计 200–300 MB（`docs/deploy.md:287`，未实测），开满 3 个可能挤占 GitLab |
| 2 | owner 用户名与邮箱 | 用户名以后不能改，3–32 位小写字母、数字、下划线；邮箱用常用的 |
| 3 | 接管备份留多久？ | **14 天**，确认正常后运行 `--finish`。备份含全部密钥，不宜长留 |

三项都不挡开发：第 1 项按推荐写成常量，第 2 项是运行参数，第 3 项是人工操作。

## 19. 待核对

都已按较安全的一侧设计；与实际不符时，预检会拒绝，不会改动生产。

| 项 | 状态 | 在哪一步核对 |
|---|---|---|
| `/home`、`/opt`、`/var/lib` 在同一文件系统 | 推断：只看到根分区 | §15.1；预检 4 |
| uid 1000 就是 `ubuntu` | 推断：库文件属主是 `ubuntu` | 预检 2 |
| nginx 对不带回源头的请求真的返回 403 | 看过配置，没有实测 | §15.1；预检 12 |
| 旧库的迁移版本是 `e6b1c4d8f203` | 按运行的提交推断 | 预检 10 |
| 看板口令哈希在库里 | 推断：用户一直在用看板 | 预检 11 |
| 南京经镜像站拉几百 MB 镜像的速度与稳定性 | 只测过小请求 | 演练第 3 步 |
| EdgeOne 对大响应的大小与时长限制 | 没查 | §6.7 第 4 项 |
| Ubuntu 26.04 自带命令（`stat`、`install`、`df`、`sync`、`sudo`）与脚本写法兼容 | 推断 | D 的 `ubuntu:26.04` 端到端 |
| 更新程序在 26.04 自带的 Python 上能跑 | 推断 | 同上；安装脚本自检 |
| Compose 2.40.3 与 5.4.0 对 `!override` 的结果一致 | 只测过 5.4.0 | C 用 2.40.3 再跑一次 |
| `internal: true` 时宿主机能访问容器地址 | 推断，本机 Docker 当时没开 | 演练第 6 步；不行就只用容器内检查 |
| EdgeOne 会覆盖客户端自带的 `EO-Connecting-IP` | 官方文档没写明，沿用现状 | §15.3 第 2、3 项 |
| CI 公钥在南京 `authorized_keys` 的哪一行 | 没看 | 第 13 步，只列指纹与备注 |
| 登录后一个槽位的真实内存占用 | 没测过 | §15.3 第 7 项 |
