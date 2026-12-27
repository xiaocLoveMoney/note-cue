# D3 部署与 CI：完成报告（2026-12-22）

部署脚本已能安全地从单用户版升级到多用户版，并支持槽位、PostgreSQL、Caddy；CI 增加了 PostgreSQL 全量测试。全部在本机临时目录与临时容器里验证，没有连接任何服务器，没有提交，没有推送。

## 改了什么

| 文件 | 内容 |
|---|---|
| `deploy/deploy.sh` | 重写流程：检查 → 构建 → 用新镜像核对配置与数据库 → 停应用、备份、迁移 → 切换 → 健康检查；切换后任何一步失败都恢复数据库与旧版本。加 `--dry-run` |
| `deploy/lib.sh`（新） | 读 `.env`、决定启用哪些部分、组装 compose 文件列表 |
| `deploy/compose.sh`（新） | 服务器上手工执行 compose 的入口，自动带齐文件和版本号 |
| `deploy/db_guard.py`（新） | 在新镜像里运行：配置检查、SQLite 备份 / 恢复、PostgreSQL 转储收发、保留最近 5 份（`KEEP_BACKUPS`） |
| `deploy/compose.job.yaml`（新） | 让一次性容器不接入项目网络 |
| `deploy/systemd/`、`deploy/slot-watchdog.cron`（新） | 看门狗安装示例，脚本不自动安装 |
| `deploy/compose.public.yaml` | 加 `ip_range`，修复 Caddy 起不来 |
| `.github/workflows/ci.yml` | 新增 `test-postgres`；其他任务和部署的触发条件没动。源码包本来就含整个 `deploy/`，不用改 |
| `docs/deploy.md`、`README.md`、`.env.example` | 升级、回滚、可信代理、可选部分的开关、看门狗步骤 |
| `tests/test_deploy_script.py`、`tests/test_db_guard.py`（新） | 86 条用例，以子进程跑真实脚本 |

启用方式：槽位看 `deploy/compose.slots.yaml` 是否存在；PostgreSQL、Caddy 看 `.env` 的 `DEPLOY_PG`、`DEPLOY_PUBLIC`。都不配时与现在一致。

## 实测中发现并修复的问题

1. **Caddy 起不来**：app 先启动，动态分到了 Caddy 的固定地址 `172.30.250.2`。
2. **腾讯云 Debian 源不能用**：`http://mirrors.cloud.tencent.com` 跳转到 https，基础镜像没有 CA 证书，边车镜像构建失败。默认改为 `http://mirrors.ustc.edu.cn`。
3. `compose run` 遇到网络定义变化会立即重建网络，把还在运行的旧版本断开。
4. 健康检查只看宿主机 8000 端口，启用 Caddy 后不发布该端口，必然失败。改为在容器内检查 `/healthz` 与 `/login`；没启用 Caddy 时另查宿主机端口。

## 验证

| 检查 | 结果 |
|---|---|
| 全量测试，SQLite | 1987 通过，4 跳过 |
| 全量测试，PostgreSQL（与 CI 相同的镜像和口令写法） | 1990 通过，1 跳过 |
| shellcheck、ruff | 通过 |
| actionlint 1.7.12 | 语法通过；内嵌 shellcheck 只对原有的两条 `ssh` 命令给 SC2029 提示（本来就要在本地展开） |
| `docker compose config`：默认、pg、public、槽位、全部 | 通过，已写成测试 |

真实 Docker 端到端（独立项目名、端口、网段；宿主机是 arm64 macOS）：

| 场景 | 结果 |
|---|---|
| 默认：`origin/main` 旧版 → 新版 | 数据保留，owner 建好，owner 的 LLBot 容器不重建 |
| 默认：迁移成功但应用起不来 | 数据库恢复、旧版本重新就绪 |
| 默认：按 `docs/deploy.md` 8.4 手工回滚 | 旧版本就绪，数据是升级前的 |
| pg：全新、升级、升级失败 | 都符合预期；失败后新建的表消失、删掉的数据回来 |
| 槽位：构建、部署、再部署 | 健康；再部署时槽位容器 ID 不变 |
| 槽位：边车镜像变了且版本坏 | 镜像标签与旧版本都还原 |
| 槽位文件丢失、Caddy 开关被关而容器还在 | 拒绝部署，不删容器 |
| 槽位 + public：部署、改网络定义再部署 | `https /login` 返回 200（本地证书） |

pg 与 public、槽位三者一起只验证了 `compose config`，没有一起真实启动。没有跑过启用槽位后的真实看门狗定时任务。

## 只能在真实服务器上验证

- EdgeOne、nginx 的来源头；伪造的 `EO-Connecting-IP` 会不会被 EdgeOne 覆盖（官方文档没有写明）；能否绕过 EdgeOne 直连。
- x64、国内镜像源的构建；`sudo chown`、`flock`；uid 不是 1000 的部署用户在 `data/` 为 700 时的权限。
- 用真实数据迁移的耗时；真实 QQ 在部署后是否保持在线。
- Caddy 向 CA 申请证书；systemd timer；GitHub 上的 `test-postgres` 任务。

## 需要知道的

- **新文件必须提交**：CI 用 `git archive HEAD` 打包，漏提交 `lib.sh`、`db_guard.py`、`compose.job.yaml` 会部署失败。
- **PostgreSQL 任务失败不会阻止部署**：按要求没有改部署任务的条件。要它把关，把 `needs` 改成 `[test, test-postgres, audit]`。
- CI 的数据库口令取 `github.run_id`：每次运行不同，但不是随机数。数据库只在 runner 本机、用完即毁。service 容器在步骤之前启动，用不了步骤里生成的值。
- 健康检查失败而回退时，新版本运行的那一两分钟里写入的数据会随备份恢复而丢掉；被换下的 SQLite 库留在 `data/backups/replaced.db`。
- **不属于本任务、没有改**：`.env.example` 里 `QQ_PUSH_USER_ID=` 留空时，`Settings` 会因「不是整数」拒绝启动，照抄样例的新部署会遇到（部署检查会提前指出）。建议在 `config.py` 里把空串当作未设置。
- `deploy/gen_slots.py` 的注释里还举例 `mirrors.cloud.tencent.com`，该文件正由别的会话修改，没有动。

## 上线当天操作清单

给仓库主人照着做，`<旧>` `<新>` 是提交哈希。

**前一天**

1. 确认本分支的 CI 全绿，包括 `test-postgres`。
2. 登录服务器，记下旧版本号：`docker inspect -f '{{.Config.Image}}' note-cue-app-1`。
3. 留一份旧源码包：`mkdir -p ~/note-cue-backup && cp -a ~/note-cue/releases/<旧> ~/note-cue-backup/`。
4. 编辑 `~/note-cue/.env`：
   - 加 `OWNER_USERNAME`、`OWNER_EMAIL`、`PUBLIC_BASE_URL`、`WEB_HTTPS_ONLY=true`；
   - `SESSION_SECRET` 不要动；`DASHBOARD_PASSWORD` 留着，至少 16 位；
   - 不要写 `CLIENT_IP_HEADER`、`TRUSTED_PROXY_CIDRS`；`DEPLOY_PG`、`DEPLOY_PUBLIC`、`SLOT_MANIFEST_PATH` 这次都不加。
5. 确认安全组只放行 EdgeOne 回源，见 `docs/deploy.md` 第 9 节。

**当天**

6. 按 `docs/deploy.md` 5.1 备份数据库，连同 `.env` 下载到服务器以外。
7. 合并到 `main`，在 Actions 页面看 `deploy` 任务。看板会停一小会儿。
8. 任务失败：看日志里 `deploy:` 开头的行。写着「已回到旧版本」就是安全的，改好再重跑；写着「app 保持停止」就先别启动，按 8.4 恢复。
9. 任务成功：用 `OWNER_USERNAME` 和原来的看板口令登录，开启二步验证，存好恢复码。
10. 核对：事务和群分级都在；QQ 在线；日历能刷新；审计日志里的 IP 是你的公网 IP；按第 9 节做三项来源检查。
11. 把 `data/backups/` 里当天的备份也下载一份。

**有问题要退回**：先按 `docs/deploy.md` 8.4 在服务器上回滚，再 revert `main`。越早越好，升级后的新数据会丢。

**稳定一两天后**：再按第 7 节开槽位（先 2–3 个）并装看门狗，之后才发邀请码。
