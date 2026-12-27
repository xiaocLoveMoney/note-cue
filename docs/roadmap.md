# notice·cue：QQ 群通知监听与重要事务整理 —— 项目规划与里程碑

## Context

群通知散落在多个 QQ 群里，容易漏掉需要本人参加/处理的事务。目标：7×24 监听 QQ 群消息，自动判断「是否与我相关、是否需要我参加」，抽取时间/地点/截止期，整理成事务并推送提醒。

已确认的决策：

- 接入层：LuckyLilliaBot 有头模式（OneBot 11，原定 NapCat 已停更），Docker 部署在**云服务器**
- 语言：Python
- 判断依据：个人画像 + 群分级白名单 + @我/@全体/群公告直通 + 反馈学习
- 输出：QQ 私聊推送、日历 (ICS)、Web 看板、Bark/邮件推送
- 模型：DeepSeek（已核对官方文档，见下）

## 进度（2026-12-11）

- M1–M5 已实现，测试全部通过；演示环境用 `mock_onebot_server` 回放合成样例，跑通从接入到推送的全流程
- 看板改用 ProtoKit 设计系统（明暗主题、强调色、窄屏布局）；新增邮件对接：每条新事务即时发结构化邮件，收件地址在看板配置
- 2026-12-23 看板界面重做（代码已完成，分支 `feat/gmail-ui`）：布局和操作方式参照常见的网页邮箱，原来的聚焦 / 分诊两套板式合并为一套列表加可选的右侧分屏，取消强调色；新增已读未读、星标、延后和手动新建事务。契约见 `docs/design/gmail/CONTRACT.md`
- 模型、SMTP、Bark 参数都可在看板「设置」页修改并立即生效；密钥加密入库，页面不回显
- 2026-12-11 用 deepseek-flash 跑 20 条评测集：召回率 1.00，准确率 0.83（误判 2 条：班长交体测名单、图书馆闭馆，均为年级群全员通知），单条约 $0.0002；评测集仍是人工构造，待积累真实消息扩到 50–100 条
- M0（真实 QQ 接入实测）与 M6（运维加固）待接入层恢复后进行
- 实现时的取舍：
  - 群公告没有推送事件，改为每 15 分钟轮询 `_get_group_notice`，字段名待真实返回值核对
  - 历史补漏每群拉最近 50 条，按 (group_id, message_id) 去重；断线超过 50 条消息的缺口暂不覆盖
  - 改期识别：模型判为 schedule_change 时，在同群事务里按标题包含度匹配；其余情况按标题相似度（≥0.8）匹配
  - config/groups.yaml 中列出的群，重启后分级以配置文件为准；看板上的修改只对未列出的群持久（多用户第一期起已改：两个配置文件只在首次启动时导入 owner，之后以看板为准）

## 多用户化（2026-12-21 起）

目标从「个人自用」改为「给 30 人以上的同学使用」：每人一个账号、接自己的 QQ、数据互相不可见，由 owner / admin / staff 管理账号。决策、各期范围和风险见 `docs/design/multi-user/README.md`，第一期的开发契约见同目录 `CONTRACT.md`，部署见 `docs/deploy.md`。

- **第一期（已完成，2026-12-21）**：账号（邀请码注册 + 审批、邮箱验证、用户名或邮箱登录、找回口令、二步验证、导出与自助注销）；四级角色与管理后台（用户、邀请码、审计日志、系统设置、系统公告）；全部业务表加 `user_id`、按用户隔离，现有数据归 owner；每人自己的模型 key、Bark、邮件、画像、日历订阅；出口代理第一层（模型接口与 Bark 走用户自己的代理，不回落直连）；SQLite / PostgreSQL 双方案与搬迁工具。这一期只有 owner 接着 QQ，其他人的看板是空的。
- **第二期（代码已完成，2026-12-22；真实 QQ 登录待用户验证）**：每人自己的 LLBot 槽位与独立的接入流水线，同学接自己的 QQ；服务器开始保存每个人的 QQ 登录会话；不活跃自动停实例；出口代理第二、三层（LLBot 插件请求、QQ 连接本身）。已用真实 LLBot 与边车容器走通不需要 QQ 号的部分；需要真号的 5 项见契约「上线前需真号验证」。契约见 `docs/design/multi-user/CONTRACT-P2.md`，完成报告见同目录 `G-foundation-report.md`。
- **第三期（代码已完成，2026-12-22；没有在真实服务器上跑过）**：群数与消息保留天数的配额、Caddy 公网入口、可信代理下的来源 IP、部署脚本支持槽位与 PostgreSQL、CI 两种数据库各跑一遍。报告见 `D3-deploy-report.md` 与 `U-quota-report.md`。
- **一个账号多个 QQ（代码已完成，2026-12-22；待真实 QQ 验证）**：默认 1 个、最多 3 个，看板可按 QQ 切换与筛选，同一条通知只算一条；Auth Token 按账号加密保存，自动下发到各槽位；托管槽位的申请入口默认关闭。契约见 `CONTRACT-P2-multi-qq.md`，升级注意见 `docs/deploy.md` 第 10 节。
- **第四期第一段（代码已完成，2026-12-22；未部署）**：独立的管理后台（账号、邀请码、审计、系统设置，节点页目前只有空状态）、发布清单与签名校验、节点模式最多 3 个槽位。契约见 `CONTRACT-P4.md`，部署见 `docs/hub-deploy.md`，收尾与待验证清单见 `Z-phase4a-multi-qq-report.md`。
- **第四期第二段（代码已完成，2026-12-22；未发布）**：节点更新程序、安装脚本、接入向导、「系统更新」页、灰度与发布流水线。已在本机的 systemd 容器里端到端演练；发布流水线没有运行过，也没有上过真实服务器。发布前要由用户生成签名密钥，步骤见 `docs/release.md`；收尾与真实服务器验证清单见 `Z5-phase4b-report.md`。
- **签名发布、镜像站与接管旧服务器（开发中，2026-12-27 起；未发布、未上线）**：安装命令、发布文件与镜像默认走 `notice.xiaoclab.top`，管理后台可以在网页上改发布地址；节点可以放在服务器已有的反向代理后面；`note-cue-node adopt` 把单用户版原机转换为节点，失败自动恢复。推送到 `main` 不再经 SSH 部署旧服务器。契约与上线步骤见 `docs/design/node-adopt/CONTRACT.md`，发布步骤见 `docs/release.md`。
- **第五期（未开工，排在第四期之后）**：每日催办、QQ 私聊通道、回复即停、去重补强。契约见 `CONTRACT-P5.md`。
- 风险：同一服务器 IP 登录几十个 QQ 号，风控概率明显上升，第二期上线后先放 5 到 10 人观察一两周再扩大。

## 已核对 / 未核对的事实

**已核对（DeepSeek 官方文档，2026-11-21）**

- OpenAI SDK 兼容，base URL `https://api.deepseek.com`
- 最便宜模型 `deepseek-flash`：输入 $0.15–0.30/M（缓存命中 $0.003–0.006/M），输出 $0.6–1.2/M；1M 上下文；支持 JSON Output、Tool Calls、**Vision**（可直接看通知图片）
- 默认开启 thinking 模式，分类任务应关闭以省钱提速
- JSON Output：`response_format={"type":"json_object"}`，prompt 中必须含 "json" 字样和示例；可能返回全空白内容，代码需重试；需合理设置 `max_tokens`
- 非高峰半价（高峰为工作日 UTC 01:00–04:00、06:00–10:00，即北京时间 9–12 点、14–18 点）

**接入层变更：NapCat → LuckyLilliaBot（2026-11-21）**

NapCat 已停更：官方镜像 `mlikiowa/napcat-docker` 已从 Docker Hub 删除，NapCat-Docker 仓库已删除，NapCatQQ 仓库于 2026-11-12 被清空，只剩「到这里告一段落」。文档站仍在但已过时。改用 LuckyLilliaBot（原 LLOneBot，仓库 `LLOneBot/LuckyLilliaBot`，仍在维护）的有头模式。代码按 OneBot 11 标准编写，切换只影响 compose。

**已核对（LuckyLilliaBot 源码与镜像仓库）**

- 镜像：`linyuchen/pmhq:9.0.6`（容器内真实 QQ 客户端，需 privileged）+ `linyuchen/llbot:8.3.2`（OneBot 11 + WebUI），均支持 amd64/arm64
- 需要 Auth Token（https://auth.luckylillia.com 获取，第三方账号），通过 pmhq 的 `PMHQ_AUTH_TOKEN` 注入
- 端口：WebUI `3080`、OneBot 正向 WS 自行配置为 `3001`；持久化 `/root/.config/QQ`（pmhq 会话）与 `/app/llbot/data`（llbot 配置）
- OneBot 正向 WS 支持 token 和 `array` 消息格式
- 动作 `get_login_info`、`get_status`、`get_group_list`、`get_group_msg_history`、`_get_group_notice`、`get_forward_msg`、`send_private_msg` 均存在；`get_group_msg_history` 支持 `message_seq` 翻页

**仍待 M0 实测确认**

- Auth Token 的获取方式与费用
- 群消息事件结构、@全体 的 segment 形式、是否有新公告推送事件（否则改为定时轮询 `_get_group_notice`）
- 机房 IP 登录后的掉线/风控情况

## 主要风险与对策

| 风险 | 对策 |
|---|---|
| 云服务器机房 IP 登录 QQ 触发风控/封号（最大风险） | 选与常用地同城的机房；手机扫码首登；持久化会话卷避免反复登录；程序以**只读**为主，主动发消息降到最低；M0 先观察 3–7 天稳定性再继续投入。若频繁掉线，退路是改为家用常开设备，代码无需改动 |
| 用 QQ 给自己发消息增加风控暴露 | Bark 作为主推送渠道，QQ 私聊推送做成可关闭的次要渠道 |
| LLBot WebUI / OneBot 端口暴露在公网 | 只绑定 `127.0.0.1`，经 SSH 隧道或 Tailscale 访问；OneBot 配 access token；Web 看板必须带登录鉴权 |
| 群聊内容（含他人信息）发往第三方模型 | 规则预筛后只送候选消息；发送前脱敏 QQ 号/手机号；日志不落消息原文 |
| 掉线期间漏消息 | 重连后按群拉取历史消息补漏，按 message_id 去重 |
| 模型漏判重要通知 | 高优先级群宁滥勿缺（低置信度也进看板待确认）；@我/@全体/公告不经模型直通 |

## 架构

```
LLBot (Docker) ──WS──> ingest ──> 原始消息库 ──> 规则预筛 ──> 上下文聚合 ──> LLM 判断+抽取
                                                                                  │
                    反馈(看板标记) <── Web 看板 <── 事务库 <── 事务去重/合并 <──────┘
                                                      │
                                         推送 (Bark / QQ / 邮件) + ICS 日历订阅
```

处理流水线：

1. **ingest**：WebSocket 客户端收事件，自动重连 + 历史补漏，原始消息落库
2. **规则预筛**（不花钱）：群分级（`full` 全量分析 / `notice_only` 只看 @全体 与公告 / `ignore`）；@我、@全体、群公告直接标记高优先；过短/纯表情/闲聊丢弃
3. **上下文聚合**：同一发送者短时间内的连续消息合并为一条候选；带上被回复消息、合并转发内容、图片
4. **LLM 判断+抽取**：system prompt = 固定指令 + 个人画像 + few-shot 反馈样例（固定前缀，吃缓存命中价）；输出 JSON：`is_relevant`、`confidence`、`category`、`title`、`start_time`、`deadline`、`location`、`action_required`、`reason`
5. **事务去重/合并**：同一通知在多个群转发、或后续补充/改时间，合并到同一事务
6. **推送**：按紧急度分级——即时推送 / 每日摘要 / 仅进看板
7. **反馈**：看板上标记「相关/无关/纠正字段」，沉淀为 few-shot 样例与评测集

技术栈：Python 3.12 + venv（依赖锁定在 requirements.lock / requirements-dev.lock）、FastAPI + Jinja2、SQLite (SQLAlchemy 2 async + aiosqlite + Alembic)、`websockets`、`openai` SDK、APScheduler 3、pydantic-settings、`icalendar`、pytest、ruff。docker compose 分三个 profile：`llbot`（pmhq + llbot + app）、`demo`（mock-onebot + app-demo）、`record`（M0 录制）。

目录结构（遵循分层规约：Web → Service → Manager → DAO）：

```
note-cue/
├── compose.yaml                # pmhq + llbot + app
├── pyproject.toml
├── .env.example                # 密钥全部走环境变量
├── config/
│   ├── profile.example.yaml    # 个人画像
│   └── groups.example.yaml     # 群分级白名单
├── src/note_cue/
│   ├── api/                    # Web 层：看板接口、ICS 订阅、健康检查
│   ├── service/                # 业务：ingest、prefilter、classify、event、notify、feedback
│   ├── manager/                # 三方封装：onebot_client、llm_client、bark/mail/qq 推送
│   ├── dao/                    # 数据访问
│   ├── model/                  # ORM Model 与 pydantic Schema
│   ├── consts/                 # 常量与枚举（群分级、事务状态、紧急度）
│   └── main.py
├── web/                        # 看板前端（M5）
├── tests/
│   ├── fixtures/               # M0 录制的真实事件样本（脱敏）
│   └── eval/                   # 标注评测集
└── docs/
```

## 开发与部署路径

1. **本地开发**：Mac 上 Docker 跑 LLBot，Python 程序在宿主机 venv 中运行，连 `ws://127.0.0.1:3001` 调试
2. **本地容器联调**：app 也打成镜像，与 LLBot 同在 compose 里，经服务名 `ws://llbot:3001` 通信，验证整套编排
3. **上云**：同一份 compose 拷到云服务器，`.env` 换成服务器配置，**在服务器上重新扫码登录**（不迁移本地 `data/qq` 会话，换 IP 复用会话更容易触发风控）

各里程碑都先在 1、2 阶段验证通过，再部署到云服务器。

## 里程碑

**M0 环境与接口验证（技术预研）**

- 本地 Docker 部署 LLBot、扫码登录、会话持久化（重启免扫码）
- 本地验证通过后，再到云服务器部署并扫码
- 写一次性脚本连 WS，录制真实事件样本（普通消息、@全体、公告、图片、合并转发、回复）并脱敏存为 fixtures
- 验证历史消息与群公告接口可用；写一份 `docs/onebot-notes.md` 记录实际接口名与事件结构
- 连续运行 3–7 天观察掉线/风控情况
- 产出：是否继续走云服务器的结论

**M1 监听与落库**

- 项目骨架、配置加载、SQLite 表（raw_message、group、sync_cursor）
- WS 客户端：重连、心跳、断线后历史补漏、去重
- 群列表同步 + 群分级配置
- 产出：稳定落库的原始消息流

**M2 预筛与 LLM 判断**

- 规则预筛、上下文聚合
- 个人画像配置、prompt、JSON 输出解析（空白重试、校验失败降级为「待人工确认」）
- 图片通知走 Vision
- 从 M0/M1 积累的真实消息里人工标注 50–100 条做评测集，离线跑准确率/召回率，以召回率优先调 prompt
- 调用量与费用统计
- 产出：命令行可查看「识别出的候选事务」

**M3 事务整理与推送**

- 事务模型（状态：待确认/已确认/已忽略/已过期）、去重合并、改期更新
- Bark 即时推送、每日摘要、截止前提醒；QQ 私聊与邮件作为可选渠道
- 产出：最小可用闭环——手机能收到提醒

**M4 日历**

- 带鉴权 token 的 ICS 订阅地址，Apple 日历/手机订阅；仅已确认或高置信度事务进日历
- 产出：日历里自动出现日程

**M5 Web 看板与反馈学习**

- 看板：事务列表、原始消息溯源、确认/忽略/改字段、群分级管理；登录鉴权 + CSRF 防护，用户内容输出转义
- 反馈沉淀为 few-shot 样例并回归评测集
- 产出：可纠正、越用越准

**M6 运维加固**

- QQ 掉线/被踢下线告警（走 Bark）、健康检查、SQLite 定时备份、日志脱敏、费用上限熔断

M3 完成即可日常使用；M4–M6 可按需调整顺序。

## 验证方式

- M0：脚本打印实时群事件；重启容器后免扫码恢复登录；fixtures 入库
- M1：断开网络数分钟后恢复，核对补漏后消息数与手机 QQ 一致、无重复
- M2：`pytest` 跑单测（预筛规则、JSON 解析、空白重试）；评测集脚本输出召回率/准确率与单条成本
- M3：在测试群发一条模拟通知（含时间地点），手机收到 Bark 推送；同一通知发到两个群只生成一条事务
- M4：Apple 日历订阅 ICS 地址后出现对应日程
- M5：看板标记「无关」后，同类消息再次出现时不再推送
- 全程：`ruff check` + `pytest` 通过

## 需要你准备的东西

- 云服务器（建议与常用登录地同城、国内机房）及 SSH 访问
- DeepSeek API Key（通过环境变量注入，不进仓库）
- Bark 推送 Key（iOS）或替代推送方式
- 个人画像初稿：学校/年级/专业/班级/社团/职务/关心的主题
- 群清单及分级（哪些全量分析、哪些只看公告）

## 接入层现状（2026-11-23，已搁置）

- LuckyLilliaBot：Auth Token 不再开放新用户注册，无法使用
- Lagrange（LagrangeDev/Lagrange.Core 的 Lagrange.Milky）：需签名服务 URL + token，纯协议实现，协议为 Milky 而非 OneBot 11
- NapCat-M（Ming-QWQ520/NapCatQQ-M）：基于 NapCat 4.18.4 最后源码的社区延续分支，无需第三方 token，适配 Linux QQ 至 3.2.34-53644；无官方 Docker 镜像，需自建（Linux QQ deb + 源码构建 + Xvfb），单人维护
- 社区留存 NapCat 镜像（如 somebottle/napcat）：来源不明且停更，不建议

恢复时优先评估 NapCat-M 自建镜像。业务代码按 OneBot 11 编写，接入层确定后只需改 compose.yaml。
