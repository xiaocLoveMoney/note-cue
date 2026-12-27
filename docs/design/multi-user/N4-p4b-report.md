# N4 报告：节点更新程序（第四期第二段）

日期：2026-12-22。依据 `CONTRACT-P4.md` 与负责人的跨会话接口。没有执行写 git 的命令，没有连接真实服务器。

## 做了什么

- `src/note_cue_release/fetch.py`、`bundle.py`：下载（只走 HTTPS，逐次核对跳转主机，限大小、跳转次数与总时长）与解包（逐个成员检查）。`consts.py` 加两个解包上限，`errors.py` 加 `FetchError`、`BundleError`，都继承 `ReleaseError`。
- `src/note_cue_node/`：`cli.py`（全部子命令与退出码）、`runner.py`（`run` 的七步）、`updater.py`（更新六步、回滚、中断恢复、替换自己）、`deployment.py`（调用 `deploy.sh`、`compose.sh`）、`hub_client.py`、`exchange.py`（状态与请求文件）、`state.py`、`setup.py`（登记、首次安装、开通码）、`site.py`（域名与网站检查）、`doctor.py`，以及 `config.py` `context.py` `env_file.py` `files.py` `patterns.py` `errors.py` `consts.py`。
- `tests/node/`、`tests/release/test_{fetch,bundle}.py`；状态文件样例 `tests/node/fixtures/status_sample.json`，供 F5 的测试共用。
- `pyproject.toml` 包列表与 ruff 的 3.10 目标；`ci.yml` 的 3.10 任务加 `tests/node`。

## 测试结果

| 环境 | 范围 | 结果 |
|---|---|---|
| Python 3.12，macOS，加载根 `conftest.py` | `tests/release` 与 `tests/node`，不含 `test_recovery.py` | 714 passed |
| Python 3.12，macOS，不加载根 `conftest.py` | `tests/node/test_recovery.py`，分两批 | 27 passed、3 passed |
| Python 3.10.22，`python:3.10-bookworm` 临时容器，只装 pytest | `tests/release` | 471 passed |
| 同上 | `tests/node`，不含 `test_recovery.py` | 240 passed，3 skipped |
| 同上 | `tests/node/test_recovery.py` | 30 passed |

跳过的 3 条要导入管理后台的代码，它要求 3.12。3.10 的警告只是没装 pytest-asyncio 时不认识两个选项。`ruff check` 通过。

另外用真实网络下载过一次公开仓库的发布文件，GitHub 的两次跳转能走通。

验收对应：

| 验收项 | 测试 |
|---|---|
| 每个错误码至少一条 | `test_updater.py` 的两张表与 `test_every_error_code_is_covered`；`interrupted`、`restore_failed` 在 `test_recovery.py` |
| 拒绝时部署目录没有变化 | `test_refused_update_changes_nothing`、`test_downgrade_is_refused`，比较部署目录、更新程序与配置目录的全部内容 |
| 恶意 tar | `test_bundle.py` |
| 每一步被杀后能恢复 | `test_*_killed_at_every_durable_write`：在第 N 次改名或刷盘前 `SIGKILL`，N 从 1 走到完整结束，更新、同一提交再发版、回滚各一遍；`test_power_loss_during_deploy`、`test_only_the_updater_is_killed` 覆盖部署脚本的每一步 |
| 请求文件不可信 | `test_exchange.py`：符号链接、管道、套接字、目录、超大、非法 JSON |
| 令牌不外泄 | `test_secrets_do_not_leak`：扫描全部文件、终端输出、子进程参数与环境 |
| 上报格式 | `test_reports_are_accepted_by_the_hub` 用 hub 自己的解析代码核对，`last_update` 只有四个字段 |

## 没验证的

- **没有和真实的 `deploy.sh --node` 联调**：测试用替身脚本 `tests/node/fixtures/deploy.sh`。我读过 D4 的 `steps.sh` 与安装脚本，参数、环境变量和结果格式对得上，但没有一起跑过。
- **两种数据库下的中断恢复**：更新程序不碰数据库，恢复由 `deploy.sh --recover` 做，要由 D4 的测试和端到端演练证明。
- systemd 单元、真实断电、真实域名与证书、真实 hub 的 HTTPS 接口。
- 本报告写成时 `docs/node.md` 还不存在，`compose.sh` 按 `<部署目录>/deploy/compose.sh` 调用（`deployment.COMPOSE_SCRIPT`），与安装脚本里的写法一致。
- 没有跑全量测试：别的会话正在改代码。只跑了引用到更新程序、`pyproject.toml`、`ci.yml` 或状态样例的 8 个测试文件（D4、P4、F5 与 hub 的），459 passed。

## 与契约不同或契约没写、由我定的

1. **中断恢复用 `deploy.sh --node --recover <提交哈希>`**，不是 `--rollback`：后者会多退一版。负责人已同意。
2. **恢复也失败（`restore_failed`）时保留现场**：上报这个结果，每次运行都再试恢复，恢复之前不接受更新与回滚。`--recover` 报告 `health_failed` 时同样保留，因为那表示已经切换到新版本、只是没就绪。
3. **更新程序被单独杀掉、部署脚本还在跑时**，锁由部署脚本继承，下一次运行得到「正忙」。锁的描述符固定在 100 以上，避开 `deploy.sh` 自己用的 9。
4. **所有命令拿不到锁都先等 20 秒**再以 75 退出。安装脚本先开定时器再运行 `setup`，不等的话会撞上第一次定时检查。
5. **自动更新只认管理后台这一次的推荐**；联系不上时不自动装之前推荐过的（可能已撤回），用户点了同意的照装。
6. **推荐版本的清单签名或内容不对时**，手动节点也记成更新失败并上报，好让管理后台暂停发布。下载失败不记。
7. **更新成功后采用发布包里的 `allowed_signers`**，换签名密钥靠它；名单认不出本版自己的签名就不采用。
8. **验签工具不可用报 `internal`**，不报 `signature_invalid`；两种都拒绝安装。
9. **查发布页失败后每小时重试**，成功后每 24 小时一次。
10. **公网 IP**：网卡上没有公网地址时请用户输入，不访问第三方查询服务。
11. 已验签的清单与签名存进 `releases/<提交哈希>/`，`NOTE_CUE_MANIFEST` 指向它，回滚与恢复时还能用。
12. **更新时不替换 systemd 单元**，它只由安装脚本装。以后改单元需要用户重跑安装脚本。

## 本机文件格式

`status.json`（负责人已同意，样例见 `tests/node/fixtures/status_sample.json`）：

- 时间都是毫秒时间戳。`checked_at` 每次写文件都更新，更新进行中也会刷新。
- 没装过版本时 `version` 为空串、`sequence` 为 0。
- `last_update`：`version` `sequence` `result` `error_code` `finished_at`，只反映更新，不反映回滚；没有错误时 `error_code` 为空串。
- `history`：新的在前，最多 20 条，比 `last_update` 多 `operation`（`update` / `rollback`）。除时间外与上一条相同的只更新时间。
- `notices[].code`：`withheld`（带版本与天数）、`release_unreachable`（带天数）、`hub_rejected`。
- `is_blocked`：正在提供的版本装过又自动恢复了，自动方式不再重试，用户再同意一次才装。

`request.json`：四个键必须齐全，用不到的写 `null`；多键、少键、重复键都删除不执行。

## 留给收尾会话

- 用真实的 `deploy.sh` 联调：正常更新、每一步 `kill -9`、回滚中断，SQLite 与 PostgreSQL 各一遍。
- `state.json` 对未知字段从严。以后加字段要同时处理旧格式，否则新版更新程序读不了旧状态；自检发现不了这个问题。
- 打包时不要用 `zipapp` 的 `main` 参数，它会丢掉退出码。P4 现在的写法是对的。
