# 群智助手（onebot-assistant）

零依赖、自托管的轻量级 **OneBot v11** QQ 群助手（Node.js ≥ 20），自带本地管理控制台与调试沙盒。

## 功能

- **OneBot v11 协议接入**：反向 WebSocket（`/onebot/v11/ws`）与 HTTP 上报（`/onebot/v11/event`），支持 Access Token 鉴权。
- **群内 AI 对话**：`/ai <问题>`、`/ask <问题>` 或 `@Bot <问题>`，支持任意 OpenAI 兼容接口（DeepSeek / OpenAI / 硅基流动 / Ollama），带按群隔离上下文与 `/reset`。
- **网页 / 文档摘要**：`/sum <URL>`（带 SSRF 内网拦截）与 `/doc <正文>`，配置 LLM Key 后自动走智能摘要，未配置时降级为本地提取式摘要。
- **定时提醒**：`/remind 10m 开会`、`/remind 21:30 喝水`、`/reminders`、`/remind del <ID>`，JSON 持久化存储并由后台定时器自动推送。
- **基础群管与限流**：入群欢迎（`group_increase`）、关键词自动回复 CRUD、滑动窗口单人/本群每分钟限流与冷却时间。
- **本地 Web 控制台**：内置运行概览、沙盒调试、事件日志、关键词/提醒管理与 AI/限流配置页面。

- **群通知收集与催办**：静默监听群消息，用大模型提取通知和截止时间，私聊推送并按期催办，引用通知回复即停止对应的一项；改写重发或跨群转发的同一通知只推送一次。

## 快速启动

```bash
cd contrib/onebot-assistant
npm start
```

打开浏览器访问：`http://127.0.0.1:3820`

运行自动化测试：

```bash
npm test
```

## 对接 LLBot（审核通过后）

- 反向 WebSocket 地址：`ws://127.0.0.1:3820/onebot/v11/ws`（如跨服务器填公网域名/反代地址并设置 `ONEBOT_ACCESS_TOKEN`）
- 或 HTTP 上报地址：`http://127.0.0.1:3820/onebot/v11/event`
- 可选环境变量见 `.env.example`。
