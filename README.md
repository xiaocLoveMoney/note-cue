# note-cue

个人自用的 QQ 群通知整理工具。它只读监听我所在的 QQ 群，用规则加大模型（DeepSeek）判断哪些消息与我相关、需要我参加或处理，再抽取时间、地点和截止日期，整理成待办，推送到手机并同步到日历。

> 只登录本人的一个 QQ 号，不对外提供服务。程序对 QQ **只读**：只调用 `get_*` 类 OneBot 动作，不发群消息，不做群管理，不刷屏，也不做营销。唯一可能主动发出的消息是「QQ 私聊推送给自己」，这个渠道默认关闭。

![看板：聚焦板式的今天页](docs/screenshots/focus-today.png)

## 功能

| 阶段 | 内容 |
|---|---|
| 接入 | OneBot 11 正向 WebSocket，自动重连；重连后拉取历史消息补漏；定时轮询群公告 |
| 预筛 | 群分级（全量分析 / 只看通知 / 忽略）；@我、@全体、群公告、关键词直通；过短、纯表情或纯图片的消息丢弃。这一步不花钱 |
| 聚合 | 同一发送者在时间窗内的连续消息合并成一条，并带上被回复的消息 |
| 判断 | DeepSeek JSON 模式，关闭 thinking；system prompt 由个人画像和反馈 few-shot 组成，前缀固定以命中缓存；返回空白或无效输出时重试，仍失败就降级为「待确认」；有每日费用熔断 |
| 整理 | 多群转发的同一通知按文本指纹去重（只看近 14 天、未过期的事务，纯图片 / 文件不算）；补充消息合并（@ 之后接着补充的，以及先发内容、再单独 @我 / @全体的，都并进同一条事务）；从别的群转发来的通知也认（逐条转发后「@全体成员」只剩字面文本：群主 / 管理员转的按 @全体 处理，普通成员转的交给模型判断；合并转发会展开里面的内容）；识别改期；事务生成之后，有人回复原通知或发通知的人又更正（改时间、改地点、取消），会直接更新原事务并重新通知；过期的事务自动归档 |
| 推送 | Bark / 邮件 / QQ 私聊（默认关）；分即时推送、开始前提醒和每日摘要；按去重键保证同一提醒不会重复发。邮件不分紧急度，每条新事务都发一封结构化邮件，收件地址在看板上配置 |
| 日历 | 带 token 的 ICS 订阅地址，Apple 日历、Google 日历都能订阅 |
| 看板 | 侧边栏分今天、收件箱、日历、全部事务、已归档，另有群分级、QQ 接入和设置；默认首页可选今天、收件箱或日历。列表有聚焦、分诊两种板式，在设置「外观」里切换：聚焦板式按时间分组（已逾期、今天、明天、本周……），右栏是下一件事倒计时、未来 14 天和月历；分诊板式是三栏，右侧直接显示事务详情和来源消息，可用 J / K 上下切换、⏎ 确认、E 忽略、C 展开纠正字段。日历有周视图（按时间轴排列，旁边是待确认的事务）和日程视图。侧边栏搜索框按标题和摘要搜索，⌘K / Ctrl+K 聚焦。每条事务可追溯来源消息，可确认、忽略或纠正字段，反馈会作为 few-shot 回到 prompt。群分级页显示每个群近 7 天的消息量和生成的事务数，以及当天的模型调用费用。界面基于 ProtoKit 设计系统，支持浅色 / 深色 / 跟随系统、强调色和排列密度三档（紧凑 / 适中 / 宽敞）；主题、强调色和密度记在浏览器本地 |

## 架构

```
OneBot 11 WS ─> ingest ─> raw_message ─> prefilter ─> aggregate ─> classify (DeepSeek)
                                                                        │
   feedback <─ Web 看板 <─ notice_item <─ dedup / merge <───────────────┘
                              │
                   notify (Bark / 邮件 / QQ) + ICS 订阅
```

代码分层为 Web（`api/`）→ Service（`service/`）→ Manager（`manager/`，封装 OneBot、DeepSeek、推送）→ DAO（`dao/`）。存储用 SQLite，迁移用 Alembic；运行时是 asyncio，Web 用 FastAPI 加 Jinja2 服务端渲染，页面另外加载少量同源脚本做增强（明暗主题、强调色、排列密度切换，⌘K 搜索，分诊板式的键盘操作，日历卡片的展开与关闭）；没有 JS 时，查看、筛选、反馈和设置都能用链接和表单完成，只是外观按默认值显示，定时任务用 APScheduler。

## 隐私与安全

- 发给模型之前，先脱敏手机号和长数字串；不发送发送者 QQ 号和真实群名，只发自己写的群备注。直通关键词只在本地匹配。
- 日志里只记录群号尾号和消息段类型，不记录消息正文。
- 看板有口令登录（常量时间比较）、签名会话 Cookie（HttpOnly、SameSite=Lax）、表单 CSRF token 和登录失败频控；模板自动转义；分页大小有上限；排序字段走白名单；CSP 只允许同源的脚本和样式文件，页面里没有内联脚本和内联样式，不加载任何第三方资源。
- 退出登录会让此前签发的所有登录 Cookie 失效（包括其他设备上的）；升级到这一版后需要重新登录一次。
- 请求体总大小上限 1 MB，超出返回 413；HTML 页面不允许缓存（`Cache-Control: no-store`），另带 `Permissions-Policy` 关闭用不到的浏览器能力；开启 `WEB_HTTPS_ONLY` 时下发 HSTS。出错时返回带同样安全头的错误页，日志只记异常类型和路由，不记异常内容。
- 在设置页修改模型接口地址、Bark 服务地址，或 SMTP 的服务器、端口（以及把加密方式改成明文）时，必须同时重新填写对应的密钥，已保存的密钥不会跟着发往新地址。回环和内网地址照常允许（自部署时模型、Bark、LLBot 常在本机或局域网）。
- `CALENDAR_TOKEN` 留空表示不开放日历订阅；填写时至少 16 个字符，否则启动报错。同一来源连续猜错订阅地址会被暂时锁定。
- 自定义邮件模板在沙箱里渲染，并限制输出长度和渲染时长（在后台线程执行）；超限按模板出错处理，退回默认模板。
- 密钥只通过 `.env` / 环境变量注入，或在看板上填写后加密存入本机数据库；不进代码和仓库。`data/`（数据库、QQ 会话）和 `.env` 已被 git 忽略。
- 所有端口只绑定 `127.0.0.1`，远程访问走 SSH 转发。

## 快速体验（不需要 QQ）

`mock_onebot_server` 按 OneBot 11 标准回放 `tests/fixtures/` 里的**合成样例**（虚构的群和消息），可以在没有真实 QQ 接入层的情况下跑通全流程：

```bash
cp .env.example .env    # 填 DEEPSEEK_API_KEY、DASHBOARD_PASSWORD、SESSION_SECRET、CALENDAR_TOKEN
docker compose --profile demo up --build
# 浏览器打开 http://127.0.0.1:8000 ，用 DASHBOARD_PASSWORD 登录
```

## 本地开发

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.lock -r requirements-dev.lock && .venv/bin/pip install --no-deps -e .
.venv/bin/pytest -q && .venv/bin/ruff check src tests

# 终端 1：模拟 OneBot
.venv/bin/python -m note_cue.tools.mock_onebot_server
# 终端 2：主程序（启动时自动执行数据库迁移）
cp config/profile.example.yaml config/profile.yaml && cp config/groups.example.yaml config/groups.yaml
.venv/bin/python -m note_cue.main

# 用真实 DeepSeek 跑评测集，输出召回率、准确率和费用
.venv/bin/python -m note_cue.tools.run_eval
```

个人画像和群分级的写法见 `config/*.example.yaml`，全部配置项见 `.env.example`。

## 看板页面

下面的截图用演示数据拍摄，群名、人名和消息都是虚构的。

分诊板式的收件箱，第一张是浅色紧凑档，第二张是深色适中档。左栏按时间分组，右栏是选中事务的详情，底部操作条可以用 ⏎ / E / C 操作：

![分诊板式收件箱](docs/screenshots/triage-inbox.png)

![分诊板式收件箱（深色）](docs/screenshots/triage-inbox-dark.png)

日历周视图。截止类事务放在顶部「全天 / 截止」行，改期的事务会在原定时间留一个虚线框；右侧是待确认的事务，可以直接确认或忽略，底部是未来四周的概览：

![日历周视图](docs/screenshots/calendar-week.png)

事务详情页，显示所在周、字段、来源消息、推送和反馈记录：

![事务详情](docs/screenshots/item-detail.png)

群分级页，每个群一行，显示近 7 天消息量、生成事务数和当前分级：

![群分级](docs/screenshots/groups.png)

## 接入真实 QQ

业务代码只依赖 OneBot 11 标准，接入层可以替换。`compose.yaml` 的 `llbot` profile 用的是 [LuckyLilliaBot](https://github.com/LLOneBot/LuckyLilliaBot) 有头模式（容器内运行官方 QQ 客户端）：

```bash
docker compose --profile llbot up -d
```

首次登录、OneBot 配置和事件录制的步骤见 [docs/m0-runbook.md](docs/m0-runbook.md)。真实事件结构还要用 M0 录制的样本核对，见 [docs/roadmap.md](docs/roadmap.md)。

## 邮件对接

每条新事务、改期、开始前 24 小时提醒和每日摘要都会发邮件，适合交给邮箱规则或助手程序二次整理。收件地址和开关在看板「设置」页修改，SMTP 服务器、端口、加密方式（SSL / STARTTLS）、发件账号和授权码也在同一页填写，保存后立即生效。设置页有「发送测试邮件」按钮，每分钟最多一次。

- 主题：`【DEV|PROD】[note-cue][新通知|改期|即将开始|每日摘要|测试] 标题`，例如 `【PROD】[note-cue][每日摘要] 3 条`。最前面的全角方括号是运行环境标记，由环境变量 `APP_ENV` 决定（`dev` → `DEV`，`prod` → `PROD`，默认 `dev`），让收件人一眼分清邮件来自开发环境还是生产环境。主题超过 150 字符时只截标题尾部，环境标记和 `[note-cue]` 前缀总会保留。按主题过滤时请匹配「包含 `[note-cue]`」而不是「以 `[note-cue]` 开头」。`compose.yaml` 里正式运行的 `app` 服务设为 `prod`，演示用的 `app-demo` 设为 `dev`。环境标记只加在邮件上，Bark、QQ 私聊、日历订阅和看板都不加。
- 邮件头：`X-Note-Cue-Kind`（`immediate` / `rescheduled` / `reminder` / `digest` / `test`），`X-Note-Cue-Item-Id`（事务编号）
- 每封邮件同时带 HTML 和纯文本两个版本（multipart/alternative）。HTML 给人看，模板可在看板「设置 → 邮件模板」里编辑、预览和恢复默认，HTML 正文最顶部是一条通栏色条，粗体写「DEV · 开发环境」（琥珀色底）或「PROD · 生产环境」（深色底）。自定义模板可用变量 `env_label`（`DEV` / `PROD`）和 `env_banner`（色条 HTML）；模板里没写 `env_banner` 时（比如以前保存的旧模板），发送和预览都会自动把色条插到 `<body>` 之后（没有 `<body>` 就放在最前面），色条由程序生成并转义，不经过用户模板；模板在 Jinja 沙箱里渲染并自动转义，出错时自动改用默认模板。下面说的固定字段格式是纯文本版本。
- 纯文本首行单独写 `【DEV · 开发环境】` 或 `【PROD · 生产环境】`，空一行后是固定字段（每日摘要只在最前面写一次首行）。
- 正文每行一个 `标签: 值` 字段，顺序固定：环境（`DEV` / `PROD`）、类型、标题、类别、开始、截止、地点、需要做、紧急度、状态、置信度、事务编号、改期次数、摘要。时间带时区，空值写 `—`。字段值都是单行（换行已压成空格），标题、地点、需要做、摘要里的手机号和长数字串同样打码。之后是 `--- 来源消息（已脱敏）---` 和每条来源消息：一行时间与发言人，接着是原文，原文每行以 `> ` 开头（因此原文里的内容不会被当成字段行或事务分隔符）。来源包括通知本身和随后的群内讨论，发言人写群名片或 QQ 昵称，每个群里最早发言的人后面标「（发起人）」，没有昵称时用「成员A」「成员B」代称；「收到」「好的」、纯表情和刷屏的重复内容已去掉。讨论可能改了原通知的细节，下游二次判断时请以讨论的结论为准。原文里的手机号和长数字串已打码，不含 QQ 号和群号（昵称不算敏感信息，照常显示）。
- 模型调用失败而降级的事务不即时发邮件，只进每日摘要（模型请求失败时先隔 1 分钟、5 分钟各重试一轮，仍失败才降级）。同一事务的同类邮件只发一次，改期后会再发。开始前提醒对开始时间和截止时间各发一次，改期后按新时间再提醒；刚发过新通知的 2 小时内不紧跟着发提醒。
- 每日摘要超过 20 条时只列最新的 20 条，主题和标题里写真实总数，例如 `【PROD】[note-cue][每日摘要] 23 条（列出最新 20 条）`。到点时程序没在运行，1 小时内启动仍会补发。
- 即时、改期推送和当天的每日摘要发送失败时每 5 分钟补发一次；开始前提醒在之后的提醒扫描里重试。同一封邮件最多尝试 4 次。程序在发送途中退出的，重启后由补发任务重新发送。

![设置](docs/screenshots/settings.png)

## QQ 接入

LLBot 以纯协议模式运行（单个容器、无需特权）。QQ 号和 LLBot Auth Token 都不写进配置文件：在看板「QQ 接入」页填入 Auth Token（交给 LLBot 保存与校验），扫码登录，之后可以随时退出换号，登录过的账号可以免扫码切回。详见 [docs/m0-runbook.md](docs/m0-runbook.md)。

「QQ 接入」页有两张容易混淆的卡片：

- **Auth Token**：LLBot 访问签名服务用的凭据，在 auth.luckylillia.com 获取，只交给 LLBot 保存与校验，note-cue 不入库、不记日志。连得上 LLBot 时随时可以更换。按 LLBot 源码，更换后 LLBot 保存新 Token 并重新校验；已登录时不会断开当前登录、不需要重新扫码，新 Token 在下次登录或断线重连时才用上（新 Token 无效时之后的重连可能失败）。已登录时更换需要勾选确认。
- **LLBot 管理口令**：note-cue 访问 LLBot 管理接口（WebUI）用的口令。来源按优先级：
  1. 看板上填写并保存的口令（加密存库；以前由 note-cue 自动生成并保存的口令也在这里，照常使用）；
  2. 自动读取 LLBot 的口令文件 `LLBOT_WEBUI_PASSWORD_FILE`（默认 `data/llbot/webui_token.txt`；文件不存在、读不了、为空或超过 4 KB 都当作没有，内容变了会重读）；
  3. 都没有时先不带口令探测：LLBot 还没设置口令，note-cue 才生成一个、设置给 LLBot 并加密存库；LLBot 已有口令，页面提示填写，不发送任何猜测。

  卡片显示当前用的是哪个来源（看板填写 / 自动读取文件 / note-cue 生成 / 未配置），不显示口令本身和长度；可以填写或更换口令，也可以清除看板保存的口令、改用自动读取。

LLBot 的管理接口连续 4 次口令错误（不分来源）会锁定 1 小时，所以 note-cue：

- 口令被 LLBot 判错后，把它的指纹（以 `SESSION_SECRET` 为键的 HMAC，不是口令摘要）存进数据库，重启后也不会再发同一个口令，直到那个来源里的口令变了（看板上重新填写也算）；口令被接受时清掉指纹。看板保存的口令被拒而口令文件里有另一个口令时，改用文件里的，页面会说明。
- 收到「锁定」后记下解锁时间，到点前不再向 LLBot 发任何请求，页面显示剩余分钟数，到点自动恢复；锁定期间口令表单照常可用，保存的口令等解锁后才发送。想立刻解除，可以重启 LLBot 容器：`docker compose --profile llbot restart llbot`（锁定计数只在 LLBot 内存里），重启后 QQ 可能需要重新登录。
- 更换 `SESSION_SECRET` 后库里的口令解不开：不生成新口令、不覆盖原来的密文，改用口令文件；页面提示重新填写或改回原来的 `SESSION_SECRET`。

### 登录设备类型

「QQ 接入」页的「登录设备类型」决定 LLBot 登录时假装成哪种 QQ 客户端：Linux、macOS、Windows 电脑和 Android 手表扫码登录；iPad、iPhone、鸿蒙 Pad、鸿蒙手机用 QQ 账号密码登录。能选哪些类型取决于 Auth Token 的授权范围，只能在未登录时切换，切换后要重新登录，不同类型的登录记录分开保存。手表拿不到群历史消息和群成员列表，断线补漏会失效；iPhone 和鸿蒙手机会与手机 QQ 互踢；其余类型会不会把你自己的电脑或手机 QQ 挤下线，未验证。

- 这个设置只存在 LLBot 的插件配置里（`data/llbot/instances/default/plugins.json`），note-cue 不另存一份。
- `compose.yaml` **不要**加 `NTQQ_PROTOCOL` 环境变量：LLBot 每次启动都会把它写进插件配置，容器一重启就会覆盖页面上的选择。
- 账号密码登录时，QQ 密码只在那一次请求里转交给 LLBot，note-cue 不保存、不记日志。为避免连续输错导致 QQ 账号被风控，每个 QQ 号和全部账号合计各自 10 分钟内最多发起 5 次。
- 需要滑块验证时，页面给出 LLBot 自带的验证中转页（`captcha.luckylillia.com`）链接，在新标签页完成即可，看板本身不加载第三方脚本；需要新设备验证时，用已登录这个号的手机 QQ 扫页面上的码。

## 运行设置

模型（API Key、接口地址、模型名、每日费用上限）、邮件（收件地址、SMTP）和 Bark 都可以在看板「设置」页修改，保存后立即生效，不需要重启；`.env` 里的同名配置只是初始值。每一项都有测试按钮（测试模型连接、发送测试邮件、发送测试推送），每分钟最多一次。

- 密钥（模型 API Key、SMTP 授权码、Bark 设备 key）用 Fernet 加密后存进本机数据库，加密密钥由 `SESSION_SECRET` 经 HKDF 派生，不单独落盘。页面上只显示「已在看板设置 / 来自 .env / 未设置」，从不回显内容；输入框留空表示保持不变。
- 勾选「清除」后，该密钥连 `.env` 里的值也不再使用，可以用来在网页上停用某个渠道。
- 更换 `SESSION_SECRET` 后旧密文无法解密，页面会提示「无法解密，请重填」。
- 只有启动必需的项留在 `.env`：OneBot 地址与 token、看板口令、`SESSION_SECRET`、日历 token、监听地址和端口，以及运行环境 `APP_ENV`（`dev` / `prod`，默认 `dev`，其他值拒绝启动；只用于邮件里的环境标记，见「邮件对接」）。

## 服务器部署

push 到 `main` 后，GitHub Actions 在测试和依赖扫描都通过后自动部署（`.github/workflows/ci.yml` 的 `deploy` 任务）。服务器访问不了 GitHub 和 Docker Hub，跨境直传镜像也太慢，所以只把构建所需的源码打包（约 300KB）经 SSH 传到 `~/note-cue/releases/<提交哈希>/`，由其中的 `deploy/deploy.sh` 在服务器上构建：基础镜像和 LLBot 镜像走 Docker 的国内镜像源，Python 依赖走腾讯云 PyPI 镜像（可用环境变量 `PIP_MIRROR` 改）。构建成功后才切换版本，等看板就绪，只保留最近 3 个版本。

- 服务器需要：Docker 与 compose 插件，部署用户在 `docker` 组，Docker 配置可用的镜像源（`/etc/docker/daemon.json` 的 `registry-mirrors`，腾讯云主机可用 `https://mirror.ccs.tencentyun.com`）；部署目录 `~/note-cue`。
- `~/note-cue/.env` 只在服务器上手工创建（权限 600），至少包含 `DASHBOARD_PASSWORD`、`SESSION_SECRET`、`CALENDAR_TOKEN`、`ONEBOT_TOKEN`；模型、邮件、Bark 在看板「设置」页填写。
- 仓库 Secrets：`DEPLOY_SSH_KEY`（部署专用私钥）、`DEPLOY_KNOWN_HOSTS`（`ssh-keyscan -p <端口> <主机>` 的输出）、`DEPLOY_HOST`、`DEPLOY_PORT`、`DEPLOY_USER`。
- 所有端口只绑定服务器的 127.0.0.1；看板用 `ssh -L 8000:127.0.0.1:8000 <服务器>` 后打开 http://127.0.0.1:8000 。
- 手工重新部署：Actions 页面重跑最近一次 `ci`；或在服务器上 `bash ~/note-cue/releases/<提交哈希>/deploy/deploy.sh <提交哈希>`。

## 当前状态

- 已完成：M1 监听落库、M2 预筛与模型判断、M3 事务整理与推送、M4 ICS 日历、M5 看板与反馈学习，以及邮件对接。全部有单元测试和端到端测试（模拟 OneBot + 假模型），CI 跑 ruff 和 pytest。
- 待完成：接入真实 QQ 协议端后做 M0 实测（事件结构、公告字段、长时间稳定性），再部署到云服务器。

## License

MIT
