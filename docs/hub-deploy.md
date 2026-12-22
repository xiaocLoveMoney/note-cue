# 管理后台部署指南

管理后台（`note_cue_hub`）是独立于事务前台的另一个站点：自己的镜像、数据库、密钥和 compose 项目（`note-cue-hub`）。两者没有共用的服务、网络与数据，可以放在不同的服务器上。前台的部署见 [deploy.md](deploy.md)。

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

目前没有自动部署，GitHub Actions 不会更新管理后台。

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
| 「版本发布」页显示「访问不了发布页」 | 服务器连不上 `RELEASE_BASE_URL`，或那里还没有正式发布过版本；日志里有具体错误 |
| 「版本发布」页显示「还没放好验签公钥」 | 见第 9 节 |

## 9. 版本发布

管理后台每 30 分钟到发布页取一次最新版本的清单，核对签名后显示在「版本发布」页，由所有者决定推荐给哪些服务器。它不连接任何用户的服务器，也不替它们下载。

- **发布页地址**：`.env.hub` 的 `RELEASE_BASE_URL`，默认是本项目的 GitHub 发布页。必须是 https，下载只允许跳转到 GitHub 的文件域名或这个地址自己的主机。
- **验签公钥**：`deploy/node/allowed_signers`，构建镜像时一起放进去。文件里只有说明、没有公钥时，管理后台不会去取发布页。换了公钥要重新构建镜像（`hub up -d --build --wait`）。
- **自动灰度**：默认关闭，新版本要在「版本发布」页逐个放行。在「系统设置」开启后，新版本先推荐给初始所有者名下更新方式为「自动」的服务器，观察期满且都正常，再分批推荐给其他自动更新的服务器。开启它或缩短观察小时数时，要再输一次口令和两步验证码；关闭或加长不用。
- **第一个版本**也要放行一次：推荐完成之后，用户才能生成安装命令。
- **撤回有问题的版本**：除了在这里点「撤回」，还要到 GitHub 把它标成预发布，否则服务器仍会把它当作最新版本。
- 定时任务在网页进程里运行，所以管理后台只能跑一个进程，不要同时启动两个。
