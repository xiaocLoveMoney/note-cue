# 代理槽位（出口代理第三层）原型与实测

> 状态：原型，已在本机 Docker（Docker Desktop 29.7.2，linux/arm64）上实测，2026-12-21。
> 代码：`deploy/proxy-slot/`（边车镜像、示例 compose、验证脚本）。
> 背景：README「出口代理能管到哪些流量」一节。QQ 协议连接是裸 TCP，不认 `HTTP_PROXY`，只能在容器网络层强制转发。

## 1. 结论

- **可行**。边车 + `network_mode: service:<边车>` 能把 LLBot 容器的全部出站 TCP 强制送进 SOCKS5 / HTTP 代理，应用容器不加任何权限。
- **每个用户一个槽位、结构一致**（2026-12-21 协调方变更）：边车配置文件有三种状态，加 / 去代理只改文件，不换容器、不重启 LLBot、不用重新登录 QQ：
  - `mode=direct`：显式直连；
  - `mode=proxy` + `proxy=<URL>`：全部出站 TCP 强制走代理，代理不通就断网；
  - 其余一切情况（没有文件、内容非法、`mode` 缺失或未知、代理地址解析不了）：断网。直连只能显式写出，不是缺省也不是出错回落。
- **工具**：Debian trixie 的 `redsocks`（0.5-2）+ `iptables`，全部来自发行版软件源，构建时不访问 GitHub。
- **HTTP 代理能否连非 443 端口取决于代理自己的 CONNECT 端口白名单**，不取决于边车。tinyproxy 发行包默认、squid 默认都只允许 443（详见 §5.3）。QQ 连接要用非 443 端口时，HTTP 代理大概率不可用，应要求 SOCKS5。
- **验证脚本 `deploy/proxy-slot/verify.sh` 最后一次运行（2026-12-22）：218 项断言全部通过，0 失败**。开发过程中暴露并已修正的问题见 §5.9。
- **内存**：边车约 4.5–8.7 MiB；空闲 LLBot（不装插件、不登录）约 78–83 MiB。

## 2. 网络结构

```
            同一个网络命名空间（边车创建，LLBot 加入）
 ┌───────────────────────────────────────────────────────────┐
 │  slotN-llbot（LLBot，cap_drop NET_RAW，无额外权限）          │
 │      │ 出站 TCP                                               │
 │      ▼ iptables nat OUTPUT：REDIRECT → 127.0.0.1:12345        │
 │  slotN-egress（边车，NET_ADMIN）                              │
 │      redsocks（uid 61080）──► 只放行到「当前代理 IP:端口」      │
 │  filter OUTPUT：其余出站一律 REJECT，策略 DROP 兜底             │
 └──────────────┬────────────────────────────────────────────┘
                │ eth0（compose 网络）
   入站：note-cue ──► slotN-egress（别名 slotN-llbot）:3080 / :3001
   出站：mode=proxy 时只有到代理的连接；mode=direct 时照常直连
```

- 应用容器写 `network_mode: service:slotN-egress`，只有边车 `cap_add: [NET_ADMIN]`。LLBot 反而 `cap_drop: [NET_RAW]`（见 §6 绕过分析）。
- 端口与 DNS 名字都属于边车：别的容器访问 `slotN-egress:3080`，示例 compose 给边车加了网络别名 `slotN-llbot`，实测别的容器用 `slot1-llbot:3080` 能访问到 LLBot WebUI。需要映射宿主端口时 `ports:` 也写在边车上。
- 启动顺序：LLBot `depends_on: {slotN-egress: {condition: service_healthy, restart: true}}`。边车的健康检查只表示「防火墙已装好」，不表示代理可用，所以 LLBot 发出第一个包之前出站已经被收紧，代理不可用时 LLBot 照样能起来（WebUI 可访问）。

### 2.1 防火墙规则（IPv4，IPv6 同构但没有中继那一段）

filter `OUTPUT`（策略 DROP，第一条跳 `PSLOT_OUT`）：

1. `-o lo` 放行；`-m addrtype --dst-type LOCAL` 放行（被 REDIRECT 到本机中继的包在 filter 里出接口仍是 eth0，按目的地址类型放行；发往本机地址的包不会离开本机）。
2. 跳 `PSLOT_DIRECT`：`mode=direct` 时这条链里先逐条拒绝到受限网段（`blocked-networks.txt`：内网、其他容器、云元数据等）的 NEW 连接，再是「NEW 连接打 conntrack 标记 0x100 + ACCEPT」，其他模式为空。别的容器连进来的回包不是 NEW，不受影响。
3. 带 0x100 标记的连接拒绝（TCP 用 `tcp-reset`）：**离开 direct 后，直连期间建立的连接在下一个出站包时被 RST**，不会继续直连。
4. `ESTABLISHED,RELATED` 放行（入站连接的回包、中继到代理的已建立连接）。
5. 中继 uid 61080 跳 `PSLOT_RELAY`：只有一条「TCP 到当前代理 IP:端口 ACCEPT」，没有代理时为空。
6. 其余 TCP `REJECT --reject-with tcp-reset`，其余一切 `REJECT`。

nat `OUTPUT`（追加在 Docker 的 `DOCKER_OUTPUT` 之后，不影响内置 DNS 的 DNAT）跳 `PSLOT_NAT`：发往本机地址与中继自己的连接 RETURN；跳 `PSLOT_NAT_DIRECT`（direct 时里面是 ACCEPT，即不做 NAT）；其余 TCP `REDIRECT --to-ports 12345`。

- 后端选择：看 Docker 在该命名空间里给内置 DNS 写的规则在哪个后端（`iptables-legacy-save` 里有 `DOCKER_OUTPUT` 就用 legacy，否则用 nft）。本机实测是 nft。
- 不在 proxy 模式时 redsocks 不运行，被 REDIRECT 的连接打到没人监听的本机端口，应用立即得到 `ECONNREFUSED`，没有包离开 eth0。
- 撤直连规则失败时（理论上不应发生）脚本把所有非 lo 网卡关掉，宁可连入站一起断也不放行。

## 3. 槽位目录与配置文件

一个槽位一个目录，挂进边车的 `/proxy-slot`。示例 compose 用 `${PROXY_SLOT_DATA_DIR:-../../data/proxy-slots}/slotN`，即仓库的 `data/proxy-slots/slotN/`；note-cue 已经把 `./data` 挂在 `/app/data`，所以在 note-cue 里就是 `/app/data/proxy-slots/slotN/`，**app 服务的 compose 不用改**。

| 文件 | 谁写 | 权限 | 内容 |
|---|---|---|---|
| `egress.conf` | note-cue | `0600`，属主 note-cue（uid 1000） | 出站模式与代理地址，含代理口令 |
| `status.json` | 边车（root） | `0644` | 当前状态，不含口令 |

目录建议属主 uid 1000、`0700`。边车以 root 运行，去掉全部能力后只加回 `NET_ADMIN`、`DAC_OVERRIDE`、`SETUID`、`SETGID`、`KILL`，另加 `no-new-privileges`（2026-12-22 用这组权限跑过 `verify.sh`：223 passed，0 failed），能读 `0600` 的配置、能在该目录写 `status.json`。部署时要预先建好目录并 `chown 1000`：Docker 自动创建的绑定目录属于 root，note-cue 写不进去。

### 3.1 `egress.conf` 完整格式

- UTF-8 文本，最大 4096 字节；按行解析，忽略空行、以 `#` 开头的注释行、每行首尾空白（含 `\r`）。除换行、回车、制表符外出现任何控制字符即判为非法。
- 每个非注释行必须是 `key=value`，按第一个 `=` 拆分，`=` 两侧允许空白。
- 只认三个键，各最多出现一次：
  - `mode`：必填，取值**严格**为 `direct` 或 `proxy`（区分大小写）。
  - `proxy`：`mode=proxy` 时必填；`mode=direct` 时**不得出现**（出现即非法，避免歧义）。
  - `allow_private`：可选，值只能是 `1`，且只能与 `mode=proxy` 一起出现；其他值、重复、与 `mode=direct` 同时出现都判为非法。带上它才放行受限网段里的代理地址（见本节末尾「受限网段」）。note-cue **只给 owner 写这个键**。
- 出现未知键、重复键、缺 `mode`、未知 `mode` 等任何不符合上面规则的内容，整个文件判为非法，出站全部断开。

`proxy` 的值是代理 URL：

```
<scheme>://[<user>:<password>@]<host>:<port>[/]
```

- `scheme`：`http`（HTTP CONNECT）、`socks5`、`socks5h`。`https`（到代理的 TLS）、`socks4` 等都判为非法。`socks5h` 与 `socks5` 行为相同（见 §5.6）。
- `user`、`password`：按 RFC 3986 百分号编码（除 `A-Za-z0-9._~-` 外都编码，包括 `@ : / % " \` 和空格）；两者都必须非空；解码后各不超过 255 字节，不得含控制字符，不允许 `%00`，原样（未编码）的反斜杠也判为非法。
- `host`：主机名或 IPv4 地址，字符集 `A-Za-z0-9.-`，最长 253；**不支持 IPv6 地址**（redsocks 只支持 IPv4）。主机名由边车经 Docker 内置 DNS 解析，每个探测周期重新解析并检查一次，变化后自动重建中继；中继只用 IPv4。
- `port`：必填，1–65535。
- 不允许路径（末尾单个 `/` 除外）、查询串、片段。

示例（`<…>` 是占位符）：

```
# 直连
mode=direct
```

```
# SOCKS5 带账号口令
mode=proxy
proxy=socks5://<百分号编码后的用户名>:<百分号编码后的口令>@203.0.113.10:1080
```

```
# HTTP 代理（只有代理允许 CONNECT 到目标端口时才可用，见 §5.3）
mode=proxy
proxy=http://<用户名>:<口令>@proxy.example.com:8080
```

```
# owner 的内网代理
mode=proxy
proxy=socks5://192.168.1.10:1080
allow_private=1
```

**受限网段**（防 DNS 重绑定：用户保存代理时域名指向公网，之后改指内网）：

- 边车每次解析代理主机，都检查得到的**全部**地址（A 与 AAAA，直接写 IP 的也查）。任何一个落在受限网段，而配置里没有 `allow_private=1`，就断网，状态为 `proxy_address_blocked`。
- 网段清单是 `deploy/proxy-slot/blocked-networks.txt`，与 note-cue 的 `EgressPolicy`（`is_blocked_ip`）口径一致：本网络、回环、链路本地与云元数据、RFC 1918 私网、CGNAT、基准测试、文档示例、组播、保留段；IPv6 只放行全球单播 `2000::/3` 中的非特殊用途部分，所以回环、链路本地、唯一本地、IPv4 映射、NAT64 都受限。`tests/test_proxy_slot_blocklist.py` 比对两边；边车只在 Teredo 所在的 `2001::/23`、6to4、站点本地、`192.0.0.9`、`192.0.0.10` 这几个特殊用途段上更严。
- 检查与连接之间结果不会再变：`resolve-proxy-host.pl` 解析一次、检查、返回一个 IPv4，防火墙放行、redsocks 上游和探测都只用这个 IP。
- 运行中域名改指受限地址时，下一个探测周期（默认 30 秒）内断网，经旧地址的连接一并关闭；在那之前中继仍连原来检查过的 IP，不会连到新地址。域名改回公网地址后自动恢复。
- 解析脚本用 Debian 基础镜像自带的 `perl-base`，没有新增依赖；脚本出错时按解析失败处理，断网。

写入方式：**在同一目录写临时文件再 `rename` 覆盖**（原子替换），文件权限 `0600`。边车每 2 秒检查一次文件摘要，所以不会读到半截文件；直接覆盖写也许大多数时候没事，但不保证。

### 3.2 `status.json`

```json
{"state":"active","mode":"proxy","detail":"","proxy":"socks5://203.0.113.10:1080","config_sha256":"<64 位十六进制>","since":1797858272,"checked_at":1797858276}
```

| 字段 | 含义 |
|---|---|
| `state` | 见下表 |
| `mode` | 当前**生效**的模式：`direct` / `proxy` / `none`（断网） |
| `detail` | 非正常状态的原因（固定英文短语，不含用户输入与口令） |
| `proxy` | `scheme://host:port`，不含账号口令；没有合法的代理配置时（`direct`、`no_config`、`invalid_config`、`firewall_error`）为空，`proxy_unresolvable` 与 `proxy_address_blocked` 仍给出所配地址 |
| `config_sha256` | 边车最近一次读到的 `egress.conf` 原始字节的 SHA-256；没有文件时为空 |
| `since` | 进入当前状态的时间（Unix 秒） |
| `checked_at` | 边车最近一次写状态的时间（Unix 秒）。**所有状态下都定期刷新**，包括断网的 `no_config`、`invalid_config`、`proxy_unresolvable`、`proxy_address_blocked`、`firewall_error` |

`checked_at` 只表示边车进程还在运行，不表示代理可用。状态没变化时，边车也每 `PROXY_SLOT_STATUS_REFRESH_SECONDS`（默认 10）秒原样重写一次文件，只更新 `checked_at`；一次探测或域名解析较慢时会晚几秒。所以超过 60 秒没更新（note-cue 的 `SIDECAR_STALE_SECONDS`），就可以判定边车停了。

| `state` | `mode` | 出站 |
|---|---|---|
| `starting` | none | 断（防火墙已装好，还没读配置；只在启动瞬间出现） |
| `direct` | direct | 直连放行（TCP、UDP、IPv6 都放行） |
| `active` | proxy | TCP 全部经代理；探测确认代理可连、口令被接受 |
| `proxy_unreachable` | proxy | 连不上代理：TCP 连接失败或挂起直到超时，不回落直连 |
| `proxy_auth_failed` | proxy | 代理拒绝口令（或要求口令而配置里没有）：连接被代理拒绝 |
| `proxy_protocol_error` | proxy | 对端不像所配协议的代理 |
| `relay_error` | proxy | redsocks 起不来：断 |
| `no_config` | none | 断 |
| `invalid_config` | none | 断，`detail` 说明哪里不合法 |
| `proxy_unresolvable` | none | 代理主机名解析不了，或没有 IPv4 地址：断（中继不启动） |
| `proxy_address_blocked` | none | 代理主机解析到受限网段，且没有 `allow_private=1`：断（中继不启动，也不探测） |
| `firewall_error` | none | 防火墙装不上：边车保持不健康，LLBot 不会被启动 |

探测（每 30 秒一次，配置变化后立即一次）：以中继 uid 连代理。SOCKS5 发「方法协商 + RFC 1929 用户名口令」，看是否回 `05 02 01 00`（或无认证时 `05 00`）；HTTP 发一个指向保留域名 `proxy-slot-probe.invalid` 的 `GET`（带 `Proxy-Authorization`），回 `407` 判为口令失败，其他 HTTP 响应判为可用。探测不会让代理连到任何真实目标。**探测通过不代表代理允许 CONNECT 到 QQ 用的端口**（HTTP 代理尤其如此）。

## 4. 生效与失败行为

- **生效时间**：边车每 `PROXY_SLOT_POLL_SECONDS`（默认 2）秒比较文件摘要；变化后切换防火墙、重启 redsocks（约 1 秒）、立即探测一次。按设计，写文件后最多一个轮询周期加约 1 秒 `status.json` 就反映新状态（没有单独计时；verify.sh 的等待上限 25 秒，所有切换都在上限内完成）。
- **切换时的旧连接**（全部实测）：
  - 代理 A → 代理 B：redsocks 重启，经 A 的旧连接被关闭，新连接走 B。
  - 代理 → 直连：经代理的旧连接被关闭，新连接直连。
  - 直连 → 代理 / 直连 → 断网：直连期间建立的长连接在下一个出站包时收到 RST（实测 `ECONNRESET`），新连接走代理或被拒绝。
  - 以上都**不重启应用容器**（脚本比对了容器 `StartedAt`）。LLBot / QQ 协议插件要靠自己的重连逻辑恢复；重连后是否需要重新扫码未验证（不登录真实 QQ 号）。
- **切换顺序**：任何从 direct 离开的切换都先撤直连规则、再动中继，过程中不会出现「既不走代理又放行」的瞬间。
- **代理不可用时**应用看到的现象：连接先被本机 redsocks 接受（三次握手在本机完成），随后被关闭（口令错、代理拒绝）或挂起到超时（代理 IP 不通）。实测：口令错 → 连上后立即关闭无数据；代理容器停掉（按 IP 配置）→ 应用 4 秒超时；按容器名配置时停掉容器 → 名字解析不了 → 断网状态，`ECONNREFUSED`。
- **边车进程**从不主动退出（出错时保持在断网状态），避免重启策略重建网络命名空间。

## 5. 实测结果

测试环境由 `verify.sh` 自动搭建，全部本机临时容器（`ncx-ps-` 前缀）：IPv4 + IPv6（ULA）双栈 bridge 网络；目标服务 socat 在 443 / 14000 / 15000（TCP）与 5353（UDP）监听并回显对端地址；测试代理为 gost 3.2.5（SOCKS5，一个带账号口令、一个不带）和 tinyproxy 1.11.3（HTTP，带 Basic 口令，一个与发行包默认一样只允许 CONNECT 443/563、一个不限端口）；应用容器就是 LLBot 9.0.13 镜像（`--entrypoint /startup.sh`，不装插件、不登录），用镜像自带的 node 发连接。口令运行时随机生成，SOCKS 口令故意带 `@ : / " \ %` 和空格。

最后一次运行（2026-12-22）：**218 passed，0 failed**。其中 73 项是为受限网段新增的（见 §5.10）；12 项是为 `checked_at` 新增的：各状态下都持续刷新、边车停掉后不再刷新、没有 `NET_ADMIN` 时保持不健康；§5.8 的内存数字仍是 2026-12-21 那次运行的。逐项：

### 5.1 SOCKS5

| 断言 | 结果 |
|---|---|
| 带账号口令（含特殊字符）→ `active`，`config_sha256` 与写入的文件一致 | 通过 |
| 应用 → 目标 443：目标看到的对端是 SOCKS 代理的 IP | 通过 |
| 应用 → 目标 14000（非 80/443）：对端是代理 IP | 通过 |
| 代理一侧日志里有到 `目标:14000` 的连接 | 通过 |
| 按主机名连目标（应用先经 Docker DNS 解析）：同样经代理 | 通过 |
| 口令错 → `proxy_auth_failed`，应用连接失败 | 通过 |
| 无认证 SOCKS5 + `socks5h://` 写法 | 通过 |

### 5.2 HTTP CONNECT

| 断言 | 结果 |
|---|---|
| Basic 口令 → `active` | 通过 |
| ConnectPort 443/563 的代理：应用 → 目标 443 经代理 | 通过 |
| 同一代理：应用 → 目标 14000 **被代理拒绝**（tinyproxy 日志 `Refused CONNECT method on port 14000`），应用连接失败、不回落直连 | 通过（符合预期） |
| 不限端口的代理：应用 → 目标 14000、443 都经代理 | 通过 |
| 口令错 → `proxy_auth_failed`，连接失败 | 通过 |

redsocks 的 http-connect 第一次发 CONNECT 不带口令，收到 407 后带 `Proxy-Authorization` 重连，之后同一实例直接带口令。所以代理的 407 响应必须带 `Proxy-Authenticate` 头（tinyproxy 带）。排查时观察到 gost 的 HTTP 代理与 redsocks 组合认证失败（gost 日志 `authentication failed`），未深究，生产上遇到同类代理要单独测。

### 5.3 HTTP 代理对非 443 端口的 CONNECT

**取决于代理服务器自己的配置，与边车无关。** 边车把任意端口都按 `CONNECT host:port` 发给代理，代理放不放行是它的 ACL：

- tinyproxy：`ConnectPort` 指令；文档原文「If no `ConnectPort` line is found, then all ports are allowed」；发行包自带配置写了 `ConnectPort 443` 和 `ConnectPort 563`，即默认只允许这两个端口（本次实测 strict 一组就是这个配置）。
- squid：Alpine 的 squid 7.6 默认配置有 `acl SSL_ports port 443` 与 `http_access deny CONNECT !SSL_ports`，默认只允许 CONNECT 443。
- 商业 / 机场类 HTTP 代理各家不同，多数也只放 443。

所以 README 里的判断成立：QQ 连接要用非 443 端口时，HTTP 代理只能标注为「仅覆盖 note-cue 自己的请求」（或要求用户确认其代理允许对应端口），QQ 连接要求 SOCKS5。QQ 实际用哪些端口本次没有核实（不登录真实 QQ），第二期要抓一次真实登录的目的端口再定。

### 5.4 断网（fail closed）与「没有直连包」的证明

每种失败状态下都把 TCP 443、TCP 14000、UDP 5353、IPv6 TCP 14000 各试一次：

| 场景 | 状态 | TCP 443 / 14000 | UDP | IPv6 |
|---|---|---|---|---|
| 代理按容器名配置、容器停掉 | `proxy_unresolvable` | ECONNREFUSED | EPERM | ECONNREFUSED |
| 代理按 IP 配置、容器停掉 | `proxy_unreachable` | 4 秒超时 | EPERM | ECONNREFUSED |
| 配置文件删除 | `no_config` | ECONNREFUSED | EPERM | ECONNREFUSED |
| 配置写错 | `invalid_config` | ECONNREFUSED | EPERM | ECONNREFUSED |
| 代理主机名不存在 | `proxy_unresolvable` | ECONNREFUSED | EPERM | ECONNREFUSED |
| 代理恢复 | `active` | 重新经代理 | — | — |

证明方法（三路互相印证）：

1. **边车一侧抓包**：一个抓包容器加入同一网络命名空间，在 eth0 上用 `tcpdump -Q out` 记录全部出方向的包。从启动到进入 direct 之前的整段（含上表全部场景）共 259 个出站包，**259 个都发往测试代理**，发往其他地址的为 0（入站连接的回包按源端口 3080 / 3001 排除）。
2. **目标一侧抓包**：目标容器 `tcpdump -p`（非混杂）记录收到的包，来源是槽位 IP、目的是目标的包为 **0**。
3. **iptables 计数**：IPv4 的 TCP 根本到不了 REJECT（全被 REDIRECT 到本机），IPv4 REJECT 计数 5 个包都是 UDP；ip6tables REJECT 计数 TCP 5、其他 13（IPv6 TCP 尝试与 ICMPv6 等）。

### 5.5 直连模式与三态切换（协调方新增）

| 断言 | 结果 |
|---|---|
| `mode=direct` → `state=direct`；应用 → 目标 14000 / 443，目标看到的对端是槽位自己的 IP | 通过 |
| direct 下 UDP 可发出 | 通过（`SENT`） |
| 代理 → 直连：不重启应用；经代理的旧长连接被关闭 | 通过 |
| 直连 → 代理：不重启应用；新连接经代理；直连期间的旧长连接被 RST（`ECONNRESET`）；切换后的窗口内抓包只有发往代理的包，目标没收到槽位的包 | 通过 |
| **配置损坏不会落到直连**：每个用例都先进入 `direct`，再原子替换成坏内容，断言状态变为断网、应用连接失败、窗口内边车 eth0 无出站包、目标没收到槽位的包 | 16 个用例全部通过 |
| direct → 删除配置文件：`no_config`，TCP / UDP / IPv6 全部失败，无出站包 | 通过 |

损坏用例：`mode=direkt`、`mode=DIRECT`、`mode=`、`mode=direct` 与 `mode=proxy` 并存、`mode=direct` 带 `proxy=`、`mode=direct` 带未知键、`mode direct`（无等号）、只有 `proxy=` 没有 `mode`、旧格式单行 URL、`mode=proxy` 缺 `proxy`、`https://` 代理、缺端口、`socks4://`、只有用户名没有口令、空文件、64 字节随机二进制；另加「代理主机名解析不了」。

### 5.6 DNS

- 应用的 `/etc/resolv.conf` 是 Docker 内置 DNS `127.0.0.11`，走 lo，不受出站规则影响；断网状态下名字照样能解析（实测）。
- 内置 DNS 由 dockerd 在**宿主机网络命名空间**向宿主机的上游 DNS 转发（本机 resolv.conf 注释为 `ExtServers: [host(192.168.65.7)]`；边车 eth0 抓包里也没有任何 DNS 包）。
- 所以：**DNS 查询不经代理**，查询的域名会被服务器所用的 DNS 解析商看到，出口是服务器 IP。QQ 服务器看到的连接来源仍是代理 IP（DNS 不泄露给 QQ），但「服务器在解析 QQ 域名」这件事对 DNS 解析商可见。
- 透明重定向只拿得到目标 IP，`socks5h` 的「由代理解析域名」语义无法保留，`socks5h://` 与 `socks5://` 等价。按地域返回不同 IP 的域名，解析结果按服务器所在地而不是代理所在地。
- 代理主机名由边车经同一个内置 DNS 解析。

### 5.7 入站

| 断言 | 结果 |
|---|---|
| 别的容器经边车名访问 LLBot WebUI `:3080`（HTTP 200） | 通过 |
| 别的容器访问应用 `:3001`（测试里用 node 小服务占住 3001 模拟 OneBot WS） | 通过 |
| 宿主机 `127.0.0.1:<随机 20000+ 端口>` → 边车映射 → WebUI / 3001 | 通过 |
| 断网状态下入站照常 | 通过 |
| 示例 compose：别的容器用别名 `slot1-llbot:3080` 访问 WebUI（HTTP 200） | 通过 |

### 5.8 资源

| 项 | 实测 |
|---|---|
| 边车内存（`docker stats`，代理 active、空闲） | 4.5 MiB（另一次 8.7 MiB；Alpine 版本 3.3 MiB，但 Alpine 版不可用，见 §5.9） |
| 空闲 LLBot（不装插件、不登录，`docker stats`） | 78–83 MiB（三次运行） |
| 参考：本机现有、已登录并装好插件的 `note-cue-llbot-1` | 133.5 MiB（只读查看一次） |
| 边车镜像 | 34.4 MB（Debian trixie-slim + redsocks + iptables + netcat-openbsd + iproute2） |

### 5.9 开发中暴露并已修正的问题

- **Alpine 的 redsocks 不能用于 HTTP 代理**：Alpine 3.23 的 `redsocks 0.5-r3`（musl）在 http-connect 模式下收到代理的 `HTTP/1.0 200 Connection established` 后不开始转发，连接挂起到超时；同样的配置和代理，Debian trixie 的 `redsocks 0.5-2+b5` 正常（抓包确认代理已回 200）。SOCKS5 两边都正常。因此边车从 Alpine 改为 Debian。
- 被 REDIRECT 的包在 filter 链里出接口仍是 eth0，只放行 `-o lo` 会把它们拒掉；改为按目的地址类型 `LOCAL` 放行。
- `redsocks -p pidfile` 在降权后写 pidfile 失败导致退出；改为脚本自己记录进程号。
- 验证脚本自身的两处问题（不是边车的问题）：目标用双栈监听时对端地址显示成 v4-mapped 形式；目标侧 tcpdump 默认混杂模式，代理容器重启换 MAC 后网桥泛洪，抓到了发往代理的帧。已改为分开监听、`tcpdump -p` 且只统计目的是目标本身的包。

### 5.10 受限网段与 DNS 重绑定

用改写边车 `/etc/hosts` 的办法模拟域名改解析（与 DNS 走同一个 `getaddrinfo`，但没有用真实 DNS 记录测）；「公网代理」放在网段为 11.77.0.0/24 的 `--internal` 网络里，不接外网。抓包覆盖全部网卡。

| 断言 | 结果 |
|---|---|
| 解析到 `127.0.0.1`、`169.254.169.254`、`10.1.2.3`、`172.16.5.4`、`192.168.7.8`、`100.64.0.9`、`fd00::1234`、`::ffff:10.1.2.3`：`proxy_address_blocked`，应用连接失败，窗口内出站包为 0，从切换前算起没有发往该地址的包 | 通过 |
| 公网地址与受限地址（IPv4 或 IPv6）同时出现：断网 | 通过 |
| 直接写私网 IP、写 `0x7f.1`：断网 | 通过 |
| 同一个私网代理带 `allow_private=1`：`active`，应用经它出站 | 通过 |
| `allow_private` 为 `0`、`true`、空、重复，或与 `mode=direct` 同时出现：`invalid_config`，断网 | 通过 |
| 先解析到公网（`active`），配置不变、改指 `10.1.2.3`：一个检查周期内断网，旧长连接关闭，没有发往 `10.1.2.3` 的包；改回公网后恢复 `active` | 通过 |

## 6. 已知限制与绕过分析

- **UDP**：proxy 与断网状态下全部拒绝（应用 `send` 得到 `EPERM`），不经 SOCKS5 UDP ASSOCIATE 转发。QQ NT 协议插件用 `node:net`（TCP），目前不受影响；以后若用到 UDP（例如音视频）在 proxy 模式下不可用。direct 模式下 UDP 放行。
- **IPv6**：proxy 与断网状态下全部拒绝（实测双栈网络上 IPv6 TCP 被拒，应用会回落 IPv4）；代理地址本身不能是 IPv6。direct 模式下放行。
- **直连模式不能主动连受限网段**：服务器上如有 fake-IP 模式（`198.18.0.0/15`）的透明代理，直连的槽位会连不上外网。不带边车的槽位（0 号，或 `--no-egress`）没有这层拦截。
- **宿主机或 dockerd 重启**：重启策略不等健康检查，LLBot 可能先于防火墙起来。槽位实例的 `autostart` 是关的，此时只有 LLBot 管理器在运行，QQ 要等 note-cue 确认边车状态正常后才启动。
- **ICMP**：proxy 与断网状态下拒绝（ping 不通）。
- **DNS 不经代理**：见 §5.6。
- **边车重启会让应用断网**：边车容器重启（崩溃后被重启策略拉起、`docker restart`）后网络命名空间重建，已在运行的应用容器留在旧命名空间里，只剩 `lo`（实测 `ENETUNREACH`，入站也断）。这是断网方向，不会泄露，但 LLBot 不可用，必须重启 LLBot 容器才恢复（实测重启后正常）。`depends_on.restart: true` 只覆盖经 compose 操作的重启。缓解：边车脚本从不主动退出；部署侧需要一个看门狗（宿主机 cron / systemd timer：边车 `StartedAt` 晚于 LLBot 时重启 LLBot），note-cue 本身不挂 Docker socket，做不了这件事。
- **中继 uid 的「绕过」只能到代理**：应用容器里的 root 进程可以 `setuid(61080)` 冒充中继，但防火墙对这个 uid 只放行「到当前代理 IP:端口」，冒充后也只能连到代理本身，没有直连能力。
- **AF_PACKET 原始套接字能绕过 iptables**：有 `CAP_NET_RAW` 的进程可以在 eth0 上直接发链路层帧，不经过 netfilter。示例 compose 给 LLBot `cap_drop: [NET_RAW]`；实测 LLBot 在去掉 NET_RAW 后正常启动、WebUI 正常。
- **探测只验证到代理这一跳**：`active` 只说明代理可连且接受口令，不说明代理允许去 QQ 的端口、也不说明代理出得了网。
- **HTTP 代理口令只支持 Basic / Digest**（redsocks 的实现），且要求代理的 407 带 `Proxy-Authenticate`。到代理的 TLS（`https://` 代理）不支持。
- **redsocks 上游已多年未发版**（0.5 发布于 2016 年），只靠发行版维护。
- **按地址类型放行 `LOCAL`**：发往容器自身任一地址的连接直接放行（不会离开本机）。

## 7. 选型

| 候选 | 是否在发行版里 | 问题 |
|---|---|---|
| **redsocks + iptables（选用，Debian）** | Debian trixie `redsocks 0.5-2+b5`；Alpine `0.5-r3` | Alpine 版 http-connect 实测不可用（§5.9），故用 Debian；IPv4 only；上游不活跃；内存极小，不需要 `/dev/net/tun` |
| tun2socks（xjasonlyu/tun2socks） | Alpine 3.23、Debian trixie 都没有（`apk search` / `apt-cache policy` 均无） | 只能从 GitHub 下载二进制，违反构建约束；还需要把 `/dev/net/tun` 交给边车 |
| badvpn-tun2socks | Alpine、Debian trixie 都没有 | 同上 |
| sing-box | Alpine community 有 1.12.12；Debian 没有 | 可做（tun 或 redirect 入站 + http/socks 出站），但是 Go 程序、JSON 配置，内存明显大于 redsocks；本次**未实测** |
| gost 3.x | Alpine community 有 3.2.5；Debian 没有 | 有透明代理（red）模式，维护活跃；本次只用作测试代理，**未实测**作边车；Go 程序内存大于 redsocks |
| ipt2socks / redsocks2 | 都没有 | 只能源码构建或下载 |

选 Debian redsocks 的理由：发行版直接装、构建只访问 Debian 源（国内有镜像）、不需要 tun 设备、内存几 MiB、与 note-cue 应用镜像同属 trixie-slim。若以后要 UDP 或 IPv6 走代理，再评估 sing-box（Alpine 包）。

## 8. note-cue 侧要做什么（第二期）

1. **部署**：compose 用 `include:` 引入槽位定义（或照示例写进根 compose），每个用户一个槽位，所有槽位结构一致；部署脚本预建 `data/proxy-slots/slotN/` 与 `data/llbot-slots/slotN/`，`proxy-slots` 下目录 `chown 1000`、`chmod 0700`；构建边车时传 `APT_MIRROR`。
2. **写配置**：用户设置出口时，note-cue 写 `/app/data/proxy-slots/slotN/egress.conf`：
   - 未配代理的用户：`mode=direct`（要显式写，不写就是断网）；
   - 配了代理：`mode=proxy` + `proxy=<URL>`，用户名口令做百分号编码；
   - 同目录临时文件 + `os.replace`，权限 `0600`。
   写之前先用 httpx 按同一代理做一次连通（note-cue 第一层出口代理本来就要用这个代理），口令错误在页面上直接提示。
3. **判断就绪**：轮询 `status.json`（建议每秒一次，超时 15 秒）：`config_sha256` 等于自己刚写入内容的 SHA-256，且 `state` 为 `direct`（写的是 direct）或 `active`（写的是 proxy）才算就绪。`proxy_auth_failed` / `proxy_unreachable` / `proxy_protocol_error` / `invalid_config` 等直接把 `detail` 转成页面提示。`config_sha256` 不等说明边车还没读到新文件（或边车没在运行）。
4. **运行中**：定期读 `status.json` 展示出口状态；`checked_at` 在任何状态下都会刷新（§3.2），长时间不更新说明边车不在运行。LLBot 不可达而边车 `checked_at` 正常时，可能是边车重启过（§6），需要运维侧重启 LLBot。
5. **改代理 / 去代理**：只改 `egress.conf`（proxy ↔ direct ↔ 另一个代理），不换容器、不重新登录 QQ；页面提示「切换时现有连接会断开重连」。
6. **释放槽位**（用户注销 / 删除）：先经 LLBot 管理接口让 QQ 退出并删除实例，再删除 `egress.conf`（槽位回到断网状态，`no_config`），最后清空 `data/llbot-slots/slotN/`（QQ 会话属于敏感数据）。槽位保持断网直到分配给下一个用户时写入新的 `egress.conf`。
7. **待查**：LLBot 首次启动要从 npm 装插件，需要出网。槽位在断网状态下首次启动时插件装不上（示例 compose 实测：容器不退出，日志 `cannot reach https://registry.npmjs.org: ECONNREFUSED`）。要么分配槽位时先写好 `mode` 再启动实例，要么预装插件到数据目录；之后切换到可出网状态时 LLBot 会不会自动重试安装，未验证。

## 9. 复现

```
deploy/proxy-slot/verify.sh             # 约 4 分钟；KEEP_IMAGES=1 保留测试镜像
```

脚本只创建 `ncx-ps-` 前缀的容器、网络、镜像与 compose 项目，端口只绑 127.0.0.1 的 20000 以上空闲端口，不动仓库 `data/`，测试账号口令运行时随机生成；结束（包括中途失败）时自动清理。需要本机能拉 `debian:trixie-slim`、`alpine:3.23` 与 LLBot 镜像，并能访问 Debian / Alpine 软件源（或传 `APT_MIRROR` / `APK_MIRROR`）。
