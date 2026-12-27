# 发布一个版本

本文写给仓库所有者。发布出去的版本会装到用户自己的服务器上，**能发布版本的人决定那些服务器运行什么代码**，所以下面涉及密钥与批准的步骤只能由你本人做。

发布由 GitHub Actions 的 `release` 流水线（`.github/workflows/release.yml`）完成，只能手动触发。清单格式与设计理由见 [CONTRACT-P4.md](design/multi-user/CONTRACT-P4.md)「发布物」。

> 流水线还没有在 GitHub 上实际运行过。第一次发布请逐步核对，见「第一次发布」。

## 一次性准备

### 1. 生成签名密钥

在自己的电脑上运行（需要 OpenSSH 8.1 及以上，`ssh -V` 可以查看）：

```bash
mkdir -m 700 -p ~/note-cue-release-key
ssh-keygen -t ed25519 -N '' -C note-cue-release -f ~/note-cue-release-key/release
```

- `release` 是私钥，`release.pub` 是公钥。
- 私钥不能带口令，流水线没法输入。因此请把私钥离线备份一份（例如放进密码管理器），然后从电脑上删掉。
- 私钥不要提交到仓库，不要发给任何人，也不要贴给 AI 助手。
- 只用于发布，不要拿现有的登录密钥代替。

### 2. 建 `release` 环境，开启人工批准

仓库页面 Settings → Environments → New environment，名字填 `release`：

1. 勾选 **Required reviewers**，加上你自己，点 **Save protection rules**。只有你一个人维护时，不要勾选 **Prevent self-review**，否则你自己触发的发布没人能批准。
2. **Deployment branches and tags** 选 Selected branches and tags，只加 `main`。
3. **Environment secrets** → Add environment secret，名字 `RELEASE_SIGNING_KEY`，内容是私钥文件的全文，包括开头和结尾的 `-----` 两行。

私钥必须放在这个环境里，不要放进仓库级的 Actions secrets：放在仓库级，不经批准的任务也读得到。**环境没有设置 Required reviewers 时，签名任务不会等人批准，直接执行**，所以发布前请确认第 1 步已保存。

### 3. 把公钥提交到仓库

用下面命令的输出替换 `deploy/node/allowed_signers` 里的占位说明：

```bash
awk '{print "note-cue-release namespaces=\"release@note-cue\" " $1 " " $2}' ~/note-cue-release-key/release.pub
```

每行一把公钥，行尾不要加注释；以 `#` 开头的整行注释可以保留。写法不对，或者还是占位说明时，流水线会在打包前失败。

### 4. 把公钥部署到管理后台

管理后台和镜像站都用这份公钥验签，公钥随管理后台的代码一起部署。提交后推送到自动部署的触发分支（见 [hub-deploy.md](hub-deploy.md) 第 10 节），等 `hub-deploy` 成功，再在管理后台所在的服务器上确认：

```bash
grep -v '^#' /opt/note-cue-hub/current/deploy/node/allowed_signers
sudo systemctl start note-cue-mirror-sync.service
journalctl -u note-cue-mirror-sync.service -n 20
```

第一条应当输出刚才的公钥；日志里不再出现「还没有发布用的公钥，不同步」，在第一次发布之前会是「上游还没有正式版本」。

发布流水线用的是 `main` 上的名单，所以公钥也要合并到 `main`。

## 发布

### 触发

先确认要发布的提交已经在 `main` 上，并且它的 `ci` 全部通过。然后打开 Actions → release → Run workflow，分支选 `main`：

| 输入 | 说明 |
|---|---|
| 版本号 | 如 `v1.4.0`，不能与已有标签重复。只用于显示，新旧由自动递增的序号决定 |
| 更新说明 | 显示在用户的「系统更新」页，纯文本，最多 2000 字 |
| 最低可升级版本的序号 | 留空沿用上一版的，`0` 表示不限。填 N 表示序号小于 N 的服务器要先装中间版本 |
| 包含安全更新 | 勾选后，比这一版旧的服务器都会看到「包含安全更新」 |
| 这是第一次发布 | 只有第一次勾选 |

网页的输入框只能写一行。更新说明要分行时用命令行触发：

```bash
gh workflow run release.yml --ref main -f version=v1.4.0 -f notes="$(cat notes.txt)"
```

### 批准

流水线依次执行 `check`（核对分支、CI、标签与序号）、`build`（构建三个镜像）、`mirror`（复制 Caddy 与 PostgreSQL 镜像）、`package`（生成发布包与清单），然后停在 `sign` 等你批准。批准之前：

1. 看 `package` 任务的摘要，核对版本号、序号、提交哈希。序号应当是上一版加 1。
2. 需要时下载产物 `release-unsigned`，查看 `manifest.json`、`install.sh` 与 `bundle.tar.gz`。
3. 确认这次是你自己触发的。

核对无误后点 **Review deployments** → 勾选 `release` → **Approve and deploy**；有疑问就 **Reject**，不会留下发布页，序号也没有用掉。之后 `sign` 签名并用仓库里的公钥验一遍，`publish` 建标签和发布页。

### 第一次发布

1. 勾选「这是第一次发布」。
2. **镜像默认是私有的**，用户的服务器取不到，所以 `package` 会失败，并指出是哪个镜像。到你的 GitHub 主页 → Packages，把 `note-cue`、`llbot-slot`、`proxy-slot`、`caddy`、`postgres` 逐个改为公开：Package settings → Danger Zone → Change visibility → Public。改成公开后不能再改回私有。
3. 回到这次运行，选 **Re-run failed jobs**，不需要重新构建。

以后的版本沿用已有的镜像仓库，不用再改。

### 更新说明里要写明的

更新只替换网站、镜像、`deploy/` 下的脚本与更新程序本身，**不会替换**下面两类文件。改动了它们的版本，更新说明里要请用户在网页上重新生成安装命令再运行一次：

- systemd 单元（`deploy/node/*.service`、`*.timer`、`*.path`）；
- QQ 槽位的设置（`deploy/gen_slots.py` 生成的 `compose.slots.yaml` 与 `slots.json`）。已有的槽位文件重装时也会保留，要改动它得另外给出步骤。

### 等镜像站同步

用户的服务器从镜像站 `notice.xiaoclab.top` 下载，镜像站每 30 分钟同步一次，文件与镜像都齐了才把它当作最新版本。等不及就在管理后台所在的服务器上运行 `sudo systemctl start note-cue-mirror-sync.service`，维护说明见 [mirror.md](mirror.md)。

同步后在自己的电脑上核对，三个镜像都能取到才算齐（`<提交哈希>` 是发布的那个提交，要写全 40 位）：

```bash
work="$(mktemp -d)"
curl -fsSL -o "$work/github.json" https://github.com/xiaocLoveMoney/note-cue/releases/latest/download/manifest.json \
  && curl -fsSL -o "$work/mirror.json" https://notice.xiaoclab.top/releases/latest/download/manifest.json \
  && cmp "$work/github.json" "$work/mirror.json" && echo 清单一致
python3 -I deploy/node/image_refs.py "$work/mirror.json" --commit <提交哈希> --arch amd64 \
  --prefix notice.xiaoclab.top/xiaoclovemoney | grep -E '^(note-cue|llbot-slot|proxy-slot) ' \
  | while read -r name reference; do
      docker buildx imagetools inspect --raw "$reference" >/dev/null && echo "$name 能取到"
    done
```

**镜像站没有同步好之前，不要在管理后台放行。** 管理后台的「系统设置 → 发布地址」可以把它自己读取的发布页也改成镜像站，这样它只会看到已经同步好的版本。

### 发布之后

管理后台会从发布页读到新版本。它默认不自动推荐，由你在管理后台放行。

放行并推荐完成后，在向导里生成一次安装命令，核对它与下面一致（`<版本>`、`<校验值>` 与管理后台网址除外）。`README.md` 与 `docs/node.md` 公布的是同一条，三处由测试核对：

```bash
curl -fsSL https://notice.xiaoclab.top/releases/download/<版本>/install.sh -o note-cue-install.sh \
  && echo "<校验值>  note-cue-install.sh" | sha256sum -c - \
  && sudo bash note-cue-install.sh https://<管理后台网址> \
  --release-base-url https://notice.xiaoclab.top/releases \
  --image-prefix notice.xiaoclab.top/xiaoclovemoney
```

校验值是 `manifest.json` 里 `files` 下 `install.sh` 的 `sha256`。命令里的下载地址与管理后台同一个域名，只看域名认不出假命令，所以公开文档要求用户第一次安装时到 GitHub 发布页再核对一次校验值。

## 撤回

发现某一版有问题时，两件事都要做：

1. 在管理后台的发布管理页点「撤回」，不再向服务器推荐它。
2. 把它在发布页上标成预发布：编辑该版本，勾选 **Set as a pre-release**；或者运行 `gh release edit v1.4.0 --prerelease`。这样「最新版本」的网址不再指向它，直接从发布页更新的服务器也不会装到它。镜像站要到下一次同步才跟着退回，急的话立即同步一次。

然后修好问题，发布一个新版本。撤回不会让已经装上的服务器退回去，它们要等新版本，或者由主人在服务器上运行 `sudo note-cue-node rollback`。

**不要删除发布页上的版本，也不要改动其中的文件。** 下一版的序号取自最近发布的一版（包括预发布的）；删掉以后同一个序号会被用第二次，已经装过它的服务器会拒绝新版本。

## 换签名密钥

服务器只信任它手里的公钥名单，名单随新版本一起下发，所以要分两步，中间隔一次发布：

1. **用旧密钥发布一版，名单里带两把公钥。** 生成新密钥，把新公钥加到 `deploy/node/allowed_signers`，旧的保留，照常发布。记下这一版的序号 N。
2. **换成新密钥，再发布一版。** 把 `release` 环境里的 `RELEASE_SIGNING_KEY` 换成新私钥，名单仍保留两行，发布时「最低可升级版本的序号」填 **N**。这样还没装过第 1 步那一版的服务器会先装它，拿到新公钥，再装这一版；不填的话，它们会因为不认识新密钥而拒绝更新。

第 2 步的版本发布后，才能从名单里删掉旧公钥，删除从再下一版起生效。提前删掉的话，流水线验不过上一版的清单，会停在 `check`。以后每一版的「最低可升级版本的序号」都不要小于 N（留空即沿用）。

管理后台的公钥名单在构建镜像时放进去。**第 1 步提交新公钥后、第 2 步发布之前，要重新构建并部署管理后台**（见 [hub-deploy.md](hub-deploy.md)），否则它和镜像站都认不出用新密钥签的版本。

**私钥泄露时**：立即从 `release` 环境删掉它，再检查发布页有没有不是你发布的版本。拿到私钥的人还要能把文件放到发布页，才能影响服务器，所以同时检查 GitHub 账号的登录记录与仓库协作者。然后尽快完成上面两步。没有办法远程让服务器不再信任旧公钥，要等它们装上只带新公钥的版本。

**私钥丢失且没有备份时**：没法再给已有的服务器发布更新，只能换新密钥，请用户重新运行新版本的安装命令。这种情况没有演练过。

## 在本机生成发布物

构建工具只用 Python 标准库，不访问网络（Python 3.12）。用来检查打包内容，或者用临时密钥演练，不会发布任何东西：

```bash
work="$(mktemp -d)"
ssh-keygen -q -t ed25519 -N '' -C test -f "$work/key"
awk '{print "note-cue-release namespaces=\"release@note-cue\" " $1 " " $2}' "$work/key.pub" >"$work/signers"
# images.json：{"note-cue": {"amd64": "sha256:…", "arm64": "sha256:…"}, …}，五个镜像都要有
identity=(--version v0.0.1 --sequence 1 --commit "$(git rev-parse HEAD)")
python3 tools/build_release.py build "${identity[@]}" --min-sequence 0 --security-sequence 0 \
  --created-at 2027-01-10T08:00:00Z --images images.json --allowed-signers "$work/signers" --output "$work/release"
python3 tools/build_release.py sign "$work/release" "${identity[@]}" --key "$work/key" --allowed-signers "$work/signers"
python3 tools/build_release.py verify "$work/release" "${identity[@]}" --allowed-signers "$work/signers"
```

同样的输入总得到同样的字节。`deploy/` 下的文件默认都会进发布包，不该给用户的要加到 `tools/build_release.py` 的 `EXCLUDED_DEPLOY_PATHS`。`--image-prefix` 与 `--release-base-url` 是写进安装脚本的默认地址，流水线传的是镜像站，演练时可以指向别处。

## 常见失败

| 任务 | 提示 | 处理 |
|---|---|---|
| `check` | 这个提交的 CI 还没有全部通过 | 等 CI 完成；有任务失败就先修好 |
| `check` | 标签已经存在，或查询失败 | 换一个版本号；括号里是 `0` 表示已存在，其他数字是网络问题，重跑即可 |
| `check` | 找不到上一版 | 第一次发布要勾选对应选项；不是第一次的话，不要勾选，先查发布页为什么是空的 |
| `check` | `ssh-keygen` 拒绝 | 上一版的签名与 `allowed_signers` 对不上，多半是旧公钥删早了 |
| `package` | 还没有公钥 | 见「把公钥提交到仓库」 |
| `package` | 匿名取不到某个镜像 | 见「第一次发布」 |
| `sign` | `ssh-keygen` 拒绝 | `RELEASE_SIGNING_KEY` 不完整、带口令，或与 `allowed_signers` 里的公钥不是一对 |
