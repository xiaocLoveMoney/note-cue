# E2 出口服务：完成报告（2026-12-22）

契约里 E 名下除部署工具以外的部分已实现，名下测试通过。全量还有 1 个失败，在 G 的 `tests/test_slot_foundation.py`，由本次按要求修改假边车引起，见「全量结果」。

## 文件

**名下，新建**：`tests/test_egress_sidecar.py`、`tests/test_slot_egress.py`、本报告。

**名下，修改**：

- `manager/egress_sidecar.py`：六个函数，另有 `build_proxy_url` 与 `SidecarConfig.is_private_allowed`。
- `service/slot_egress_service.py`：全部方法，另有 `check_user_proxy`、`view_for_user`、`describe_sidecar`、`SIDECAR_STATE_HINTS`。
- `service/user_settings_service.py`：监听器、兼容性检查、`get_allowed_proxy`，以及代理密文解不开时报错。
- `api/settings_routes.py`：网络标签；删掉两行直接调用 `invalidate`。
- `api/templates/settings.html`：网络标签。

**别人的文件，协调者已授权**：

- `service/slot_gateways.py`：`slot_lock` 与它的字段。
- `consts/slot_consts.py`：`SidecarState.PROXY_ADDRESS_BLOCKED`。
- `tests/fakes_sidecar.py`：`allow_private` 的解析与校验、新状态、断网状态下仍给出代理地址。
- `CONTRACT-P2.md`：「接口登记」第 9 小节。

**`app_context.py`**：加了一行 `user_settings.add_proxy_listener(slot_egress)`，在构造 `SlotEgressService` 之后。

## 检查结果

| 检查 | 结果 |
|---|---|
| 名下两个测试文件 | 全部通过 |
| 改过的 10 个 Python 文件，`ruff check` 与 `ruff format --check` | 通过 |
| 全量 pytest，SQLite，按文件分 6 组并行 | 1766 passed，4 skipped，1 failed |
| Orca 浏览器打开网络标签（假环境渲染的静态页，深色主题，「HTTP 代理加待同步」一种情形） | 版式正常；看到徽标在待同步时仍显示「经代理」，已改并加断言，改后没有再截图 |

## 全量结果

- `tests/test_slot_foundation.py::test_fake_sidecar_follows_status_rules`（G 的文件，未改）：它断言 `proxy_unresolvable` 时 `proxy` 为空，这是 `proxy-slot.md` 更正之前的写法。把期望值改成 `("none", "socks5://proxy.example:1080")` 即可。
- 早些时候的一次全量里，`test_scheduler_isolation.py` 有 8 项失败。当时我误起的另外 4 个全量进程也在跑，机器负载高；之后单独跑和最后一次全量都通过。没有查具体原因，这些用例可能对负载敏感。

## 与契约的偏离

1. `update_proxy` 仍返回脱敏地址，不带「同步失败」标记；页面读 `is_proxy_sync_pending` 提示，刷新后仍在。
2. 写 `egress.conf` 失败时，除了停实例，还尽力删除旧文件，让槽位断网（协调者已同意）。边车不响应时不删，因为新配置已经在文件里。
3. `on_proxy_changed` 先标待同步再动手，成功后清掉。进程中途退出时由 `reconcile` 补上。
4. 暂停中、带边车的槽位，`retry_pending` 会直接写 `egress.conf`，不启动实例。这样清除代理后旧口令最多留到下一次 `reconcile`（10 分钟）。
5. `wait_applied` 不接受 `checked_at` 已过期的状态，防止边车停了之后旧摘要恰好相等。
6. 写槽位之前再过一次 `EgressPolicy`；只是暂时解析不了时照常写入，由边车断网。

## 需要别人知道的

- **保存代理可能等待较久**：槽位正在分配或回收时，请求会等锁；边车不响应时最多再等 15 秒，加上停实例的时间。
- **owner 转让**：原 owner 若用带边车的槽位和内网代理，转让后 `egress.conf` 里的 `allow_private=1` 会留到下一次写配置。0 号槽位不涉及。
- **第一期已保存的代理**：升级后不会自动写进 0 号的 `builtin:proxy`，要重新保存一次才生效。

## 没有验证

- 真实边车与真实 LLBot：只用假边车和假 LLBot 测过。
- PostgreSQL 下的全量。
- QQ 在切换代理后的重连。
