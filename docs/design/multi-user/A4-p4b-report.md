# A4 报告：版本推荐、灰度与发布管理页

hub 现在会定时取最新版本的清单并验签，按状态图灰度、分批推荐，所有者可以在网页上放行、暂停、恢复和撤回。`tests/hub` 在 SQLite 和 PostgreSQL 上各 803 条全部通过。真实发布页的下载还没验证：`deploy/node/allowed_signers` 里只有说明，没有公钥。

## 做了什么

| 部分 | 文件（省略 `src/note_cue_hub/`） |
|---|---|
| 推荐哪个版本、灰度怎么走（纯函数） | `service/recommend.py`、`service/rollout.py` |
| 取清单并验签 | `service/release_source.py` |
| 同步、推进、放行、暂停、恢复、撤回、灰度设置 | `service/release_service.py`、`dao/release_dao.py` |
| 定时任务，随 hub 进程启停 | `scheduler.py`、`main.py` |
| 版本发布页 | `api/admin_release_routes.py`、`templates/admin/releases*.html` |
| 服务器列表与详情：心跳、版本、更新结果、吊销 | `api/admin_node_routes.py`、`service/node_admin_service.py`、`templates/admin/node*.html` |
| 系统设置里的两个灰度设置 | `api/admin_system_routes.py`、`templates/admin/system.html` |
| 敏感操作的口令与验证码核对，和用户管理共用频控 | `api/admin_reauth.py` |
| `RELEASE_BASE_URL` | `config.py`、`deploy/hub/env.hub.example` |
| hub 镜像装 openssh-client、放入验签公钥 | `deploy/hub/Dockerfile` |
| 部署说明：排查表两行、第 9 节 | `docs/hub-deploy.md` |

共用文件只追加了几行：`consts/release_consts.py`、`consts/web_consts.py`、`dao/node_dao.py`（`revoke_node`，U4 也在用）、`app_context.py`、`api/app.py`、`api/render.py`、`api/admin_audit_routes.py`、`templates/admin/_admin.html`、`static/css/admin.css`。

新用例：`tests/hub/test_{recommend,rollout,release_service,admin_releases}.py` 与 `release_fakes.py`。另改了 `test_admin_permissions.py`、`test_admin_pages.py`、`test_hub_foundation.py`、`test_hub_compose.py`。

`test_hub_compose.py` 不在最初批准我改的文件里，负责人事后已认可。它核对镜像的 COPY 清单，Dockerfile 加了公钥后必须一起改；我只加了 `allowed_signers` 和 openssh-client 两处断言。

## 契约没写细、由我定的行为

**推荐**
- 「回滚过的版本不再推荐」按 `highest_sequence` 判断，指用户在本机主动回滚。更新失败后自动恢复的仍继续推荐，不占名额，用户可以在本机点「重试」。
- 一台服务器在本轮被推荐后一直有效。120 分钟没有结果只让出名额，算「已有结果」，不算失败。

**灰度中**
- 被推荐过的灰度服务器失联后仍算灰度服务器，会挡住通过。
- 灰度中在本机主动回滚算失败。

**分批推荐中**
- 不等 24 小时没消息的服务器，也不等当前版本太旧、装不上的服务器。
- 没有自动更新的服务器时直接完成。首个版本因此放行后就能用于安装命令。
- 恢复推荐一律回到分批推荐，恢复之前的失败不再计入。

**权限与审计**
- 管理员可以吊销自己的服务器；吊销别人的要求等级严格更高。等级不够返回 403，与现有用户管理一致；不存在返回 404。
- 推荐完成没有专门的审计动作，记在 `release.rollout` 的详情里。
- 相同的拒绝原因连续出现只写一次审计，重启后重新计。没取到内容不算拒绝，只写日志和页面状态。

## 测试结果

第一次交付时的结果；追加改动后的结果见文末「追加」一节：

| 检查 | 结果 |
|---|---|
| SQLite，`tests/hub` 全部 | `785 passed in 47.15s` |
| PostgreSQL 18.7，`tests/hub` 全部，分四组各用独立数据库 | `199 passed in 23.01s`、`158 passed in 22.29s`、`291 passed in 52.81s`、`137 passed in 15.74s`，合计 785 |
| `ruff check src/note_cue_hub tests/hub` | `All checks passed!` |
| `ruff format --check`，同上范围 | `69 files already formatted` |

任务要求的验收项都有用例：状态图每条边、没有自动更新的灰度服务器时停住并写明原因、手动更新不占批次、同一用户多台失败只算一次、版本太旧先推荐中间版本、回滚过的不再推荐、四种角色 × 每条路由的 GET 与 POST。

手工检查：
- hub 镜像构建成功。镜像内用临时密钥验签：正确的签名通过，改过内容的被拒绝。
- 本机用临时 SQLite 启动真实 hub，版本列表、版本详情、服务器列表、服务器详情、系统设置五页显示正常。只看了约 700 像素宽的深色界面，没有在这些页面上点按钮提交。

## 没验证的

- 从真实 GitHub 发布页下载并验签。
- 真实服务器走完一次灰度到完成。
- 宽屏、手机宽度和浅色界面。
- `tests/hub` 以外的测试，本会话没有跑。

## 留给收尾会话

1. 放入真实公钥后重新构建 hub 镜像，再用一次真实发布验证同步。
2. 用户少于 3 人时全部失败也会「已完成」的问题已改，见文末「追加」。
3. 已知限制，负责人决定这一版不改：失败是否属于本轮，看服务器上报的 `last_update_at`；服务器时钟偏差大时会判断错。成功看版本序号，不受影响。
4. 清单和签名分两次下载，恰好在发布那一刻可能对不上，会记一次拒绝，下次同步恢复。
5. 定时任务在网页进程里，hub 只能跑一个进程。
6. 撤回版本后，还要到 GitHub 把它标成预发布，否则它仍是发布页上的最新版本。已写进部署说明。

## 走查时影响到别的会话

截图时没有指定标签，把另一个会话的浏览器标签（`127.0.0.1:18764`）带到了我的 hub 登录页，随后已把地址改回。那次访问可能覆盖了 `127.0.0.1` 和 `localhost` 上的 `note_cue_hub_session` cookie，相关会话可能需要重新登录。我自己起的进程、容器、镜像、标签和临时文件已清理。

## 追加：参与的人不足 3 个时的自动暂停

负责人决定后改的，任务 `task_500a2736fde1`。

**改了什么**
- 分批推荐中，失败的用户达到 `min(ROLLOUT_MAX_FAILED_USERS, 参与分批的自动更新服务器的不同主人数)` 就暂停，最少为 1，原因是 `ROLLOUT_FAILED`。「参与」与进度里的口径相同：24 小时内有消息、能装这个版本。
- 推荐完成的版本，列表和详情都显示成功与失败的台数；有失败时状态显示「已完成，有失败」。台数按服务器最近一次上报实时统计，手动更新的也算，已吊销的不算；失败后重试成功的只算成功。
- 契约「灰度」一节只改了「失败按用户去重」那一条。状态图里的「失败涉及 3 个用户」没动，那一条里写明了它是上限。
- `consts/node_consts.py` 追加了 `FAILURE_RESULTS`，由灰度规则和统计共用。

**用例**：1 人参与 1 人失败、2 人都失败、5 人中 3 人失败时暂停；2 人中 1 人失败、3 人中 2 人失败、5 人中 2 人失败时不暂停；同一人多台只算一人；手动更新的失败计入、主人不算参与；唯一的用户失败时经调度器写库后为已暂停；页面台数与状态文字。

**结果**

| 检查 | 结果 |
|---|---|
| SQLite，`tests/hub` 全部 | `803 passed in 70.55s (0:01:10)` |
| PostgreSQL 18.7，`tests/hub` 全部，分四组 | `200 passed in 34.45s`、`174 passed in 33.11s`、`291 passed in 80.94s (0:01:20)`、`138 passed in 23.90s`，合计 803 |
| `ruff check` / `ruff format --check` | `All checks passed!` / `69 files already formatted` |

新的台数显示只由用例核对过页面内容，没有在浏览器里看。

**按现在的规则会出现的两种情况**
1. 只有 1 个人（或没有人）用自动更新时，任何一台手动更新的服务器失败都会让发布暂停，即使那台自动更新的服务器一切正常。
2. 全部失败而暂停后，所有者点「恢复推荐」，暂停之前的失败不再计入，而这些服务器已有结果，所以大约一分钟内就会变成「已完成，有失败」，这个版本也会用于新服务器的安装命令。版本确有问题时应点「撤回」，不要点「恢复推荐」。
