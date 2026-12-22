# D4 报告：节点部署脚本与安装脚本

`deploy.sh --node` 的部署、自动恢复、`--rollback`、`--recover` 都已实现，在本机 Docker 上用真实镜像跑通，SQLite 与 PostgreSQL 各一遍。安装脚本在 Debian 13 与 Ubuntu 22.04 容器里走通第 1–5 步。带 systemd 的完整安装、与真实更新程序的联调没有做，留给收尾会话。

## 做了什么

- `deploy/node/steps.sh`：节点分支的全部实现，只在带 `--node` 时载入。`deploy.sh`、`lib.sh`、`compose.sh` 只加了接入点。
- `deploy/compose.node.yaml`、`deploy/node/image_refs.py`（从清单取本机架构的镜像引用）。
- `deploy/db_guard.py`：`check --node`；`backup` 与 `finalize` 加 `--keep`，清理旧备份时保留回滚要用的那份。
- `deploy/node/install.template.sh`、`note-cue-node.{service,timer,path}`、`allowed_signers` 占位。
- `docs/node.md`：用户说明与「部署脚本接口」。
- `tests/test_deploy_node.py`、`tests/fakes_node_docker.py`（有状态的假 docker）、`tests/test_node_install.py`。

## 测试结果

最后一次运行（各文件同时跑）：

| 范围 | 结果 |
|---|---|
| `tests/test_deploy_node.py` | 82 passed |
| `tests/test_deploy_script.py`（现有，未改） | 64 passed |
| `tests/test_node_install.py` 与 `tests/test_db_guard.py`（后者未改） | 70 passed（48 + 22） |
| `tests/node`（N4） | 273 passed |
| `tests/test_build_release.py`（P4） | 73 passed |
| ruff check、ruff format、shellcheck | 通过 |

`test_deploy_node.py` 在部署与回滚各 6 个位置的前后强行结束整个进程组，再运行 `--recover`，都回到新版本或旧版本，数据完整；恢复过程本身再被杀也能重来。

没有跑全量测试。

### 本机 Docker 演练

本地 registry，compose 项目 `nc4d4-sqlite` 与 `nc4d4-pg`。前台镜像从仓库构建，v2、v3 各多一个演练用迁移，v3 启动即退出。Caddy 与 PostgreSQL 用官方镜像。**槽位镜像是 alpine 替身，没有运行真的 LLBot 与出口边车。**

| 步骤 | 两种数据库的结果 |
|---|---|
| 首次部署 v1 | `succeeded`，HTTPS 登录页 200，请求目录可写 |
| 更新到 v2（有迁移，槽位镜像不变） | `succeeded`，1 号槽位的容器没有重建 |
| 更新到 v3 | `rolled_back` + `health_failed`，v2 与数据都在 |
| `--rollback` | `succeeded`，回到 v1，数据库回到更新前 |
| 再更新 v2，进入 `start` 步骤时 `kill -9` | `--recover` 得到 `rolled_back` + `interrupted` |
| 再运行一次 `--recover` | `failed`，错误码为空，v1 正常 |

### 安装脚本演练

- 真实 apt 与 Docker 官方源：两个系统都装上了 Docker 与 compose 插件。第一次约 1 分 43 秒（Debian）与 3 分 14 秒（Ubuntu），取决于网络。
- 第 3–5 步用 P4 的工具构建并签名的发布包、容器内的 HTTPS 假发布页与假管理后台、N4 的真实更新程序。`systemctl` 与 Docker 守护进程是替身，端口检查因此跳过了（端口占用另外单独试过）。
- 第二次运行：`.env` 校验值不变，不重复登记。安装码没有留在 `/opt`、`/etc`、日志与状态目录里；进程列表没有实际抓取，只由单元测试确认安装码走标准输入、不在参数里。
- 第 6 步停在问域名（没有终端输入），提示运行 `setup`，符合预期。
- `note-cue-node` 的三个 systemd 单元在 systemd 257 与 249 上都通过 `systemd-analyze verify`。

## 查证

- **Docker Compose 最低 2.24.4。** 文档写明 `!override` 从这一版起支持；实测 2.24.3 不报错但忽略它，结果里仍有 0 号槽位，2.24.4 正确。
- Docker Engine 最低 25.0：槽位的 `start_interval` 需要它。
- 文档经 Context7 查得；直接抓取 docs.docker.com 被本机策略拒绝。

## 与 N4 的接口核对

- `compose.sh` 路径一致：`<部署目录>/deploy/compose.sh`，谁都不用改。
- 锁描述符一致：N4 用 100 以上，`deploy.sh` 用 9。
- 参数、环境变量、步骤与结果格式按读代码核对一致，**没有一起跑过**。

## 契约没写、由我定的

1. **新增 `--recover`**（负责人已批准）。改动前把现场写进 `.deploy-journal`；现场没恢复之前拒绝再部署，错误码 `interrupted`。
2. **回滚前先备份现在的数据库**，旧版本起不来时能回到回滚之前。
3. **第一次安装失败报 `failed` 加失败原因**，不是 `restore_failed`；没起来的网站容器会删掉，可以直接重来。
4. **节点必须启用公网入口**，`DEPLOY_PUBLIC` 不是 `true` 就拒绝部署；也不接受 `.env` 里自定义槽位镜像。
5. **Caddy、PostgreSQL 用固定的本地标签** `note-cue/caddy:node`、`note-cue/postgres:node`，内容不变就不重建容器。
6. **不只清理旧版本目录，也删掉旧版本独有的镜像**；回滚目标不清理。
7. 服务结束后停 5 秒（`ExecStopPost`），避免前台反复写请求文件时单元因触发太频繁被 systemd 停用。
8. 安装脚本发现本机装过更高的序号时拒绝运行，不会把更新程序换旧。
9. 默认生成 3 个槽位，容器全部启动。2 GB 内存够不够没有测过。

## 补充：QQ 断网检查（负责人同意后追加）

出口边车被 Docker 自动重启后，对应的 LLBot 会一直断网。现在节点每分钟运行一次 `deploy/slot_watchdog.py`，发现后重启那个 LLBot。

- 新增 `deploy/node/note-cue-slot-watchdog.{service,timer}`，安装脚本与另外三个单元一起装上并启用。更新时同样不替换单元；被运行的脚本在部署目录里，随版本更新。
- 间隔与 `deploy/slot-watchdog.cron` 相同（每分钟），PATH 写死，都有测试核对。
- 两种情况下跳过：网站还没装好；有 `.deploy-journal`，即部署正在改动容器或中断后还没恢复。后者避免两边同时重启同一个容器。代价是恢复失败、现场一直留着时，检查也一直暂停，已写进 `docs/node.md`。检查恰好在部署写下现场之前开始的话仍会重叠，这个窗口没有消除。
- 定时用 `OnCalendar`，没有照搬 `deploy/systemd/` 示例的 `OnUnitActiveSec`：后者从服务上次启动算起，服务被跳过时没有新的起算时间。

测试：`tests/test_node_install.py` 53 passed（新增 5 个），`test_build_release.py` 与 `test_slot_watchdog.py` 通过，shellcheck、ruff 通过。

另外在 Debian 13（systemd 257）与 Ubuntu 22.04（systemd 249）容器里用真的 systemd 跑了约 7 分钟，docker 命令是替身，结果相同：没有脚本时跳过；脚本放好后下一分钟就重启了 `slot1-llbot`，之后不重复重启；有现场文件时连续跳过 3 次；删掉后下一分钟恢复检查。没有用真的边车与 LLBot 试过。

## 没验证的

- 带 systemd 的完整安装，以及 `note-cue-node` 的定时器与路径单元的实际触发（`note-cue-slot-watchdog` 的定时器已验证）。
- 真实域名、证书、`ghcr.io` 拉取，以及 Ubuntu 24.04、Debian 12、amd64。
- `flock` 的互斥与等待：本机 macOS 没有这个命令，测试与演练都跳过了这一段。
- 磁盘写满时的 `disk_full`。
- 真的 LLBot 在更新后是否保持在线。
- 内存与磁盘要求的实际数值。

## 留给收尾会话

- 在 Linux 上用真实更新程序调用真实 `deploy.sh`：更新、每一步 `kill -9`、回滚中断，两种数据库各一遍。
- 向导页列出的五行与安装脚本第 1–5 步的名称一致（只读代码核对）；第 6、7 步不在这几行里，请在走查时确认页面别处有没有说明。
- 更新不会替换 systemd 单元与槽位文件，以后改动它们需要用户重新运行安装命令；发布说明里要写明。

## 清理

演练用的容器、网络、镜像与 `/tmp` 下的文件都已删除。拉取过的公共镜像 `registry:3`、`debian:13`、`ubuntu:22.04` 保留，别的会话可能在用。`note-cue-llbot-1` 的启动时间没有变化。没有执行写 git 的命令，没有推送。
