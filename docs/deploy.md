# 部署指南：SQLite / PostgreSQL 两套方案与公网入口

本文讲多用户版 notice·cue 的部署：数据库怎么选、怎么从 SQLite 升到 PostgreSQL、怎么开公网入口、怎么备份，以及哪些数据是敏感数据。

下文命令都在部署目录（仓库根目录，或服务器上的 `~/note-cue`）执行。用 `deploy/deploy.sh` 部署的服务器上，下文写作 `docker compose [-f ...] [--profile ...] <子命令>` 的地方一律换成：

```bash
bash deploy/compose.sh <子命令>        # 例如 bash deploy/compose.sh logs --tail 50 app
```

它自动带上部署覆盖文件、当前版本号，以及这台服务器启用了的槽位、PostgreSQL 与公网入口。不要手工拼 `-f`：漏带一个文件再执行 `up --remove-orphans`，对应的容器就被删掉。

**从单用户版升级，先看第 8 节；经 EdgeOne、nginx 访问的，看第 9 节；已经是多用户版、要升级到一个账号多个 QQ 的，看第 10 节。**

用法：把源码包解压到 `~/note-cue/releases/<提交哈希>/`，再在服务器上运行 `bash ~/note-cue/releases/<提交哈希>/deploy/deploy.sh <提交哈希>`。推送代码不会自动更新服务器。

`deploy.sh` 启用哪些可选部分，只由服务器上的配置决定，什么都不配就是 SQLite、不带槽位、不带 Caddy：

| 部分 | 怎么启用 |
|---|---|
| PostgreSQL | `.env` 里 `DEPLOY_PG=true`，并按 2.2 填口令与 `DATABASE_URL` |
| Caddy 公网入口 | `.env` 里 `DEPLOY_PUBLIC=true` 与 `NOTE_CUE_DOMAIN` |
| 槽位 | 存在 `deploy/compose.slots.yaml`（7.1 生成），并设置 `SLOT_MANIFEST_PATH` |

改完先看会用到哪些文件（不调用 docker，也不改任何东西）：`bash releases/<提交哈希>/deploy/deploy.sh --dry-run <提交哈希>`。

## 1. 两套方案怎么选

| | SQLite（默认） | PostgreSQL |
|---|---|---|
| 适合 | 10 人以内 | 人多（10 人以上，目标 30 人以上），或并发写入多 |
| 额外服务 | 无，数据库就是 `data/note_cue.db` 一个文件 | 多起一个 `postgres` 容器（compose 的 `pg` profile） |
| 运维 | 拷文件就能备份 | 要用 `pg_dump` 备份，多一个口令要保管 |
| 切换 | 只改 `.env` 里的 `DATABASE_URL`，代码和迁移完全相同 | 同左 |

先用 SQLite；人多了、或者看到「database is locked」之类的写锁等待，再按第 3 节搬到 PostgreSQL。

## 2. 启动命令与 `.env` 配置

### 2.1 SQLite 方案

`.env`（从 `.env.example` 复制）里保持默认：

```dotenv
DATABASE_URL=sqlite+aiosqlite:///data/note_cue.db
```

启动：

```bash
docker compose --profile llbot up -d
```

### 2.2 PostgreSQL 方案

`.env` 里加上：

```dotenv
# 数据库口令：只用十六进制，免得在 DATABASE_URL 里还要做 URL 编码。生成：openssl rand -hex 24
POSTGRES_PASSWORD=<生成的口令>
# 可选，默认都是 note_cue
POSTGRES_USER=note_cue
POSTGRES_DB=note_cue
# 应用连接地址：主机名是 compose 服务名 postgres，口令与上面相同
DATABASE_URL=postgresql+asyncpg://note_cue:<生成的口令>@postgres:5432/note_cue
```

启动（两个 profile 都要带）：

```bash
docker compose --profile llbot --profile pg up -d
```

- `POSTGRES_PASSWORD` 没配置时 `postgres` 容器直接报错退出，notice·cue 也不会启动。
- notice·cue 会等 `postgres` 健康检查通过后再启动，启动时自动把库迁移到最新版本。
- 数据在 `data/postgres/`。数据库端口不发布到宿主机，只在 compose 网络内可达；要在宿主机上查库，用：
  `docker compose --profile pg exec postgres psql -U note_cue -d note_cue`。
- `POSTGRES_PASSWORD` / `POSTGRES_USER` / `POSTGRES_DB` 只在数据目录**第一次初始化**时生效。之后再改 `.env` 不会改掉库里的口令，要改口令先在 psql 里执行 `ALTER USER`，再同步改 `.env` 里的两处。

## 3. 从 SQLite 升到 PostgreSQL

搬迁工具 `note_cue.tools.migrate_sqlite_to_pg` 做的事：把目标库迁移到最新版本，然后在**一个事务**里按外键顺序逐表分批复制、逐表核对行数、把自增序列对齐到各表最大 id。任何一步失败整个事务回滚，目标库不留半截数据；SQLite 源文件只读不改。日志只打表名和行数。

前提：源库已经是当前版本的结构（用当前版本的 notice·cue 至少启动过一次；版本不一致时工具会拒绝执行并提示）。

### 3.1 步骤

1. **停服务**（LLBot 可以不停，只停 notice·cue，保证搬迁期间没人写库）：

   ```bash
   docker compose --profile llbot stop app
   ```

2. **备份 SQLite**：notice·cue 停下后把数据库文件连同可能存在的 `-wal`、`-shm` 一起拷走（存放要求见第 6 节；`data/` 按第 6 节收紧权限后，宿主机上的命令可能要加 `sudo`）：

   ```bash
   umask 077
   backup_dir=~/note-cue-backup/sqlite-$(date +%Y%m%d-%H%M%S)
   mkdir -p "$backup_dir" && cp -p data/note_cue.db* "$backup_dir"/
   ```

3. **配置并启动 PostgreSQL**：按 2.2 在 `.env` 里加 `POSTGRES_PASSWORD`（`DATABASE_URL` 先**不要**改）；另加一行搬迁目标地址，工具从环境变量读取，口令不会出现在命令行和 shell 历史里：

   ```dotenv
   TARGET_DATABASE_URL=postgresql+asyncpg://note_cue:<生成的口令>@postgres:5432/note_cue
   ```

   ```bash
   docker compose --profile pg up -d --wait postgres
   ```

4. **跑搬迁工具**（在 notice·cue 镜像里跑，经 compose 网络连数据库）：

   ```bash
   docker compose --profile llbot --profile pg run --rm --no-deps app \
     python -m note_cue.tools.migrate_sqlite_to_pg --source sqlite+aiosqlite:///data/note_cue.db
   ```

   最后一行是 `done: N tables, M rows, row counts match` 才算成功。退出码：`0` 成功；`2` 参数错误（如源文件不存在）；`3` 目标库已有数据；`4` 源库与目标库迁移版本不一致；`5` 复制失败（已回滚）；`6` 行数不一致（已回滚）。

   目标库已有数据时默认拒绝执行。确认要覆盖（例如上一次搬完又想重搬）时加 `--replace-target`，会先清空目标库的业务表。

5. **改 `DATABASE_URL`**：把 `.env` 里的 `DATABASE_URL` 改成 2.2 里的 PostgreSQL 地址，删掉 `TARGET_DATABASE_URL` 这一行。

6. **启动**：

   ```bash
   docker compose --profile llbot --profile pg up -d
   ```

7. **核对**：
   - `docker compose --profile llbot --profile pg logs --tail 50 app`，确认没有数据库错误；
   - 用 owner 账号登录看板，事务列表、群列表、设置页的内容和搬迁前一致；在「QQ 接入」页确认 QQ 仍在线；
   - 抽查行数：`docker compose --profile pg exec postgres psql -U note_cue -d note_cue -c 'select count(*) from notice_item'`，与工具日志里的数字一致。

   核对无误后，`data/note_cue.db` 不再使用，可以连同备份按第 6 节保存一段时间后删除。

### 3.2 回退

切换后发现问题，回到 SQLite：

1. `docker compose --profile llbot --profile pg stop app`
2. `.env` 里的 `DATABASE_URL` 改回 `sqlite+aiosqlite:///data/note_cue.db`；
3. `docker compose --profile llbot up -d`（不带 `pg`），然后可以 `docker compose --profile pg stop postgres`。

搬迁工具不改 SQLite 文件，所以回退后数据停在搬迁那一刻；**切换后写进 PostgreSQL 的新数据不会自动回到 SQLite**，没有反向搬迁工具。所以核对要尽快做，发现问题就尽早回退。万一 `data/note_cue.db` 也坏了，用第 2 步的备份还原（见 5.1）。

## 4. 公网入口（Caddy 反向代理）

默认所有端口只绑 `127.0.0.1`。要让同学从公网访问，叠加 `deploy/compose.public.yaml`：它起一个 Caddy，自动申请 HTTPS 证书，只反代 notice·cue 的看板。

启用后的端口：

| 端口 | 谁监听 | 对外 |
|---|---|---|
| 80/tcp | Caddy | 是（申请证书、跳转 HTTPS） |
| 443/tcp、443/udp | Caddy | 是（HTTPS、HTTP/3） |
| 8000 | notice·cue | 否，不再发布，只有 Caddy 经内部网络访问 |
| 3080、3001 | LLBot | 否，仍只绑 127.0.0.1 |
| 5432 | PostgreSQL | 否，不发布 |

### 4.1 步骤

1. **准备域名**：国内服务器对外提供网站必须用**已完成 ICP 备案**的域名，否则云厂商会拦截 80/443 的访问；域名备案主体要与服务器所在云厂商的备案接入一致。
2. **域名解析**：在 DNS 里加一条 A 记录（有 IPv6 再加 AAAA），把域名（如 `notes.example.com`）指向服务器公网 IP。用 `dig +short notes.example.com` 确认生效后再继续，否则证书申请会失败，多次失败可能被 CA 限流。
3. **开放端口**：在云厂商安全组和服务器防火墙里放行 80/tcp、443/tcp、443/udp。不要放行 8000、3080、3001、5432。
4. **配置 `.env`**：

   ```dotenv
   NOTE_CUE_DOMAIN=notes.example.com
   ```

   `WEB_HTTPS_ONLY` 由覆盖文件固定设为 `true`（会话 Cookie 只走 HTTPS），不用手工改；在 `.env` 里写成 `true` 也可以，效果相同。
5. **启动**：

   ```bash
   # SQLite 方案
   docker compose -f compose.yaml -f deploy/compose.public.yaml --profile llbot up -d
   # PostgreSQL 方案
   docker compose -f compose.yaml -f deploy/compose.public.yaml --profile llbot --profile pg up -d
   # 用 deploy.sh 部署的服务器：在 .env 加 DEPLOY_PUBLIC=true，然后重新部署当前版本
   ```

6. **验证**：`curl -I https://notes.example.com/login` 返回 200；`curl -I http://notes.example.com/` 跳转到 HTTPS；看板登录正常。日历订阅地址变成 `https://notes.example.com/calendar/<token>.ics`，已经订阅的同学需要换成新地址。

### 4.2 说明

- **来源地址**：Caddy 用 `X-Real-IP` 把客户端真实地址传给后端，客户端自己伪造的同名头会被覆写。notice·cue 只在对端是 Caddy 固定地址（`172.30.250.2`，在单独的 `edge` 网络上）时读这个头，由环境变量 `CLIENT_IP_HEADER` 和 `TRUSTED_PROXY_CIDRS` 配置；它们会覆盖 `deploy/compose.deploy.yaml` 里 EdgeOne 用的那一组，所以同一套部署只能走一种公网入口。若 `172.30.250.0/28` 与服务器上已有网络冲突，在仓库的 `deploy/compose.public.yaml` 里把网段、`ip_range`、Caddy 地址、`TRUSTED_PROXY_CIDRS` 四处一起改。用 `deploy.sh` 部署的服务器上，`deploy/` 里除 `compose.slots.yaml` 外的文件每次部署都会被仓库里的版本覆盖，直接在服务器上改会丢。
- **证书数据**：在 `data/caddy/`，含 TLS 私钥，按敏感数据处理（第 6 节）；丢了会自动重新申请，但频繁重签可能被限流。
- **改 `deploy/Caddyfile` 后**重启 Caddy 容器生效。
- Caddy 不记访问日志：日历订阅地址里带 token，访问日志会把它写到磁盘上。

## 5. 备份与恢复

`deploy.sh` 只在这次要改表结构时备份数据库，放在 `data/backups/`（`auto-<UTC 时间>-<提交哈希>.db` 或 `.dump`，保留最近 5 份）。它只用来应付升级失败，和数据库在同一块盘上，不能代替下面的定期备份。

备份文件一律按第 6 节的要求存放。建议每天一次，至少保留 7 份；每次大版本升级前额外手工备份一次。

### 5.1 SQLite

**备份**（在线，不用停服务；用 SQLite 自带的备份接口在容器里拿到一致的快照再输出到宿主机，不要在运行中直接 `cp` 数据库文件）：

```bash
umask 077
mkdir -p ~/note-cue-backup
docker compose --profile llbot exec -T app sh -c \
  'python -c "import sqlite3; s=sqlite3.connect(\"data/note_cue.db\"); d=sqlite3.connect(\"/tmp/snapshot.db\"); s.backup(d); d.close(); s.close()" && cat /tmp/snapshot.db && rm /tmp/snapshot.db' \
  > ~/note-cue-backup/note_cue-$(date +%Y%m%d-%H%M%S).db
```

**恢复**（`data/` 按第 6 节收紧权限后，下面操作 `data/` 的命令可能要加 `sudo`；放回的文件属主要是 uid 1000）：

```bash
docker compose --profile llbot stop app
# 先把当前文件挪走留底，再放回备份；-wal / -shm 要一起挪走，否则会和备份混在一起
mkdir -p data/replaced && mv data/note_cue.db data/note_cue.db-wal data/note_cue.db-shm data/replaced/ 2>/dev/null
cp ~/note-cue-backup/note_cue-<时间>.db data/note_cue.db && chown 1000:1000 data/note_cue.db
docker compose --profile llbot start app
```

### 5.2 PostgreSQL

**备份**（在线，`pg_dump` 拿到的是一致快照）：

```bash
umask 077
mkdir -p ~/note-cue-backup
docker compose --profile pg exec -T postgres \
  pg_dump -U note_cue -d note_cue --format=custom > ~/note-cue-backup/note_cue-$(date +%Y%m%d-%H%M%S).dump
```

**恢复**（覆盖当前库）：

```bash
docker compose --profile llbot --profile pg stop app
docker compose --profile pg exec -T postgres \
  pg_restore -U note_cue -d note_cue --clean --if-exists --no-owner --single-transaction < ~/note-cue-backup/note_cue-<时间>.dump
docker compose --profile llbot --profile pg start app
```

只适用于备份与当前程序版本相同的情况。跨版本恢复时，新版本多出来的表不在备份里、`--clean` 清不掉，要先清空：停掉 `app` 后执行 `docker compose --profile pg exec postgres psql -U note_cue -d note_cue -c 'DROP SCHEMA public CASCADE; CREATE SCHEMA public;'`，再执行上面的 `pg_restore`，并去掉 `--clean --if-exists`。

`--single-transaction` 让恢复要么全部成功、要么不动原库。恢复到一台新服务器时，先按 2.2 起一个空的 `postgres`，再执行上面的 `pg_restore`。

### 5.3 其他要一起备份的

- `.env`：口令与密钥，丢了看板上保存的加密密钥就解不开（`SESSION_SECRET`）。
- `data/llbot/`：各用户的 QQ 登录会话；丢了每个人都要重新扫码登录。备份前先停 LLBot（`docker compose --profile llbot stop llbot`），避免拷到写了一半的文件。
- `config/`：旧版单用户配置（多用户版的画像已在数据库里）。

## 6. 敏感数据与存放要求

`data/` 目录和 `.env` 里都是敏感数据，任何时候不进 Git（`.gitignore` 已忽略），不发到聊天群、网盘公开链接或工单附件里。

| 路径 | 内容 | 敏感在哪 |
|---|---|---|
| `.env` | 数据库口令、`SESSION_SECRET`、各类 token | 拿到就能登录看板、解密数据库里加密保存的密钥、连上数据库 |
| `data/note_cue.db`（SQLite）/ `data/postgres/`（PostgreSQL） | 全部用户的账号、群消息原文、事务、画像、加密后的模型 key 与 SMTP 口令 | 同学的聊天内容与个人信息 |
| `data/llbot/` | 每个用户的 QQ 登录会话、LLBot Auth Token、WebUI 口令 | 拿到就能以同学的 QQ 身份收发消息，**风险最高** |
| `data/backups/` | 部署时自动做的数据库备份，与数据库同等敏感 | 同上 |
| `data/caddy/` | TLS 证书私钥、ACME 账户密钥 | 可被用来冒充站点 |
| `data/records/` | 录制的原始 QQ 事件 | 含他人聊天原文 |

要求：

- **目录权限**：`data/` 归应用容器的用户（uid 1000）所有，其他用户不可读：

  ```bash
  sudo chown 1000:1000 data && sudo chmod 700 data
  chmod 600 .env
  ```

  `data/postgres/` 由 PostgreSQL 容器自己设成 700，不要改它的属主。服务器上只给需要运维的人开 SSH 账号。
- **备份存放**：
  - 备份文件权限 600、目录 700（上面的命令都先 `umask 077`）；
  - 至少一份放在服务器以外的地方（另一台机器或对象存储的私有桶），离开服务器前先加密，例如 `age -r <公钥> -o x.age x.dump` 或 `gpg --symmetric`，私钥 / 口令不和备份放在一起；
  - 不放在 Web 可访问的目录、不放公开分享链接；
  - 定期删除过期备份，删用户数据时（用户注销）要记得旧备份里还有，按保留期限自然过期。
- **注册提示**：服务器上保存着同学的 QQ 登录会话，注册页应写明这一点，让同学知情后再接入。

## 7. 槽位：每人一个 LLBot 容器

owner 用原有的 `llbot` 服务（0 号槽位）。其他用户每接一个 QQ 占一个**槽位**（默认每人 1 个，最多 3 个）：一个 LLBot 容器 `slotN-llbot`，加一个与它共用网络的出口边车 `slotN-egress`。槽位数量在部署时定好，notice·cue 只负责把空闲槽位分给用户和回收，不能自己增减容器。

- 槽位不发布端口，只有 compose 网络内能访问。
- 没分配的槽位出站全部断开；分配时 notice·cue 才写入直连或代理的配置。代理不通时断网，不会改走服务器 IP。
- 直连的槽位也连不到内网、其他容器和云元数据地址。服务器上装了 fake-IP 模式（`198.18.0.0/15`）的透明代理时，直连的槽位会断网，要让槽位绕开它。
- 槽位里的 QQ 只由 notice·cue 启动：容器或宿主机重启后，正常的槽位最多约 1 分钟恢复；已暂停、停用、回收中和有异常的不会自己上线。notice·cue 没在运行时，重启过的槽位会一直停着。
- 容量：每个槽位未登录时约 80–110 MiB，登录后估计 200–300 MiB（未实测）。默认生成 10 个，先少放几个人，观察内存与 QQ 风控情况再加。

### 7.1 首次启用

1. **生成**（在部署目录执行，需要宿主机有 Python 3.10 以上，不用装依赖）：

   ```bash
   python3 deploy/gen_slots.py --count 10
   ```

   生成 `deploy/compose.slots.yaml` 与清单 `data/llbot-slots/slots.json`，并建好 `data/llbot-slots/<编号>/`、`data/proxy-slots/<编号>/`。`data/` 不属于当前用户时加 `sudo` 运行。输出样例见 `deploy/compose.slots.example.yaml`。

2. **改属主**：脚本会打印这条命令，Linux 上必须执行，否则 LLBot（uid 1000）写不了数据，notice·cue 也写不了代理配置：

   ```bash
   sudo chown -R 1000:1000 data/llbot-slots data/proxy-slots
   ```

3. **`.env`** 加一行：

   ```dotenv
   SLOT_MANIFEST_PATH=data/llbot-slots/slots.json
   ```

4. **构建镜像并启动**：

   ```bash
   docker compose -f compose.yaml -f deploy/compose.slots.yaml --profile llbot build slot1-egress slot1-llbot
   docker compose -f compose.yaml -f deploy/compose.slots.yaml --profile llbot up -d --no-build
   ```

   所有槽位共用同两个镜像，构建一次即可。公网入口、PostgreSQL 的覆盖文件和 profile 照旧叠加，`compose.yaml` 必须放在第一个 `-f`。

5. **检查**：`docker compose -f compose.yaml -f deploy/compose.slots.yaml --profile llbot ps`，各 `slotN-egress`、`slotN-llbot` 都是 healthy。

6. **装上看门狗**（7.3），否则边车崩溃重启后对应用户的 QQ 会一直断网。

### 7.2 用 `deploy.sh` 部署的服务器

`gen_slots.py` 从第一次部署多用户版起就在部署目录的 `deploy/` 里。按 7.1 做完第 1–3 步，第 4 步换成重新部署当前版本：

```bash
bash releases/<当前提交哈希>/deploy/deploy.sh <当前提交哈希>
```

- 之后每次部署都会带上槽位。两种镜像按内容打标签，`deploy/llbot-slot/`、`deploy/proxy-slot/` 没变就不重新构建，槽位容器不重建，用户的 QQ 不掉线；内容变了才会重建并短暂断线。
- 边车镜像默认用 `http://mirrors.ustc.edu.cn` 安装 Debian 软件包，要换就在 `.env` 设 `APT_MIRROR`。必须是**不跳转 https** 的 http 源：`mirrors.cloud.tencent.com` 会跳转，而基础镜像里没有 CA 证书，构建会失败。
- `deploy/compose.slots.yaml` 丢了而槽位容器还在时，部署会拒绝执行，不会把它们删掉。
- `gen_slots.py` 的模板在新版本里改过时，要用原来的 `--count` 重新生成一次才会生效。

### 7.3 看门狗

边车容器被 Docker 重启后，LLBot 会留在旧的网络里、完全断网，必须重启 LLBot 才能恢复。notice·cue 不接触 Docker，所以由宿主机每分钟跑一次 `deploy/slot_watchdog.py`：发现边车比 LLBot 晚启动，就重启对应的 `slotN-llbot`。

- 只处理清单里的槽位；人工停掉的 LLBot 不会被拉起。
- 边车还没健康（防火墙没就位）时不重启，打印 `waiting-for-egress`，等下一轮。
- 先用 `--dry-run` 看它会执行什么：

  ```bash
  python3 deploy/slot_watchdog.py --dry-run
  ```

退出码：`0` 正常；`1` 有槽位没能重启；`2` 清单或 docker 命令有误。运行它的用户要能执行 `docker`。服务器上也不用带 `compose.deploy.yaml`：看门狗只查询和重启已有容器，不会重建。

部署脚本只把这些文件放进 `deploy/`，不会自动安装，二选一：

**systemd timer**（推荐，上一轮没跑完不会重复启动）。示例在 `deploy/systemd/`，把 `<部署用户>` 换成实际用户名：

```bash
for unit in service timer; do
  sed 's/<用户>/<部署用户>/g' deploy/systemd/note-cue-slot-watchdog.$unit \
    | sudo tee /etc/systemd/system/note-cue-slot-watchdog.$unit > /dev/null
done
sudo systemctl daemon-reload && sudo systemctl enable --now note-cue-slot-watchdog.timer
journalctl -u note-cue-slot-watchdog.service --since today
```

**cron**：把 `deploy/slot-watchdog.cron` 里那一行加进 `crontab -e`。

### 7.4 增减槽位

- **增加**：用更大的 `--count` 重新运行 `gen_slots.py`（已有槽位的内容不变），执行 `chown`，再 `up -d --no-build`，最后 `restart app` 让 notice·cue 重读清单。
- **减少**：先在管理端回收要去掉的槽位（编号最大的几个），再用更小的 `--count` 重新生成，`up -d --no-build --remove-orphans`，重启 `app`。没回收就去掉的槽位，notice·cue 会标成异常。数据目录不会自动删除，确认槽位已回收后再手工删。
- 不要手工改 `deploy/compose.slots.yaml` 和 `slots.json`，下次生成会被覆盖。

槽位建好后，还要在「管理 → 系统设置」打开「允许用户申请托管槽位」（默认关闭），其他用户才能申请；管理员手动分配不受这个开关限制。每人能接几个 QQ 也在这一页设（1–3，留空为 1），每个 QQ 占一个槽位，估算数量时要算进去。

**只给自己用的服务器（节点模式）**：`.env` 里写 `NODE_MODE=true`，槽位用 `python3 deploy/gen_slots.py --node` 生成（默认 3 个，也最多 3 个）。这时整台服务器最多 3 个 QQ，每个账号默认就能接 3 个，不用 0 号槽位，也不看上面的开关。清单超过 3 个槽位时 notice·cue 拒绝启动。这里是手工部署的写法；一键安装与自动更新见 [node.md](node.md)。

### 7.5 敏感数据与备份

- `data/llbot-slots/` 里是各用户的 QQ 登录会话、LLBot Auth Token 与 WebUI 口令；`data/proxy-slots/` 里的 `egress.conf` 含用户的代理口令。两者都按第 6 节对 `data/llbot/` 的要求处理。
- 备份 `data/llbot-slots/` 前先停对应的 LLBot，避免拷到写了一半的文件；丢了用户要重新录入 Token 并扫码。

## 8. 从单用户版升级到多用户版

单用户版（main 上原来的版本）第一次部署多用户版时，会把数据库改成多用户结构。**升级不丢数据，但上线后再退回去会丢**：旧版本只能装下一个人的数据。所以先备份，上线后尽早核对。

本节讲的是用 `deploy.sh` 原地升级，升级后仍由你自己从源码部署。想改成能自动更新的自带服务器节点，用接管命令，数据留在原机，见 [adopt.md](adopt.md)。不要在这样的服务器上直接运行 `deploy.sh --node`：它会拒绝执行，不改动任何东西。

### 8.1 升级前

1. **手工备份一份，放到服务器以外**：数据库（5.1，容器名和命令对旧版本同样适用）、`.env`、`data/llbot/`。
2. **留一份旧版本源码包**：服务器只保留最近 3 个版本，回滚要用它。旧版本号用 `docker inspect -f '{{.Config.Image}}' note-cue-app-1` 查：

   ```bash
   mkdir -p ~/note-cue-backup && cp -a ~/note-cue/releases/<旧提交哈希> ~/note-cue-backup/
   ```

3. **补 `.env`**。下面几项缺了，部署会在动数据库之前失败，并一次列出缺哪些：

   | 变量 | 说明 |
   |---|---|
   | `SESSION_SECRET` | **保持原值**。换掉的话，看板上保存过的密钥与日历订阅都解不开 |
   | `OWNER_USERNAME` | 你的登录名，3–32 位小写字母、数字、下划线；只在第一次启动时采用，之后不能改 |
   | `OWNER_EMAIL` | 你的邮箱，之后可在看板「账号」页改 |
   | `PUBLIC_BASE_URL` | 看板对外的根地址，如 `https://note.example.com`，用于邮件里的链接；只用 SSH 转发访问就填 `http://127.0.0.1:8000` |
   | `WEB_HTTPS_ONLY` | 上一项是 https 时必须明确写，正常填 `true`（登录 Cookie 只走 HTTPS）。用 Caddy 公网入口时不用填 |

   有条件的几项：
   - `DASHBOARD_PASSWORD`：在单用户版看板上登录过的，口令已在数据库里，可以不填；否则必须有，至少 16 位。以后可能要回滚的话先留着。
   - `DASHBOARD_PASSWORD`、`CALENDAR_TOKEN` 只要填了就必须至少 16 位。
   - `CLIENT_IP_HEADER`、`TRUSTED_PROXY_CIDRS` **不要**写在 `.env` 里：服务器上以 `deploy/` 下的 compose 文件为准，见第 9 节。

### 8.2 部署时发生什么

1. 检查 `.env`；构建新镜像；用新镜像核对配置取值与数据库版本。到这里为止旧版本照常运行，失败了不受影响。
2. 停掉旧版本的看板，备份数据库，执行迁移。
3. 启动新版本，等 `/healthz` 与登录页都正常。看板从第 2 步起停止服务，一般不到一分钟。
4. 第 2、3 步任何一步失败，都会恢复备份、还原部署文件、重新启动旧版本，`deploy.sh` 以非 0 退出。连恢复也失败时，看板保持停止并打印备份位置，这时不要直接启动旧版本。

迁移做的事：建账号、邀请码、审计等新表；插入 owner 账号；原有的事务、群消息、群分级、设置全部归 owner；看板口令转成 owner 的口令；日历订阅地址继续可用。

外部 PostgreSQL（不是 compose 里的 `postgres`）脚本没法代为备份，需要迁移时会停下来，备份后按它打印的命令带上 `DEPLOY_BACKUP_CONFIRMED=<提交哈希>` 在服务器上执行。

### 8.3 owner 首次登录

所有旧登录都会失效。打开登录页，用户名填 `OWNER_USERNAME`，口令用**原来的看板口令**，登录后会要求开启二步验证，恢复码只显示一次，当场存好。如果原来从没在看板上登录过，口令是 `DASHBOARD_PASSWORD`，会先要求改掉。

然后核对：事务与群分级都在；「QQ 接入」页显示在线；日历客户端能刷新；「管理 → 审计日志」里登录记录的 IP 是你自己的公网 IP（不是就看第 9 节）。

### 8.4 回滚

部署失败时会自动回到旧版本，不用手工处理。下面是**已经上线后**又要退回单用户版的做法。

代价：升级之后产生的数据全部丢失，包括其他同学的账号、设置和事务，以及你自己这段时间的新事务。所有槽位和 Caddy 也会停掉。

要先恢复数据库，再部署旧版本：旧代码不能用新结构的库，顺序反了看板起不来。

```bash
cd ~/note-cue
bash deploy/compose.sh stop app
ls -l data/backups/            # 找升级当天的 auto-<时间>-<新版本哈希>.db
# 当前的库挪走留底；data/ 收紧过权限时，下面的命令要加 sudo
mkdir -p data/replaced && mv data/note_cue.db* data/replaced/
cp data/backups/<备份文件> data/note_cue.db && sudo chown 1000:1000 data/note_cue.db
[ -d releases/<旧提交哈希> ] || cp -a ~/note-cue-backup/<旧提交哈希> releases/
bash releases/<旧提交哈希>/deploy/deploy.sh <旧提交哈希>
```

`.env` 里新加的变量不用删，旧版本会忽略。其他同学的 QQ 登录会话还在 `data/llbot-slots/`，确定不再升级就删掉。

`alembic downgrade` 也能降级，但它在当前数据上直接删除其他用户的数据，且 owner 登录过之后口令、加密的密钥都带不回去，不如恢复备份。

## 9. EdgeOne → nginx → 容器：可信代理怎么配

线上链路是：用户 → EdgeOne → 服务器上的 nginx → `127.0.0.1:8000` → 容器。容器看到的对端地址永远是 docker 网关，真实 IP 在 EdgeOne 加的 `EO-Connecting-IP` 头里。登录、注册、找回口令等按来源的频控，以及审计日志里的 IP，都靠它。

`deploy/compose.deploy.yaml` 已经配好应用这一段，不用在 `.env` 里填：

```yaml
CLIENT_IP_HEADER: EO-Connecting-IP
TRUSTED_PROXY_CIDRS: 172.29.254.1/32   # 只信任 default 网络的网关，即 nginx 经端口映射进来的请求
```

改网段时与同文件里的 `networks` 一起改。另外两段要你自己保证：

1. **nginx 原样转发这个头**。默认就会转发，不要用 `proxy_set_header EO-Connecting-IP ...` 改写它；同时传 `proxy_set_header Host $host;`。
2. **只有 EdgeOne 能连到 nginx**。应用信任的是「从 nginx 来的请求」，分不出它原先是不是经过 EdgeOne。谁都能直连服务器 80 / 443 的话，自己带一个 `EO-Connecting-IP` 就能冒充任意来源。任选一种：
   - 安全组只放行 EdgeOne 的回源网段（[源站防护](https://www.tencentcloud.com/document/product/1145/48535)，需付费套餐；网段会变，要跟着更新）；
   - 在 EdgeOne 规则里给回源请求加一个只有你知道的头，nginx 校验不符就拒绝。这个值是密钥，不要写进仓库。

配错的后果：

| 情况 | 后果 |
|---|---|
| 没设 `CLIENT_IP_HEADER`，或 `TRUSTED_PROXY_CIDRS` 没包含网关 | 所有人算成同一个来源：一个人连续输错口令，全站都登录不了；审计日志的 IP 全是网关 |
| `TRUSTED_PROXY_CIDRS` 太宽，或能绕过 EdgeOne 直连 nginx | 客户端可以伪造来源：换着 IP 无限次试口令，审计日志也不可信 |
| 头名写成 `X-Forwarded-For` | 它可以由客户端预先填写，同样可伪造；带多个地址时会被忽略，退回成同一个来源 |

上线后各验证一次：

- 用手机流量和电脑各登录一次，审计日志里应是两个不同的公网 IP。
- `curl -H 'EO-Connecting-IP: 203.0.113.9' https://<域名>/login` 走 EdgeOne 发一次伪造的头，在 nginx 日志（临时记录 `$http_eo_connecting_ip`）里应看到你的真实 IP。[EdgeOne 文档](https://www.tencentcloud.com/document/product/1145/54211)只说默认携带这个头，没有写明会覆盖客户端自带的值，所以要实测。
- 从外网直连服务器 IP 的 443，应该连不上或被拒绝。

### 自带服务器节点

节点默认用自带的 Caddy。本机已经有 nginx、前面还有 EdgeOne 时，在 `.env` 里改用外部入口：

| 变量 | 值 |
|---|---|
| `DEPLOY_EXTERNAL_PROXY` | `true` |
| `DEPLOY_PUBLIC` | `false`。两者必须恰好开一个，都开或都不开时拒绝部署 |
| `NOTE_CUE_DOMAIN` | 对外的域名 |
| `WEB_HTTPS_ONLY` | `true` |

这时不下载也不启动 Caddy，应用只绑定 `127.0.0.1:8000`；来源地址与网段由 `deploy/compose.external.yaml` 配好，取值与上面相同。上面要你自己保证的两条同样适用，证书、80 / 443 端口与 nginx 配置也由你自己维护，部署和更新都不会碰它们。

`DEPLOY_EXTERNAL_PROXY` 只用于节点，不带 `--node` 运行 `deploy.sh` 时会拒绝：那种部署本来就走这条链路，不需要开关。

### 改用 Caddy

改用 Caddy 公网入口（第 4 节）时不经过 EdgeOne 与 nginx，由 `deploy/compose.public.yaml` 换成 `X-Real-IP` 和 Caddy 的固定地址。同一台机器上 nginx 与 Caddy 会抢 80 / 443，只能选一个。

## 10. 升级到「一个账号多个 QQ」

适用于已经在跑多用户版的服务器。从单用户版直接升上来的，先看第 8 节，本节同样适用。

### 10.1 升级前

1. 按第 5 节备份数据库与 `.env`，放一份到服务器以外。
2. 有自己写的邮件规则、按行号取字段的，先改成按标签取：登录过两个以上 QQ 的账号，「摘要」之后会多一个「来源 QQ」。
3. 读数据导出文件的脚本：格式版本由 1 变成 2，多了消息与事务的来源 QQ。

### 10.2 升级后会看到的变化

- **不用重新登录看板**，登录密钥没有变。升级那一刻正停在「输入验证码」这一步的人，要从用户名和口令重来一次。
- **先用原来的 QQ 登录一次，再换号。** 升级后第一次登录的号会接上原来的全部历史；如果这时换了别的号，历史会记到新号名下。
- **「允许用户申请托管槽位」默认关闭**。要继续开放申请，由管理员到「管理 → 系统设置」打开。已经开通的不受影响。
- 每人默认仍是 1 个 QQ。要放宽，在同一页改默认值，或在用户详情里单独设置，最多 3 个。
- **开第 2 个 QQ 前要重新填一次 Auth Token**：以前填的只存在 LLBot 里，notice·cue 读不回来。第 1 个 QQ 不受影响。
- 保存 Auth Token 后 10 秒内不能再提交。
- 改出口代理时逐个等边车生效，每个最多 15 秒；3 个都没有响应时，保存要等 45 秒左右。
- 不带边车的槽位（0 号）：账号不再是 owner 之后，如果他的代理指向内网，notice·cue 会清掉 LLBot 里的这项代理。

### 10.3 节点模式与普通模式切换

节点模式不使用 0 号槽位：以 `NODE_MODE=true` 启动一次，0 号就会解绑并停用，原来登录的 QQ 只留历史。改回普通模式后，0 号**不会自动绑回 owner，管理端也不能手动分配 0 号**。要继续用 0 号，只能恢复切换前的数据库备份；否则给 owner 分配一个 1 号以后的槽位，重新扫码。所以在用着 0 号的服务器上，不要试着打开节点模式。

### 10.4 回退

优先恢复升级前的备份。用 `alembic downgrade e6b1c4d8f203` 也能退，但是：

- 有人占着两个以上槽位时会拒绝执行，先释放到每人一个。
- 备注名、每条消息来自哪个 QQ、「不再是我的号」标记都会丢失。
- 退回后再升级，这个账号多个 QQ 的历史会合并到第一个 QQ 名下。
