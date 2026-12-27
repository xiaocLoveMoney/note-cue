# H4 报告：管理后台的管理页面与部署

日期：2026-12-22。依据 `CONTRACT-P4.md` 与 `G4-report.md`。没有执行写 git 的命令，没有触发 GitHub Actions，没有连接真实服务器。

## 测试结果

只跑 `tests/hub`，全量回归留给收尾会话。最终代码上：

| 数据库 | 结果 |
|---|---|
| SQLite | 345 passed（187 + 158，两份并行） |
| PostgreSQL | 345 passed（187 + 53 + 105，三份并行，各用一个库） |

- PostgreSQL 用临时容器，镜像与 `compose.yaml` 一致，已删除。
- `ruff check`、`ruff format --check` 对 `src/note_cue_hub tests/hub` 通过。
- 权限矩阵 187 条：四种角色 × 每条管理路由，GET 与 POST。
- 两处样式修复没有配自动测试，用浏览器量了修复后的尺寸。

## 做了什么

- 管理页：用户（审批、拒绝、禁用、启用、强制下线、重置链接、改角色、删除、转让所有者）、邀请码、审计、系统设置（注册开关、发件服务器、测试邮件）、全部服务器的列表与详情骨架。
- 业务规则都在共享服务里，路由不比较角色；没有槽位、配额、公告、QQ、事务的入口。
- `deploy/hub/`：Dockerfile、compose（`pg` 与 `public` 两个 profile）、Caddyfile、`env.hub.example`。`docs/hub-deploy.md`：部署、反向代理、备份恢复、升级回滚。

### 经负责人同意、不在我名下的改动

1. 新建 `service/user_action_policy.py`：只算页面上显示哪些按钮与可选角色，真正的校验仍在 `UserAdminService`。
2. `dao/node_dao.py` 加 `get_by_public_id`，只供已通过 `node.view_all` 的管理端调用。

## 镜像与启动验证

compose 项目 `note-cue-hub-test`，独立端口，容器、网络、镜像与临时目录都已删除。

- `docker compose config` 能展开；镜像能构建（约 85.5 MB），以 uid 1000 运行，里面没有 `.env*`。
- SQLite 与 PostgreSQL 两种配置都能启动，迁移到 `9a3d6c1e7f40`，健康检查通过。
- 经 Caddy 的 HTTPS 登录页返回 200。伪造的 `X-Real-IP` 经 Caddy 会被覆写，直连端口不被采信（在 SQLite 配置上验证）。
- 文档里的 PostgreSQL 备份与两种恢复方式都实际跑过：删掉审计记录后恢复，行数与备份前一致，程序能重新启动。SQLite 只跑了备份，备份文件通过 `integrity_check`。

## 浏览器走查

用 Orca 内置浏览器，以所有者身份在两种数据库上各走一遍：登录、首次改口令、开启二步验证、带验证码登录、我的服务器、用户列表与详情、邀请码、全部服务器、审计、系统设置。实际点过：生成邀请码、审批、禁用、改角色（验证失败；成功只在 SQLite 上点过）、生成重置链接（只在 SQLite 上点过）、保存注册开关（只在 PostgreSQL 上点过）、退出。看了 1280 与 390 宽、深色与浅色，页面没有横向溢出，控制台没有报错。

发现并修好两处：

1. 窄屏下审计的「详情」列被压到 44px，一行高 257px。现在列宽至少 192px，最高的行 77px，表格自己横向滚动。
2. 详情页返回链接的箭头偏高。

没有改的（不归我）：

- **深色主题下所有下拉框没有箭头**，前台也受影响：`protokit/components.css` 第 122 行用 `background` 简写，盖掉了箭头的 `background-image`，改成 `background-color` 即可。
- 窄屏顶部导航不会滚到当前项，靠后的页面看不出选中了哪一个（`base.html`）。

## 与契约不同或契约没写的

1. **契约「接口登记」要补一条**：`GET /admin/nodes/{public_id}`，H4，`node.view_all`，查不到返回 404。
2. 目标用户存在但等级不够时返回 403，与前台一致；目标不存在返回 404。
3. 审计筛选只列账号与管理动作，不含槽位、公告、配额。

## 没验证的

- 真实 SMTP 发信、真实域名与证书签发、GitHub Actions。
- Linux 服务器上的目录属主与权限（只在 macOS 的 Docker 上跑过）。
- 文档里的 nginx 配置、SQLite 恢复步骤、`HUB_TAG` 升级与回滚。
- 协管与管理员没有在浏览器里登录看过，由权限矩阵测试覆盖；删除账号与转让所有者也只有自动测试。

## 留给后续会话

- 第二段开始写 `HubAuditAction` 时，把它加进 `admin_audit_routes.py` 的 `FILTER_ACTIONS`，并在 `templates/admin/_admin.html` 补文案。
- 节点详情页只有登记信息，心跳、版本与吊销按钮由第二段补。
- 夹具 `hub_mails` 截不到 `user_admin_service` 按名导入的 `send_email`，涉及审批与重置邮件的测试要另外 monkeypatch，否则会真的去连发件服务器。
- 账号邮件与测试邮件的正文仍写「note-cue」，没有区分管理后台。
- 没有把管理后台从 SQLite 搬到 PostgreSQL 的工具，也没有自动部署。
