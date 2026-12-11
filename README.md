# note-cue

个人自用的 QQ 群通知整理工具。它只读监听我所在的 QQ 群，用规则加大模型（DeepSeek）判断哪些消息与我相关、需要我参加或处理，再抽取时间、地点和截止日期，整理成待办，推送到手机并同步到日历。

> 只登录本人的一个 QQ 号，不对外提供服务。程序对 QQ **只读**：只调用 `get_*` 类 OneBot 动作，不发群消息，不做群管理，不刷屏，也不做营销。唯一可能主动发出的消息是「QQ 私聊推送给自己」，这个渠道默认关闭。

![看板](docs/screenshots/dashboard.png)

## 功能

| 阶段 | 内容 |
|---|---|
| 接入 | OneBot 11 正向 WebSocket，自动重连；重连后拉取历史消息补漏；定时轮询群公告 |
| 预筛 | 群分级（全量分析 / 只看通知 / 忽略）；@我、@全体、群公告、关键词直通；过短、纯表情或纯图片的消息丢弃。这一步不花钱 |
| 聚合 | 同一发送者在时间窗内的连续消息合并成一条，并带上被回复的消息 |
| 判断 | DeepSeek JSON 模式，关闭 thinking；system prompt 由个人画像和反馈 few-shot 组成，前缀固定以命中缓存；返回空白或无效输出时重试，仍失败就降级为「待确认」；有每日费用熔断 |
| 整理 | 多群转发的同一通知按文本指纹去重；补充消息合并；识别改期；过期的事务自动归档 |
| 推送 | Bark / 邮件 / QQ 私聊（默认关）；分即时推送、开始前提醒和每日摘要；按去重键保证同一提醒不会重复发。邮件不分紧急度，每条新事务都发一封结构化邮件，收件地址在看板上配置 |
| 日历 | 带 token 的 ICS 订阅地址，Apple 日历、Google 日历都能订阅 |
| 看板 | 事务列表、来源消息溯源、确认 / 忽略 / 纠正字段、群分级管理、邮件设置；反馈会作为 few-shot 回到 prompt。界面基于 ProtoKit 设计系统，支持明暗主题与强调色切换 |

## 架构

```
OneBot 11 WS ─> ingest ─> raw_message ─> prefilter ─> aggregate ─> classify (DeepSeek)
                                                                        │
   feedback <─ Web 看板 <─ notice_item <─ dedup / merge <───────────────┘
                              │
                   notify (Bark / 邮件 / QQ) + ICS 订阅
```

代码分层为 Web（`api/`）→ Service（`service/`）→ Manager（`manager/`，封装 OneBot、DeepSeek、推送）→ DAO（`dao/`）。存储用 SQLite，迁移用 Alembic；运行时是 asyncio，Web 用 FastAPI 加 Jinja2 服务端渲染（页面不执行任何脚本），定时任务用 APScheduler。

## 隐私与安全

- 发给模型之前，先脱敏手机号和长数字串；不发送发送者 QQ 号和真实群名，只发自己写的群备注。直通关键词只在本地匹配。
- 日志里只记录群号尾号和消息段类型，不记录消息正文。
- 看板有口令登录（常量时间比较）、签名会话 Cookie（HttpOnly、SameSite=Lax）、表单 CSRF token 和登录失败频控；模板自动转义；分页大小有上限；排序字段走白名单；CSP 只允许同源的脚本和样式文件，页面里没有内联脚本和内联样式，不加载任何第三方资源。
- 所有密钥只通过 `.env` 或环境变量注入。`data/`（数据库、QQ 会话）和 `.env` 已被 git 忽略。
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

## 接入真实 QQ

业务代码只依赖 OneBot 11 标准，接入层可以替换。`compose.yaml` 的 `llbot` profile 用的是 [LuckyLilliaBot](https://github.com/LLOneBot/LuckyLilliaBot) 有头模式（容器内运行官方 QQ 客户端）：

```bash
docker compose --profile llbot up -d
```

首次登录、OneBot 配置和事件录制的步骤见 [docs/m0-runbook.md](docs/m0-runbook.md)。真实事件结构还要用 M0 录制的样本核对，见 [docs/roadmap.md](docs/roadmap.md)。

## 邮件对接

每条新事务、改期、开始前 24 小时提醒和每日摘要都会发邮件，适合交给邮箱规则或助手程序二次整理。收件地址和开关在看板「邮件设置」页修改，立即生效；SMTP 账号与授权码只从 `.env` 读取（`SMTP_HOST`、`SMTP_PORT`、`SMTP_USER`、`SMTP_PASSWORD`，`SMTP_SECURITY` 可选 `ssl` / `starttls`）。设置页有「发送测试邮件」按钮，每分钟最多一次。

- 主题：`[note-cue][新通知|改期|即将开始|每日摘要] 标题`
- 邮件头：`X-Note-Cue-Kind`（`immediate` / `rescheduled` / `reminder` / `digest` / `test`），`X-Note-Cue-Item-Id`（事务编号）
- 正文每行一个 `标签: 值` 字段，顺序固定：类型、标题、类别、开始、截止、地点、需要做、紧急度、状态、置信度、事务编号、改期次数、摘要。时间带时区，空值写 `—`。之后是 `--- 来源消息（已脱敏）---` 和每条来源消息的时间与原文。原文里的手机号和长数字串已打码，不含发送者 QQ 号和群号。
- 模型调用失败而降级的事务不即时发邮件，只进每日摘要。同一事务的同类邮件只发一次，改期后会再发。

![邮件设置](docs/screenshots/settings.png)

## 当前状态

- 已完成：M1 监听落库、M2 预筛与模型判断、M3 事务整理与推送、M4 ICS 日历、M5 看板与反馈学习，以及邮件对接。全部有单元测试和端到端测试（模拟 OneBot + 假模型），CI 跑 ruff 和 pytest。
- 待完成：接入真实 QQ 协议端后做 M0 实测（事件结构、公告字段、长时间稳定性），再部署到云服务器。

## License

MIT
