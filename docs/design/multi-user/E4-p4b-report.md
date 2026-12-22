# E4 报告：hub 的节点登记与心跳

日期：2026-12-22。依据 `CONTRACT-P4.md`。没有执行写 git 的命令，没有触发 GitHub Actions，没有连接真实服务器。

## 测试结果

| 范围 | SQLite | PostgreSQL 18.7 |
|---|---|---|
| 本会话三个文件 `test_node_{enroll,heartbeat,api}.py` | 94 passed | 94 passed |
| `tests/hub` 全部（当时的工作区，含别的会话已写的部分） | 291 + 187 passed | 291 + 187 passed |

- `ruff check`、`ruff format --check` 对本会话的文件通过。
- PostgreSQL 用临时容器 `note-cue-e4-pg`，已删除。
- 联通：真实 uvicorn + N4 的 `HubClient`（本机 HTTP，SQLite）跑通登记、上报、安装码重复使用被拒、禁用用户后被拒；INFO 日志里没有令牌和来源地址。这是一次性脚本，没有留在仓库里。
- 变异检查（PostgreSQL）：去掉用户行锁后，「并发生成安装码只留一个」的用例失败，说明它有效。「登记与禁用用户同时发生」的用例在去掉行锁后仍通过，它只验证结果，不能证明行锁起了作用。

## 做了什么

- `service/node_enroll_service.py`：`issue_token(user_id, public_id, request=None)`、`register(form)`。
- `service/heartbeat_service.py`：`handle(token, report)`，在同一事务里写状态并调用 `ReleaseService.recommend_for`。
- `api/node_api_routes.py`：两个接口。已在 `app.py`、`app_context.py` 接线，接的是 A4 真正的服务。
- 新建 `dao/node_token_dao.py`、`model/node_schemas.py`（请求结构）、`service/node_errors.py`；`consts/node_consts.py` 末尾追加常量，另加 `NodeArch`。
- 测试辅助 `tests/hub/node_api_helpers.py`。

验收要点都有用例：并发登记只有一个成功；吊销、轮换、禁用用户后 401；只生成安装码不影响旧令牌；响应、日志、数据库里没有来源地址和令牌明文；超大、畸形、重复字段、错误 Content-Type；四个频控；不需要 Cookie，已登录的 Cookie 也换不来节点身份，不会跳转登录页或被 CSRF 拦下。

## 契约没写、这里定下的

1. **状态码**：正文超过 4096 字节是 413，Content-Type 不是 `application/json` 是 415，其余格式错误是 422。错误正文都是 `{"error": "<错误码>"}`。
2. **`last_update` 恰好四个字段**，多一个就是 422。`finished_at` 是毫秒时间戳；没有错误时 `error_code` 是空串，不是 null。`last_update` 为 null 时清空 hub 上的旧结果。
3. **频控口径**：
   - 登记：格式正确的请求才计数，成功与失败都算。
   - 无效令牌：只算心跳接口的 401。用满后该来源的心跳一律 429，带有效令牌的也一样，不透露令牌对不对。同一出口地址下的多台服务器共用这个额度。
   - 心跳：确认令牌有效之后才计数。
4. 主人不是启用状态时，登记返回 403，心跳返回 401。
5. `issue_token` 自己写审计 `node.command_issue`。

## 没验证的

- 经 Caddy 与 HTTPS 的真实请求、真实节点上的登记与上报。
- 没有跑前台的测试；本会话没有改 `src/note_cue`。
- 频控在内存里，hub 重启后清零；多进程部署时每个进程各算各的。

## 留给其他会话与收尾

- **U4**：调用 `issue_token` 时传 `request`，不要再写一次 `node.command_issue`。异常从 `service/node_errors.py` 导入：`NodeNotFoundError` 按 404，`InstallCommandLimitedError` 显示「生成得太频繁了，请过一会儿再试」。
- **N4**：上报的 `last_update` 不要直接用状态文件里的那份，它多一个 `version` 字段，会被 422 拒绝。
- **收尾**：N4 的 `runner` 写完后，用它真实生成的上报内容对着 hub 跑一遍。
