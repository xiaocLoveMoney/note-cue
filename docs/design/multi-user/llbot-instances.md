# LLBot 多实例实测（第二期前置调研）

2026-12-21 在本机 Docker（Apple Silicon，容器内 aarch64）实测，镜像为 compose 固定的
`linyuchen/llbot:9.0.13@sha256:24e9a9e3…`，插件 `@luckylillia-dev/plugin-nt-protocol` 1.1.9、`@luckylillia-dev/plugin-onebot11` 1.2.0。
源码取自镜像里的 `llbot-manager.js.map`、`llbot-core.js.map`、`chunks/settings-*.js.map`（带 `sourcesContent`，可还原 TypeScript 源文件），以及两个插件的 npm 包。

每条结论后标注来源：**【实测】**、**【读源码】**、**【未能验证】**。
文中口令、token 一律打码：`<sha256(口令)>` 表示 WebUI 口令的 SHA-256 十六进制，`***` 表示 token。

---

## 0. 先看这几条：会改变第二期方案的发现

1. **Auth Token 是整个容器共用一份，不是每个实例一份。**【实测 + 读源码】
   nt-protocol 把 Auth Token 存在 `data/plugin-data/@luckylillia-dev+plugin-nt-protocol/auth_token.txt`。这是插件的 `host` 存储目录，全容器共用，不在 `data/instances/<name>/` 下。
   实测：给 `u-alice` 提交一个假 token 后，`default` 实例的 `/auth-token/status` 立刻也变成 `hasToken: true`，`validation` 随后一起变成 `invalid`。
   1.2.0、1.3.0 版本的插件也是同一路径（读源码）。
   → README「已核实的事实」里说每个实例有自己的 Auth Token，这一条不对。「Auth Token 每人自带、互不相通」**在同一个容器里做不到**，需要人来决定方案（见 §9）。
2. **QQ 会话和设备身份也是全容器共用。**【读源码】
   `qq-session-<uin>[-<protocol>].json`、`machine_guid.bin`、`<protocol>_device.json`、`windows-devices/`、`database/` 都在上面那个共用目录。
   - 任何一个实例的 `GET /quick-login-list` 都会列出**容器里所有人**保存过的 QQ 会话，`POST /quick-login {uin}` 可以用别人的会话登录。note-cue 必须自己过滤列表，并校验 uin 属于当前用户（安全规约：水平越权）。
   - 同一个容器里所有 QQ 号共用同一个设备 GUID 和设备信息，存在被风控关联的风险。【未能验证】
3. **全新数据目录下按 compose 现在的写法启动，会一直崩溃重启。**【实测】
   `--plugin` 安装的是插件目录包 `@luckylillia-dev/market` 审核过的版本。目录已经把 nt-protocol 升到 1.3.0（CNB 制品库发布于 2026-12-21 08:08 UTC），它要求 `plugin-sdk ^1.3.0`，而 9.0.13 只提供 1.2.0：
   ```
   [E] startup-plugins @luckylillia-dev/plugin-nt-protocol: @luckylillia-dev/plugin-nt-protocol@1.3.0 cannot run on this bot: 1.3.0 requires @luckylillia-dev/plugin-sdk ^1.3.0, host provides 1.2.0
   [E] main 启动插件未全部就绪：…
   [manager] 实例 default 意外退出（1），1 秒后重启
   ```
   已经装过插件的数据目录不受影响：`ensureRequested` 看到已安装的包就不会升级（读源码）。但**换服务器、丢了 `data/llbot`、或第二期新建容器时都会遇到**。绕过办法见 §3.3。
4. **容器级环境变量 `ONEBOT_WS_PORT` / `ONEBOT_WS_TOKEN` 会在每个实例每次启动时覆盖该实例自己的配置。**【实测】
   多实例容器里必须去掉这两个变量，改为按实例经插件配置接口设置（§2）。
5. **WebUI 口令与错误锁定是全容器的。**【读源码 + 实测】
   连续 4 次口令错误会锁住**所有**实例的接口 1 小时，计数只在内存里，容器重启后清零。

---

## 1. 实例管理接口

所有 `/api/manager/*` 都由管理器网关处理，不经过实例；鉴权方式和实例接口相同。【读源码 `manager/gateway.ts`、`manager/api.ts`】

### 1.1 鉴权【实测 + 读源码 `manager/auth.ts`】

- 全容器只有一个 WebUI 口令，存在 `data/webui_token.txt`（数据目录根，不在实例目录里）；文件 mtime 变化时会重新读取。
- 请求头 `x-webui-token: <sha256(口令)>`；也接受查询参数 `?token=<sha256(口令)>`。网关转发给实例前会去掉这两者。
- 还没设置口令时：`401`，响应头 `x-webui-auth: unset`，响应体 `{"success":false,"message":"请先设置WebUI密码"}`。
- 设置口令：`POST /api/set-token`，请求体 `{"token":"<口令明文>"}` → `200 {"success":true,"message":"Token设置成功"}`。已经有口令时，这个请求本身也要带正确的口令。
- 没带口令：`403`，`x-webui-auth: required`，`{"success":false,"message":"请输入密码"}`，**不计入**错误次数。
- 口令错：`403`，`x-webui-auth: wrong`，`{"success":false,"message":"Token校验失败，剩余尝试次数：3","remainingAttempts":3}`。
- 连续 4 次口令错误：`403`，`x-webui-auth: locked`，`{"success":false,…,"locked":true,"remainingMinutes":60}`，锁 1 小时，不分来源 IP；口令正确时计数清零。

现有 `LlbotClient` 的鉴权逻辑可以照用。区别在于锁定状态是全容器的，见 §8.1。

### 1.2 实例名【读源码 `common/instanceName.ts`，实测】

- 正则 `^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$`：只能用字母、数字、`_`、`-`，必须以字母或数字开头，最长 64 个字符。
- 实测 `-bad`、65 个 `a`、`中文`、`_x` 都返回 `400 {"success":false,"message":"实例名只能用字母、数字、_ 和 -，以字母或数字开头，最长 64 个字符"}`。
- 实例名就是目录名 `data/instances/<name>/`，也用作锁文件名 `data/state/instances/<name>.{json,sock}`。
- **没有数量上限**：`Registry` 和管理器里都没有计数限制（读源码）。实测同时运行 6 个实例没有问题。

### 1.3 实例状态对象 `ManagedInstanceInfo`【读源码 `manager/instance.ts`、`api.ts`，实测】

| 字段 | 类型 | 说明 |
|---|---|---|
| `name` | string | 实例名 |
| `phase` | `stopped` \| `starting` \| `running` \| `stopping` \| `failed` | `running` 表示实例的内部 WebUI 已经就绪，**不代表插件已加载、更不代表 QQ 在线** |
| `pid` | number? | 子进程 PID，只在有子进程时出现 |
| `webuiPort` | number? | 实例内部 WebUI 端口（127.0.0.1 上的随机端口），只供网关转发用 |
| `exitCode` | number \| null? | 上次退出码；被信号杀死时为 `null` |
| `error` | string? | 只在 `failed` 时出现，如 `一分钟内退出了 6 次，已停止自动重启` |
| `startedAt` | number? | 毫秒时间戳 |
| `autostart` | boolean | 容器（管理器）启动时是否自动启动 |
| `isDefault` | boolean | 是否是默认实例（没带 `/i/<name>` 前缀的请求会落到它上面） |

### 1.4 接口一览

| 方法与路径 | 请求体 | 成功响应 `data` | 失败 |
|---|---|---|---|
| `GET /api/manager/instances` | — | `{"selected":"default","instances":[ManagedInstanceInfo…]}`，默认实例排第一，其余按名字排序 | — |
| `POST /api/manager/instances` | `{"name":"u-42","autostart":true,"start":true}`；`autostart`、`start` 只认 `=== true`，缺省为 false | `ManagedInstanceInfo` | `400` 名字为空 / 不合法 / JSON 不对；`409` `实例 u-42 已存在`；`413` 请求体超过 64 KiB |
| `PATCH /api/manager/instances/<name>` | `{"renameTo":"新名"}` 和/或 `{"autostart":false}` | 改完后的 `ManagedInstanceInfo` | `404` `没有实例 x`；`400` 新名不合法、`autostart 必须是布尔值`；`409` 新名已存在、或实例被其他进程占用 |
| `DELETE /api/manager/instances/<name>` | — | 无 `data`，只有 `{"success":true}` | `404`；`409` `实例正在其他进程中运行，请先停止后再删除` |
| `POST /api/manager/instances/<name>/start` | — | `ManagedInstanceInfo`（通常是 `starting`） | `404` |
| `POST /api/manager/instances/<name>/stop` | — | `ManagedInstanceInfo`（`stopped`） | `404` |
| `POST /api/manager/instances/<name>/restart` | — | `ManagedInstanceInfo`（`starting`） | `404` |
| `GET /api/manager/instances/<name>/logs` | — | `{"name":"u-42","lines":["…",…]}`，最多保留最近 300 行 stdout/stderr | `404` |
| `GET /api/manager/gateway` | — | `{"host":"","port":3080,"listening":3080,"envLocked":[…]}` | — |

几点语义（读源码，实测吻合）：

- `start` 不等待启动完成，立即返回 `starting`；`stop` 会等子进程退出（先经 IPC 发 shutdown，25 秒后还没退出就 SIGKILL）；`restart` = 等 `stop` 完成再 `start`。
- 所有响应都是 `{"success":bool,"message"?:string,"data"?:…}` 外壳，与现有 `_unwrap` 兼容。

实测示例（口令打码）：

```http
POST /api/manager/instances
x-webui-token: <sha256(口令)>
content-type: application/json

{"name":"u-bob","start":true}

HTTP/1.1 200
{"success":true,"data":{"name":"u-bob","phase":"starting","pid":39,"startedAt":1797857852281,"autostart":false,"isDefault":false}}
```

```http
GET /api/manager/instances
HTTP/1.1 200
{"success":true,"data":{"selected":"default","instances":[
  {"name":"default","phase":"running","pid":27,"webuiPort":39293,"startedAt":1797857990827,"autostart":true,"isDefault":true},
  {"name":"u-bob","phase":"running","pid":51,"webuiPort":41191,"startedAt":1797858007842,"autostart":false,"isDefault":false},
  {"name":"u-t1","phase":"stopped","exitCode":0,"startedAt":1797858027550,"autostart":false,"isDefault":false}]}}
```

```http
POST /api/manager/instances/u-dave/stop
HTTP/1.1 200
{"success":true,"data":{"name":"u-dave","phase":"stopped","exitCode":0,"startedAt":1797857878052,"autostart":false,"isDefault":false}}
```

```http
POST /api/manager/instances/nope/start
HTTP/1.1 404
{"success":false,"message":"没有实例 nope"}
```

### 1.5 实例接口经网关的返回【实测 + 读源码 `gateway.ts`】

经 `/i/<name>/api/...` 访问实例时：

| 情况 | 状态码与响应体 |
|---|---|
| 实例不存在 | `404 {"success":false,"message":"没有实例 u-dave"}` |
| 实例已停止 / 正在停止 / 失败 | `503 {"success":false,"message":"实例 u-alice 已停止","data":{"instance":"u-alice","phase":"stopped"}}`（`正在停止`、`启动失败` 同理） |
| 子进程已起、内部 WebUI 还没就绪 | `503 {"success":false,"message":"实例 u-alice 正在启动","data":{"instance":"u-alice","phase":"starting"}}` |
| WebUI 已就绪、提供该接口的插件还没加载完 | `404 {"success":false,"message":"接口不存在，或者提供它的插件未启用 / 尚未就绪"}` |
| 实例进程没有响应 | `502 {"success":false,"message":"实例 x 没有响应：…"}` |

这些拒绝都**不带** `x-webui-auth` 头，所以不会被现有客户端误判为口令错误。但 `503` 和这种 `404` 是暂时的，客户端要能区分出来并重试（§8）。

---

## 2. 每个实例的 OneBot 11 正向 WebSocket

### 2.1 按实例配置：可以，经插件配置接口【实测】

每个实例有自己的插件条目和配置，存在 `data/instances/<name>/plugins.json`。onebot11 的 `connect[type=ws]` 的 host、port、token 可以逐实例设置：

1. `GET /i/<name>/api/plugins` 找到 `name == "@luckylillia-dev/plugin-onebot11"` 的条目 `id`（每个实例的 id 不同，比如 `default` 里是 `3fe6e6e7`，`u-alice` 里是 `b4a3f518`）。
2. `GET /i/<name>/api/plugins/<id>/schema` → `data` 里有 `schema`、`defaults`、`config`、`effective`、`rev`、`secrets`。
   - `secrets` 为 `["connect.*.token"]`；`config`、`effective` 里的 token 返回打码值 `"********#352f1718"`，不会返回明文。
   - schema 默认值：ws 的 `host` 默认 `127.0.0.1`、`port` 默认 3001、`heartInterval` 60000；http 的 `port` 默认 3000。
3. `PUT /i/<name>/api/plugins/<id>/config`，请求体：
   ```json
   {"config":{"connect":[{"type":"ws","host":"0.0.0.0","enable":true,"port":3002,"token":"***"}]},"ifRev":"148fe0721942"}
   ```
   → `200`，`data` 是插件状态对象。`ifRev` 过期时返回 `409 {"success":false,"message":"the config changed since it was loaded","data":{"rev":"cb7b1f187db8"}}`，需要重新读取后再写。
4. 写入后 `plugins.json` 里是**明文** token（实测：文件里的值与提交值相同）。

实测：容器**没有设** `ONEBOT_WS_PORT/TOKEN` 时，给 `u-bob` 设置 port 3002 和独立 token，重启实例后配置保持不变。

### 2.2 容器级环境变量在多实例时的行为【实测 + 读源码 `main/startupPlugins.ts`】

- 插件在 `package.json` 的 `llbot.launch` 里声明自己认的启动参数和环境变量。onebot11 1.2.0 声明了 `ONEBOT_WS_HOST/PORT/TOKEN`、`ONEBOT_HTTP_*`、`ONEBOT_WS_REVERSE_*`、`ONEBOT_HTTP_POST_*`，每项都附带 `connect[type=…].enable = true`。nt-protocol 声明了 `NTQQ_MODE`、`NTQQ_PROTOCOL`、`NTQQ_SIGN_CDN`、`NTQQ_ACCOUNT`、`NTQQ_QQ_PATH`、`NTQQ_HOOK_MODE`。
- 管理器把自己的环境变量原样传给每个子进程（`instance.ts` 的 `spawn`）。每个实例**每次启动**都会把这些变量写进自己的插件配置，并**启用**对应插件（带 trust）。
- 实测：容器设了 `ONEBOT_WS_PORT=3001` 时，先把 `u-alice` 的 port 改成 3002、换上独立 token，重启实例后 `plugins.json` 又变回 `port 3001` 和容器的 token。日志：
  ```
  [u-alice] [I] startup-plugins @luckylillia-dev/plugin-onebot11 已应用命令行配置（connect[type=ws].host、connect[type=ws].enable、connect[type=ws].port、connect[type=ws].token）
  ```
- 所以按 compose 现在的写法，所有实例都会被配成同一个 3001 端口、同一个 token。第二个登录的实例开 WS 时会撞端口。按源码，onebot11 的 `OB11WebSocket.start()` 遇到监听错误会记 `OneBot V11 正向 WS 错误` 并抛出（读源码）；实际表现【未能验证，需要登录】。
- **可以利用这一点**：只保留 `NTQQ_MODE=direct` 和 `ONEBOT_WS_HOST=0.0.0.0`，去掉 `ONEBOT_WS_PORT`、`ONEBOT_WS_TOKEN`。这样每个新实例启动时会自动启用两个插件，并打开 ws（host 0.0.0.0），port 和 token 由 note-cue 按实例写入，重启也不会被覆盖。在 `ncv-b` 容器上实测过：
  ```
  [u-bob] [I] startup-plugins @luckylillia-dev/plugin-onebot11 已应用命令行配置（connect[type=ws].host、connect[type=ws].enable）
  ```

### 2.3 两个实例能否同时各监听一个端口【未能验证】

不登录 QQ 时，onebot11 的状态是「已启用，等待所需服务就绪」。它的 `inject` 需要 `qqProtocol`、`app`、`store`、`ntMsgApi` 等服务，这些只在 QQ 登录后才会提供（读源码）。实测容器内此时只监听 3080（网关）和各实例的随机内部端口，没有 3001、3002。
按源码，每个实例是独立的 Node 进程，各自 `new WebSocketServer({host, port})`。只要端口不同，同时监听没有障碍，但需要两个真实 QQ 号登录后才能实测确认。

### 2.4 端口暴露

note-cue 与 llbot 在同一个 compose 网络里，可以直接连 `ws://llbot:<实例端口>`，不需要把实例端口发布到宿主机。建议在 compose 里预留一个端口段（例如 3101–3199）给实例，由 note-cue 在库里分配，不要用 3001（避免与旧配置冲突）。

---

## 3. 插件

### 3.1 包装一份，条目每个实例一份【实测 + 读源码 `main/main.ts`、`plugin/host`】

- 插件包装在**全容器共用**的 `data/plugins/@luckylillia-dev/plugin-*`。实测：在 `default` 里安装后，目录下只有一份，新实例直接看到这些包。占用约 44 MB。
- 「启用、信任、配置」是每个实例一份，在 `data/instances/<name>/plugins.json` 里。
- 安装或卸载时，管理器经 IPC 通知所有共用这个目录的实例重新扫描（`PackageCoordinator`）。安装响应里有 `"instances":[{"instance":"default","status":"unchanged",…}]`。
- 插件数据分三档（读源码 `plugin/host/storage.ts`）：`global` = `data/instances/<name>/plugin-data/<pkg>/shared`（按实例）；`bot` = 按实例、按 bot；`host` = `data/plugin-data/<pkg>`（**全容器**）。nt-protocol 把 Auth Token、会话、设备信息都放在 `host` 里，这就是 §0 第 1、2 条的原因。

### 3.2 新建的实例怎样启用这两个插件

- **启动参数 `--plugin` 只作用于目标实例**（没指定时是 `default`），其他实例拿不到（读源码 `manager/args.ts`：`--plugin`、`--ntqq-*` 之类的参数归 `target`，只有 `--plugin-dir`、`--dev`、`--debug`、`--plugin-hmr` 是共享的）。
- **途径一：容器环境变量（推荐）**。如 §2.2 所述，容器带 `NTQQ_MODE` 和 `ONEBOT_WS_HOST` 时，每个新实例启动时都会自动启用并信任这两个插件，不需要额外调接口。【实测：`u-alice`、`u-bob`、`u-carol`、`u-t1…3` 都是这样】
- **途径二：接口**。`POST /i/<name>/api/plugins/<id>/enable`，请求体 `{"trust":true}` → `200`，`data` 里有 `state: "active"`、`trusted: true`。不带 `trust:true` 时，从本地上传的包仍是未信任状态。【实测：在 `u-bob` 上先 disable nt-protocol，`/auth-token/status` 变成 404；enable 后恢复 200】
- 停用：`POST /i/<name>/api/plugins/<id>/disable`。

### 3.3 安装与 9.0.13 不兼容的问题

- `--plugin <包名>` 只接受包名，不能带版本号，装的是插件目录审核过的版本（读源码 `startupPluginNames`、`Market.ensureRequested`）。这个版本今天是 1.3.0，9.0.13 跑不了（§0 第 3 条）。
- 市场接口 `POST /i/<name>/api/market/install` 同样只能装目录里的版本：请求 `{"name","version"}` 时 version 必须等于目录版本，否则 `409`。
- **绕过办法**：本地上传。`POST /i/<name>/api/market/install-local`，`multipart/form-data`，两个字段：`confirm=true`，`file=<tgz>`。本地包不需要目录审核，只检查 SDK 兼容性。实测：
  ```
  nt-protocol-1.1.9.tgz → 200 {"success":true,"data":{"name":"@luckylillia-dev/plugin-nt-protocol","version":"1.1.9","packages":56,…}}  耗时 9.7 s（要从镜像源拉 56 个依赖包）
  onebot11-1.2.0.tgz    → 200 {"success":true,"data":{"name":"@luckylillia-dev/plugin-onebot11","version":"1.2.0","packages":6,…}}   耗时 0.7 s
  ```
  上传后条目是 `disabled`、`trusted: false`，需要按 §3.2 的方式启用。
- 版本来源：npmjs 上的 nt-protocol 只到 1.0.4，1.1.x 及之后只发布在 CNB 制品库 `npm.cnb.cool/luckylillia/i/-/packages`，SDK 要求都是 `^1.0.1`，直到 1.3.0 才改成 `^1.3.0`。onebot11 在 npmjs 上有 1.0.3–1.3.1，SDK 要求都是 `^1.0.1`，依赖 `nt-protocol ^1.1.2`。
- 另一条路是把镜像升到 9.1.1（管理器日志里已经提示 `发现新版本 9.1.1`）。它是否兼容 1.3.0、存储布局有没有变化【未能验证】。

### 3.4 安装与运行会访问的外网地址【读源码 + 实测日志】

| 用途 | 地址 |
|---|---|
| 插件目录与包（主源） | `https://registry.npmjs.org`（目录包 `@luckylillia-dev/market`） |
| 下载镜像（按顺序） | `https://registry.npmmirror.com`、`https://mirrors.huaweicloud.com/repository/npm`、`https://mirrors.cloud.tencent.com/npm`、`https://npm.cnb.cool/luckylillia/i/-/packages`（nt-protocol 1.1+ **只在这里**有） |
| GitHub 来源的包 / 核心更新 / 更新日志 | `https://gh-proxy.com/`、`https://ghfast.top/`、`https://eo.gh-proxy.cn/github/`，最后直连 `https://github.com`。管理器启动后会**自动检查核心更新**（实测日志里能看到它在访问这些镜像） |
| 市场图标 | `https://cdn.jsdelivr.net` |
| Auth Token 校验与签名（运行时） | `auth.luckylillia.com`、`api-auth.luckylillia.com`、`captcha.luckylillia.com`、`llbot-api-auth.wumiao.wang` 等（nt-protocol 源码中出现的地址；具体哪些在登录流程中实际访问【未能验证】） |

市场的源可以在每个实例的 `builtin:market` 配置里改（`registry`、`mirrors`、`catalog`、`githubMirrors`）。

---

## 4. Auth Token 是否按实例独立：否【实测 + 读源码】

实验步骤（容器 `ncv-a`，`default` 和 `u-alice` 都在运行，两边一开始都是 `hasToken:false`）：

```http
POST /i/u-alice/api/auth-token
{"token":"ncv-fake-<随机 16 位十六进制>"}
→ 200 {"success":true,"message":"Auth Token 已保存，正在校验"}   （耗时 0.8 s）
```

1 秒后，两个实例的 `/auth-token/status` 完全一样：

```json
u-alice: {"applicable":true,"online":false,"hasToken":true,"validation":"validating",…}
default: {"applicable":true,"online":false,"hasToken":true,"validation":"validating",…}
```

2 秒后两边一起变成：

```json
{"applicable":true,"online":false,"hasToken":true,"validation":"invalid","message":"Auth Token 无效、已失效或无权限，请重新获取","loginError":"","authTokenPageUrl":"https://auth.luckylillia.com"}
```

文件落在 `data/plugin-data/@luckylillia-dev+plugin-nt-protocol/auth_token.txt`（权限 0600），实例目录里没有。nt-protocol 源码：
`authTokenUtil = new AuthTokenUtil(() => path.join(getHostDataDir(), "auth_token.txt"))`，`getHostDataDir()` 即 `ctx.storage.dir("host")`。

结论：一个容器只能有一个 Auth Token；同一个容器里的用户共用一个 token，谁提交都会覆盖所有人的。一个 Auth Token 能否同时让多个 QQ 号在线，取决于 luckylillia 授权服务的策略【未能验证】。

---

## 5. 生命周期

| 项 | 结论 | 来源 |
|---|---|---|
| 新数据目录首次启动 | 自动创建 `default` 实例，`autostart:true`，写 `data/manager.json` | 实测 |
| 新建后是否自动启动 | 不会；只有请求体里 `"start":true` 才会立即启动 | 实测 |
| `autostart` 的含义 | 只决定容器（管理器）启动时是否自动启动这个实例；设成 true 不会立即启动它。实测 `docker restart` 后 `default`、`u-carol2`（autostart true）在运行，`u-bob`（false）是 stopped | 实测 |
| stop 后数据 | 实例目录（`settings.json`、`plugins.json`、`database.db`、`plugin-data/`）都保留 | 实测 |
| delete | 先停止（运行中也可以直接删），再 `rm -rf data/instances/<name>`，并删除 `data/state/instances/<name>.{json,sock}`。之后访问 `/i/<name>/…` 返回 `404 没有实例`。**全容器共用目录里的 QQ 会话 `qq-session-<uin>.json` 不会被删** | 实测 + 读源码 |
| rename | 直接改目录名，插件配置随目录一起保留；运行中的实例会先停止，再用新名字启动（实测返回 `phase: starting`）；`autostart` 设置跟着迁移；如果它是默认实例，默认实例名也随之改。会话按 uin 存在共用目录，不受影响。note-cue 库里存的实例名会失效，所以**不建议改名** | 实测 + 读源码 |
| 崩溃重启 | 非 0 退出或被信号杀死后，按 1、2、4、8、16、30（上限）秒退避重启；60 秒内重启超过 5 次就标记为 `failed`，并带 `error: "一分钟内退出了 6 次，已停止自动重启"`。对 `failed` 的实例调 `start` 会清空计数并重新启动。退出码 0 视为正常停止，不重启 | 实测（连续 `kill -9` 6 次）+ 读源码 |
| 插件更新后重启 | 实例以 `RESTART_EXIT_CODE` 退出时管理器会立即重新拉起（仍计入崩溃计数） | 读源码 |
| 管理器重启 | 容器收到 SIGTERM 时，管理器最多等 25 秒让所有实例退出；`compose.yaml` 的 `stop_grace_period: 30s` 足够 | 读源码 |

实测日志：

```
20:58:58 [manager] 实例 u-bob 意外退出（SIGKILL），1 秒后重启
20:59:00 [manager] 实例 u-bob 已就绪
…
20:59:26 [manager] 实例 u-bob 意外退出（SIGKILL），16 秒后重启
20:59:43 [manager] 实例 u-bob 一分钟内退出了 6 次，已停止自动重启
```

---

## 6. 资源占用【实测】

测量方法：读容器的 cgroup `memory.current`（与 `docker stats` 一致），再按进程读 `/proc/<pid>/smaps_rollup` 里的 PSS。所有实例都已启用 nt-protocol 和 onebot11，**都没有登录 QQ**。

| 场景 | 容器内存（cgroup） |
|---|---|
| 只有管理器（所有实例都停止） | 43.5 MiB |
| 管理器 + 3 个用户实例 | 172.0 MiB |
| 管理器 + default + 3 个用户实例 | 236 MiB |
| 管理器 + 6 个实例 | 301 MiB |
| 从 6 个实例停掉 3 个 | 172 MiB（释放 129 MiB） |

- **每个空闲实例约 43 MiB**（cgroup 增量；PSS 45–49 MB，RSS 约 105 MB，RSS 重复计算了 node 的共享页）。
- 常驻开销：`llbot.js` 监督进程 PSS 约 15 MB，`llbot-manager.js` 约 34 MB，合计约 44 MiB。
- 空闲 CPU：6 个实例合计 0.2–0.3%。
- 磁盘：共用插件目录约 44 MB；每个实例目录在未登录时只有几 KB。
- 参考值：本机现有的 `note-cue-llbot-1`（单实例，只用 `docker stats` 读了一次，没有进入容器确认登录状态）是 133.9 MiB。如果它在线，一个已登录实例大约在 90 MiB 左右，但这一点【未能验证】。登录后的消息缓存、SQLite、图片处理都会让内存上涨，下表按保守值估算。

### 容量估算

公式：容器内存 ≈ 44 MiB + 每实例内存 × 人数（不含 note-cue 应用本身与数据库）。

| 人数 | 空闲未登录（43 MiB/实例，实测推算） | 登录后·中等（100 MiB/实例，估计） | 登录后·保守（150 MiB/实例，估计） |
|---|---|---|---|
| 10 | 0.47 GiB | 1.0 GiB | 1.5 GiB |
| 20 | 0.88 GiB | 2.0 GiB | 2.9 GiB |
| 30 | 1.3 GiB | 3.0 GiB | 4.4 GiB |
| 50 | 2.1 GiB | 4.9 GiB | 7.4 GiB |

建议第二期上线前登录 1～2 个真实账号，挂一天后测出实际值，再修正这张表。

---

## 7. 内置插件 `builtin:proxy`【实测 + 读源码 `service/proxy/settings.ts`】

- 每个实例都有自己的 `builtin:proxy` 条目（id 每个实例不同），默认是启用状态。
- 配置只有一项：`{"proxyAgent": string}`，默认空串（不走代理）。允许 `http://`、`https://`、`socks5://`、`socks://`，需要账号密码时写成 `http://用户名:密码@地址:端口`。保存时会去掉首尾空白。
- 用法和其他插件一样：`GET /i/<name>/api/plugins` 找 `name == "builtin:proxy"` 的 id，再 `GET …/schema` 取 `rev`，最后 `PUT …/config`：
  ```http
  PUT /i/u-carol2/api/plugins/991677fb/config
  {"config":{"proxyAgent":"socks5://127.0.0.1:1"},"ifRev":"<rev>"}
  → 200 {"success":true,"data":{"id":"991677fb","name":"builtin:proxy",…}}

  {"config":{"proxyAgent":"127.0.0.1:7890"},"ifRev":"<rev>"}
  → 400 {"success":false,"message":"要以 http://、https:// 或 socks5:// 开头 (at proxyAgent)","data":{"issues":[{"path":["proxyAgent"],"message":"要以 http://、https:// 或 socks5:// 开头"}]}}

  旧 rev 再写一次
  → 409 {"success":false,"message":"the config changed since it was loaded","data":{"rev":"cb7b1f187db8"}}
  ```
- 实测只影响自己：`u-carol2` 的 `plugins.json` 里有 `{"proxyAgent":"socks5://127.0.0.1:1"}`，`u-bob` 的条目没有任何配置。值以**明文**存在 `plugins.json` 里（含代理口令）。
- 管理器自己的出站请求（核心更新、市场目录）用的是目标实例或默认实例的 `builtin:proxy` 设置（读源码 `createManagerFetch(instancesDir, preferredInstances)`），与各用户实例无关。
- 代理是否真的接管了 `ctx.http` 的流量，以及 QQ 协议连接不走它（README 已写），这次都没有用真实代理测【未能验证】。

---

## 8. 新建实例到「可以提交 Auth Token」要多久【实测】

前提：共用插件目录里已经装好两个插件，容器带 `NTQQ_MODE`、`ONEBOT_WS_HOST`。

`POST /api/manager/instances {"name":…,"start":true}` 后，每 0.1–0.25 秒轮询一次 `GET /i/<name>/api/auth-token/status`：

| 实例 | 可用耗时 | 依次收到的状态码 |
|---|---|---|
| u-alice（先建后 start） | 0.63 s | 503（正在启动）→ 200 |
| u-bob | 0.78 s | 503 → 404（插件未就绪）→ 200 |
| u-t1 | 0.59 s | 503 ×2 → 404 → 200 |
| u-t2 | 0.53 s | 503 ×2 → 404 → 200 |
| u-t3 | 0.46 s | 503 ×2 → 404 → 200 |

- 期间的响应体见 §1.5：先是 `503 实例 x 正在启动`，再是 `404 接口不存在，或者提供它的插件未启用 / 尚未就绪`，然后 `200`，返回 `{"applicable":true,"online":false,"hasToken":false,"validation":"idle",…}`。
- 如果共用目录里还没有插件（新服务器首次部署），首次本地上传安装约 10 秒；用 `--plugin` 安装则取决于镜像源速度（今天会失败，见 §0 第 3 条）。
- 容器冷启动：网关在 1 秒内开始监听，`default` 实例 1 秒内进入 `running`（实测日志时间戳）。

### 8.1 对现有客户端的影响

- `LlbotClient` 现在是一个实例一个对象，锁定状态 `_locked_until` 和互斥锁都在对象里。多实例下口令和锁定是全容器的，应拆出一个**容器级**对象，负责口令候选、被拒指纹、锁定倒计时和串行化，所有实例共用它，否则每个实例各试一次错口令，4 次就把全容器锁 1 小时。
- `_call` 固定拼接 `/i/<instance>/api` 前缀，管理接口是 `/api/manager/...`，需要一个不带实例前缀的调用路径。

---

## 9. 对 `LlbotClient` 的建议

> 仅为建议，未改代码。方法名遵循现有风格（`async`、返回 `dict`/dataclass、异常继承 `LlbotError`）。

### 9.1 结构

- `LlbotGateway`（新，容器级）：持有 `base_url`、口令存储、口令文件、`httpx.AsyncClient`、锁定状态与互斥锁；提供 `call_root(method, path, …)`（管理接口）和 `call_instance(instance, method, path, …)`。现有 `_credentials`、`_probe`、`_reject`、`_lock_from` 等逻辑整体移到这里。
- `LlbotClient`（保留，实例级）：构造参数从 `(base_url, instance, store, password_file, …)` 改为 `(gateway, instance)`，现有方法签名不变。
- `LlbotManagerClient`（新，或直接作为 `LlbotGateway` 的方法）：实例管理。

### 9.2 新增数据类与异常

```python
@dataclass(frozen=True)
class LlbotInstanceInfo:
    name: str
    phase: LlbotInstancePhase        # StrEnum: stopped/starting/running/stopping/failed
    autostart: bool
    is_default: bool
    pid: int | None = None
    exit_code: int | None = None
    error: str | None = None
    started_at: int | None = None

class LlbotInstanceNotFoundError(LlbotError): ...       # 404 没有实例
class LlbotInstanceExistsError(LlbotError): ...         # 409 已存在
class LlbotInstanceBusyError(LlbotError): ...           # 409 被其他进程占用
class LlbotInstanceUnavailableError(LlbotError):        # 503，带 phase；starting 时可重试
    phase: LlbotInstancePhase
class LlbotPluginNotReadyError(LlbotError): ...         # 404「接口不存在，或者提供它的插件未启用 / 尚未就绪」，可重试
class LlbotConfigConflictError(LlbotError):             # 409 ifRev 过期
    current_rev: str
```

识别方法：网关的 `503` 响应体带 `data.phase`；插件未就绪的 `404` 只能靠 message 文本识别（LLBot 没有给出错误码），把这段文本提取成常量放进 `llbot_consts.py`。

### 9.3 新增方法

| 方法 | 参数 | 返回 | 可能抛出 |
|---|---|---|---|
| `list_instances()` | — | `list[LlbotInstanceInfo]` | 鉴权类错误、`LlbotUnreachableError` |
| `create_instance(name, *, autostart=True, start=True)` | 名字须匹配 `^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$`，调用前先本地校验 | `LlbotInstanceInfo` | `LlbotInstanceExistsError`、`LlbotRequestError(400)` |
| `start_instance(name)` / `stop_instance(name)` / `restart_instance(name)` | — | `LlbotInstanceInfo` | `LlbotInstanceNotFoundError`；`stop` 最长约 25 秒，超时要比 10 秒的默认值长 |
| `set_instance_autostart(name, autostart)` | bool | `LlbotInstanceInfo` | `LlbotInstanceNotFoundError` |
| `delete_instance(name)` | — | `None` | `LlbotInstanceNotFoundError`、`LlbotInstanceBusyError` |
| `get_instance_logs(name)` | — | `list[str]`（≤300 行；里面可能有 QQ 号等信息，不要原样写进 note-cue 日志） | `LlbotInstanceNotFoundError` |
| `wait_instance_ready(name, timeout_seconds)` | 轮询 `/auth-token/status`，遇到 503(starting) 或插件未就绪的 404 就继续等，遇到 `failed`、`stopped` 立即报错 | `dict`（最后一次 status） | `LlbotInstanceUnavailableError`、`TimeoutError` |
| `LlbotClient.find_plugin_id(package_name)` | 如 `"@luckylillia-dev/plugin-onebot11"`、`"builtin:proxy"` | `str` | `LlbotRequestError`（找不到） |
| `LlbotClient.enable_plugin(plugin_id, *, trust=True)` | — | `dict`（插件状态） | `LlbotRequestError` |
| `LlbotClient.configure_onebot_ws(host, port, token)` | 端口在 note-cue 分配的端口段内；token 来自密钥生成 | `None` | `LlbotConfigConflictError`（内部可以重读 rev 重试一次） |
| `LlbotClient.set_proxy(proxy_url)` | 空串表示清除 | `None` | `LlbotRequestError(400)`（地址格式不对）、`LlbotConfigConflictError` |

不建议包装 rename：实例名用不会变的 `u-<用户 id>`，改用户名不影响实例。

### 9.4 note-cue 为每个用户建实例的推荐顺序

前提（容器级，一次性）：容器环境变量只保留 `NTQQ_MODE=direct`、`ONEBOT_WS_HOST=0.0.0.0`，去掉 `ONEBOT_WS_PORT`、`ONEBOT_WS_TOKEN`；共用插件目录里已有兼容版本的两个插件（§3.3）；compose 网络内预留实例端口段。

1. 在库里为用户分配实例名 `u-<user_id>`、WS 端口（端口段内未占用的）、WS token（`secrets.token_urlsafe`），加密存库，状态记为 `provisioning`。**先存库再建实例**，失败时可以重试或回收。
2. `create_instance(name, autostart=True, start=True)`；如果返回 409（上次中途失败留下的），就转为 `start_instance`。
3. `wait_instance_ready(name, timeout=30s)`。
4. `find_plugin_id` 找到 nt-protocol 和 onebot11，确认都是 `active`；不是就 `enable_plugin(id, trust=True)`。
5. `configure_onebot_ws("0.0.0.0", port, token)`；然后 `restart_instance` 再 `wait_instance_ready`，确保新配置生效（PUT 后是否热生效【未能验证】，重启只需 0.5 秒）。
6. 用户配了代理时调 `set_proxy`（只影响插件经 `ctx.http` 发的请求，见 README）。
7. 把状态改为 `need_auth_token`，进入现有的 QQ 接入流程（Auth Token → 扫码 / 快速登录）。**Auth Token 这一步要等 §0 第 1 条的决策**。
8. QQ 上线后，note-cue 用 `ws://llbot:<port>` 加 token 连接该用户的 OneBot WS。
9. 快速登录：`get_quick_login_list` 的结果必须过滤成该用户自己绑定过的 uin；`quick_login(uin)` 前校验 uin 归属（§0 第 2 条）。

删除或禁用用户：先 `logout`（会不会删除共用目录里的会话文件【未能验证】），再 `stop_instance` 或 `delete_instance`，回收端口。共用目录里该 uin 的 `qq-session-*.json` 需要另想办法清理（note-cue 不挂载 LLBot 数据目录时做不到）。

### 9.5 需要人来决定的事（Auth Token 共用）

同一个容器只能有一个 Auth Token，可选方向：

- **A. 每个用户一个容器**（与 README 里的代理槽位方案合并：一个槽位 = 一个 LLBot 容器，可选边车）。Auth Token、设备身份、会话自然隔离，快速登录列表也不会串号。代价是每个容器多出约 44 MiB 的管理器开销，加上 compose 静态槽位管理。
- **B. 一个容器内多实例，共用 owner 的一个 Auth Token**。改动最小，但与「Auth Token 每人自带、互不相通」的决定冲突；一个 token 能否带多个 QQ 号同时在线【未能验证】。快速登录列表和设备身份仍然共用，需要 note-cue 侧过滤。
- **C. 混合**：自带 Auth Token 的用户各占一个容器槽位，其余用户共用 owner token 的多实例容器。

---

## 10. 没能验证的项

| 项 | 原因 |
|---|---|
| 两个实例同时各监听一个 OneBot WS 端口；端口冲突时的实际表现 | WS 服务要等 QQ 登录后才启动，任务要求不登录真实 QQ |
| 已登录实例的常驻内存 | 同上；只有现有容器的一次 `docker stats` 作参考，没有确认它的登录状态 |
| 一个 Auth Token 能否同时让多个 QQ 号在线 | 取决于 luckylillia 授权服务，需要真实 token |
| PUT 插件配置后，正在运行的 WS 服务是否热更新 | WS 没有启动，看不到 |
| `logout` 是否删除共用目录里的 `qq-session-<uin>.json` | 需要登录 |
| 同一个容器里两个实例快速登录同一个 uin 会怎样 | 需要登录 |
| 共用设备 GUID 是否会引发 QQ 风控 | 需要多个真实账号长期观察 |
| `builtin:proxy` 实际接管 `ctx.http` 流量的效果 | 没有搭真实代理 |
| 9.1.1 镜像与插件 1.3.0 的兼容性、存储布局是否有变化 | 超出本次范围（只测 compose 固定的 9.0.13） |
| 登录流程实际访问哪些外网地址 | 需要登录；表中是源码里出现的地址 |

## 附：实验环境与清理

- 容器 `ncv-a`：带 compose 原样的环境变量（含 `ONEBOT_WS_PORT=3001`、`ONEBOT_WS_TOKEN`），用于验证环境变量覆盖与 Auth Token 共用。
- 容器 `ncv-b`：只带 `NTQQ_MODE`、`ONEBOT_WS_HOST`，用于验证按实例配置、生命周期、内存和就绪时间。
- 端口只绑定 127.0.0.1:200xx，数据目录用 `mktemp -d` 创建；WebUI 口令和 WS token 都在运行时随机生成，没有写进文档。
- 实验结束后两个容器和全部临时目录都已删除；没有动本机已有的容器、卷和仓库的 `data/`。

---

## 11. 槽位方案的验证（2026-12-21，方案 A：每个用户独占一个 LLBot 容器）

方案 A：每个用户独占一个 LLBot 容器（称为槽位），容器里只跑 `default` 一个实例。槽位在 compose 里静态预置，note-cue 不挂 Docker socket，只能经 LLBot 的 HTTP 接口和共享挂载的数据目录来操作槽位。
本节实验用的是临时容器 `ncv-pa`、`ncv-pb`、`ncv-up`/`ncv-up2`、`ncv-pw`、`ncv-perm` 和临时卷 `ncv-vol-*`，结束后都已删除。构建文件在 `deploy/llbot-slot/`。

### 11.0 结论速览

| 问题 | 结论 |
|---|---|
| 1. 全新数据目录怎样稳定起槽位 | **推荐 a：基于 9.0.13 的派生镜像，把插件预装到镜像里**。实测全新目录 1.2 秒内可以提交 Auth Token，不访问插件目录，也不会自动升级插件。b（9.1.1）全新目录也能起来，但每个新槽位首次启动都要在线安装插件（约 19 秒），装的是目录当天的最新版；用 9.0.13 的数据目录直接换成 9.1.1，会因 1.1.9 不兼容而在线自动升级到 1.3.0 |
| 2. 槽位回收 | 实测可以不重启容器完成：`DELETE` 实例 → 删 `data/plugin-data/*`、`data/temp/*`、`data/logs/llbot-*.log` → 重新 `POST` 建 `default`，0.4 秒后回到全新状态。**前提是 LLBot 容器要以 note-cue 相同的 uid（1000）运行**，否则 note-cue 删不掉 root 写的文件（实测 Permission denied） |
| 3. `ONEBOT_WS_PORT/TOKEN` 环境变量 | 单实例槽位里可以直接用（实测生效）。建议只用环境变量固定 `ONEBOT_WS_HOST`、`ONEBOT_WS_PORT`，token 由 note-cue 在分配槽位时经插件配置接口写入：实测这样写入的 token 在实例重启和容器重启后都保留，回收时随实例目录一起清掉，下一个用户会拿到新 token |
| 4. 每槽位独立 WebUI 口令 | 实测可用：用 note-cue 现有的 `LlbotClient` 打全新槽位，走完「unset → 生成 → 存库 → `/api/set-token`」，口令文件是数据目录根下的 `webui_token.txt`（明文，权限 0644） |
| 5. 容量 | 每个槽位：没有 token 时约 80 MiB；提交 token（加载原生模块）后约 106 MiB（`docker stats`）/ 157 MiB（cgroup，含 49 MiB 原生库文件页）；登录后为估计值。详见 11.5 |
| 6. 核心更新检查 | 没有配置开关。派生镜像里用 `sed` 删掉启动时调度检查的那一行（构建时校验补丁已生效）；实测启动 25 秒以上都没有再出现检查日志 |

### 11.1 全新数据目录起槽位

#### a. 镜像保持 9.0.13：派生镜像预装固定版本插件【实测】

文件：`deploy/llbot-slot/Dockerfile`、`deploy/llbot-slot/plugins/{package.json,package-lock.json,.npmrc}`。

做法：
- 插件装在镜像里的 `/opt/llbot-plugins/node_modules`，用 `CMD ["--plugin-dir", "/opt/llbot-plugins/node_modules"]` 作为额外插件目录交给 LLBot。`--plugin-dir` 是所有实例共用的参数（`manager/args.ts`）。
- 插件不放进挂载的数据目录，所以换数据目录、回收槽位都不会把插件弄丢。
- 插件市场只管理 `data/plugins` 里的包：9.1.1 新增的「启动失败时自动从市场更新」只更新这个目录里的包（`Market.updateRequested` 里有 `manages(name, root)` 判断，读源码），`/opt` 里的包不会被改动。
- 启用插件靠环境变量 `NTQQ_MODE=direct`、`ONEBOT_WS_HOST=0.0.0.0`（§2.2 的机制），不再传 `--plugin`。`ensureRequested` 发现包已存在，就不会访问插件目录（读源码；实测 `data/plugins` 下只有空的 `.llbot-packages`）。
- 版本固定：nt-protocol **1.1.9**、onebot11 **1.2.0**（两者 peer 要求都是 `plugin-sdk ^1.0.1`，与 9.0.13 提供的 1.2.0 兼容）。
- 校验和：锁文件 `package-lock.json` 记录了全部 72 个包的 sha512，`npm ci` 会逐个校验。两个插件本体的校验和如下，与官方源一致：
  - `@luckylillia-dev/plugin-nt-protocol@1.1.9`：`sha512-sOGaGKbnoZZtlCjJqRFzoMKmrL1IVJO54Rkija6VfDgybalOfS77y3mreU+3dqqSE9N0xJTVHG6F+nEvLSSdMw==`（与 CNB 元数据一致）
  - `@luckylillia-dev/plugin-onebot11@1.2.0`：`sha512-PuDUlTVybqN8REkqXcnVGF6cjm0a1h1WNL88kn/VwKw5UGYZfssvnEjndVDsMGVEGaP327AU9by3RqgL3CGefw==`（CNB 与 npmjs 上的 tarball 一致）
- 下载来源：锁文件里的地址只有 `npm.cnb.cool`（10 个，`@luckylillia-dev/*`）和 `registry.npmmirror.com`（62 个），不访问 GitHub，也不访问 Docker Hub 以外的任何镜像仓库。基础镜像用 `--build-arg LLBOT_IMAGE=<镜像加速前缀>/linyuchen/llbot:9.0.13@sha256:24e9…` 指定，digest 固定，换了来源内容也不会变。
- `.npmrc` 里设了 `legacy-peer-deps=true`：插件的 peer 依赖（cordis、plugin-sdk 等）必须用 LLBot 本体那份。运行时 `SHARED_SPECIFIERS` 会把它们固定到本体（读源码 `plugin/host/resolve-hook.ts`）；不加这一项时，`npm install` 会因 peer 冲突（`cordis 4.0.0-rc.11` 与 `^4.0.0-rc.15`）直接报 ERESOLVE（实测）。
- nt-protocol 的原生模块按平台选择 optional 包：锁文件里有全部 8 个平台的条目（带 `os/cpu/libc`），`npm ci` 只装当前平台的那个。本机 arm64 实测装的是 `linux-arm64-musl`；x64 服务器会装 `linux-x64-musl`。构建时会检查确实装上了一个 `*-musl` 包。
- 锁文件必须在基础镜像里生成（Alpine/musl），Dockerfile 顶部写了命令。

实测结果（全新临时目录，`ncv-pa`）：
```
21:10:42 [manager] 实例 default 已就绪
[I] startup-plugins @luckylillia-dev/plugin-nt-protocol 已应用命令行配置（mode）
[I] startup-plugins @luckylillia-dev/plugin-nt-protocol 已启用
[I] startup-plugins @luckylillia-dev/plugin-onebot11 已应用命令行配置（connect[type=ws].host、…port、…token）
[I] startup-plugins @luckylillia-dev/plugin-onebot11 已启用，等待所需服务就绪

GET /i/default/api/plugins →
  @luckylillia-dev/plugin-nt-protocol 1.1.9 state=active  trusted=True
  @luckylillia-dev/plugin-onebot11    1.2.0 state=pending trusted=True   （pending = 等 QQ 登录后才有的服务，正常）
POST /i/default/api/auth-token {"token":"ncv-fake-…"} → 200 {"success":true,"message":"Auth Token 已保存，正在校验"}
```
- `docker restart` 后 1.21 秒，`/auth-token/status` 返回 200。
- 构建耗时约 6 秒（本机网络）。镜像比基础镜像多约 44 MB。
- 以 `--user 1000:1000` 运行也正常：原生模块从 `/opt/...` 加载，缓存写到 `/tmp/lucky-lillia-node`（实测）。

#### b. 镜像升到 9.1.1【实测 + 读源码】

镜像 `linyuchen/llbot:9.1.1@sha256:5ac27e7bcdde72e416e83503450b666a2ab322406aeecc5c080104211bc0423a`（2026-12-21 11:45 UTC 构建）。

**全新目录直接起**（compose 现在的写法，`--plugin` 两个包）：可以起来。启动后约 19 秒，从插件目录装好 nt-protocol **1.3.0** 和 onebot11 **1.3.1**，两个插件都已启用，可以提交 Auth Token。
```
21:11:48 [I] market installed @luckylillia-dev/plugin-nt-protocol@1.3.0
21:11:51 [I] market installed @luckylillia-dev/plugin-onebot11@1.3.1
```
每个新槽位都要联网装一次插件，装的是**当天目录里的版本**。今天能用，等目录哪天再升 SDK 要求，又会出现今天 9.0.13 这样的故障。

**与 9.0.13 的差异：**
- Auth Token、QQ 会话、设备文件、消息数据库：**位置不变**。
  - 9.1.1 的 `configPaths.ts`、`storage.ts`（只改了注释）与 9.0.13 相同。
  - nt-protocol 1.3.0 与 1.1.9 的 `getHostDataDir()` 下路径完全相同：`auth_token.txt`、`machine_guid.bin`、`<protocol>_device.json`、`watch_device.json`、`windows-devices/`、`packets/`、`qq-session-<uin>[-<protocol>].json`、`database/<uin>.v3.db`（读源码）。
  - 实测 9.1.1 的 Auth Token 也落在 `data/plugin-data/@luckylillia-dev+plugin-nt-protocol/auth_token.txt`。
- note-cue 调用的接口：
  - 路径：nt-protocol 1.1.9 与 1.3.0 注册的 16 条路由完全相同（读源码）。
  - 鉴权与网关：`manager/auth.ts`、`gateway.ts`、`api.ts`、`registry.ts`、`instance.ts` 两版逐字相同（读源码）。
  - 返回字段（两个容器上实测，逐字段对比）：
    - `/auth-token/status`：`applicable、authTokenPageUrl、hasToken、loginError、message、online、validation`，两版相同。
    - `/login-info`：`loginMethod、loginMethods、mode、nativeQQSupported、nick、ntProtocol、online、protocol、uid、uin`，相同。
    - `/login-state`：`phase、supported`，相同。
    - `/quick-login-list`：`ready、LocalLoginInfoList`，相同。
    - `/direct/supported-protocols`：`protocols、quas、source`，相同。
    - `/plugins` 的条目字段：相同。
    - nt-protocol 的 `schema` 默认值（`mode/protocol/nativeQQ/signCDN/autoLoginUin`）和全部常量取值（`linux…harmonypad`、`cf/china`、`direct/native`），两版相同。
  - 没有实测的：`/login-qrcode` 的成功返回、`/password-login` 等需要有效 token 或登录的接口。
- 新行为：启动插件失败时，会自动从插件市场更新再重试（`startupPlugins.ts` 的 `updateRequested`）。

**9.0.13 的数据目录直接换 9.1.1 镜像**（按生产形态准备的临时目录：9.0.13 用本地上传把 nt-protocol 1.1.9、onebot11 1.2.0 装进 `data/plugins`，并提交过一个假 token）：
```
21:15:42 [W] startup-plugins @luckylillia-dev/plugin-nt-protocol 启动失败（The requested module 'cordis' does not provide an export named 'defaultFormatters'），尝试从插件市场更新后重试
21:16:00 [W] plugin-service 插件 @luckylillia-dev/plugin-onebot11 使用了已弃用的服务名（timer -> std:timer），当前由兼容层托管，将在未来大版本移除
21:16:00 [I] market installed @luckylillia-dev/plugin-nt-protocol@1.3.0 (was 1.1.9)
21:16:00 [I] startup-plugins @luckylillia-dev/plugin-nt-protocol 已自动更新至 1.3.0，重新启用
```
- 结果：nt-protocol 1.1.9 跑不起来（9.1.1 换成了 cordis rc.15），被**自动在线升级**到 1.3.0；onebot11 1.2.0 保留，靠兼容层运行，有弃用警告。Auth Token 保留（`hasToken: true`），实例和插件配置保留。
- 推论【未能验证】：服务器访问不了插件源时，自动更新失败，实例会像今天的 9.0.13 一样崩溃重启。
- 所以「派生镜像里的插件版本」必须和基础镜像配套：1.1.9 不能直接放进 9.1.1 用。

#### 推荐：a（9.0.13 派生镜像，插件版本固定）

理由：
1. 启动不依赖插件目录当天的版本，没有今天这类故障；新槽位、回收后的槽位都在 1–2 秒内可用，不需要联网装插件。
2. 构建只访问 `npm.cnb.cool`、`registry.npmmirror.com` 和镜像加速地址，校验和固定，可以在国内服务器上构建。
3. 插件在镜像里，数据目录里只有用户数据，回收时不用考虑保留插件。
4. 现有部署就是 9.0.13 + nt-protocol 1.1.9，行为最接近已验证过的状态。

风险：
- 9.0.13 和 1.1.9 已经不是上游最新版。上游修协议问题（例如 QQ 协议变更导致登录失败）时，我们需要主动升级。升级办法：用同一个 Dockerfile，`LLBOT_IMAGE` 换成 9.1.1 的 digest，`package.json` 换成 nt-protocol 1.3.0 和 onebot11 1.3.x，在 9.1.1 镜像里重新生成锁文件。9.1.1 的 `llbot-manager.js` 里有同样一行 `stopAutoCheck = scheduleAutoCheck(updater, { log });`，补丁同样适用（读源码）。这个 9.1.1 派生版本**没有实测**。
- 关掉自动更新检查用的是改上游打包后的 JS。换基础镜像时，补丁行可能对不上，所以 Dockerfile 里补丁没打上就让构建失败。
- `legacy-peer-deps` 意味着插件的 peer 依赖都靠本体提供。onebot11 的 peer `react`、`react-dom` 只给浏览器端 WebUI 用，服务端没有用到（实测插件能加载并进入 pending）；登录后的完整功能【未能验证】。

### 11.2 槽位回收【实测】

前提：
1. **LLBot 槽位容器要以 uid 1000 运行**（compose 里写 `user: "1000:1000"`，数据目录事先 `chown 1000:1000`）。实测（Docker 命名卷，真实 Linux 权限）：
   - LLBot 以 root 运行时，文件属主是 root，`auth_token.txt` 权限是 0600。以 uid 1000 运行的进程（note-cue 的 Dockerfile 就是 `USER app`、uid 1000）读不了 token，删除时报 `rm: can't remove '…/auth_token.txt': Permission denied`。
   - LLBot 以 `--user 1000:1000` 运行时，插件正常启用，假 token 校验时原生模块正常加载；uid 1000 的进程可以删掉 `plugin-data` 下的全部文件。
2. 槽位容器不传针对 `default` 的启动参数（`--plugin`、`--ntqq-*` 之类）。实例被删除再重建后，管理器的 `target` 变成 undefined，这些参数直到容器重启前都不会再作用到新的 `default` 上（读源码 `manager/index.ts` 的 `onRemoved` 与 `args`）。派生镜像只有共用参数 `--plugin-dir`，不受影响。

**流程**（不重启容器，只用 LLBot 接口加共享数据目录的文件操作）：

| 步骤 | 操作 | 说明 |
|---|---|---|
| 1 | （可选）`POST /i/default/api/logout` | 让 QQ 端也下线；会不会删会话文件【未能验证】，反正第 3 步会删 |
| 2 | `DELETE /api/manager/instances/default` | 实例在运行时，管理器会先停止它并**等进程退出**，然后删除 `data/instances/default/` 和 `data/state/instances/default.{json,sock}`。必须等进程退出：nt-protocol 把 GUID、设备信息缓存在进程内存里（`loadMachineGuidSync` 的 `cache`、`getMobileDevice` 的 `cache3`），进程不退出就可能把它们写回去 |
| 3 | 删除共享目录里的用户文件（见下表） | note-cue 经共享挂载直接删 |
| 4 | `POST /api/manager/instances` `{"name":"default","autostart":false,"start":true}` | 重建并启动；插件由环境变量自动启用。`autostart` 必须是 false：槽位里的 QQ 只由 note-cue 启动，容器重启后不能自己上线（`CONTRACT-P2.md`「实例只由 note-cue 启动」） |
| 5 | 轮询 `/i/default/api/auth-token/status` 直到 200 | 实测从第 2 步到这里共 0.4 秒 |
| 6 | 写入新用户的 OneBot WS token（§11.3）、按需写 `builtin:proxy` | 回收后插件配置是全新的 |

**必须删除的路径**（相对 LLBot 数据目录 `data/`）：

| 路径 | 内容 |
|---|---|
| `instances/default/`（第 2 步由 `DELETE` 删除） | `plugins.json`（OneBot token、代理地址和口令都是明文）、`settings.json`、`database.db`（插件数据库）、`plugin-data/`（按实例、按 bot 的插件数据，如 `…/bots/ntqq+<uin>/`） |
| `plugin-data/`（下面全部，主要是 `@luckylillia-dev+plugin-nt-protocol/`） | `auth_token.txt`、`machine_guid.bin`（及损坏时留下的 `machine_guid.bin.bad-*`）、`<protocol>_device.json`、`watch_device.json`、`windows-devices/`、`qq-session-<uin>[-<protocol>].json`、`database/<uin>.v3.db*`（消息库）、`packets/`（抓包，调试时才有） |
| `temp/` 下全部 | 收发的图片、语音等临时文件 |
| `logs/llbot-*.log` | 实例日志，含 QQ 号、昵称、消息摘要 |
| `logs/webui_access.log`（建议清空） | 只有调用方 IP 和 URL，没有用户数据，留着也可以 |

**必须保留的路径：**

| 路径 | 原因 |
|---|---|
| `webui_token.txt` | 槽位自己的 WebUI 口令，note-cue 库里也有一份；删了就变成「未设置」，任何能连到这个端口的人都能设置口令 |
| `manager.json` | 管理器配置（网关地址、实例自启设置）；`DELETE` 和 `POST` 会自己维护 |
| `state/` | 管理器自己的锁（`_manager.sock`、`manager.json`）和更新日志缓存，运行中不要动 |
| `plugins/` | a 方案下这里是空的（插件在镜像里）；b 方案下这里是已装插件，删了要重新联网安装 |

**实测**（`ncv-pa`）：先模拟上一个用户留下的数据：提交过一个假 token，并按 nt-protocol 的文件名放入 `machine_guid.bin`（16 字节随机）、`linux_device.json`、`qq-session-10001.json`、`database/10001.v3.db`、`packets/`、`windows-devices/`、实例级 `bots/ntqq+10001/`、`temp/` 里的图片。

回收前：
```
/auth-token/status → hasToken:true, validation:"invalid"
/quick-login-list  → {"ready":true,"LocalLoginInfoList":[{"uin":"10001","nickName":"simulated",…}]}
```
回收后（第 2～5 步合计 0.4 秒）：
```
/auth-token/status → {"applicable":true,"online":false,"hasToken":false,"validation":"idle",…}
/quick-login-list  → {"ready":true,"LocalLoginInfoList":[]}
/plugins           → nt-protocol 1.1.9 active trusted；onebot11 1.2.0 pending trusted
剩余文件：instances/default/{database.db,plugins.json,settings.json}（新建的）、logs/llbot-<新>.log、logs/webui_access.log、manager.json、webui_token.txt
```
- 删除时没有遇到被进程占用而删不掉的文件：实例已经退出，管理器进程只持有 `state/` 下的锁和 WebUI 端口，不会打开 `plugin-data`、`temp` 和 `llbot-*.log`（读源码；实测删除都成功）。在 Linux 上，即使文件还被打开也能删除（unlink），真正的风险是进程用内存缓存把文件写回去，所以一定要在进程退出后再删。
- 「设备文件重新生成且与之前不同」【未能实测】：没有有效 Auth Token 时，扫码接口返回 `500 获取登录二维码失败`，GUID 和设备文件都不会生成。读源码：`machine_guid.bin` 不存在时用 `randomBytes(16)` 新生成，设备信息按新 GUID 派生。另外，Docker 环境下会话文件的加密密钥是 `sha256("luckylillia-session-v1|" + machine_guid)`（`getMachineKey`），换了 GUID 以后，残留的旧会话也解不开了。

### 11.3 单实例槽位里的 `ONEBOT_WS_PORT` / `ONEBOT_WS_TOKEN`【实测】

- 可以直接用：每个槽位各设一组环境变量，`default` 每次启动都会写入（实测 `ncv-pa` 回收重建后，`plugins.json` 里的 port 是 3001，token 等于环境变量）。一个容器一个实例，不存在 §2.2 那种多实例互相覆盖的问题；每个槽位有独立的网络命名空间，端口都用 3001 也不冲突，note-cue 连 `ws://<槽位服务名>:3001`。
- **建议**：环境变量里固定 `ONEBOT_WS_HOST=0.0.0.0` 和 `ONEBOT_WS_PORT=3001`（这两个各槽位一样，同时让 onebot11 自动启用），`ONEBOT_WS_TOKEN` **不设**，token 由 note-cue 在分配槽位时生成，经 `PUT /i/default/api/plugins/<id>/config` 写入。实测（`ncv-pw`，环境变量只有 HOST 和 PORT）：
  ```
  PUT 后            : port 3001, token == 接口写入的值
  实例 restart 后    : port 3001, token == 接口写入的值   （日志：已应用命令行配置（connect[type=ws].host、enable、port）——没有 token）
  docker restart 后  : port 3001, token == 接口写入的值
  ```
  理由：
  - note-cue 不能改容器环境变量。token 放在环境变量里就只能在部署时生成一次，回收槽位也不会换，下一个用户沿用上一个人的 token。
  - token 放进 compose 或 `.env`，等于又多一处明文密钥。
  - 回收时 `DELETE` 会连同 `plugins.json` 一起删掉 token，新用户的 token 是新生成的。
- 注意：回收后、写入 token 之前，WS 配置里 token 为空。WS 要在 QQ 登录后才监听（§2.3），而 note-cue 在让用户提交 Auth Token 之前就会写好 token，所以不会出现无鉴权的窗口。实现上要保证「先写 token，再进入 QQ 接入流程」这个顺序。

### 11.4 每槽位独立 WebUI 口令【实测】

- 全新槽位：`GET /api/manager/instances` → `401`，`x-webui-auth: unset`。
- 用 note-cue 现有代码实测：`LlbotClient(base_url, "default", <内存 store>, WebuiPasswordFile(<槽位数据目录>/webui_token.txt))`，调用 `get_auth_token_status()`。脚本放在仓库外，以 `PYTHONDONTWRITEBYTECODE=1` 运行，没有写仓库。输出：
  ```
  password file exists before: False
  status keys: ['applicable', 'authTokenPageUrl', 'hasToken', 'loginError', 'message', 'online', 'validation']
  store has generated password: True len 32
  file exists after: True file == stored: True
  password status: WebuiPasswordStatus(source=GENERATED, has_stored=True, is_stored_rejected=False, …, locked_minutes=0)
  ```
- 口令文件：LLBot 数据目录根下的 `webui_token.txt`（不在实例目录里，回收时保留），内容是**口令明文**，权限 0644。
- 每个槽位一个口令、一份锁定计数（锁定计数只在该槽位的管理器进程内存里），一个槽位被锁不影响其他槽位。
- 多槽位时，note-cue 需要按槽位分别保存口令和被拒指纹（现在的 `WebuiPasswordStore` 是全局一份），口令文件路径也要按槽位配置，例如 `data/llbot-slots/<n>/webui_token.txt`。

### 11.5 修正后的容量估算【实测 + 估计】

每个用户一个槽位容器，常驻内存就是这个容器的全部（管理器 + 一个实例），不含出口代理边车（见 proxy-slot.md）。

实测（本机 Docker Desktop，aarch64；`docker stats` 不计非活跃的文件缓存，cgroup 的 `memory.current` 计入全部页缓存）：

| 槽位状态 | `docker stats` | cgroup `memory.current` | 其中 anon |
|---|---|---|---|
| 9.0.13 派生镜像，全新，未提交 token | 79–83 MiB | 78–85 MiB | 73–78 MiB |
| 9.0.13 派生镜像，已提交 token（原生模块已加载，未登录） | 106 MiB | 157 MiB | 99 MiB（另有 49 MiB 原生库文件页） |
| 9.1.1 + 插件 1.3.x，已提交 token（未登录） | 154 MiB | 204 MiB | 142 MiB |
| 参考：现有 `note-cue-llbot-1`（9.0.13，单实例，登录状态未确认） | 134 MiB | — | — |

- 原生模块要提交 Auth Token、开始校验时才加载（实测日志 `[Native] 原生模块加载完成 … rssDelta=+28~30MB`），用户实际使用时一定处于这个状态，所以按「已提交 token」估算。
- 原生库从各容器自己的 `/tmp/lucky-lillia-node` 加载，多个容器之间不共享这部分页缓存。

估算表（9.0.13 派生镜像；登录后的数值是估计，未验证）：

| 人数 | 已提交 token、未登录（实测，按 157 MiB/人） | 登录后·中等（估计 200 MiB/人） | 登录后·保守（估计 300 MiB/人） |
|---|---|---|---|
| 10 | 1.5 GiB | 2.0 GiB | 2.9 GiB |
| 20 | 3.1 GiB | 3.9 GiB | 5.9 GiB |
| 30 | 4.6 GiB | 5.9 GiB | 8.8 GiB |
| 50 | 7.7 GiB | 9.8 GiB | 14.6 GiB |

- 和多实例方案比（§6，每实例约 43 MiB，未加载原生模块），每人多出一个管理器（约 44 MiB），加上原生模块的约 30 MiB anon 和 49 MiB 文件页。
- 用 9.1.1 时，每人再多约 50 MiB。
- 不活跃自动停实例（README 第一版可选功能）在槽位方案下可以用 `POST /api/manager/instances/default/stop`：停掉后容器只剩管理器（约 44 MiB，§6 实测）。

### 11.6 核心更新检查【读源码 + 实测】

- 9.0.13 和 9.1.1 的管理器启动 15 秒后都会调用 `CoreUpdater.check`，之后每 6 小时一次（`AUTO_CHECK_DELAY = 15_000`、`AUTO_CHECK_INTERVAL = 6h`）。它会：
  - 访问 npm 源查 `@luckylillia-dev/luckylillia` 的版本（主源 `registry.npmjs.org`，再试各镜像）；
  - 发现新版本后，经 GitHub 镜像（`gh-proxy.com`、`ghfast.top`、`eo.gh-proxy.cn`）预取更新日志，最后直连 `github.com`。
- 这些请求走默认实例的 `builtin:market` 源设置和 `builtin:proxy`。
- **没有关闭它的环境变量、启动参数或配置项**（读源码 `scheduleAutoCheck` 与 `manager/index.ts`：无条件调用）。
- 可行办法：
  1. **派生镜像里打补丁（已采用）**：`sed` 把 `stopAutoCheck = scheduleAutoCheck(updater, { log });` 换成 `stopAutoCheck = void 0;`，构建时 grep 校验补丁已生效。实测：未打补丁的 9.0.13 启动约 26 秒后打出 `发现新版本 v9.1.1…`，并依次访问三个 GitHub 镜像和 github.com（§3.4 的日志）；打了补丁的镜像启动 25 秒以上，日志里没有任何「更新」或「新版本」字样。WebUI 里手动点「检查更新」（`/api/core-update/check`）仍然可以用，只在调用时联网。
  2. 只改配置做不到：`builtin:market` 的 `githubMirrors` 清空后仍然会直连 GitHub，改 `registry`/`mirrors` 又会影响插件市场；在网络层封出站也不行，槽位还要访问 QQ 和 Auth Token 服务。

### 11.7 仍未能验证的项

| 项 | 原因 |
|---|---|
| 设备文件、GUID 在回收后重新生成且与之前不同 | 要有效的 Auth Token 才会生成；只验证了旧文件被删干净，以及源码里的生成逻辑 |
| `logout` 是否删除 `qq-session-<uin>.json` | 需要登录；回收流程不依赖它 |
| 登录后单个槽位的内存 | 需要登录真实 QQ |
| onebot11 以 `legacy-peer-deps` 安装、登录后的完整功能（收发消息、WS 推送） | 需要登录；只验证了插件能加载并进入 pending |
| 9.1.1 派生镜像（插件 1.3.x 预装）能否正常工作 | 本次只实测了 9.0.13 派生；9.1.1 的补丁行和存储路径已读源码确认 |
| 在访问不了 GitHub 与 Docker Hub 的服务器上构建 | 本机能访问外网；构建步骤只用到锁文件里的 `npm.cnb.cool`、`registry.npmmirror.com` 和 `LLBOT_IMAGE` 指定的地址，但没有在受限网络里实际跑过 |
| x64 服务器上装的原生包是 `linux-x64-musl` | 本机是 arm64；按 npm 的 `os/cpu/libc` 选择规则推断 |
| 9.1.1 在访问不了插件源时的表现 | 没有搭断网环境；按源码推断会崩溃重启 |

本节实验结束后，删除了容器 `ncv-pa/pb/up/up2/pw/perm/lockgen/src-*`、卷 `ncv-vol-root`、`ncv-vol-u1000`、镜像 `ncv-llbot-slot:test` 和本次拉取的 `linyuchen/llbot:9.1.1`，以及全部临时目录；没有动本机已有的容器、卷和仓库的 `data/`。
