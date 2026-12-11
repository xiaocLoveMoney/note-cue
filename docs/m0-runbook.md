# M0 本地运行手册

接入层为 LuckyLilliaBot（LLBot）有头模式：`pmhq` 容器运行真实 QQ 客户端，`llbot` 容器提供 OneBot 11 接口与 WebUI。

## 1. 准备

```bash
cp .env.example .env
# 填写 QQ_ACCOUNT、LLBOT_AUTH_TOKEN（https://auth.luckylillia.com 获取）、ONEBOT_TOKEN（openssl rand -hex 16）
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
```

## 2. 启动并登录

```bash
docker compose --profile llbot up -d pmhq llbot
docker compose --profile llbot logs -f pmhq llbot
```

打开 WebUI <http://127.0.0.1:3080>：

1. 首次进入设置 WebUI 口令
2. 用手机 QQ 扫码登录（二维码也可能出现在 `pmhq`/`llbot` 日志中）
3. 在 OneBot 11 配置中新增 **WebSocket 正向**连接：端口 `3001`，host 留空（监听所有地址，容器外由 compose 限制为本机），**token 填 `.env` 里的 `ONEBOT_TOKEN`**，消息格式 `array`，不上报自身消息

验证会话持久化：`docker compose --profile llbot restart pmhq llbot` 后应无需重新扫码。

## 3. 录制事件

宿主机运行（开发调试）：

```bash
.venv/bin/python -m note_cue.tools.record_events
```

或容器运行（验证编排）：

```bash
docker compose --profile record up --build recorder
```

事件写入 `data/records/events-<日期>.jsonl`，终端只打印类型与消息段摘要。
请尽量让以下类型各出现几条：普通文本、@全体成员、@我、图片通知、回复、合并转发、群公告发布。

## 4. 探测接口

```bash
.venv/bin/python -m note_cue.tools.probe_api --group-id <群号> --count 20
.venv/bin/python -m note_cue.tools.probe_api --group-id <群号> --count 20 --message-seq <上次最早一条的 message_seq>
```

响应写入 `data/records/probe-<日期>.jsonl`，终端打印响应结构。重点确认历史消息翻页结果与群公告字段结构。

## 5. 生成测试样本

```bash
.venv/bin/python -m note_cue.tools.sanitize_fixture data/records/events-<日期>.jsonl tests/fixtures/events.jsonl
```

**入库前人工抽查**输出文件，确认无真实号码、姓名、手机号。

## 6. 记录结论

把实测的事件结构、@全体 消息段形式、公告是否有推送事件、历史分页方式写进 `docs/onebot-notes.md`。

## 安全注意

- `data/` 含 QQ 会话与他人消息，已被 `.gitignore` 忽略，切勿提交或外传
- 3080/3001 只绑定 127.0.0.1；上云后同样不开放公网，经 SSH 转发访问：
  `ssh -L 3080:127.0.0.1:3080 user@server`
- `pmhq` 以特权模式运行（上游要求），镜像版本已固定，升级前先看上游变更
- 上云时在服务器上重新扫码，不要拷贝本地 `data/qq`
