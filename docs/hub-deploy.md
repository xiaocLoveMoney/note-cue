# 管理后台部署指南

管理后台（`note_cue_hub`）是独立于事务前台的另一个站点：自己的镜像、数据库、密钥和 compose 项目（`note-cue-hub`）。两者没有共用的服务、网络与数据，可以放在不同的服务器上。前台的部署见 [deploy.md](deploy.md)。

第 1–9 节是手工部署。要推送后自动部署，直接看第 10 节；用 CDN 从非标准端口接入，看第 11 节。

第一段只有账号、邀请码、审计、系统设置和服务器登记信息的查看；节点接入功能还没有。

## 1. 准备

1. **单独的目录**。把仓库放进管理后台自己的目录，例如 `~/note-cue-hub`，**不要放进前台的部署目录**：前台容器挂载了那里的整个 `data/`，放在一起就能读到管理后台的数据库。下文命令都在这个目录（仓库根目录）执行。
2. **配置文件**：

   ```bash
   cp deploy/hub/env.hub.example .env.hub
   chmod 600 .env.hub
   ```

   按文件里的说明填「必填」一节。`SESSION_SECRET` 必须单独生成（`openssl rand -hex 32`），不要从前台的 `.env` 复制。误填成一样时，两边的登录仍然互不相认，但二步验证密钥与发件授权码会由同一个密钥保护，一处泄露两处都要换，所以发现相同就要改；改了之后所有人要重新登录，二步验证与发件授权码要重新设置。所有值里都不要出现 `$`，compose 会把它当成变量替换。
3. **数据目录**。容器以 uid 1000 运行，目录要先建好，否则 Docker 会建成 root 所有，程序写不进去：

   ```bash
   mkdir -p data/hub/app
   sudo chown 1000:1000 data/hub/app && sudo chmod 700 data/hub/app
   ```

`.env.hub` 与 `data/` 都已被 `.gitignore` 忽略。

## 2. 选数据库

| | SQLite（默认） | PostgreSQL |
|---|---|---|
| 适合 | 人少、单机 | 人多或写入多 |
| 数据位置 | `data/hub/app/hub.db` | `data/hub/postgres/` |
| `.env.hub` | 不用改 | 填 `POSTGRES_PASSWORD`，并改 `HUB_DATABASE_URL`（见示例文件） |
| 启动参数 | 无 | 加 `--profile pg` |

必须是管理后台自己的库，不能指向前台的库。目前没有把 SQLite 数据搬到 PostgreSQL 的工具，开始使用前先选定。

`POSTGRES_PASSWORD` 只在数据目录第一次初始化时生效，之后只改 `.env.hub` 会连不上，要同时在库里执行 `ALTER ROLE`。

## 3. 启动

每条命令都要带 `--env-file .env.hub`，并且**始终带上同一组 `--profile`**。先设一个函数，下文的 `hub` 都指它：

```bash
hub() { docker compose --env-file .env.hub -f deploy/hub/compose.hub.yaml "$@"; }
# 启用了 PostgreSQL 或 Caddy 的，在 -f 后面加上对应的参数，例如：
# hub() { docker compose --env-file .env.hub -f deploy/hub/compose.hub.yaml --profile pg --profile public "$@"; }

hub config --quiet          # 只检查配置能否展开
hub up -d --build --wait    # 构建并启动，等到健康检查通过
curl http://127.0.0.1:8010/healthz
```

国内服务器构建慢时，在 `.env.hub` 里填 `PIP_MIRROR`。启动时自动执行数据库迁移。

管理后台只监听 `127.0.0.1:8010`（`HUB_PORT` 可改），公网访问必须经过下面两种入口之一。

### 3.1 自带的 Caddy

1. 域名解析到这台服务器；国内服务器的域名须已完成 ICP 备案。
2. `.env.hub` 里填 `HUB_DOMAIN=hub.example.com`、`PUBLIC_BASE_URL=https://hub.example.com`，`WEB_HTTPS_ONLY` 保持 `true`。
3. 放行 80/tcp、443/tcp、443/udp，不要放行 8010 与 5432。
4. 带 `--profile public` 启动，证书自动申请与续期。

**同一台机器上 80 / 443 只能由一个程序监听。** 前台已经用了 Caddy 或 nginx 时，不要再启用这里的 `public`，改用第 4 节的方式，把管理后台的域名加到已有的反向代理上。

### 3.2 首次登录

用 `OWNER_USERNAME` 与 `DASHBOARD_PASSWORD` 登录。系统会要求先改口令；进入管理页之前还要开启二步验证，恢复码只显示一次，请离线保存。

这三项（`OWNER_USERNAME`、`OWNER_EMAIL`、`DASHBOARD_PASSWORD`）只在第一次启动时使用。登录成功后建议在「系统设置」配好发件服务器，再到「邀请码」生成邀请码。没配发件服务器时，找回口令要由管理员在用户详情页生成重置链接。

## 4. 用其他反向代理

宿主机上的 nginx 等代理转发到 `http://127.0.0.1:8010`，并告诉管理后台该信任谁传来的来源地址，否则所有人在频控与审计里都是同一个地址。

nginx：

```nginx
location / {
    proxy_pass http://127.0.0.1:8010;
    proxy_set_header Host $host;
    # 必须是覆写，不能沿用客户端带来的值
    proxy_set_header X-Real-IP $remote_addr;
}
```

`.env.hub`：

```dotenv
CLIENT_IP_HEADER=X-Real-IP
# 容器看到的对端是 edge 网络的网关，不是 127.0.0.1
TRUSTED_PROXY_CIDRS=172.30.251.1/32
```

- 改完执行 `hub up -d`，再登录一次，看「审计日志」的来源是不是你的真实 IP。
- 前面还有 CDN（如 EdgeOne）时，`$remote_addr` 是 CDN 的地址，要改用 CDN 传来的头，并且只允许 CDN 连到源站。做法与风险见 [deploy.md 第 9 节](deploy.md)。
- 找回口令与邮箱验证的链接里带一次性令牌，代理的访问日志会记下它们。给这个站点关掉访问日志，或不记录查询参数与路径。
- 网段 `172.30.251.0/28` 与已有网络冲突时，`compose.hub.yaml` 里的网段、网关、`ip_range`、Caddy 地址与 `TRUSTED_PROXY_CIDRS` 要一起改。

## 5. 备份与恢复

备份与数据库同样敏感：目录权限 700、文件 600，至少一份加密后放在服务器以外。`.env.hub` 要一起备份：丢了 `SESSION_SECRET`，已开启的二步验证与已保存的发件授权码都要重新设置。

### 5.1 SQLite

备份（在线，不要在运行中直接 `cp` 数据库文件）：

```bash
umask 077 && mkdir -p ~/hub-backup
hub exec -T hub python -c "import sqlite3; s=sqlite3.connect('/app/data/hub.db'); d=sqlite3.connect('/app/data/hub-backup.db'); s.backup(d); d.close(); s.close()"
sudo mv data/hub/app/hub-backup.db ~/hub-backup/hub-$(date +%Y%m%d-%H%M%S).db
```

恢复：

```bash
hub stop hub
# 先把当前文件挪走留底；-wal / -shm 要一起挪走
sudo sh -c 'mkdir -p data/hub/replaced && mv data/hub/app/hub.db* data/hub/replaced/'
sudo cp ~/hub-backup/hub-<时间>.db data/hub/app/hub.db && sudo chown 1000:1000 data/hub/app/hub.db
hub up -d --wait hub
```

### 5.2 PostgreSQL

备份（在线）：

```bash
umask 077 && mkdir -p ~/hub-backup
hub exec -T postgres pg_dump -U note_cue_hub -d note_cue_hub --format=custom > ~/hub-backup/hub-$(date +%Y%m%d-%H%M%S).dump
```

恢复（覆盖当前库，要么全部成功、要么不动原库）：

```bash
hub stop hub
hub exec -T postgres pg_restore -U note_cue_hub -d note_cue_hub --clean --if-exists --no-owner --single-transaction < ~/hub-backup/hub-<时间>.dump
hub up -d --wait hub
```

备份来自另一个版本时，先清空再恢复，否则新版本多出来的表会留下。**清空后原库不可找回，先确认备份可用**：

```bash
hub exec -T postgres psql -U note_cue_hub -d note_cue_hub -c 'DROP SCHEMA public CASCADE; CREATE SCHEMA public;'
hub exec -T postgres pg_restore -U note_cue_hub -d note_cue_hub --no-owner --single-transaction < ~/hub-backup/hub-<时间>.dump
```

## 6. 升级与回滚

用 `HUB_TAG` 给每次构建留一个标签，回滚时不用重新构建。标签写在 `.env.hub` 里，不要只在 shell 里 `export`：换一个终端再执行 `up` 就会退回 `local` 标签的镜像。

升级：先按第 5 节备份，更新代码，把 `.env.hub` 的 `HUB_TAG` 改成新提交的短哈希（没有这一行就加上），再执行 `hub up -d --build --wait`。

回滚：`hub stop hub`，恢复升级前的备份，把 `HUB_TAG` 改回旧值，执行 `hub up -d --wait`（不带 `--build`）。升级没有改表结构时可以不恢复数据库。

静态文件在浏览器里缓存 10 分钟，升级后样式不对先强制刷新。

以上是手工部署的做法。装了自动部署的服务器不要这样升级，见第 10 节。

## 7. 敏感数据

| 路径 | 内容 |
|---|---|
| `.env.hub` | 会话密钥、数据库口令、所有者初始口令、发件授权码 |
| `data/hub/app/`、`data/hub/postgres/` | 全部账号、邮箱、口令散列、加密后的二步验证密钥、审计记录 |
| `data/hub/caddy/` | 证书私钥与 ACME 账户密钥 |

`data/hub/postgres/` 的属主由 PostgreSQL 容器自己设置，不要改。

## 8. 排查

| 现象 | 原因 |
|---|---|
| `postgres` 或 `caddy` 反复重启，日志写「未在 .env.hub 中配置」 | 对应的 `POSTGRES_PASSWORD` 或 `HUB_DOMAIN` 没填，或命令漏了 `--env-file .env.hub` |
| `hub` 启动失败，数据库文件打不开 | `data/hub/app` 不属于 uid 1000 |
| 登录后又回到登录页 | `WEB_HTTPS_ONLY=true` 但用 http 访问，浏览器不保存会话 Cookie |
| 审计里所有来源都是 `172.30.251.1` | 用了别的反向代理但没按第 4 节配置 |
| Caddy 拿不到证书 | 域名没解析到本机、80 端口没放行，或端口被别的程序占用 |
| 「版本发布」页显示「访问不了发布页」 | 服务器连不上「系统设置」→「发布地址」里本站读取新版本的发布页（没在网页上设置过就是 `RELEASE_BASE_URL`），或那里还没有正式发布过版本；日志里有具体错误 |
| 「版本发布」页显示「还没放好验签公钥」 | 见第 9 节 |

## 9. 版本发布

管理后台每 30 分钟到发布页取一次最新版本的清单，核对签名后显示在「版本发布」页，由所有者决定推荐给哪些服务器。它不连接任何用户的服务器，也不替它们下载。

- **发布地址**：所有者在「系统设置」的「发布地址」里修改，每次保存都要输当前口令，开了二步验证的还要验证码。取值顺序是网页上保存的值、`.env.hub`、默认值；网页上清空某一项就恢复成后两者。

  | 网页上的名字 | `.env.hub` | 默认值 | 用途 |
  |---|---|---|---|
  | 本站读取新版本的发布页 | `RELEASE_BASE_URL` | `https://github.com/xiaocLoveMoney/note-cue/releases` | 管理后台从这里发现新版本，下次检查时生效，不用重启 |
  | 给服务器用的发布页 | `NODE_RELEASE_BASE_URL` | `https://notice.xiaoclab.top/releases` | 写进安装、重新登记与接管命令 |
  | 给服务器用的镜像前缀 | `NODE_IMAGE_PREFIX` | `notice.xiaoclab.top/xiaoclovemoney` | 同上 |

  两个网址必须是 https，下载只允许跳转到 GitHub 的文件域名或这个地址自己的主机。镜像前缀全部小写，不带 `https://` 与末尾斜杠。`.env.hub` 里的值不合格时管理后台拒绝启动。

  后两项改了只影响之后生成的命令，已经装好的服务器要用重新登记命令才会换地址。镜像站同步出第一个版本后，建议把第一项也改成镜像站的发布页：这样只会看到镜像站已经备齐的版本，不会推荐服务器还下载不到的版本。
- **验签公钥**：`deploy/node/allowed_signers`，构建镜像时一起放进去。文件里只有说明、没有公钥时，管理后台不会去取发布页。换了公钥要重新构建镜像（`hub up -d --build --wait`）。
- **自动灰度**：默认关闭，新版本要在「版本发布」页逐个放行。在「系统设置」开启后，新版本先推荐给初始所有者名下更新方式为「自动」的服务器，观察期满且都正常，再分批推荐给其他自动更新的服务器。开启它或缩短观察小时数时，要再输一次口令和两步验证码；关闭或加长不用。
- **第一个版本**也要放行一次：推荐完成之后，用户才能生成安装命令。
- **撤回有问题的版本**：除了在这里点「撤回」，还要到 GitHub 把它标成预发布，否则服务器仍会把它当作最新版本。
- 定时任务在网页进程里运行，所以管理后台只能跑一个进程，不要同时启动两个。

## 10. 自动部署

推送到触发分支后，GitHub 先跑检查，再由服务器上的自托管 runner 部署；失败时自动恢复旧版本。触发分支写在 `.github/workflows/hub-deploy.yml` 的 `on.push.branches`，只有这一处。

runner 用专门的低权限账号，唯一能做的是经 sudo 运行部署入口 `note-cue-hub-deploy <提交哈希>`。入口自己从官方仓库取代码，核对提交在允许的分支上、并且不早于已部署的版本，再执行那个版本里的 `deploy/hub/deploy.sh`。

### 10.1 先了解风险

- **能推送到允许分支的人，等于拥有这台服务器的 root**，包括同一台机器上其他项目的数据。这是「推送即部署」的必然结果，请保护好 GitHub 账号（开两步验证）与这些分支。
- 这是公开仓库，任何人都能提 PR。仓库的 Actions 设置里，外部 PR 的工作流要设为**全部需要批准**；批准之前先看它有没有改 `.github/`，改了就不要批准。
- 批准错了时，任务守卫 `runner-job-guard.sh` 会让来源不符的任务失败，runner 账号本身也没有权限。但 GitHub 官方不建议在公开仓库使用自托管 runner，这几道措施只是降低风险。
- Actions 日志谁都能看，所以那里只有步骤名、提交哈希与结果。详细输出在服务器的 `/var/log/note-cue-hub/`。

### 10.2 安装

要求：Ubuntu，x86_64，已装 Docker 与 git。把仓库代码传到服务器上任意目录，在里面执行：

```bash
sudo deploy/hub/setup-server.sh install --owner-username <用户名> --owner-email <邮箱>
# 可选：--domain <域名>、--port <端口>，默认 notice.xiaoclab.top 与 8443
```

它会建目录与账号、安装部署入口与 sudo 规则、生成 `.env.hub` 与 `.env.gateway`。可以重复执行，已有的配置文件不会改。生成的值不会打印，自己到文件里看：

```bash
sudo grep DASHBOARD_PASSWORD /opt/note-cue-hub/.env.hub          # 初始口令
sudo grep GATEWAY_ORIGIN_SECRET /opt/note-cue-hub/.env.gateway   # 回源密钥，第 11 节要用
```

再注册 runner。令牌在仓库的 Settings → Actions → Runners → New self-hosted runner 页面，一小时内有效；运行后粘贴，不要写在命令里：

```bash
sudo deploy/hub/setup-server.sh register-runner
```

之后推送触发分支，就会开始第一次部署。

| 路径 | 内容 |
|---|---|
| `/opt/note-cue-hub/current` | 正在运行的版本的源码 |
| `/opt/note-cue-hub/.env.hub`、`.env.gateway` | 配置与密钥，要备份 |
| `/opt/note-cue-hub/data/`、`backups/` | 数据；每次部署前的数据库备份，保留最近 5 份 |
| `/etc/note-cue-hub/deploy.conf` | 官方仓库地址与允许的分支 |
| `/var/log/note-cue-hub/` | 每次部署一个日志文件 |

### 10.3 日常操作

第 5、6 节里的 `hub` 命令，在这里换成下面这个。它自动带上全部配置文件与当前版本号：

```bash
hub() { sudo /opt/note-cue-hub/current/deploy/hub/compose.sh "$@"; }
hub ps
hub logs --tail 50 hub
hub up -d --no-build --wait     # 改过 .env.hub 或 .env.gateway 之后
```

- **重新部署**：在 Actions 页面对那次运行点「Re-run jobs」。已在运行且正常的版本不会重复部署。工作流文件进了默认分支之后，也可以手动触发。
- **撤掉有问题的改动**：推送一个 `git revert` 提交。不能直接部署旧提交，入口会拒绝早于当前版本的提交，免得有漏洞的旧版本被重新部署。
- **合并到 main 必须用普通合并提交**。压缩合并或变基合并会产生新的提交，已部署的提交不再是它的祖先，入口会拒绝。
- **数据库**：支持默认的 SQLite，与 compose 里的 PostgreSQL。外部 PostgreSQL 脚本不会备份，因此拒绝部署。部署会先停 hub 再备份，停机时间通常是几十秒。
- **更新部署入口、任务守卫或 runner 单元**：它们不随部署更新，要用新代码重新运行一次 `setup-server.sh install`；单元再运行一次 `register-runner`，然后 `sudo systemctl restart note-cue-runner`。
- **停掉自动部署**：`sudo systemctl disable --now note-cue-runner`。
- **磁盘**：旧版本与旧备份会自动清理。Docker 的构建缓存与 `/var/log/note-cue-hub/` 不会，因为同一台机器上还有别的项目，脚本不运行任何全局清理命令；请偶尔看一下 `docker system df`。

### 10.4 分支改写过历史

强制推送之后，入口会以「提交早于已部署的版本，或分支改写过历史」拒绝。没有绕过参数。确认新的历史没有问题后，二选一：

- 推荐：把已部署的提交合并回分支（`git merge <已部署的提交>`），再推送。已部署的提交在 `/var/lib/note-cue-hub/deployed-commit`。
- 确实要丢弃旧历史：在服务器上把 `/var/lib/note-cue-hub/deployed-commit` 改成新历史里的一个提交，它必须已经导出在 `/opt/note-cue-hub/releases/` 下，否则部署失败时没有旧版本可以恢复。

### 10.5 连数据库一起退回

自动恢复只在部署失败时发生。上线之后才发现问题、又需要旧数据库时，手工操作。只有最近 3 个版本有现成的镜像，**备份之后写入的数据会丢**：

```bash
cd /opt/note-cue-hub
sudo ls -1 backups                     # 名字是 hub-<UTC 时间>-<备份时正在运行的提交>
hub stop hub
# 先留底，再换成备份
sudo sh -c 'mkdir -p data/hub/replaced && mv data/hub/app/hub.db* data/hub/replaced/'
sudo install -m 600 -o 1000 -g 1000 backups/<备份文件> data/hub/app/hub.db
echo "HUB_TAG=<旧提交>" | sudo tee /var/lib/note-cue-hub/deployed.env
hub up -d --no-build --wait
```

用 PostgreSQL 时，换备份那两行改成第 5.2 节的恢复命令。`deployed-commit` 不要改：下次推送修好的版本时，仍以它判断先后。

### 10.6 部署失败怎么看

Actions 日志的最后一行说明旧版本有没有恢复。具体原因在服务器上：

```bash
sudo ls -1t /var/log/note-cue-hub | head -n 1
```

| 现象 | 原因 |
|---|---|
| 「另一个部署正在进行」 | 上一次还没做完。取消 Actions 任务不会中断服务器上的部署，等它结束再重试 |
| 任务一开始就失败，日志里是 `job-guard` | 任务不是由允许分支上的 `hub-deploy.yml` 触发的 |
| 「取不到官方仓库的代码」 | 服务器连不上 GitHub，或 `deploy.conf` 里的分支都不存在 |
| 「自带的 caddy 还在运行」 | 第 3.1 节的 `public` 与入口网关只能二选一，先停掉它 |
| 一直排队，没有 runner 领取 | `systemctl status note-cue-runner`；长期停用后 runner 版本过旧也会这样 |

## 11. 经 EdgeOne 接入

自动部署自带入口网关：一个 Caddy 容器，只占一个非标准端口（默认 8443），80 与 443 留给同一台机器上的其他项目。对外由 EdgeOne 用 443 接入，再回源到这个端口。它与第 3.1 节的 `public` 二选一。

网关同时为镜像站提供 `/v2/` 与 `/releases/`；镜像站没装时，这两个路径不可用，管理后台不受影响。

在 EdgeOne 控制台配置：

1. 加速域名填 `.env.gateway` 里的 `GATEWAY_DOMAIN`，回源协议 HTTPS，端口 `GATEWAY_PORT`。加速区域含中国大陆时，域名要已备案。
2. 规则引擎里，回源时**设置**（不是追加）请求头 `X-Origin-Auth`，值是 `GATEWAY_ORIGIN_SECRET`。没有它的请求一律得到 403。
3. 源站用自签证书。如果开过「源站证书校验」，对这个域名关掉。
4. `/v2/*` 与 `/releases/*` 的「HTTP 应答超时」调到 300 秒以上，否则第一次取旧版本的大镜像会得到 524。
5. 缓存：`/v2/*`、`/releases/*` 遵循源站；其余路径不缓存。
6. 云防火墙放行这个端口的 TCP，最好只对 EdgeOne 的回源网段。**Docker 发布的端口绕过 ufw，本机防火墙挡不住。**

配好后检查：

```bash
curl -k -o /dev/null -w '%{http_code}\n' https://<服务器 IP>:8443/     # 直连应当是 403
curl https://<域名>/healthz                                             # 经 EdgeOne 应当正常
```

再登录一次，看「审计日志」的来源是不是你的真实 IP。来源地址取自 EdgeOne 写的 `EO-Connecting-IP`，网关把它覆写成 `X-Real-IP`，所以 `.env.hub` 里的 `CLIENT_IP_HEADER` 与 `TRUSTED_PROXY_CIDRS` 保持留空。

更换回源密钥：改 `.env.gateway`（64 位十六进制，`openssl rand -hex 32`），执行 `hub up -d --no-build --wait`，再改 EdgeOne 的规则。两步之间网站会返回 403。
