# 管理后台自动部署与发布镜像站：开发契约

本文供两个实现会话并行开工：**A = 自动部署与入口，B = 镜像站**。节点协议、清单与签名以 `docs/design/multi-user/CONTRACT-P4.md` 为准，本文不改它们。

用词：

| 名称 | 含义 |
|---|---|
| **hub** | 管理后台（包 `note_cue_hub`，compose 项目 `note-cue-hub`） |
| **入口网关** | 本期新增的 Caddy 容器，服务名 `gateway`，宿主机只发布一个端口 |
| **部署入口** | root 所有的脚本 `/usr/local/sbin/note-cue-hub-deploy`，runner 账号唯一能经 sudo 运行的东西 |
| **常驻仓库 / 缓存仓库** | 容器 `registry-pinned` / `registry-cache` |
| **上游** | GitHub 发布页与 `ghcr.io/xiaoclovemoney` |
| **主会话** | 与用户对话、在服务器上操作的会话。A、B 都不连服务器 |

「实测」指 2026-12-26 起草时在本机用真的 Caddy 2.11.9 与 distribution 3.1.5 跑过；标 **待核对** 的见第 10 节。

## 1. 目标与范围

**做**

1. 推送 `main` 后（2026-12-28 起；此前是 `feat/gmail-ui`），GitHub 先跑检查，再由服务器上的自托管 runner 部署 hub；失败自动恢复旧版本。
2. 在同一台服务器上提供国内节点能用的发布文件与镜像。常驻「最新 1 个 + 历史 3 个」版本；更早的版本按原摘要从 ghcr.io 取回，保留 24 小时。
3. 两者共用域名 `notice.xiaoclab.top` 与一个非标准端口，由 EdgeOne 用 443 接入后回源。

**不做**

- 不碰服务器上另一个项目：`/opt/v2-hub`、compose 项目 `v2-hub`、账号 `github-runner`、它的网络与 runner，也不占 80 / 443。
- 不改节点更新程序、安装脚本、清单格式与 `release.yml`。
- 不在本机重新编译发布镜像：节点按签名清单里的摘要拉取，重编译的摘要必然不同。
- 不让安装命令、节点默认值、hub 的 `RELEASE_BASE_URL` 指向镜像站。本期只把镜像站建好并验证，下一期再切换。
- 不改 `compose.hub.yaml` 里 `caddy`（profile `public`）的行为。它与入口网关二选一。

## 2. 结构与数据流

```
浏览器 / 国内节点
   │ https://notice.xiaoclab.top（443）
   ▼
EdgeOne ── 加上 X-Origin-Auth 与 EO-Connecting-IP
   │ HTTPS 回源到服务器 8443
   ▼
┌─ 服务器 ─────────────────────────────────────────────────────────────┐
│ gateway（Caddy，tls internal，172.30.251.2）                          │
│   ├─ /v2/*        → registry-pinned ─404 或连不上─▶ registry-cache ──┼─▶ ghcr.io
│   ├─ /releases/*  → 静态目录 /opt/note-cue-mirror/releases（只读）    │
│   └─ 其余         → hub:8000（X-Real-IP）→ SQLite 或 PostgreSQL       │
│                                                                      │
│ note-cue-mirror-sync（普通账号，每 30 分钟）◀──验签、下载、复制镜像──┼── GitHub 发布页、ghcr.io
│   ├─ 写静态目录                                                       │
│   └─ 经 127.0.0.1:5010 写入或删除 registry-pinned                     │
│                                                                      │
│ runner（账号 note-cue-runner，不在 docker 组）◀── 领取任务 ──────────┼── GitHub Actions
│   └─ sudo note-cue-hub-deploy <提交>                                  │
│        └─ 取官方仓库 → 核对 → 导出 → deploy.sh → docker               │
└──────────────────────────────────────────────────────────────────────┘
```

**部署**：推送 → GitHub 机器上检查 → 自托管任务只执行一条 sudo → 部署入口从官方仓库取代码、核对提交 → 执行该提交里的 `deploy/hub/deploy.sh` → 构建、停旧、备份、启动、检查；失败则恢复。

**镜像站同步**：列出上游正式版本 → 逐个取清单并验签 → 下载文件并核对校验值 → 常驻版本的镜像按摘要复制进常驻仓库 → 切换 `latest` → 删掉不再常驻的镜像 → 每天一次垃圾回收。

**节点拉旧版本**：常驻仓库返回 404 → 网关改投缓存仓库 → 它从 ghcr.io 取回、核对摘要、存下并返回 → 24 小时后自动删除。

## 3. 硬约束与安全要求

### 3.1 威胁模型

GitHub 官方文档的说法是：自托管 runner「几乎不应该」用于公开仓库，因为任何人都能提 PR，而且机器可能被不可信代码**持久**控制（[Secure use reference](https://docs.github.com/en/actions/reference/security/secure-use)）。用户已决定使用，所以要按「总有一天会有人在 runner 账号下跑任意代码」来设计。

| 威胁 | 对策 |
|---|---|
| 外部 PR 新增一个 `runs-on` 指向我们标签的工作流 | 标签不是安全边界。①仓库已设为所有外部 PR 都要批准；②`runner-job-guard.sh` 在任何步骤之前核对任务来源，不符就让任务失败（3.2 第 3 条）；③账号权限最小 |
| runner 账号被控制后想拿 root | 不在 `docker`、`sudo`、`adm` 组；sudoers 只有一条；部署入口、它调用的一切文件与上级目录都归 root 且别人不可写 |
| 用部署入口部署恶意代码 | 入口不接受仓库地址、分支、路径，只接受一个提交哈希，并自己从写死的官方仓库取代码 |
| 重放有漏洞的旧版本 | 已部署的提交必须是新提交的祖先或同一个 |
| 从 runner 账号访问本机服务或云元数据 | systemd 单元用 `IPAddressDeny` 挡住回环、私有网段与 `169.254.0.0/16`，只放行本机 DNS |
| 部署日志泄露（公开仓库的 Actions 日志**谁都能看**） | 入口的标准输出只有固定步骤名、提交哈希与结果；构建输出、容器日志、命令报错只写服务器上的日志文件 |
| 绕过 EdgeOne 直连源站，伪造来源地址 | 网关核对 `X-Origin-Auth`，不符 403；云防火墙尽量只对 EdgeOne 回源网段放行 |
| 镜像站被当成公开代理 | 方法、仓库、引用形式都走白名单 |
| 上游被篡改 | 验签通过才镜像；镜像按签名清单里的摘要复制，节点还会再核对一次 |

**剩余风险，必须写进 `docs/hub-deploy.md`**：能推送受允许分支的人，等于拥有这台服务器的 root，包括 v2-hub 的数据。这是「推送即部署」的必然结果，应保护好 GitHub 账号与分支。批准外部 PR 的工作流之前，要先看它改没改 `.github/`。

### 3.2 硬约束

**自动部署**

1. `hub-deploy.yml` 只有 `push` 与 `workflow_dispatch`，不得出现任何 `pull_request*`、`workflow_run`、`issue_comment`。
2. 自托管任务只有一个步骤、一条命令，不 checkout、不用第三方 action、不读 secrets；`permissions: {}`。
3. 任务守卫（`ACTIONS_RUNNER_HOOK_JOB_STARTED`）要求以下全部成立，否则退出 1：`GITHUB_REPOSITORY` 是官方仓库；`GITHUB_EVENT_NAME` 是 `push` 或 `workflow_dispatch`；`GITHUB_REF` 是 `refs/heads/<允许的分支>`；`GITHUB_WORKFLOW_REF` 等于 `<仓库>/.github/workflows/hub-deploy.yml@<GITHUB_REF>`。
4. 部署入口只接受一个匹配 `^[0-9a-f]{40}$` 的参数，**校验全在脚本里做**。sudoers 里不用通配符或正则：Ubuntu 从 25.10 起默认用 sudo-rs，它只支持把通配符放在最后一个参数。
5. runner 的单元**不得**设 `NoNewPrivileges=`，也不得设会隐含它的选项（`RestrictSUIDSGID`、`SystemCallFilter`、`PrivateDevices`、`ProtectKernel*`、`RestrictNamespaces`、`LockPersonality`、`DynamicUser` 等），否则 sudo 失效。
6. root 不执行 runner 目录里的任何文件，因为那个目录归 runner 账号，可能已被改过。所以不用官方的 `svc.sh`，单元由我们自己写。唯一例外是第一次安装：压缩包核对校验值、由 root 解压之后，**改属主之前**运行 `bin/installdependencies.sh`。
7. 分支改写过历史（强制推送、压缩合并）时，入口会拒绝，这是防重放的正常结果。处理办法写进文档，不提供绕过参数。

**数据与 Docker**

8. 不运行任何全局清理命令：`docker system prune`、`image prune`、`builder prune`、`volume prune`。清理只按确切的镜像名。
9. 不运行 `docker compose down`；`up` 只作用于自己的项目。
10. 任何容器都不挂 Docker socket。
11. 动数据库之前必须先有核对过的备份；备份失败就不切换。

**密钥**

12. 密钥只在服务器的 `.env.hub`、`.env.gateway`（root 0600）里。不进仓库、日志、命令行参数；测试里的值在运行时生成。
13. 回源密钥放 `.env.gateway`，不放 `.env.hub`：后者整个注入 hub 容器，hub 不需要它。网关转发前删掉 `X-Origin-Auth`。
14. runner 注册令牌从标准输入读，经环境变量 `ACTIONS_RUNNER_INPUT_TOKEN` 交给 `config.sh`，不作为命令行参数（会出现在 `ps`）。

**镜像站**

15. 先验签再解析，任何 `ReleaseError` 都当作拒绝。
16. **垃圾回收不得带 `--delete-untagged`**：我们按摘要推送，全部镜像都没有标签，带上它会清空仓库。
17. 同步程序不以 root 运行，不在 docker 组。只有垃圾回收脚本以 root 运行，它不读取任何外来内容。
18. 不吞错误：某个版本失败时继续处理其他版本，最后以非 0 退出并逐条记日志。

**代码**

19. 不写魔法值；正则预编译；公开函数写文档注释；`subprocess` 用列表参数并设超时。Shell 用 `set -euo pipefail`，过 shellcheck，变量后面紧跟中文时写成 `${name}`，函数里的 `return` 带状态值。

## 4. 目录与文件布局

| 路径 | 属主 / 权限 | 内容 | 谁建 |
|---|---|---|---|
| `/opt/note-cue-hub/` | root 0755 | 部署目录 | A |
| `/opt/note-cue-hub/.env.hub` | root 0600 | hub 配置 | A |
| `/opt/note-cue-hub/.env.gateway` | root 0600 | 域名、端口、回源密钥 | A |
| `/opt/note-cue-hub/repository.git/` | root 0700 | 官方仓库的裸仓库 | A |
| `/opt/note-cue-hub/releases/<提交>/` | root 0755 | `git archive` 导出的源码 | A |
| `/opt/note-cue-hub/current` | root 符号链接 | 指向 `releases/<已上线的提交>`，原子替换。**B 只读引用** | A |
| `/opt/note-cue-hub/deploy/hub/` | root 0755 | 正在使用的 compose 与 Caddy 文件 | A |
| `/opt/note-cue-hub/data/hub/app/` | uid 1000，0700 | SQLite 数据 | A |
| `/opt/note-cue-hub/data/hub/gateway/{data,config}/` | root 0700 | 网关内部 CA 与证书 | A |
| `/opt/note-cue-hub/backups/` | root 0700，文件 0600 | 部署前的数据库备份 | A |
| `/etc/note-cue-hub/deploy.conf` | root 0644 | 仓库地址、允许的分支，无密钥 | A |
| `/var/lib/note-cue-hub/` | root 0755 | `deployed-commit`、`deployed.env`（只有 `HUB_TAG=<提交>`） | A |
| `/var/log/note-cue-hub/` | root 0700 | 每次部署一个日志文件 | A |
| `/run/lock/note-cue-hub-deploy.lock` | root 0600 | 部署锁 | A |
| `/usr/local/sbin/note-cue-hub-deploy` | root 0755 | 部署入口 | A |
| `/usr/local/libexec/note-cue-hub/runner-job-guard.sh` | root 0755 | 任务守卫 | A |
| `/etc/sudoers.d/note-cue-runner` | root 0440 | 唯一的 sudo 规则 | A |
| `/etc/systemd/system/note-cue-runner.service` | root 0644 | runner 服务 | A |
| `/var/lib/note-cue-runner/` | note-cue-runner 0700 | 账号主目录，`actions-runner/` 在里面 | A |
| `/opt/note-cue-mirror/` | root 0755 | 镜像站 | B |
| `/opt/note-cue-mirror/releases/` | A 先建 root 0755；B 改属主为 note-cue-mirror | 发布文件，网关只读挂载 | A 建，B 接管 |
| `/opt/note-cue-mirror/data/{pinned,cache}/` | root 0700 | 两个仓库的数据 | B |
| `/opt/note-cue-mirror/deploy/` | root 0755 | compose 与仓库配置 | B |
| `/etc/note-cue-mirror/mirror.env` | root 0644 | 镜像站配置，无密钥 | B |
| `/var/lib/note-cue-mirror/` | note-cue-mirror 0750 | 标记文件 `gc-requested`、临时文件 | B |
| `/run/note-cue-mirror/lock` | 目录 root:note-cue-mirror 0750，文件 0660 | 同步与垃圾回收互斥；由 tmpfiles.d 建 | B |
| `/etc/systemd/system/note-cue-mirror-{sync,gc}.{service,timer}` | root 0644 | 定时任务 | B |

`/opt/note-cue-mirror/releases/` 内部：

```
download/v1.4.0/{manifest.json,manifest.json.sig,bundle.tar.gz,install.sh}
latest/download  →  ../download/v1.4.0        相对符号链接，原子替换
```

`allowed_signers` 不镜像：它没有签名保护，从镜像站取公钥来核对镜像站的文件没有意义。

## 5. 常量、配置与默认值

### 5.1 两边共用（在此定死，改动要两边同时改）

| 名称 | 值 | 谁定义 |
|---|---|---|
| 域名 | `notice.xiaoclab.top` | A，`.env.gateway` |
| 宿主机端口 / 容器端口 | `8443` / `8443` | A |
| 网关服务名、固定地址 | `gateway`，`172.30.251.2`（hub 项目的 `edge` 网络） | A |
| 共用网络 | `note-cue-mirror`，`172.30.252.0/28`，普通 bridge | A 的初始化脚本创建；两边 compose 都写 `external: true` |
| 常驻仓库 | 服务名与网络别名 `registry-pinned`，容器内 `:5000`，宿主机 `127.0.0.1:5010` | B |
| 缓存仓库 | 服务名与网络别名 `registry-cache`，容器内 `:5000`，不发布端口 | B |
| 静态目录 | `/opt/note-cue-mirror/releases` → 网关内 `/srv/releases:ro` | A 挂载，B 写入 |
| 对外镜像前缀 / 发布页基址 | `notice.xiaoclab.top/xiaoclovemoney` / `https://notice.xiaoclab.top/releases` | 由上面推出 |
| 仓库白名单 | `xiaoclovemoney/` 加 `note_cue_release.consts.IMAGE_NAMES` 的五个名字 | A 写在 Caddyfile，**由测试与 `IMAGE_NAMES` 核对** |
| 已部署源码 | `/opt/note-cue-hub/current` | A |

网关地址沿用 `172.30.251.2`，所以 `CLIENT_IP_HEADER`、`TRUSTED_PROXY_CIDRS` 用 `compose.hub.yaml` 的默认值，不用改。它与 `public` 的 `caddy` 地址相同，两者不能同时启用。

### 5.2 A 的配置

| 名称 | 默认 | 位置 |
|---|---|---|
| `REPOSITORY_URL` | `https://github.com/xiaocLoveMoney/note-cue.git` | `deploy.conf` |
| `REPOSITORY_NAME` | `xiaocLoveMoney/note-cue` | `deploy.conf`，任务守卫用 |
| `ALLOWED_BRANCHES` | `feat/gmail-ui main` | `deploy.conf` |
| `GATEWAY_DOMAIN`、`GATEWAY_PORT` | `notice.xiaoclab.top`、`8443` | `.env.gateway` |
| `GATEWAY_ORIGIN_SECRET` | 初始化时生成，64 位十六进制 | `.env.gateway` |
| `KEEP_RELEASES` / `KEEP_BACKUPS` | 3 / 5 | `deploy.sh` 常量 |
| `HEALTH_TIMEOUT_SECONDS` | 120 | `deploy.sh`，环境变量可改 |
| `FETCH_TIMEOUT_SECONDS` | 300 | 部署入口常量 |
| `RUNNER_VERSION`、`RUNNER_SHA256` | `2.339.1`、`54f810059f43463d2caf9d57fec2fc04fab8f57fd207c6d77be57ff7f07ba11f`（linux-x64） | 初始化脚本常量 |
| `RUNNER_LABEL` | `note-cue-hub` | 初始化脚本与工作流，测试核对一致 |

**触发分支只在 `hub-deploy.yml` 的 `on.push.branches` 一处写。** 服务器从一开始就同时允许 `feat/gmail-ui` 与 `main`，切换只改工作流这一行；2026-12-28 已从 `feat/gmail-ui` 切到 `main`。**合并到 `main` 必须用普通合并提交**，压缩或变基合并会让已部署提交不再是祖先。

### 5.3 B 的配置

`/etc/note-cue-mirror/mirror.env`，systemd 与 compose 共用：

| 名称 | 默认 | 校验 |
|---|---|---|
| `MIRROR_HISTORY_VERSIONS` | `3` | 0–20 的整数 |
| `MIRROR_CACHE_TTL` | `24h` | `^[1-9][0-9]{0,3}[mh]$`，**必须带单位**：不写单位会被当成纳秒 |
| `MIRROR_UPSTREAM_RELEASES_URL` | `https://github.com/xiaocLoveMoney/note-cue/releases` | https |
| `MIRROR_UPSTREAM_API_URL` | `https://api.github.com/repos/xiaocLoveMoney/note-cue/releases` | https |
| `MIRROR_UPSTREAM_IMAGE_PREFIX` | `ghcr.io/xiaoclovemoney` | 由 `image_reference` 校验 |
| `MIRROR_PINNED_IMAGE_PREFIX` | `127.0.0.1:5010/xiaoclovemoney` | 主机必须是 `127.0.0.1` |

`note_cue_mirror/consts.py`：

```python
SYNC_INTERVAL_MINUTES = 30; SYNC_JITTER_MINUTES = 5       # 与 systemd 单元由测试核对
DEFAULT_HISTORY_VERSIONS = 3; MAX_HISTORY_VERSIONS = 20
RELEASES_PER_PAGE = 100; MAX_RELEASE_PAGES = 10; MAX_RELEASE_PAGE_BYTES = 8 * 1024 * 1024
IMAGE_COPY_TIMEOUT_SECONDS = 1800; IMAGE_COPY_RETRIES = 3
REGISTRY_TIMEOUT_SECONDS = 30; MIN_FREE_DISK_GB = 5
EXIT_OK = 0; EXIT_FAILED = 1; EXIT_USAGE = 64; EXIT_BUSY = 75
```

镜像固定到摘要：Caddy 与 `compose.hub.yaml` 用同一个；仓库用 `registry:3.1.5@sha256:b16f50434f3fc0f545c4b340b166b0d80f229c027859729bff1407396d006586`（2026-12-26 从 Docker Hub 查得）。

## 6. 接口

### 6.1 工作流 `.github/workflows/hub-deploy.yml`（A）

```
on:            push.branches: [main]；workflow_dispatch
permissions:   {}
concurrency:   group: hub-deploy；cancel-in-progress: false
jobs:
  check        ubuntu-latest；permissions contents: read
               checkout（persist-credentials: false）→ Python 3.12 → 装锁定依赖
               → ruff check、ruff format --check（目录同 ci.yml）
               → pytest -q tests/hub tests/release tests/mirror 与 tests/test_hub_*.py、tests/test_mirror_deploy.py
  deploy       needs: check；runs-on: [self-hosted, note-cue-hub]；permissions: {}；timeout-minutes: 45
               唯一一步：sudo -n /usr/local/sbin/note-cue-hub-deploy "$GITHUB_SHA"
```

- `deploy` 不带 `if`、`continue-on-error`、`environment`。
- action 固定到提交哈希并注明版本，用 `ci.yml` 已有的那几个。
- `workflow_dispatch` 要等工作流文件进了**默认分支**才能用（GitHub 的规定）。在那之前，重新部署用 Actions 页面的「Re-run jobs」。

### 6.2 部署入口 `deploy/hub/deploy-entry.sh` → `/usr/local/sbin/note-cue-hub-deploy`（A）

`note-cue-hub-deploy <40 位提交哈希>`

| 退出码 | 含义 |
|---|---|
| 0 | 已上线；或该提交已经在运行且正常 |
| 1 | 取代码或部署失败；旧版本是否恢复看输出的最后一行 |
| 2 | 参数不对 |
| 3 | 拒绝：不在允许的分支上，或早于已部署的提交 |
| 75 | 另一个部署正在进行 |

步骤：

1. 校验参数。重设 `PATH` 为系统目录，`umask 022`，`GIT_CONFIG_NOSYSTEM=1`、`GIT_CONFIG_GLOBAL=/dev/null`、`GIT_TERMINAL_PROMPT=0`。
2. 读 `deploy.conf`，取锁（`flock -n`）。
3. 对每个允许的分支，从 `REPOSITORY_URL` 强制更新到裸仓库的同名分支。某个分支不存在时跳过；全部取不到就失败。
4. `git merge-base --is-ancestor` 核对两件事：提交是**某个**允许分支顶端的祖先或它本身；`deployed-commit` 存在时，它是该提交的祖先或同一个。git 返回 0 与 1 之外的值一律算失败，不能当成「不是祖先」。
5. `git archive` 到 `releases/.<提交>.tmp`，完成后改名；已有完整目录就复用。
6. 执行 `releases/<提交>/deploy/hub/deploy.sh <提交>`，全部输出写日志文件。标准输出只打印 `deploy.sh` 经 3 号描述符送出的步骤行。

入口不会随部署自动更新，改了它要重新运行初始化脚本。

### 6.3 部署脚本 `deploy/hub/deploy.sh`（A）

`deploy.sh [--dry-run] <提交哈希>`，要 root。退出码 0 / 1 / 2。环境变量 `HUB_DEPLOY_DIR`（默认 `/opt/note-cue-hub`）、`HUB_STATE_DIR` 供测试改。读 `.env.hub`、打日志用 `deploy/lib.sh` 的 `env_value`、`log`、`fail`；为此把 `lib.sh` 的 `ENV_FILE` 改成可由 `DEPLOY_ENV_FILE` 覆盖，默认仍是 `.env`，这是对现有部署脚本的唯一改动。

compose 参数固定为下面这一组，由 `deploy/hub/compose.sh` 统一组装，手工维护也用它：

```
docker compose --env-file .env.hub --env-file .env.gateway --env-file <状态目录>/deployed.env
  --project-directory <部署目录>/deploy/hub
  -f <来源>/deploy/hub/compose.hub.yaml -f <来源>/deploy/hub/compose.gateway.yaml [--profile pg]
```

- `HUB_TAG` 由脚本作为环境变量传入，优先于所有 env 文件（实测）。上线后写进 `deployed.env`，这样手工运行 `compose.sh up` 也用同一版本，不必改 `.env.hub`。第一次部署时还没有 `deployed.env`，不带这个参数。
- `--project-directory` 让 `../../data`、`../../.env.hub` 指向部署目录而不是版本目录（实测）。但它也会改变构建上下文，所以**不用 compose 构建**，直接 `docker build -f <版本目录>/deploy/hub/Dockerfile -t note-cue-hub:<提交> <版本目录>`，启动一律带 `--no-build`。
- `HUB_DATABASE_URL` 指向 compose 里的 `postgres` 时启用 `pg`。SQLite 只支持默认路径；外部 PostgreSQL 或其他路径直接失败，说明脚本不会备份它。

步骤：

1. 检查：两个 env 文件存在且权限为 0600；必填项齐全（一次列全，只列名字）；`caddy` 服务没有在运行。`--dry-run` 到此为止，不调用 docker。
2. 构建镜像。失败时旧版本不受影响。
3. **停 hub → 备份 → 启动新版本**。备份名 `hub-<UTC 时间>-<旧提交>.{db,dump}`。SQLite 用新镜像的一次性容器执行 `hub_db.py`；PostgreSQL 用 `pg_dump --format=custom`。
4. 安装 `deploy/hub/` 下的 compose 与 Caddy 文件；`up -d --no-build --wait --wait-timeout`。`gateway.Caddyfile` 有变化才重启网关，免得每次部署都打断正在下载的镜像。
5. 健康检查：经 `compose exec` 在 hub 容器里访问 `/healthz` 与 `/login`。不从宿主机访问 `127.0.0.1:8010`：runner 的网络限制对 sudo 出来的进程同样生效。
6. 成功：写 `deployed.env`、`deployed-commit`，切换 `current`，清理旧版本与旧备份。清理失败只告警。
7. 步骤 3 之后任何失败或收到信号：停 hub；**数据库版本变了才恢复备份**，没变就保留现有数据；换回旧文件与旧标签，等它就绪。没有旧版本时保持停止并说明。

与最初设想的不同：不是「在线备份」，而是先停再备份。hub 启动时会自动迁移，在线备份之后、停止之前写入的数据，恢复时会丢；先停的代价只是停机时间多出备份所需的那一段。

清理：保留最近 3 个版本目录与同名镜像，`current` 指向的与上一个成功版本永远不删；先删镜像再删目录。

`deploy/hub/hub_db.py`（只用标准库，在 hub 镜像里运行）：

```
hub_db.py revision                 打印 hub_alembic_version 的值，没有表时打印空行
hub_db.py backup <文件名>          SQLite 备份接口，之后做 integrity_check
```

### 6.4 初始化脚本 `deploy/hub/setup-server.sh`（A）

```
setup-server.sh install --owner-username <名> --owner-email <邮箱> [--domain <域名>] [--port <端口>]
setup-server.sh register-runner            从标准输入读注册令牌
```

要 root，可重复执行，每步打印「完成」「已存在，跳过」或「失败：原因」。退出码 0 / 1 / 2。

`install`：

1. 检查系统与架构、docker、git、端口没被占用、两个网段不与现有网络重叠。
2. 建第 4 节里 A 的目录、账号 `note-cue-runner`（系统账号，`nologin`，不加任何附加组）、网络 `note-cue-mirror`。
3. 安装部署入口、任务守卫、`deploy.conf`。
4. sudoers 先写临时文件，`visudo -c -f` 通过才放到位。内容只有一条：允许 `note-cue-runner` 以 root 身份、免口令运行部署入口，命令写绝对路径，不写参数。脚本里用保存入口路径的常量拼出这一行。
5. `.env.hub` 不存在才生成：随机 `SESSION_SECRET` 与 `DASHBOARD_PASSWORD`，`PUBLIC_BASE_URL` 为 `https://<域名>`。`.env.gateway` 同理。**已有的一个字都不改。**
6. 结尾只提示去哪里看初始口令与回源密钥，不打印值。初始口令就在 `.env.hub` 里，不另存一份。

`register-runner`：下载固定版本，核对 SHA-256，按硬约束 6 的顺序解压、装依赖、改属主；以 runner 账号运行 `config.sh --unattended --url … --name … --labels note-cue-hub --work _work --replace`；安装并启动单元。已注册时跳过。

- runner 保持自动更新。关闭的话，新版本发布后 63 天内必须人工更新，否则不能用；固定版本只用于第一次下载的校验。
- 单元要点：`User=note-cue-runner`；`ExecStart` 是目录里的 `bin/runsvc.sh`，`WorkingDirectory` 是 `actions-runner/`；`KillMode=process`、`KillSignal=SIGTERM`、`TimeoutStopSec=5min`（与官方模板一致）；`Environment=ACTIONS_RUNNER_HOOK_JOB_STARTED=…`；`IPAddressAllow=127.0.0.53`；`IPAddressDeny=` 列出回环、`10.0.0.0/8`、`172.16.0.0/12`、`192.168.0.0/16`、`169.254.0.0/16`、`fc00::/7`、`fe80::/10`；`InaccessiblePaths=/opt/v2-hub /home`；`MemoryMax=512M`。

### 6.5 入口网关：`compose.gateway.yaml` 与 `gateway.Caddyfile`（A 创建，B 不改）

compose 覆盖文件只加一个服务 `gateway`：镜像与 `caddy` 相同；只发布 `${GATEWAY_PORT:-8443}:8443`；`env_file` 是 `.env.gateway`；接 `edge`（固定地址）与 `note-cue-mirror` 两个网络；挂载 Caddyfile、静态目录（只读）、自己的 data 与 config；`mem_limit: 128m`；日志限制大小。启动前检查域名非空、密钥匹配 `^[0-9a-f]{64}$`，不符就拒绝启动。

全局选项：`admin off`、`auto_https disable_redirects`、`default_sni` 设为域名、`skip_install_trust`。站点用 `tls internal`。不开访问日志。

路由按顺序匹配，**写在一个 `route` 块里**，否则 Caddy 会按指令种类重排：

| # | 条件 | 动作 |
|---|---|---|
| 1 | `X-Origin-Auth` 不等于密钥，或没有 `EO-Connecting-IP` | 403，空正文 |
| 2 | GET / HEAD，路径恰好是 `/v2/` | 200，`{}`，带 `Docker-Distribution-Api-Version: registry/2.0` |
| 3 | GET / HEAD，匹配 `^/v2/xiaoclovemoney/(五个名字)/(manifests\|blobs)/sha256:[0-9a-f]{64}$` | 转 `registry-pinned:5000`；返回 404 时改转 `registry-cache:5000` |
| 4 | 其余 `/v2/*`（标签、目录、上传、删除） | 404 |
| 5 | GET / HEAD，匹配 `^/releases/(latest/download\|download/v数字.数字.数字)/(manifest.json\|manifest.json.sig\|bundle.tar.gz\|install.sh)$` | 去掉 `/releases` 前缀后读 `/srv/releases`，不开目录浏览 |
| 6 | 其余 `/releases/*` | 404 |
| 7 | 其余 | 转 `hub:8000`，`X-Real-IP` **覆写**为 `EO-Connecting-IP`，`Host` 设为域名 |

- 改投用 `reverse_proxy` 的响应匹配器加 `handle_response`，里面再写一个 `reverse_proxy`。常驻仓库**连不上**时不会走到这里，要另用 `handle_errors 502` 对第 3 条的路径做同样的改投，垃圾回收期间就不会中断服务。两种情况都实测通过。不用 `lb_retry_match`：文档没有保证重试时一定换到另一个仓库。
- 所有转发都删掉 `X-Origin-Auth`。
- 缓存头：`/releases/latest/*` 为 `no-store`，免得清单与签名来自两个版本；`/releases/download/*` 与第 3 条的 200 响应为 `public, max-age=31536000, immutable`；错误响应 `no-store`。
- B 还没上线时，`/v2/` 的镜像请求返回 502，`/releases/` 返回 404，hub 不受影响。

### 6.6 镜像站的 compose 与仓库配置（B）

`deploy/mirror/compose.mirror.yaml`，项目名 `note-cue-mirror`，两个服务，都接外部网络 `note-cue-mirror`，`restart: unless-stopped`，`mem_limit: 256m`，日志限制大小。

| | `registry-pinned` | `registry-cache` |
|---|---|---|
| 配置文件 | `registry-pinned.yml` | `registry-cache.yml` |
| 端口 | `127.0.0.1:5010:5000` | 不发布 |
| `storage.delete.enabled` | `true` | `true`，不开的话到期内容清不掉 |
| `storage.cache` | 不配，免得内存里的记录与回收后的磁盘不一致 | 不配 |
| `proxy` | 无 | `remoteurl: https://ghcr.io`，`ttl` 由 `REGISTRY_PROXY_TTL=${MIRROR_CACHE_TTL:-24h}` 传入，`cachewritetimeout: 10m`；不填账号 |

- 24 小时从**存入时**算起，再次访问不会延长；到期后再要就重新取回。
- distribution 3.1.5 会把整个层下载并核对完才开始响应，所以第一次取旧版本的大层时，客户端会先等一段时间没有数据。客户端断开后下载仍会继续，重试即可命中。EdgeOne 的超时因此要调大，见 9.3。

### 6.7 同步程序 `src/note_cue_mirror`（B）

只用标准库与 `note_cue_release`，兼容 Python 3.10，函数内不 import。

```python
config.py    @dataclass(frozen=True) class MirrorConfig      # 5.3 的各项，加 releases_dir、state_dir、allowed_signers_path
             load_config(environment: Mapping[str, str]) -> MirrorConfig            # 抛 ConfigError
errors.py    class MirrorError(Exception)；ConfigError、UpstreamError、ImageCopyError、RegistryError
upstream.py  has_signing_key(allowed_signers: str) -> bool                          # 只有注释与空行时为假
             list_versions(api_url: str, fetch=fetch_file) -> tuple[str, ...]       # 正式版本；去掉预发布与标签名不合格的
store.py     class ReleaseStore(root: Path):
                 list_manifests() -> tuple[ReleaseManifest, ...]
                 add(manifest, files: Mapping[str, bytes]) -> None                  # 临时目录写完再改名
                 set_latest(version: str) -> None;  get_latest() -> str | None
images.py    class ImageRegistry(upstream_prefix: str, pinned_prefix: str, run=subprocess.run):
                 has(name: str, digest: str) -> bool
                 copy(name: str, digest: str) -> None                               # 抛 ImageCopyError
                 delete(name: str, digest: str) -> None                             # 404 算成功
plan.py      select_resident(manifests, latest_version: str, history_versions: int) -> tuple[ReleaseManifest, ...]
             plan_images(resident, known) -> ImagePlan                              # 要有的、要删的，按 (名字, 摘要) 去重
sync.py      run_sync(config, *, fetch=fetch_file, registry=None) -> SyncReport
cli.py       main(argv: Sequence[str] | None = None) -> int                         # 子命令 sync、status
```

**`sync` 的步骤**

1. 取锁，拿不到返回 75。没有验签公钥时记一行日志，返回 0。
2. 列出上游版本。成功取到且为空，返回 0；**请求失败返回 1，不能当成没有版本**。
3. 取 `latest/download` 的清单并验签，确定最新版本。它可能因撤回而变旧，照跟。
4. 对本地没有的版本：`fetch_verified_manifest` → 核对清单里的 `version` 等于目录名 → 下载两个文件并核对大小与 SHA-256 → 存入。
   - 最新版本验签失败，整次算失败。
   - 较旧的版本验签失败，记警告并跳过，不算失败：换过签名密钥后，更早的版本本来就验不过。
   - 已存入的不再重新验签，理由相同。
5. 常驻 = 最新版本 + 序号小于它的最近 N 个正式版本。逐个复制缺少的镜像（五个名字 × 两种架构）；磁盘剩余不足 `MIN_FREE_DISK_GB` 时停止复制并算失败。
6. **最新版本的文件与镜像都齐了**才切换 `latest`。
7. 只有前面全部成功才删除：本地已知清单里出现过、但不属于任何常驻版本的摘要。Caddy 与 PostgreSQL 的镜像常被多个版本共用，所以按摘要算，不按版本删。删过就写 `gc-requested`。

**镜像复制用 skopeo**（Ubuntu 26.04 的 universe 源里有 1.21）：

```
skopeo --insecure-policy copy --preserve-digests --src-no-creds --dest-no-creds --dest-tls-verify=false \
  --retry-times 3 docker://<上游前缀>/<名字>@<摘要> docker://<常驻前缀>/<名字>@<摘要>
```

| 方案 | 取舍 |
|---|---|
| **apt 装的 skopeo（选用）** | 普通账号可运行，不需要 Docker；`--preserve-digests` 在摘要保不住时直接失败；安全更新随系统 |
| 标准库自己实现仓库接口 | 要自己处理令牌、跳转、大文件流式上传与重试。`fetch_file` 整个读进内存且限时 60 秒，不能用于镜像层 |
| `docker pull` / `push` 或 skopeo 容器 | 要给同步程序 Docker 权限，等于 root |

清单里的摘要都是单一架构的镜像（`release.yml` 关掉了来源证明，`platform-digests` 取的也是各架构的摘要），所以不需要 `--all`。`--insecure-policy` 只是不读系统的签名策略；内容由摘要保证，摘要来自已验签的清单。

### 6.8 定时任务与安装脚本（B）

- `note-cue-mirror-sync.service`：`User=note-cue-mirror`，`EnvironmentFile=/etc/note-cue-mirror/mirror.env`，`Environment=PYTHONPATH=/opt/note-cue-hub/current/src PYTHONDONTWRITEBYTECODE=1`，`ExecStart=/usr/bin/python3 -s -P -m note_cue_mirror sync`，`SuccessExitStatus=75`。这个服务不需要提权，加 `NoNewPrivileges=yes`、`ProtectSystem=strict` 与必要的 `ReadWritePaths`。验签公钥读 `/opt/note-cue-hub/current/deploy/node/allowed_signers`。**代码与公钥随 hub 部署自动更新**，不必另外安装。
- `note-cue-mirror-gc.service`：root，每天 04:30（带随机延迟），运行 `/opt/note-cue-hub/current/deploy/mirror/collect-garbage.sh`。没有 `gc-requested` 就退出 0。否则取锁 → 停 `registry-pinned` → 用同一份配置 `run --rm` 执行 `garbage-collect` → **无论成败都重新启动仓库** → 成功才删标记。官方要求回收时仓库停止或只读；停机期间网关改投缓存仓库。
- `deploy/mirror/setup.sh`：root，可重复执行。检查网络 `note-cue-mirror` 与 `current` 已存在（没有就提示先跑 A 的脚本）；装 skopeo；建账号与目录；安装配置、compose 文件、单元、tmpfiles；启动容器与定时器。已有的 `mirror.env` 不覆盖。改了 `deploy/mirror/` 下的 compose、仓库配置或单元时，要重新运行它。

## 7. 文件归属

每个文件只归一方。需要改对方的文件时告诉主会话，不直接改。

**A：自动部署与入口**

- `.github/workflows/hub-deploy.yml`；需要时 `.github/actionlint.yaml`（登记自定义标签）
- `deploy/hub/`：`deploy-entry.sh` `deploy.sh` `compose.sh` `hub_db.py` `setup-server.sh` `runner-job-guard.sh` `note-cue-runner.service` `deploy.conf.example` `compose.gateway.yaml` `gateway.Caddyfile` `env.gateway.example`
- `deploy/lib.sh`：只改 `ENV_FILE` 那一行
- `tests/test_hub_deploy_workflow.py` `tests/test_hub_deploy_entry.py` `tests/test_hub_deploy_script.py` `tests/test_hub_server_setup.py` `tests/hub/test_hub_gateway.py`
- `docs/hub-deploy.md`：加「自动部署」「经 EdgeOne 接入」，改掉「目前没有自动部署」

**B：镜像站**

- `src/note_cue_mirror/`：`__init__.py` `__main__.py` `consts.py` 与 6.7 的模块
- `deploy/mirror/`：`compose.mirror.yaml` `registry-pinned.yml` `registry-cache.yml` `mirror.env.example` `collect-garbage.sh` `setup.sh` `note-cue-mirror-{sync,gc}.{service,timer}` `note-cue-mirror.tmpfiles.conf`
- `tests/mirror/`、`tests/test_mirror_deploy.py`
- `pyproject.toml`：包列表加 `src/note_cue_mirror`，新包与 `tests/mirror` 按 3.10 检查
- `.github/workflows/ci.yml`：3.10 任务加一行 `tests/mirror`
- `docs/mirror.md`

**都不改**：`compose.hub.yaml`、`deploy/hub/{Caddyfile,Dockerfile,env.hub.example}`、`deploy/deploy.sh`、`release.yml`、`src/note_cue*` 其他包、现有测试。

`hub-deploy.yml` 引用了 B 的 `tests/mirror`，所以**两边都合入后才能推送**。

## 8. 验收标准

两边共同：

```bash
ruff check src tests migrations hub_migrations tools
ruff format --check src tests migrations hub_migrations tools
pytest -q                     # 全量通过；现有测试一条断言都不改
shellcheck -x <自己的全部脚本>
```

测试不连外网、不起容器。脚本照 `tests/test_deploy_script.py` 的方式：临时目录里跑真脚本，`docker`、`sudo`、`systemctl` 等换成只记录参数的假命令。compose 照 `tests/hub/test_hub_compose.py` 用 `docker compose config` 展开。

**A**

- 工作流：照 `tests/test_release_workflow.py` 核对触发方式、权限、并发、action 固定到哈希、`run` 里没有表达式；自托管任务只有那一步；全文没有 `secrets`；标签与初始化脚本一致。
- 入口：用本地临时 git 仓库当官方仓库。分支顶端、分支上较新的提交可以部署；非十六进制、长度不对、多余参数退出 2；不存在的提交、只在其他分支上的提交、早于已部署的提交、分支被强制改写退出 3；锁被占退出 75；`git` 出错退出 1 而不是 3；标准输出里没有构建输出与应用日志。
- 部署脚本：命令顺序为构建 → 停 → 备份 → 启动；备份失败不启动新版本；启动或健康检查失败时恢复旧标签；数据库版本没变不恢复备份、变了才恢复；第一次部署失败时保持停止；清理只删确切的镜像名；日志里没有任何 `prune`、`down`；`.env.hub` 逐字节不变；两种数据库都测。`hub_db.py` 用真的 SQLite 文件测。
- 任务守卫：正确的组合通过；换仓库、事件（含 `pull_request`、`pull_request_target`）、分支、工作流文件，以及缺变量，逐项失败。
- 初始化脚本：运行两次第二次不改文件；已有 `.env.hub` 不变；输出里没有生成的密钥；注册令牌不出现在任何命令参数里；校验值不符时不解压；单元里没有硬约束 5 禁止的选项。
- 网关：展开后只多一个服务、只发布一个端口、不挂 Docker socket、地址等于 hub 信任的地址；镜像名白名单等于 `IMAGE_NAMES`；Caddyfile 里的密钥来自环境变量。本机有 `caddy` 命令时再跑真的 Caddy，用本地假后端逐行核对 6.5 的表，含 404 改投、连不上改投、伪造 `X-Real-IP` 被覆写；没有就跳过。

**B**

- 3.10 与 3.12 都通过；测试扫描 import，只允许标准库与 `note_cue_release`。
- 占位公钥、空的版本列表返回 0 且不写文件；列表请求失败返回 1。
- 签名密钥在测试里现生成。清单被改、签名不对、版本与目录名不符、文件校验值不符时都不落盘；下载中途失败不留半个目录。
- 常驻选择：版本不足 4 个、最新版本被撤回、历史数为 0、多个版本共用摘要时不误删；有一步失败就不删除。
- `latest` 只在镜像齐全后切换，切换是原子的。
- `skopeo` 用假命令核对参数，超时与非 0 退出都抛 `ImageCopyError`；仓库接口用本地 HTTP 假服务测，删除遇到 404 算成功。
- 垃圾回收：没有标记不停仓库；回收失败仍会重启仓库并保留标记；参数里没有 `--delete-untagged`。
- compose 展开后，缓存仓库不发布端口，常驻仓库只绑定 `127.0.0.1`；TTL 默认 `24h`；单元里的间隔与常量一致。

## 9. 上线与回退

### 9.1 上线

| # | 谁 | 做什么 |
|---|---|---|
| 1 | A、B | 完成代码与测试，各交一份简短报告 |
| 2 | 主会话 | 合并、跑全量测试、看实际 diff；**经用户确认后**提交，先不推送 |
| 3 | 主会话 | 记录另一个项目的容器 ID 与启动时间，供第 9 步核对 |
| 4 | 主会话 | 把代码传到服务器临时目录，运行 `setup-server.sh install` |
| 5 | 用户 | 看初始口令与回源密钥，按 9.3 配好 EdgeOne 与云防火墙 |
| 6 | 用户 / 主会话 | 用户在仓库 Settings → Actions → Runners 取注册令牌（短时有效）；主会话运行 `register-runner` 并从标准输入送入 |
| 7 | 主会话 | 推送 `feat/gmail-ui`，看第一次自动部署 |
| 8 | 主会话 | 运行 `/opt/note-cue-hub/current/deploy/mirror/setup.sh`，手动触发一次同步；目前应当安静成功 |
| 9 | 主会话 | 逐条做 9.2，并确认另一个项目的容器没有变化 |
| 10 | 用户 | 首次登录 hub，改口令，开两步验证 |

### 9.2 上线后实测

- 部署一个启动必失败的提交，确认恢复旧版本（在测试目录里做，不推到受允许的分支）。
- 直连 `https://<服务器 IP>:8443/`，不带密钥得到 403。
- 经 EdgeOne 带伪造的 `EO-Connecting-IP` 与 `X-Real-IP` 登录一次，hub 审计里应是真实 IP。
- 以 runner 账号运行：`sudo -l` 只有一条；`docker ps` 被拒；在它的服务单元里访问 `127.0.0.1:8010`、`169.254.0.23` 不通，访问 `github.com` 正常；部署入口能走完。
- 有正式版本之后：`docker pull notice.xiaoclab.top/xiaoclovemoney/note-cue@<摘要>`，常驻与非常驻版本各一次；按标签拉取应失败。

### 9.3 用户在控制台配置的事项

1. EdgeOne 加速域名 `notice.xiaoclab.top`，回源协议 HTTPS，端口 `8443`。
2. 规则引擎：回源时**设置**（不是追加）请求头 `X-Origin-Auth` 为 `.env.gateway` 里的值。
3. 源站用的是自签证书。EdgeOne 文档说默认不校验源站证书；若开过「源站证书校验」，对这个域名关掉。
4. `/v2/*` 与 `/releases/*` 的「HTTP 应答超时」调到 300 秒以上。默认 15 秒，可设 5–600；不调的话，第一次取旧版本的大层会得到 524。
5. 缓存：`/v2/*`、`/releases/*` 遵循源站；其余路径不缓存。
6. 云防火墙放行 8443/tcp，最好只对 EdgeOne 回源网段。**Docker 发布的端口绕过 ufw，本机防火墙挡不住。**
7. 加速区域含中国大陆时，域名要已备案。

### 9.4 回退

| 情况 | 做法 |
|---|---|
| 新版本启动失败 | 自动恢复 |
| 上线后才发现问题 | 推送一个 `git revert` 提交，走正常部署 |
| 要连数据库一起退 | 按文档手工停 hub、恢复 `backups/` 里的备份、把 `deployed.env` 改回旧提交再启动；只有最近 3 个版本有现成镜像 |
| 停掉自动部署 | `systemctl disable --now note-cue-runner` |
| 停掉镜像站 | 停两个定时器与 `note-cue-mirror` 项目；hub 不受影响，节点本来就直连 GitHub |
| 全部撤掉 | 再停 `note-cue-hub` 项目，删 sudoers 规则与 runner 账号；`data/`、`backups/`、两个 env 文件由用户决定是否删除 |

## 10. 依据、待核对与没法在本机验证的

### 10.1 查证依据

| 结论 | 依据 |
|---|---|
| `proxy.ttl` 存在，默认 168h，不带单位按纳秒，0 为永不过期；要开 `delete` 才会清理 | [distribution 配置文档](https://github.com/distribution/distribution/blob/v3.1.5/docs/content/about/configuration.md)、[镜像缓存说明](https://github.com/distribution/distribution/blob/main/docs/content/recipes/mirror.md)；实测 `ttl: 20s` 到期后内容被删 |
| 代理 ghcr.io 的公开镜像不用账号 | 实测；ghcr.io 的令牌地址是同一主机，也不用配 `trustedrealms` |
| 未命中时整层下载完才响应，客户端断开不影响下载 | 前半句见同一份配置文档；后半句见 v3.1.5 源码 `registry/proxy/proxyblobstore.go`，没有单独实测 |
| 回收时仓库要停止或只读；不带 `--delete-untagged` 时保留无标签镜像 | [垃圾回收文档](https://github.com/distribution/distribution/blob/main/docs/content/about/garbage-collection.md)；实测：按摘要推送后回收仍在，删除后回收则清空 |
| `--preserve-digests` 在摘要保不住时失败；目标可以写摘要 | [skopeo-copy](https://github.com/containers/skopeo/blob/main/docs/skopeo-copy.1.md)；目标写摘要见 container-libs 源码 `PutManifest`，**没有实际运行过** |
| 404 改投、连不上改投、按请求头拒绝、`tls internal` | [Caddy reverse_proxy](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)；全部实测 |
| 任务前脚本返回非 0 时任务不运行 | [Running scripts before or after a job](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/run-scripts) |
| runner 自动更新与 63 天期限 | [Self-hosted runners reference](https://docs.github.com/en/actions/reference/runners/self-hosted-runners) |
| 令牌可经 `ACTIONS_RUNNER_INPUT_*` 传入；服务单元的写法 | actions/runner v2.339.1 源码 `CommandSettings.cs`、`actions.runner.service.template` |
| `workflow_dispatch` 要求文件在默认分支 | [Events that trigger workflows](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#workflow_dispatch) |
| sudo-rs 的通配符限制 | [sudo-rs README](https://github.com/trifectatechfoundation/sudo-rs) |
| EdgeOne 默认带 `EO-Connecting-IP`；超时默认 15 秒，5–600；默认不校验源站证书 | [默认回源请求头](https://www.tencentcloud.com/document/product/1145/54211)、[524 排查](https://edgeone.ai/document/69573)；5–600 与证书两项来自搜索摘要，**以控制台为准** |

### 10.2 待核对

1. skopeo 1.21 按上面的参数推送到 `127.0.0.1:5010` 能否成功（参数都在文档里，但没有运行过）。B 有 Linux 环境时核对，否则由主会话在服务器上核对。
2. 哪些 systemd 选项隐含 `NoNewPrivileges`：3.2 第 5 条的列表部分凭经验，以服务器上 `man systemd.exec` 为准；A 只加 6.4 列出的选项就不受影响。
3. `IPAddressDeny`、`InaccessiblePaths` 对 sudo 出来的 docker、git 命令是否有副作用；服务器的 DNS 是否走 `127.0.0.53`。
4. 服务器默认的 sudo 是不是 sudo-rs（「25.10 起默认」没有查到原文），`visudo -c -f` 是否可用。
5. ghcr.io 对匿名拉取的限额；包仍是私有时，缓存仓库返回什么状态码。

### 10.3 没法在本机验证的

- EdgeOne 的真实行为：会不会覆盖客户端自带的 `EO-Connecting-IP`（文档没写）、回源时的 SNI、大文件与分段请求、套餐限制。
- GitHub 与自托管 runner 的真实交互，以及任务守卫挡住外部 PR 的效果。
- 1.9 GB 内存下构建镜像时是否会影响另一个项目；构建缓存的增长。因为不能全局清理，磁盘要人工留意。
- 真实的发布版本：目前上游没有版本，公钥还是占位。镜像站的完整流程要等第一次发布后再验证。
- 国内节点经 EdgeOne 拉取镜像的速度。
