# M0 本地运行手册

接入层为 LuckyLilliaBot（LLBot）9.0.13 纯协议模式：单个 `llbot` 容器，加载 NTQQ 协议与 OneBot 11 两个插件。
QQ 号与 Auth Token 都不写进配置文件，在 notice·cue 看板「QQ 接入」页完成录入、扫码与换号。

## 1. 准备

```bash
cp .env.example .env
# 填写 ONEBOT_TOKEN（openssl rand -hex 16）、DASHBOARD_PASSWORD、SESSION_SECRET、CALENDAR_TOKEN
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
```

## 2. 启动并登录

```bash
docker compose --profile llbot up -d llbot      # 只起 LLBot，note-cue 在宿主机跑时用
docker compose --profile llbot up -d            # LLBot + note-cue 一起起
```

打开看板 <http://127.0.0.1:8000/qq>：

1. LLBot 管理口令（notice·cue 访问 LLBot WebUI 用）：看板「LLBot 管理口令」卡片里填写的优先；没填写时自动读取 `data/llbot/webui_token.txt`；两者都没有、且 LLBot 还没设置口令时，才由 notice·cue 生成并设置（加密存在 notice·cue 数据库）。LLBot 已有口令而 notice·cue 拿不到时，页面会提示填写，不会去猜
2. 在 <https://auth.luckylillia.com> 获取 Auth Token，填进「Auth Token」卡片；Token 交给 LLBot 保存和校验，notice·cue 不保存。之后可以在同一张卡片里随时更换
3. 校验通过后页面出现二维码，用要接入的 QQ 号（可以先用小号）在手机 QQ 扫码
4. 换号：点「退出并换号」，再扫码；登录过的账号可以在「登录过的账号」里免扫码登录
5. 可以在「登录设备类型」里选择设备类型：电脑（和 Android 手表）类型扫码登录，iPad、iPhone、鸿蒙类型用 QQ 账号密码登录，细节见 README 的「登录设备类型」小节

管理接口因口令连续错误被 LLBot 锁定时，页面会显示剩余时间，解除办法见 README 的「QQ 接入」一节。

OneBot 11 正向 WebSocket（端口 3001，token 为 `.env` 的 `ONEBOT_TOKEN`）由 compose 的环境变量配置，无需在 LLBot WebUI 里手动添加。

验证会话持久化：`docker compose --profile llbot restart llbot` 后应无需重新扫码。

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
- 3080/3001 只绑定 127.0.0.1；上云后同样不开放公网，看板经 SSH 转发访问：
  `ssh -L 8000:127.0.0.1:8000 user@server`
- LLBot 镜像版本与摘要已固定，升级前先看上游变更
- 纯协议模式由代码模拟 QQ 协议，被风控的概率一般高于官方客户端；先用小号验证
- 上云时在服务器上重新扫码，不要拷贝本地 `data/llbot`（含登录会话与 Auth Token）
