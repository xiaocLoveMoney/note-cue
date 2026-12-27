# 发布镜像站

镜像站让国内的服务器从 `notice.xiaoclab.top` 下载发布文件与镜像，不必直连 GitHub 与 ghcr.io。管理后台生成的安装命令默认就用它。它与管理后台装在同一台服务器上，经同一个入口网关对外提供。设计与取舍见 [CONTRACT.md](design/hub-ops/CONTRACT.md)。

## 它做什么

| 内容 | 来源 | 保留多久 |
|---|---|---|
| 发布文件（清单、签名、发布包、安装脚本） | 验过签后存在 `/opt/note-cue-mirror/releases/` | 一直保留 |
| 最新版本与之前 3 个版本的镜像 | 常驻仓库 `registry-pinned` | 常驻，被更新的版本挤出后删除 |
| 更早版本的镜像 | 缓存仓库 `registry-cache`，有人拉取时从 ghcr.io 取回 | 从存入时算起 24 小时，再次访问不会延长 |

- 镜像都按原摘要保存。节点按签名清单里的摘要拉取，重新编译的镜像摘要不同，会被拒绝。
- 每 30 分钟同步一次。最新版本的文件与镜像都齐了，才切换 `releases/latest`。
- 没通过验签的内容不会存入。`allowed_signers` 不镜像：它没有签名保护，从镜像站取公钥来核对镜像站的文件没有意义。
- 上游撤回最新版本后，`latest` 会跟着退回；撤回的版本不再常驻，但已存入的文件仍在。

## 安装

先完成 [hub-deploy.md](hub-deploy.md) 的自动部署，并成功部署过一次（要有 `/opt/note-cue-hub/current` 与 Docker 网络 `note-cue-mirror`）。然后：

```bash
sudo /opt/note-cue-hub/current/deploy/mirror/setup.sh
```

脚本可以重复运行。它会安装 skopeo，建低权限账号 `note-cue-mirror`，写入配置，启动两个仓库与两个定时器。已有的 `/etc/note-cue-mirror/mirror.env` 不会改动。

同步程序的代码与验签公钥取自 `/opt/note-cue-hub/current`，随管理后台自动更新。**改了 `deploy/mirror/` 下的 compose、仓库配置、单元，或者改了 `mirror.env`，要重新运行 `setup.sh`。** 重新运行会重建两个仓库的容器，中断几秒；有同步或垃圾回收在进行时，会先等它结束，最多 10 分钟。

## 配置

`/etc/note-cue-mirror/mirror.env`，没有密钥。每行一个 `名字=值`，不加引号，值后面不写注释。

| 名称 | 默认 | 说明 |
|---|---|---|
| `MIRROR_HISTORY_VERSIONS` | `3` | 最新版本之外，另外常驻几个历史版本，0–20 |
| `MIRROR_CACHE_TTL` | `24h` | 更早的版本保留多久，必须带单位 `m` 或 `h` |
| `MIRROR_UPSTREAM_RELEASES_URL` | GitHub 发布页 | 只能是 https，末尾不带斜杠 |
| `MIRROR_UPSTREAM_API_URL` | GitHub 接口 | 同上 |
| `MIRROR_UPSTREAM_IMAGE_PREFIX` | `ghcr.io/xiaoclovemoney` | 只影响常驻仓库的来源；缓存仓库的上游写在 `registry-cache.yml` |
| `MIRROR_PINNED_IMAGE_PREFIX` | `127.0.0.1:5010/xiaoclovemoney` | 主机只能是 `127.0.0.1`，端口与 `compose.mirror.yaml` 一致 |

## 日常维护

```bash
# 同步与垃圾回收的日志、下次运行的时间
journalctl -u note-cue-mirror-sync.service -n 50
journalctl -u note-cue-mirror-gc.service -n 50
systemctl list-timers 'note-cue-mirror-*'

# 立即同步一次
sudo systemctl start note-cue-mirror-sync.service

# 本机有哪些版本、镜像齐不齐（按默认配置；改过 mirror.env 的话，把改过的项加在 env 后面）
sudo -u note-cue-mirror env PYTHONPATH=/opt/note-cue-hub/current/src PYTHONDONTWRITEBYTECODE=1 \
  python3 -s -P -m note_cue_mirror status

# 两个仓库的状态与日志
cd /opt/note-cue-mirror/deploy
sudo docker compose --env-file /etc/note-cue-mirror/mirror.env -f compose.mirror.yaml ps
sudo docker compose --env-file /etc/note-cue-mirror/mirror.env -f compose.mirror.yaml logs --tail 50
```

### 磁盘

删除镜像只是去掉引用，磁盘要等垃圾回收才释放。同步删过镜像后会留下标记 `/var/lib/note-cue-mirror/gc-requested`，每天 04:30 左右的任务看到标记才回收。回收期间常驻仓库会停下，入口网关改用缓存仓库，下载不中断。

- **不要给 `garbage-collect` 加 `--delete-untagged`。** 全部镜像都是按摘要推送的，没有标签，加上会清空仓库。
- 剩余空间不足 5 GB 时停止复制镜像，这次同步算失败。
- 不要运行 `docker system prune` 之类的全局清理命令，这台服务器上还有别的项目。

## 出错时

同步失败会以非 0 退出，`systemctl status note-cue-mirror-sync.service` 显示 failed，下一轮自动重试。某个版本失败不影响其他版本，但只要有一处失败，这一轮就不删除任何镜像。

| 日志 | 原因与处理 |
|---|---|
| 还没有发布用的公钥 | 管理后台部署的版本里还没有公钥，见 [release.md](release.md)「把公钥部署到管理后台」 |
| 上游还没有正式版本 | 正常，等第一次发布 |
| 没能取得上游的版本列表 | 连不上 GitHub，或超过匿名访问的次数限制，等下一轮 |
| 跳过 v…：没通过验签 | 换过签名密钥后，还没存入的旧版本会这样，不算失败 |
| `ssh-keygen 拒绝`，且没有「跳过」 | 最新版本验签失败，不会对外提供。核对发布流程与 `allowed_signers` |
| 上游的 v… 与本机已有的内容不同 | 同一个版本号发布了两次。确认上游没被篡改后，删除 `releases/download/v…` 再同步 |
| 镜像 … 没能就绪：复制 … 失败 | 看后面 skopeo 的说明。`denied` 多半是 ghcr.io 上的包还没设为公开 |
| 连不上常驻仓库 | 看仓库的状态与日志；服务器在垃圾回收途中断电时，仓库会停着，重新运行 `setup.sh` 即可 |
| 另一次同步或垃圾回收正在进行 | 正常（退出码 75） |

节点拉取更早的版本时：

- 第一次拉取大的层会先等一段时间没有数据，因为缓存仓库要整层下载并核对完才开始响应。超时后重试即可。
- 返回 500 且缓存仓库的日志里有 `denied`：ghcr.io 上没有这个镜像，或包不是公开的。

## 停用

已经装好的服务器从镜像站取更新，**停用前要先把它们换走**，否则之后收不到新版本：

1. 在管理后台「系统设置 → 发布地址」把三项都改为 GitHub 与 ghcr.io 的地址：发布页 `https://github.com/xiaocLoveMoney/note-cue/releases`，镜像前缀 `ghcr.io/xiaoclovemoney`。
2. 改动只影响之后生成的命令，所以每台已经装好的服务器都要用管理后台给出的命令重新登记一次。访问不了 GitHub 的服务器没有别的下载来源。

然后停掉镜像站：

```bash
sudo systemctl disable --now note-cue-mirror-sync.timer note-cue-mirror-gc.timer
cd /opt/note-cue-mirror/deploy
sudo docker compose --env-file /etc/note-cue-mirror/mirror.env -f compose.mirror.yaml stop
```

管理后台的其他功能不受影响。`/opt/note-cue-mirror/` 里没有不能重新取得的数据，确认不再使用后可以删除；其中 `releases/` 被入口网关挂载，网关还在运行时只清空内容，不要删目录本身。
