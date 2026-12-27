# I 合入 main 报告

日期：2026-12-22。合并提交 `7d45b72`，第二父提交是 `origin/main`（`86c4313`）。`git merge-tree` 试合并回 main 无冲突，结果与本分支的树相同。

## 上线前要知道的

- **owner 用原来的看板口令登录**，用户名是 `OWNER_USERNAME`，没配就是 `owner`。登录后会被带去开启二步验证，开启前看不了其他页面。
- 旧日历订阅地址继续可用。
- 原先只跑过第一期代码的本地库（alembic 版本已是 `c5e8a1d4f7b2`）没有 `bulk_batch` 表和 `feedback.source` 列。迁移顺序改过之后，alembic 认为它们已是最新，不会补建，需要重建这类库。线上库停在 main 的版本，不受影响。
- 降级有损，见「降级」一节，降级前先备份数据库。

## 各 PR 的处理

| PR | 移植了什么 | 与 main 的差别和原因 |
|---|---|---|
| #7 真实客户端 IP | `api/client_ip.py` 是唯一实现，只信任 `TRUSTED_PROXY_CIDRS` 里的对端。登录、TOTP、注册、找回口令、重发验证、个人与系统发信测试、日历订阅的按来源频控都用 `client_key` | 新增 `client_ip`，给审计与日志记完整地址；`client_key` 仍把 IPv6 归并到 /64。uvicorn 的 `proxy_headers` 关闭。Caddy 部署由 `FORWARDED_ALLOW_IPS` 改为 Caddy 覆写 `X-Real-IP`、应用只信任 Caddy 的固定地址 |
| #8 口令与日历 token 入库 | 页面与端点以账号体系为准，不保留全局口令；已入库的口令哈希与日历 token 转给 owner | 删除 `dashboard_routes.py`、`settings_service.py`、`dashboard_auth_service.py` 和「设置 → 安全」页，改口令在账号页，重置日历地址在设置页。**第一期没有「关闭日历订阅」按钮**，这个功能没有移植；升级前已关闭的保持关闭 |
| #9 相对时间基准 | 全部移植 | 无 |
| #10 新设备验证提示 | 全部移植 | 无；QQ 接入仍只给初始 owner |
| #11 群分级筛选、排序、批量 | 全部移植，按当前用户取数和写入 | 勾选里有别人的或不存在的群，整批 404、不写入。去掉「由配置文件固定」的标记，多用户下 `groups.yaml` 只在启动时导入初始 owner 还没有的群 |
| #12 事务批量处理与撤销 | 全部移植，`bulk_batch` 加 `user_id` | 勾选里有别人的或不存在的事务，整批 404（main 会跳过不存在的）。撤销别人的或不存在的批次返回 404，过期或已撤销仍是提示。批量反馈照 main 不进 few-shot，但会出现在账号导出里 |
| #13 部署修正 | `deploy/deploy.sh`、`deploy/compose.deploy.yaml`、`.github/workflows/` 与 main 逐字节一致 | `compose.yaml` 保留第一期加的 PostgreSQL |

另一处差别：`.env` 里的 `DASHBOARD_PASSWORD`、`CALENDAR_TOKEN` 只要非空就必须满足最短长度（16），否则拒绝启动。main 在库里已有值时会忽略过短的旧值。

## 迁移顺序与数据转移

`… → 361ed094ab61 → e6b1c4d8f203（main 的批量处理）→ c5e8a1d4f7b2（多用户，唯一 head）`

| 数据 | 升级时怎么处理 |
|---|---|
| 业务表与批量批次 | `user_id` 全部回填为 owner |
| `dashboard_password_hash` | scrypt 哈希不可逆，不能直接换成 argon2id，所以原样搬到 owner 的 `password_hash`，不要求改口令。应用能校验 scrypt，首次登录成功后自动改存 argon2id。格式不对或超长的不搬，启动时用 `DASHBOARD_PASSWORD` 生成并要求改口令 |
| `calendar_token` | 迁移没有密钥，解不开密文。启动时由 `BootstrapService` 解密，把摘要写给初始 owner，再把原行置空，表示已处理。解不开（`SESSION_SECRET` 不对）时保留密文并告警，改对后重启即恢复 |
| 个人设置 | 搬到 owner 的 `user_setting`，启动时改用按用户派生的密钥加密 |

### 降级

- 只保留 owner 的数据，其他用户的数据删除。
- owner 升级后没登录过，scrypt 哈希会搬回去；登录过的已是 argon2id，旧版本不认识，改用 `.env` 的 `DASHBOARD_PASSWORD`，所以它必须有值。
- 从库里转移过的日历 token 在旧版本里显示为已关闭，要重新生成。如果 token 一直来自 `.env`，旧版本会重新接受 `.env` 里的值，即使在多用户版里重置过。
- 按用户密钥加密的个人密钥，旧版本解不开，要重新填写。

## 测试与验证

| 检查 | 结果 |
|---|---|
| `pytest -q`（SQLite，单进程全量） | 1258 passed，4 skipped |
| 全量，`TEST_DATABASE_URL` 指向临时 PostgreSQL（`compose.yaml` 里的 18.7 镜像），分 8 组并行、各用一个库 | 1261 passed，1 skipped；容器已删除 |
| `ruff check src tests migrations`、`ruff format --check src tests migrations` | 通过 |
| `alembic heads` | 只有 `c5e8a1d4f7b2` |
| 四种 compose 叠加的 `docker compose config`、`caddy validate` | 通过，来源头与受信网段符合预期 |

- 迁移：`test_multi_user_migration.py`、`test_main_upgrade.py`、`test_migration_round_trip.py` 覆盖「main 的表结构加数据 → 升级 → 降级 → 再升级」，两种数据库都跑过。
- 两种部署各有一条端到端测试（`test_client_ip.py` 的 `test_edgeone_nginx_deployment`、`test_caddy_deployment`），请求头与网段直接读自 compose 文件，并验证伪造的头无效。
- 真实进程升级（SQLite）：用 main 的代码启动、改口令、重新生成日历 token，再用本分支启动同一个库。新口令能登录，`.env` 的旧口令 401，旧订阅地址 200，日志里没有口令和 token。
- 浏览器（普通用户）：事务页勾选两条、忽略、撤销都正常，看不到 owner 的事务；群分级页显示正常。
- 测试覆盖：第一期的测试函数一个没少。main 的测试函数有 21 个没有同名的：17 个在 `test_secure_settings.py`，测的是被取代的页面与服务，其中哈希校验、引导和日历转移改由 `test_main_upgrade.py` 覆盖；另外 4 个在这批 PR 之前就有，第一期改造时已不再保留。

## 没有验证的

- 没有在真实的 EdgeOne、nginx、Caddy 链路上发过请求，也没有用线上数据库的副本试升级。
- 没有在真实 QQ 上验证 PR #10 的提示。
- 浏览器里没有逐个试快捷键，也没有点群分级的批量提交；后者由接口测试覆盖。
