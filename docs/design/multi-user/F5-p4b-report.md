# F5 报告：`/setup` 与「系统更新」页（第四期第二段）

日期：2026-12-22。依据 `CONTRACT-P4.md`、负责人的跨会话接口，以及负责人转来的 `status.json` / `request.json` 细化。没有执行写 git 的命令，没有碰真实 `.env`、`data/` 与 `note-cue-llbot-1`。

## 做了什么

- `/setup`：`service/node_setup_service.py`、`api/node_setup_routes.py`、`templates/auth/setup.html`；`user_dao.initialize_owner` 是带条件的 UPDATE。
- `/admin/update`：`service/node_update_service.py`、`api/node_update_routes.py`、`templates/admin/update.html`；管理页二级导航加「系统更新」，仅节点模式且 owner 可见。
- `api/node_common.py`：两个页面共用的 404。
- `tools/node_status.py`：只输出 `{"slots_total", "slots_used"}`，都不含 0 号；失败时标准输出为空、退出码 1。
- `consts/node_update_consts.py`；`Permission.SYSTEM_UPDATE`（仅 owner）；审计动作 `owner.setup`、`system.update_approve`、`system.update_policy`。
- 配置项 `SETUP_CODE_HASH`（空串或 64 位小写十六进制，写错拒绝启动）、`NODE_STATUS_DIR`、`NODE_REQUEST_DIR`，以及 `.env.example`。
- `tests/test_node_setup.py`、`tests/test_node_update.py`；另在 `tests/test_permission_matrix.py` 的权限表里登记了新权限点（一行）。

## owner 行怎样建出来（D4 依赖）

不用改流程。迁移 `c5e8a1d4f7b2` 插入 owner 占位行，口令为空；`OWNER_*` 与 `DASHBOARD_PASSWORD` 都为空时，`OwnerBootstrap` 原样保留它，应用照常启动，只是谁也登录不了。`/setup` 再一次写入用户名、邮箱与口令。只改了 `owner_bootstrap.py` 的一句日志与说明。

节点的 `.env` 不能写 `DASHBOARD_PASSWORD`：写了启动时会照旧给 owner 设口令，`/setup` 随之 404。

## 契约没写、由我定的

1. **两个页面只在节点模式挂载路由**，其他部署上根本没有这些地址。
2. **未登录访问 `/admin/update` 跳登录页**，与其他管理页一致；已登录的非 owner 一律 404，先于强制改口令、开二步验证的跳转，残缺表单也是 404 而不是 422。
3. **`/setup` 成功后直接登录**，跳到开启二步验证的页面，`must_change_password` 为假。
4. **先核对开通码再校验其余内容**，猜错按来源计；查锁定、核对、计数之间没有异步等待，并发提交不能多猜。计数在进程内存里，重启清零。
5. **上一个请求没被取走时**，15 分钟内不接受新的「同意」与「改更新方式」，免得互相覆盖；「立即检查」直接算成功，因为处理任何请求都会检查。超过 15 分钟允许覆盖。
6. **改成手动不用二次验证**，它只会让更新停下。
7. 三种请求合计每账号每小时 30 次；二次验证失败与其他管理动作共用锁定计数。
8. `checked_at` 比现在晚一小时以上也算过期（时钟往回调过）。过期时照常显示旧内容，不显示「正在更新」。
9. 「立即检查」不写审计，它不改变状态。
10. 写请求与写审计在一起：请求写不进去，审计回滚。

## 测试结果

| 范围 | SQLite | PostgreSQL 18.7（临时容器） |
|---|---|---|
| `tests/test_node_setup.py` 与 `tests/test_node_update.py`（最终代码） | 129 passed | 129 passed |
| `tests/test_*.py` 全部，分 5 组并行后相加 | 2590 passed，4 skipped | 2593 passed，1 skipped |
| `tests/hub` | 803 passed | 803 passed |

没有失败。前台全量运行期间我改了 `admin/update.html` 三处显示和一条用例，改完只重跑了第一行的两个文件；别的会话同时也在改代码，合并后的最终结果以收尾会话重跑为准。没有跑 `tests/node`、`tests/release`。前台与两个用例文件的 `ruff check`、`ruff format --check` 通过。

「缺失、损坏、超长、过期不报 500」的用例含目录、管道、符号链接、超长、截断、非 UTF-8、嵌套过深、超大数字。N4 的样例 `tests/node/fixtures/status_sample.json` 用我的解析函数读通过，逐字段一致。

浏览器走查（Orca 内置浏览器，独立的临时配置，真实启动的 note-cue，SQLite）：

- `/setup`：深色、浅色、开通码错误、手机宽度；用真实开通码走完创建、开启二步验证，之后 `/setup` 返回 404。
- 「系统更新」：正常与「三条提示加重试」两种状态各看了浅色和深色；更新中、状态文件缺失、同意之后只看了浅色；手机宽度看了一次。实际提交一次同意，`request.json` 内容正确；控制台没有报错。
- 走查后改了三处：读不到状态时「上次更新」显示「—」；有请求在等时隐藏同意表单；刚提交完不重复显示两条提示。

## 没验证的

- 没有和真实的更新程序一起跑：状态文件是测试造的，请求没有被真实的 `note-cue-node` 处理过。
- 没有在容器里验证两个挂载目录的权限（状态目录只读、请求目录 uid 1000），也没有在前台镜像里运行过 `node_status`。
- 真实更新过程中页面短暂打不开、恢复后的样子。

## 留给收尾会话

- 状态文件从严解析，多一个键就显示「更新程序没有在运行」。以后加字段时要想到：前台回滚到旧版后，读到的是新版更新程序写的文件。
- 只打开域名、没带 `/setup` 的人会看到登录页，上面没有去 `/setup` 的入口（登录页与管理后台共用，没有改）。N4 的终端提示已经给出完整网址。
- `SETUP_CODE_HASH` 在启动时读取，换开通码后要重建前台容器才生效。
