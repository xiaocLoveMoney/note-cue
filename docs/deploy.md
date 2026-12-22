# 部署指南：SQLite / PostgreSQL 两套方案与公网入口

本文讲多用户版 note-cue 的部署：数据库怎么选、怎么从 SQLite 升到 PostgreSQL、怎么开公网入口、怎么备份，以及哪些数据是敏感数据。

下文命令都在部署目录（仓库根目录，或服务器上的 `~/note-cue`）执行。服务器上的 compose 命令要多带部署覆盖文件和当前版本号，下文写作 `docker compose ...` 的地方，在服务器上换成：

```bash
NOTE_CUE_TAG=<当前运行的提交哈希> docker compose -f compose.yaml -f deploy/compose.deploy.yaml ...
```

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

- `POSTGRES_PASSWORD` 没配置时 `postgres` 容器直接报错退出，note-cue 也不会启动。
- note-cue 会等 `postgres` 健康检查通过后再启动，启动时自动把库迁移到最新版本。
- 数据在 `data/postgres/`。数据库端口不发布到宿主机，只在 compose 网络内可达；要在宿主机上查库，用：
  `docker compose --profile pg exec postgres psql -U note_cue -d note_cue`。
- `POSTGRES_PASSWORD` / `POSTGRES_USER` / `POSTGRES_DB` 只在数据目录**第一次初始化**时生效。之后再改 `.env` 不会改掉库里的口令，要改口令先在 psql 里执行 `ALTER USER`，再同步改 `.env` 里的两处。

## 3. 从 SQLite 升到 PostgreSQL

搬迁工具 `note_cue.tools.migrate_sqlite_to_pg` 做的事：把目标库迁移到最新版本，然后在**一个事务**里按外键顺序逐表分批复制、逐表核对行数、把自增序列对齐到各表最大 id。任何一步失败整个事务回滚，目标库不留半截数据；SQLite 源文件只读不改。日志只打表名和行数。

前提：源库已经是当前版本的结构（用当前版本的 note-cue 至少启动过一次；版本不一致时工具会拒绝执行并提示）。

### 3.1 步骤

1. **停服务**（LLBot 可以不停，只停 note-cue，保证搬迁期间没人写库）：

   ```bash
   docker compose --profile llbot stop app
   ```

2. **备份 SQLite**：note-cue 停下后把数据库文件连同可能存在的 `-wal`、`-shm` 一起拷走（存放要求见第 6 节；`data/` 按第 6 节收紧权限后，宿主机上的命令可能要加 `sudo`）：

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

4. **跑搬迁工具**（在 note-cue 镜像里跑，经 compose 网络连数据库）：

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

默认所有端口只绑 `127.0.0.1`。要让同学从公网访问，叠加 `deploy/compose.public.yaml`：它起一个 Caddy，自动申请 HTTPS 证书，只反代 note-cue 的看板。

启用后的端口：

| 端口 | 谁监听 | 对外 |
|---|---|---|
| 80/tcp | Caddy | 是（申请证书、跳转 HTTPS） |
| 443/tcp、443/udp | Caddy | 是（HTTPS、HTTP/3） |
| 8000 | note-cue | 否，不再发布，只有 Caddy 经内部网络访问 |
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
   # 服务器上：在 compose.yaml 后面先加 -f deploy/compose.deploy.yaml，再加 -f deploy/compose.public.yaml
   ```

6. **验证**：`curl -I https://notes.example.com/login` 返回 200；`curl -I http://notes.example.com/` 跳转到 HTTPS；看板登录正常。日历订阅地址变成 `https://notes.example.com/calendar/<token>.ics`，已经订阅的同学需要换成新地址。

### 4.2 说明

- **来源地址**：Caddy 用 `X-Real-IP` 把客户端真实地址传给后端，客户端自己伪造的同名头会被覆写。note-cue 只在对端是 Caddy 固定地址（`172.30.250.2`，在单独的 `edge` 网络上）时读这个头，由环境变量 `CLIENT_IP_HEADER` 和 `TRUSTED_PROXY_CIDRS` 配置；它们会覆盖 `deploy/compose.deploy.yaml` 里 EdgeOne 用的那一组，所以同一套部署只能走一种公网入口。若 `172.30.250.0/28` 与服务器上已有网络冲突，在 `deploy/compose.public.yaml` 里把网段、Caddy 地址、`TRUSTED_PROXY_CIDRS` 三处一起改。
- **证书数据**：在 `data/caddy/`，含 TLS 私钥，按敏感数据处理（第 6 节）；丢了会自动重新申请，但频繁重签可能被限流。
- **改 `deploy/Caddyfile` 后**重启 Caddy 容器生效。
- Caddy 不记访问日志：日历订阅地址里带 token，访问日志会把它写到磁盘上。

## 5. 备份与恢复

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

owner 用原有的 `llbot` 服务（0 号槽位）。其他用户每人占一个**槽位**：一个 LLBot 容器 `slotN-llbot`，加一个与它共用网络的出口边车 `slotN-egress`。槽位数量在部署时定好，note-cue 只负责把空闲槽位分给用户和回收，不能自己增减容器。

- 槽位不发布端口，只有 compose 网络内能访问。
- 没分配的槽位出站全部断开；分配时 note-cue 才写入直连或代理的配置。代理不通时断网，不会改走服务器 IP。
- 容量：每个槽位未登录时约 80–110 MiB，登录后估计 200–300 MiB（未实测）。默认生成 10 个，先少放几个人，观察内存与 QQ 风控情况再加。

### 7.1 首次启用

1. **生成**（在部署目录执行，需要宿主机有 Python 3.10 以上，不用装依赖）：

   ```bash
   python3 deploy/gen_slots.py --count 10
   ```

   生成 `deploy/compose.slots.yaml` 与清单 `data/llbot-slots/slots.json`，并建好 `data/llbot-slots/<编号>/`、`data/proxy-slots/<编号>/`。`data/` 不属于当前用户时加 `sudo` 运行。输出样例见 `deploy/compose.slots.example.yaml`。

2. **改属主**：脚本会打印这条命令，Linux 上必须执行，否则 LLBot（uid 1000）写不了数据，note-cue 也写不了代理配置：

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

### 7.2 服务器部署的差别

`deploy/deploy.sh` 目前还不认识槽位（计划在第三期接入），启用前要知道：

- **自动部署会移除槽位容器**：`deploy.sh` 执行 `up -d --remove-orphans` 时没有带 `compose.slots.yaml`，槽位容器会被当作多余的删掉。数据目录不受影响，但用户的 QQ 会掉线，每次部署后都要重新执行第 4 步的 `up`。接入 `deploy.sh` 之前，不建议在自动部署的服务器上给用户开放槽位。
- 部署目录里没有完整源码，脚本要从版本目录复制，镜像也从版本目录构建：

  ```bash
  cp releases/<提交哈希>/deploy/{gen_slots,slot_watchdog}.py deploy/
  docker build -t note-cue/llbot-slot:9.0.13-p1 releases/<提交哈希>/deploy/llbot-slot
  docker build -t note-cue-proxy-slot:local \
    --build-arg APT_MIRROR=http://mirrors.cloud.tencent.com releases/<提交哈希>/deploy/proxy-slot
  NOTE_CUE_TAG=<当前运行的提交哈希> docker compose -f compose.yaml -f deploy/compose.deploy.yaml \
    -f deploy/compose.slots.yaml --profile llbot up -d --no-build
  ```

### 7.3 看门狗

边车容器被 Docker 重启后，LLBot 会留在旧的网络里、完全断网，必须重启 LLBot 才能恢复。note-cue 不接触 Docker，所以由宿主机每分钟跑一次 `deploy/slot_watchdog.py`：发现边车比 LLBot 晚启动，就重启对应的 `slotN-llbot`。

- 只处理清单里的槽位；人工停掉的 LLBot 不会被拉起。
- 边车还没健康（防火墙没就位）时不重启，打印 `waiting-for-egress`，等下一轮。
- 先用 `--dry-run` 看它会执行什么：

  ```bash
  python3 deploy/slot_watchdog.py --dry-run
  ```

退出码：`0` 正常；`1` 有槽位没能重启；`2` 清单或 docker 命令有误。运行它的用户要能执行 `docker`。服务器上也不用带 `compose.deploy.yaml`：看门狗只查询和重启已有容器，不会重建。

**systemd timer**（推荐，上一轮没跑完不会重复启动）。把 `<用户>` 换成部署用户：

```ini
# /etc/systemd/system/note-cue-slot-watchdog.service
[Unit]
Description=note-cue slot watchdog
After=docker.service

[Service]
Type=oneshot
User=<用户>
ExecStart=/usr/bin/python3 /home/<用户>/note-cue/deploy/slot_watchdog.py --project-dir /home/<用户>/note-cue
```

```ini
# /etc/systemd/system/note-cue-slot-watchdog.timer
[Unit]
Description=Run note-cue slot watchdog every minute

[Timer]
OnBootSec=1min
OnUnitActiveSec=1min
AccuracySec=5s

[Install]
WantedBy=timers.target
```

```bash
sudo systemctl daemon-reload && sudo systemctl enable --now note-cue-slot-watchdog.timer
journalctl -u note-cue-slot-watchdog.service --since today
```

**cron**（`crontab -e`；`flock` 防止上一轮没结束又起一轮）：

```cron
* * * * * flock -n /tmp/note-cue-slot-watchdog.lock python3 $HOME/note-cue/deploy/slot_watchdog.py --project-dir $HOME/note-cue 2>&1 | logger -t note-cue-slot-watchdog
```

### 7.4 增减槽位

- **增加**：用更大的 `--count` 重新运行 `gen_slots.py`（已有槽位的内容不变），执行 `chown`，再 `up -d --no-build`，最后 `restart app` 让 note-cue 重读清单。
- **减少**：先在管理端回收要去掉的槽位（编号最大的几个），再用更小的 `--count` 重新生成，`up -d --no-build --remove-orphans`，重启 `app`。没回收就去掉的槽位，note-cue 会标成异常。数据目录不会自动删除，确认槽位已回收后再手工删。
- 不要手工改 `deploy/compose.slots.yaml` 和 `slots.json`，下次生成会被覆盖。

### 7.5 敏感数据与备份

- `data/llbot-slots/` 里是各用户的 QQ 登录会话、LLBot Auth Token 与 WebUI 口令；`data/proxy-slots/` 里的 `egress.conf` 含用户的代理口令。两者都按第 6 节对 `data/llbot/` 的要求处理。
- 备份 `data/llbot-slots/` 前先停对应的 LLBot，避免拷到写了一半的文件；丢了用户要重新录入 Token 并扫码。
