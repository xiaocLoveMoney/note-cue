# 自己的服务器：安装与维护

给在自己服务器上运行 notice·cue 的人看。最后一节[部署脚本接口](#部署脚本接口)给开发者看。

网站、数据和 QQ 登录信息都只在你的服务器上。管理后台只负责登记服务器、推荐版本，连不进你的服务器，也拿不到服务器密码。

## 需要什么样的服务器

| 项目 | 要求 |
|---|---|
| 系统 | Ubuntu 22.04、24.04、26.04，或 Debian 12、13，用 systemd 启动。Ubuntu 26.04 要先自己装好 Docker |
| CPU | amd64 或 arm64 |
| 内存 | 至少 2 GB（轻量数据库）；人多、用重型数据库时建议 4 GB 以上 |
| 硬盘 | 至少剩余 10 GB |
| 端口 | 80 和 443 没有被别的程序占用，并在云服务商的安全组里放行 |
| 域名 | 一个能添加解析记录的域名。服务器在国内的，域名要先备案 |

内存和硬盘是估计值，还没有在真实服务器上校准。测试环境（arm64，3 个槽位都没有登录 QQ）里，全部容器合计占内存约 270 MB（轻量数据库）或 300 MB（重型数据库），镜像占硬盘 1.0 GB 或 1.4 GB；登录 QQ 之后的内存占用没有测过。

已经装了 Docker 的，Docker 至少要 25.0，Docker Compose 至少要 2.24.4；没装的由安装脚本从 Docker 官方源安装（Ubuntu 26.04 除外）。

**服务器上已经有从源码部署的单用户版时，不要直接安装**，用[接管](adopt.md)把它转过来。安装脚本发现旧部署时会停下，不改动任何东西。

## 安装

在管理后台的网页上点「生成安装命令」，把命令复制到服务器的终端里运行。命令长这样：

```bash
curl -fsSL https://notice.xiaoclab.top/releases/download/<版本>/install.sh -o note-cue-install.sh \
  && echo "<校验值>  note-cue-install.sh" | sha256sum -c - \
  && sudo bash note-cue-install.sh https://<管理后台网址> \
  --release-base-url https://notice.xiaoclab.top/releases \
  --image-prefix notice.xiaoclab.top/xiaoclovemoney
```

**运行前核对两件事，原因见[已知限制](#已知限制)：**

1. 下载地址以 `https://notice.xiaoclab.top/releases/` 开头，其余部分除了尖括号里的三处都与上面相同。不一样就不要运行。
2. 第一次安装时，用自己的电脑打开 [GitHub 发布页](https://github.com/xiaocLoveMoney/note-cue/releases)，下载对应版本的 `manifest.json`，其中 `files` 下 `install.sh` 的 `sha256` 与命令里的校验值相同。

发布文件与镜像都从镜像站 `notice.xiaoclab.top` 下载，服务器不需要能访问 GitHub。内容由 GitHub Actions 签名，安装与更新时都会验证。

脚本分七步，每步打印「完成」，或「失败：原因。下一步：……」：

1. 检查服务器
2. 安装需要的软件
3. 下载并核对 notice·cue
4. 基本设置：选轻量或重型数据库，直接回车是轻量
5. 向管理后台登记：粘贴网页上的安装码。安装码 30 分钟内有效，只能用一次
6. 填写域名并安装网站：按提示添加解析记录，脚本会等它生效
7. 创建你的账号：打开终端里显示的网址，填开通码

中途断开时：

- 还没登记（第 5 步之前）：再运行一次同样的命令。已经做完的会跳过，已有的设置不会被覆盖。
- 已经登记：运行 `sudo note-cue-node setup`。
- 提示登记没有成功：安装码可能已经用掉，回网页重新生成一个，再运行一次同样的命令。

国内下载 Docker 很慢时，可以换 Docker 的镜像站：把命令里的 `sudo bash` 改成下面这样，后面的参数不变。

```bash
sudo NOTE_CUE_DOCKER_APT_URL=https://mirrors.aliyun.com/docker-ce/linux bash note-cue-install.sh https://<管理后台网址> …
```

镜像站给出的公钥会与 Docker 官方的核对，不一致就停止安装。

数据库选定后没有工具可以把轻量换成重型，开始使用前先想好。

## 日常命令

都在服务器的终端里运行：

| 命令 | 作用 |
|---|---|
| `sudo note-cue-node check` | 立即检查有没有新版本 |
| `sudo note-cue-node update` | 安装管理后台推荐的版本 |
| `sudo note-cue-node update --latest` | 安装发布页上的最新版本，管理后台长期打不开时用 |
| `sudo note-cue-node rollback` | 回到上一个版本，先看[回滚](#回滚) |
| `sudo note-cue-node restart` | 重启网站 |
| `sudo note-cue-node setup` | 继续没走完的安装 |
| `sudo note-cue-node setup-code` | 换一个新的开通码 |
| `sudo note-cue-node enroll https://<管理后台网址> --release-base-url … --image-prefix …` | 重新登记，完整命令由网页给出 |
| `sudo note-cue-node doctor` | 检查哪里不正常 |
| `sudo note-cue-node adopt --status` | 看[接管旧部署](adopt.md)走到了哪一步 |
| `sudo note-cue-node adopt --undo` | 撤回接管，回到旧部署 |
| `sudo note-cue-node adopt --finish` | 删除接管备份，之后不能再撤回 |

更新程序大约每 10 分钟联系一次管理后台。默认**不会**自动更新，要在网站的「系统更新」页点同意，或在那里改成自动更新。

更新时网站会短暂打不开。没有成功的话会自动恢复到原来的版本和数据。QQ 部分没有变化的更新不会让 QQ 掉线。

看网站的日志：

```bash
sudo bash /opt/note-cue/deploy/compose.sh logs --tail 50 app
```

不要直接用 `docker compose up`：漏带其中一个文件会删掉对应的容器。

### QQ 断网

看断网检查最近做了什么：

```bash
sudo journalctl -u note-cue-slot-watchdog.service --since today
```

- `restarted slot1-llbot`：已经重启了 1 号 QQ。
- `waiting-for-egress slot1-llbot`：网络组件还没准备好，下一分钟再看。
- `restart-failed`，或者没有记录但 QQ 仍然断网：手工重启，`sudo bash /opt/note-cue/deploy/compose.sh restart slot1-llbot`（2、3 号同理）。

更新进行中，或者更新中断后还没恢复时，这个检查会暂停。`sudo note-cue-node doctor` 和网站的「系统更新」页会提示。

## 使用本机已有的反向代理

普通安装由自带的 Caddy 占用 80 和 443 并申请证书。[接管](adopt.md)来的服务器改用**外部入口**：前面是本机已有的 nginx 与 CDN，`.env` 里是 `DEPLOY_EXTERNAL_PROXY=true`、`DEPLOY_PUBLIC=false`。目前只有接管会这样设置，全新安装不支持。

- 网站只监听 `127.0.0.1:8000`，不启动 Caddy，证书由你自己的 nginx 与 CDN 管理。
- 访问者的 IP 取自 `EO-Connecting-IP`，只信任本机转发来的请求。nginx 必须拒绝没有回源头的请求，否则别人可以伪造 IP，见 [deploy.md](deploy.md) 第 9 节。
- 更新、回滚与普通安装相同。`doctor` 不要求域名直接解析到这台服务器，另外检查应用端口有没有对外开放。

## 回滚

`sudo note-cue-node rollback` 回到上一次更新之前的版本。运行前要知道：

- **更新之后产生的数据可能丢失。** 那次更新改过数据库结构的话，数据库也会恢复到更新前的备份。
- **之后不能再装回这个版本**，只能等更新的版本。
- **只能回一版。** 回滚过一次之后，要等下次更新才能再回滚。
- 接管来的服务器在第一次更新之前没有可以回到的节点版本，要退回旧部署用 `sudo note-cue-node adopt --undo`。
- 更新前的备份已经不在，或者用的是你自己另外搭的 PostgreSQL 时，不能自动回滚，命令会直接失败，不改动任何东西。

回滚没有成功时，会恢复到回滚之前的版本和数据。

## 换安装码（重新登记）

管理后台不再认识这台服务器、怀疑登记信息泄露，或换了管理后台时：

1. 在网页上重新生成安装码。
2. 运行网页给出的重新登记命令，按提示粘贴。

登记成功之前，旧的登记一直有效，中途放弃不影响使用。网站和数据不受影响。

## 备份

网站的全部数据在 `/opt/note-cue/data`，设置在 `/opt/note-cue/.env`。**两样要一起备份**：你保存的各种口令用 `.env` 里的 `SESSION_SECRET` 加密，丢了就解不开。

更新前的自动备份在 `/opt/note-cue/data/backups`，只在更新要改数据库结构时才有，通常保留最近 5 份。它和网站在同一块硬盘上，不能代替你自己的备份。

## 已知限制

- **管理后台被攻破后，它的页面可能显示一条假的安装命令。** 下载地址与管理后台是同一个域名，只看域名认不出假命令，所以第一次安装要到 GitHub 发布页核对校验值。已经装好的服务器不受影响：它只安装签过名、而且比现有更新的版本。
- **能发布版本的人决定你的服务器上运行什么代码。** 管理后台不能强迫你更新，但你装的每个版本都来自发布者。
- 你对自己的服务器有完全的控制权。每台服务器最多 3 个 QQ 是软件里的限制，拦不住改代码的人；管理后台因此也不会相信服务器上报的内容。
- 管理后台打不开时，网站照常使用，只是收不到推荐的新版本。连续 14 天查不到新版本，「系统更新」页会提示。
- **发布页一直给旧版本时，服务器分辨不出来，也不会提示。** 能控制发布页或中间网络的人可以这样拖住更新，但不能让你装上旧版本或假版本。可以不时到 [GitHub 的发布页](https://github.com/xiaocLoveMoney/note-cue/releases)对照一下版本号。
- 镜像站停机时不能安装和更新，网站不受影响。能访问 GitHub 的服务器可以重新登记，把地址改成 GitHub：`--release-base-url https://github.com/xiaocLoveMoney/note-cue/releases --image-prefix ghcr.io/xiaoclovemoney`。
- QQ 的网络组件被 Docker 自动重启后，对应的 QQ 会断网。服务器每分钟检查一次并重启那个 QQ 的容器，所以通常会断一两分钟。一直没恢复时，见[QQ 断网](#qq-断网)。

## 文件位置

| 路径 | 内容 |
|---|---|
| `/opt/note-cue/` | 网站：`.env`、`data/`、`releases/`、`deploy/` |
| `/usr/local/sbin/note-cue-node` | 更新程序 |
| `/etc/note-cue-node/` | 登记信息（只有 root 可读）与核对用的公钥 |
| `/var/lib/note-cue-node/` | 更新程序的状态，以及与网站交换文件的目录 |
| `/var/log/note-cue-node/` | 安装与更新的日志 |

## 部署脚本接口

更新程序（`src/note_cue_node`）与 `deploy/deploy.sh --node` 之间的约定。实现在 `deploy/node/steps.sh`，改动时两边和 `tests/test_deploy_node.py` 一起改。

### 调用

```
bash <部署目录>/releases/<哈希>/deploy/deploy.sh --node <提交哈希>
bash <部署目录>/releases/<当前哈希>/deploy/deploy.sh --node --rollback
bash <部署目录>/releases/<哈希>/deploy/deploy.sh --node --recover <提交哈希>
```

- 哈希必须是完整的 40 位。加 `--dry-run` 只检查 `.env` 并打印计划，不调用 docker、不写结果文件；计划里有一行 `external=<true/false>`，表示是不是外部入口。
- `data/` 归容器里的用户所有。里面的挂载目录有符号链接时，脚本不改动任何东西就停下；下载期间才放进来的，切换时停下并恢复。
- `--recover` 的哈希是被中断的那次操作**要到达**的版本：更新时是新版本，回滚时是要回到的版本。
- 脚本用 9 号描述符锁 `<部署目录>/.deploy.lock`，其他继承来的描述符原样保留，所以调用者不要占用 9 号。脚本不留后台进程。

| 环境变量 | 说明 |
|---|---|
| `NOTE_CUE_DEPLOY_DIR` | 部署目录，默认 `/opt/note-cue` |
| `NOTE_CUE_MANIFEST` | **已验签**的清单的绝对路径，只有部署用。脚本不验签，只核对 `commit` 与要部署的哈希一致 |
| `NOTE_CUE_IMAGE_PREFIX` | 镜像前缀，默认 `ghcr.io/xiaoclovemoney`，只有部署用 |
| `NOTE_CUE_STEP_FILE` / `NOTE_CUE_RESULT_FILE` | 步骤文件、结果文件的绝对路径，不设就不写 |
| `HEALTH_TIMEOUT_SECONDS` | 等网站就绪的秒数，默认 90 |
| `NOTE_CUE_NODE_STATE_DIR` | 默认 `/var/lib/note-cue-node`，只在演练时改 |

`.env` 里 `DEPLOY_PUBLIC`（自带 Caddy）与 `DEPLOY_EXTERNAL_PROXY`（外部入口）必须恰好一个是 `true`，否则脚本不改动任何东西就停下。外部入口时叠加 `deploy/compose.external.yaml`，不拉取 `caddy`，就绪检查改为访问 `127.0.0.1:8000`。

`PATH` 由调用者给出，要能找到 `docker`、`python3`、`flock`、`curl`。

### 步骤文件

一行文字，进入每一步时原子替换：`download`、`backup`、`migrate`、`start`、`health`。不需要迁移时没有 `migrate`，`backup` 一闪而过；回滚时 `migrate` 表示正在恢复数据库备份。自动恢复旧版本期间保持在失败的那一步。

### 结果文件

`{"result": "…", "error_code": "…"}`，退出前原子写入。退出码 0 仅当 `succeeded`；参数用法错误是 2，不写结果文件。

| `result` | 含义 |
|---|---|
| `succeeded` | 已经是目标版本，而且就绪；`error_code` 是空串 |
| `rolled_back` | 改动之后失败，已恢复到操作之前的版本与数据 |
| `failed` | 正在运行的版本没有变。例外见下 |

`failed` 有三种例外：

- `restore_failed`：改动后没能恢复，网站可能停着。现场还在，处理后可以再运行 `--recover`。
- 第一次安装失败：没有旧版本可回，网站容器已删除，可以直接再运行一次。错误码是失败的原因。
- `--recover` 返回 `health_failed`：那次操作其实已经做完，现在运行的就是目标版本，但没有就绪。

| `error_code` | 出现在 |
|---|---|
| `manifest_invalid`、`arch_unsupported` | 清单缺失、读不懂、与哈希不符；没有本机架构的镜像 |
| `pull_failed`、`backup_failed`、`migrate_failed`、`start_failed`、`health_failed` | 对应的步骤 |
| `disk_full` | 拉取或备份失败，并且磁盘已满 |
| `interrupted` | 收到停止信号；`--recover` 恢复了旧版本；或上次中断的现场还没恢复就要求部署 |
| `restore_failed` | 见上 |
| `internal` | 其他，例如 `.env` 不合格、另一个部署正在进行、没有可以回滚的版本；部署目录里是不用节点方式部署的旧版本（要用 `note-cue-node adopt` 接管），这时什么都没改动 |

### 中断恢复

改动开始前，脚本把现场写进 `<部署目录>/.deploy-journal`，旧的部署文件放在 `.deploy-previous`，做完后都删掉。`--recover` 据此判断：

| 现场 | 结果 |
|---|---|
| 没有，目标版本没在运行 | `failed`，`error_code` 是空串：还没改动，或上一次 `--recover` 已经恢复完 |
| 没有，目标版本在运行且就绪 | `succeeded` |
| 有，目标版本的容器已建好 | 补完剩下的步骤并等它就绪：`succeeded`；不就绪就恢复：`rolled_back` |
| 有，其余情况 | 恢复数据库、部署文件与旧版本：`rolled_back` + `interrupted` |

可以重复执行，执行到一半再被杀也可以重来。数据库只恢复一次，旧版本起来之后写的数据不会被再次覆盖。被杀时遗留的一次性容器（迁移、备份）会先删掉。

### 回滚

每次部署成功后，上一版写进 `<部署目录>/.deploy-record`。`--rollback` 只能回这一版，成功后记录删除。那次部署做过迁移的，先备份现在的数据库，再恢复当时的备份；没做过迁移的不动数据库。回滚用版本目录里的 `.images` 取镜像，不需要清单。

### 对正在运行的网站的操作

一律经 **`<部署目录>/deploy/compose.sh`**（不是 `releases/` 里的那份）。它随版本切换一起更新，总是与正在运行的版本一致；第一次部署成功之前不存在。

```
compose.sh restart app
compose.sh exec -T app python -m note_cue.tools.node_status                  # 槽位数
compose.sh exec -T app python -m note_cue.tools.node_status --with-health    # 上报时用，多一项 is_healthy
compose.sh up -d --no-build --no-deps app      # 改过 .env 之后
```

### 分工

安装脚本负责：更新程序、`allowed_signers`、systemd 单元（`note-cue-node.{service,timer,path}` 与 `note-cue-slot-watchdog.{service,timer}`）、`/var/lib/note-cue-node/{public,requests}`、数据目录的属主、槽位文件（`gen_slots.py --node`），以及 `.env` 的初始内容。然后依次调用：

```
note-cue-node enroll <管理后台> --release-base-url <URL> --image-prefix <前缀>    # 安装码从标准输入读
note-cue-node setup --version <版本> --sequence <序号>
```

更新程序负责 `config.json`，以及 `.env` 里的 `NOTE_CUE_DOMAIN`、`PUBLIC_BASE_URL`、`SETUP_CODE_HASH`、`DEPLOY_PUBLIC`。定时器在登记之后、安装网站之前就打开了；接管旧部署时由 `note-cue-node adopt` 在成功之后才打开。

`note-cue-slot-watchdog` 每分钟运行 `<部署目录>/deploy/slot_watchdog.py`，脚本随版本更新。脚本不存在，或有 `.deploy-journal`（部署正在改动容器，或没能恢复）时跳过。

更新**不会**替换 systemd 单元与槽位文件；它们要改动时，用新版本的安装命令重新运行一次。
