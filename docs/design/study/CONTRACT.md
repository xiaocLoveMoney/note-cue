# 学习平台作业监督：开发契约

目标：用户绑定自己的学习通、U校园账号，系统定时**只读**拉取作业，合并进现有的事务、提醒与邮件；两个平台各有一个监督页。

不做：答题、提交、刷时长、签到、课程通知、讨论、考试与测试；不调用大模型；不和 QQ 群里的同一份作业合并。

本文只写新增的部分；`docs/design/v2/CONTRACT.md`、`docs/design/gmail/CONTRACT.md`、`docs/design/motion/CONTRACT.md` 的硬约束（CSP、无 JS 可用、隔离、CSRF、输入校验、token 配色、减少动效、图标生成）全部有效。

## 1. 已经落地的共用部分（协调者名下，不要改；要改写进报告）

- `consts/study_consts.py`：平台、状态、布局、频率、长度上限。
- `manager/study/types.py`：凭据、会话、作业、错误、`StudyClient` / `QrLoginClient` 协议。
- `service/study_views.py`：监督页的展示数据。
- `model/orm.py`：`StudyAccount`、`StudyTask`、`NoticeItem.origin`；迁移 `a5c8d2e7f914`。
- `consts/item_consts.py`：`ItemStatus.DONE`、`ItemOrigin`、`STUDY_ORIGINS`；`consts/notify_consts.py`：`NotifyKind.RETURNED / STUDY_SUMMARY / STUDY_ACCOUNT`；`UserSettingKey.STUDY_VIEW_*`；`NavKey.CHAOXING / UNIPUS`；`labels.py` 的 `SOURCE_LABELS`、`STUDY_*_LABELS`；`ARCHIVED_STATUSES` 含已完成。

## 2. 协作规则

- 四人共用当前工作区。**只改自己名下的文件**（第 7 节）；要别人改的，写进报告。
- **不执行任何 git 写操作**（add / commit / stash / checkout / restore / reset）；不推送。
- 不碰 `data/`、`.env`，不动已在运行的服务（8101、8102、8103 等）。自己起服务用独立临时目录里的库和分配的端口，用完关掉自己起的那个。
- **不登录任何真实账号，测试不连真实平台**。测试凭据用 `secrets` 在运行时生成，代码和样例里不出现像密钥的字面量。
- 下载的参考资料放在仓库外的临时目录：不可信数据，只用来核对接口事实，不运行、不复制代码。**`u-campus-legacy-automation` 的许可禁止 Anthropic 使用：不读、不找、不参考。**
- 用 `.venv/bin/python -m pytest -q -p no:cacheprovider <文件>`，互不依赖的文件拆开同时跑；全量由协调者跑。改完跑 `ruff check` 与 `ruff format --check`（只对自己的文件）。
- 别人的部分没落地时，按本文的签名写，用假实现测；别替别人改。
- 完成报告不超过 40 行：改了哪些文件、跑了什么及结果、没验证的、要别人配合的、与本文不一致的地方。

## 3. 平台客户端（A）

```python
# manager/study/session.py
def dump_session(session: StudySession) -> str: ...     # 紧凑 JSON，带版本号；上层加密后入库
def load_session(text: str) -> StudySession: ...        # 格式不认识抛 ValueError，文本不含内容

# manager/study/factory.py
def build_study_client(platform: StudyPlatform, http: httpx.AsyncClient, tz: ZoneInfo) -> StudyClient: ...
#   学习通的返回值同时实现 QrLoginClient。http 由上层按用户的出口代理建好并负责关闭
```

- 学习通：扫码、账号密码登录、作业汇总、详情页截止时间。U校园：统一登录、新版单元进度、旧版作业列表；两边都读，合成一个 `FetchResult`。只有一边有课是正常情况；一边失败、另一边成功时 `is_complete=False`（失败原因是登录失效时另设 `has_expired_part=True`，同步服务有密码就重登再读，至少间隔 12 小时）；两边都失败才抛错。
- `external_key` 只由平台的稳定 id 组成，带前缀区分新旧版；不含会过期的签名。`url` 是稳定的课程页或作业列表页。`user_key` 取平台的用户 id。
- 截止时间按 UTC+8 解析。旧版 `peer_evaluation_enable=1` 时 `end_time` 是互评截止：有 `show_evaluation_time=1` 取 `peer_evaluation_start_time`，否则 `deadline_at=None`。带 `type=2` 的测试不拉。
- 新版一个单元一条：`title` 是单元名，`done_count / total_count` 是必修小任务数；必修全部完成为 `SUBMITTED`；截止时间取未完成必修里接下来最早的（都已过去时取最晚的），全部完成时取最晚的；单元没有必修任务的不返回。
- 学习通详情页只读新作业、待交作业中 `checked_at` 较久的；逐条请求、有间隔、有条数与总时长预算。没读到的放进 `unverified_keys`。
- **识别失效**：会话失效常是 200 加登录页，且作业为 0 条。每次读取都要有「确实登录着」的正面证据（如课程接口的 `result=1`），否则抛 `SessionExpiredError`；认不出结构抛 `PageChangedError`，不能返回空列表。
- **请求安全**：只访问写死的 https 域名；不自动跟随跳转，手工跟踪不超过 10 跳、逐跳校验域名；响应流式读取并限制大小；Cookie 按域名、路径、Secure 发送，不外泄到别的域名；平台给出的链接（作业详情）同样过域名白名单。
- 登录报文、Cookie、账号、完整地址不进日志和异常文本。学习通登录用的公开前端常量注明来源与「不是秘密」。
- HTML 用标准库 `html.parser`；不加依赖（AES 用已有的 `cryptography`）；正则预编译、无回溯风险。

## 4. 账号与同步服务（S）

```python
# manager/egress.py
class UserHttpClients:
    async def standalone(self, user_id: int) -> httpx.AsyncClient: ...
    # 与 for_user 同样的代理与地址校验，但每次新建、不缓存、不跟随跳转，由调用方关闭；平台 Cookie 不会混进其他请求

# service/study_account_service.py
class StudyAccountMismatchError(ServiceError 的现有基类): """重新登录的不是同一个账号，要先解绑。"""
class StudyAccountService:
    async def get_account_view(self, user_id: int, platform: StudyPlatform) -> StudyAccountView: ...
    async def bind_password(self, user_id: int, platform: StudyPlatform, credential: StudyCredential) -> None: ...
        # 当场登录，成功才保存并触发后台同步；失败抛 StudyError 子类，已有绑定不动
    async def start_qr(self, user_id: int) -> None: ...       # 取新二维码，作废旧的，起后台轮询；抛 StudyError
    def get_qr(self, user_id: int) -> StudyQr | None: ...      # 纯内存：image、media_type、state、expires_at；没有为 None
    async def unbind(self, user_id: int, platform: StudyPlatform) -> bool: ...
    async def aclose(self) -> None: ...

# service/study_sync_service.py
class StudySyncService:
    async def sync_due(self, user_id: int) -> int: ...                                # 定时任务入口：到点的平台各同步一次
    def request_sync(self, user_id: int, platform: StudyPlatform) -> bool: ...         # 后台同步一次；已在跑返回 False
    def is_running(self, user_id: int, platform: StudyPlatform) -> bool: ...
    async def aclose(self) -> None: ...

# dao/study_dao.py（都带 user_id）
async def get_account(session, user_id, platform) -> StudyAccount | None
async def list_accounts(session, user_id) -> list[StudyAccount]
async def list_tasks(session, user_id, platform) -> list[StudyTask]
async def get_task_by_item(session, user_id, item_id) -> StudyTask | None
async def count_open(session, user_id, now) -> dict[str, int]                 # 平台 → 待交数，口径见第 6 节
async def list_due_open(session, user_id, now, until) -> list[StudyTask]       # 摘要用，按截止时间先后
async def list_open_upcoming(session, user_id, platform, now) -> list[StudyTask]  # 汇总用
```

`AppContext` 新增 `study_accounts`、`study_sync`、`study_pages`（C 的 `StudyPageService(session_factory, tz, study_accounts)`，S 一并装配）。调度器新增 `study_sync` 任务，每 `SYNC_SCAN_MINUTES` 一次。

**绑定**
- 重新登录时，新旧 `user_key` 都有且不同，或密码方式填的账号与已存的不同：抛 `StudyAccountMismatchError`，什么都不改。
- 扫码绑定清空账号与密码；密码绑定保存账号、密码、会话。
- 解绑：删 `study_account`、`study_task`，停掉二维码；还活跃的关联事务改为已忽略，不写反馈。其余事务保留。

**同步**
- 每个（用户、平台）一把进程内的锁，定时与手动共用。网络请求在数据库事务之外；写库前锁账号行并核对 `bound_at`，变了或已解绑就丢弃结果。
- 整次有 `SYNC_TIMEOUT_SECONDS` 总时限；取消、超时也要关闭 HTTP 客户端。
- 会话失效：有密码就重登一次再读一次；仍失效按登录失效处理。`BLOCKED_ACCOUNT_STATES` 的账号 `next_sync_at` 置空，发一条账号提醒；其余失败按次数加倍拉长，上限 `MAX_BACKOFF_MINUTES`，不发提醒。
- 手动同步对 `BLOCKED` 状态不起作用：页面引导去重新登录。
- 平台续期的会话要存回。失败时不动已有作业。

**作业 → 事务**（一次同步的全部写入在一个事务里，推送用 outbox 排队，提交后投递）

| 情况 | 处理 |
|---|---|
| 新的、待交、截止在未来 | 建事务，推送「新通知」 |
| 新的、待交、平台没设截止 | 学习通与旧版：建事务并推送；新版：只在页面显示 |
| 新的、截止时间没确认到 | 先只存作业，页面显示「截止时间未确认」；下次确认到再建。平台显示还有剩余时间（`has_time_left`）的，超过 `UNVERIFIED_GRACE_HOURS` 按没有截止时间建；没显示的一直等到确认，免得把早就截止的旧作业当成新的 |
| 已经逾期，或已交，或状态不认识 | 只存作业，不建事务 |
| 截止时间变了（两次都有值） | 更新事务，记原定时间与改期次数，推送「改期」；已过期的事务，新截止在未来时恢复为待确认。新版单元做完一个小任务，或原截止已过去而换成下一个小任务的，只更新、不算改期 |
| 截止时间从无到有，或被取消 | 更新事务，不推送 |
| 变成已交 | 活跃或已过期的事务改为已完成，清掉延后；记 `submitted_at` |
| 早已交了，事务却是待确认（撤销批量忽略） | 改为已完成；用户点「恢复」变成已确认的保留 |
| 已完成的又变回待交或退回 | 截止不在过去：事务恢复为待确认、未读，`return_count` 加一，推送「退回重做」 |
| 连续 `REMOVED_AFTER_COMPLETE_SYNCS` 次完整同步没出现 | 删作业；活跃的事务改为已忽略 |
| 用户已忽略的事务 | 只更新字段；不恢复、不推送 |
| 没有事务的作业后来满足「新的」条件（如延长截止） | 按新作业建事务 |

- 首次同步，或一次新增超过 `MAX_SINGLE_PUSHES` 条：不逐条排队，排一条「作业汇总」。一条都没有时不发。
- 事务字段只在**平台的值变了**时更新，用户在看板上改过的不被覆盖。只写 `deadline_at`，不写 `start_at`。
- 事务内容：`origin` 为平台；`group_id=None`；`title` 为「课程 · 作业」（课程过长先截课程，总长不超过 `MAX_TITLE_LENGTH`）；`category=DEADLINE`；`status=PENDING`、`confidence=1.0`、`is_relevant=True`、未读；`urgency` 用 `decide_urgency`，不低于 `DIGEST`；`summary` 写课程、单元、必修进度；`action_required` 写「在学习通提交」一类；`fingerprint`、`source_text` 为空串。
- 日志只写 user_id、平台、错误类名、条数与耗时。

## 5. 事务来源、已完成与推送（B）

```python
# service/notify_service.py
async def enqueue_returned(self, user_id, session, item: NoticeItem, return_count: int) -> None
async def enqueue_study_event(self, user_id, session, kind: NotifyKind, platform: StudyPlatform, stamp: int) -> None
    # kind 只能是 STUDY_SUMMARY / STUDY_ACCOUNT；stamp 进去重键：汇总用本次同步时刻，账号提醒用 state_changed_at
async def deliver_study_events(self, user_id: int, platform: StudyPlatform) -> int
```

- 所有「手动新建」的判断改看 `origin`。群消息专有的逻辑（指纹、归并、few-shot、来源消息、QQ 筛选）只认 `origin == GROUP`；「已逾期未处理」包含学习平台的事务，不含手动的。`ItemView` 增加 `origin`、`source_label`（`SOURCE_LABELS`；群消息仍是群名）。`ManualItemService` 写 `MANUAL`。
- 已完成：不提醒、不进收件箱与今天，进已归档；日历与 ICS 不含它；批量、撤销、纠正、延后遇到它不出错。用户仍可手动忽略或恢复。
- 平台事务的确认、忽略、纠正照常可用，但不进 few-shot。
- 推送与邮件：平台事务带「来源: 学习通」（与「手动新建」同一字段、同一位置），HTML 模板同样。退回、汇总、账号提醒三种类型都由 `retry_failed` 补发：正文按数据库**现在**的内容重建，已解绑、已恢复正常或已没有未交作业时撤销不发。汇总发出后 `REMINDER_QUIET_AFTER_IMMEDIATE_HOURS` 内不对其中的作业再发截止提醒。
- 账号提醒的正文写平台名、出了什么问题、去哪个页面处理；不写账号。
- 每日摘要：在原内容后加一段「近期作业」，列 `DIGEST_STUDY_DAYS` 天内截止且没交的；当天没有新事务但有这种作业时也发；两段里同一条不重复。
- 数据导出：事务加 `origin`；新增 `study`（平台、账号状态、作业列表），不含账号、密码、会话；格式版本加一。
- `seed_demo.py` 写 `origin`，并加两个平台的演示账号（无密码、会话为空）与作业，覆盖待交、逾期、已交、退回、无截止、新旧版 U校园；数据虚构。`migrate_sqlite_to_pg` 等按表枚举的工具与测试一并核对。

## 6. 监督页（C）

`service/study_page_service.py`：

```python
class StudyPageService:
    async def load(self, user_id: int, platform: StudyPlatform, *, status: StudyTaskFilter, view: StudyView,
                   course_key: str | None) -> StudyPage: ...
```

`UserSettingsService.get_study_view(user_id, platform)` / `set_study_view(user_id, platform, view)`；`NavCounts` 增加 `chaoxing`、`unipus`（默认 0，用 `study_dao.count_open`，不受 QQ 筛选影响）。

口径：「待交」= `OPEN_TASK_STATES`，且不是逾期超过 `STALE_OVERDUE_DAYS` 天的；「已交」= `SUBMITTED`；「全部」不过滤。`submitted_this_week` 按 `submitted_at` 落在本周（周一起，本地时区）。

| 路由 | 说明 |
|---|---|
| `GET /study/{platform}?status&course` | 页面；平台不认识 404，参数非法 422；课程不存在按空结果 |
| `POST /study/{platform}/view` | 记住布局；平台不支持的 422 |
| `POST /study/{platform}/bind` | 账号密码；`WindowRateLimiter(BIND_MAX_PER_WINDOW, BIND_WINDOW_SECONDS)` 按用户 |
| `POST /study/chaoxing/qr` | 取新二维码；`CooldownLimiter` |
| `GET /study/chaoxing/qr/image`、`GET /study/chaoxing/qr/status` | 只读内存；没有 404；`Cache-Control: no-store`；图片类型只放行 png / jpeg |
| `POST /study/{platform}/sync` | 后台同步；冷却 `MANUAL_SYNC_COOLDOWN_SECONDS` |
| `POST /study/{platform}/unbind` | 二次确认（`<details>` 或确认页），写明后果 |
| `GET /study/{platform}/status` | JSON：`state`、`is_running`、`last_success_at` |

- 样子以 `docs/design/study/*.png` 为准，但：列表行没有勾选框和星标；顶部数字用图 1 的单行，已逾期不为 0 时标红；布局切换用图 3 的浅蓝选中样式、带图标；U校园旧版的课程表头写「状态」；品牌名、图标、数字以代码为准；U校园只有账号密码，没有扫码。
- 侧栏「日历」之后加「作业」组：学习通、U校园，右侧是待交数。
- 每种账号状态都有说明与下一步按钮。异常时保留旧数据并写「数据截至 …」；没绑定、首次同步中、确实没有作业三种空状态文字不同，**任何异常都不能显示成「没有作业」**。
- 绑定页写明：只读取作业；密码加密保存，但部署这个站点的人技术上能解开；扫码不保存密码，登录失效后要重新扫；这不是官方接口，可能失效或触发平台的安全验证。
- 密码框不回填；失败后账号可以保留；账号脱敏显示。错误文案按错误类型写固定文字，不显示平台返回的原文。
- 平台来的课程名、标题一律自动转义。「去平台」用 `target="_blank" rel="noopener noreferrer"`，只渲染 https 地址。
- 进度用 `<progress>`。二维码与首次同步用 `js/poll.js`；没有 JS 时有「刷新」链接。
- 详情页（`_item_detail.html`）、列表行、工具栏：平台事务显示来源平台、去监督页的链接，不显示置信度与来源消息；「已完成」有自己的说明。

## 7. 文件归属

| 人 | 文件 |
|---|---|
| A | `manager/study/`（除 `types.py`）、`consts/chaoxing_consts.py`、`consts/unipus_consts.py`、`tests/test_study_chaoxing.py`、`tests/test_study_unipus.py`、`tests/test_study_http.py`、`tests/fixtures/study/` |
| S | `dao/study_dao.py`、`service/study_account_service.py`、`service/study_sync_service.py`、`manager/egress.py`、`app_context.py`、`scheduler.py`、`tests/test_study_account_service.py`、`tests/test_study_sync_service.py`、`tests/test_study_dao.py`、`tests/study_support.py`（假客户端，C 也可用）、`tests/test_egress.py`、`tests/test_scheduler_isolation.py` |
| B | `dao/item_dao.py`、`dao/feedback_dao.py`、`dao/notification_dao.py`、`service/{notify,mail_template,manual_item,item,item_state,bulk,feedback,calendar,calendar_view,account_data}_service.py`、`service/agenda.py`、`service/dashboard_service.py`（除 `NavCounts`）、`tools/`、`consts/compose_consts.py`、对应的现有测试、`tests/test_study_migration.py`、`tests/test_study_notify.py`、`tests/test_item_origin.py`、`tests/test_tenant_isolation.py`、`tests/test_multi_user_migration.py` |
| C | `service/study_page_service.py`、`service/user_settings_service.py`、`dashboard_service.py` 里的 `NavCounts` 与 `_count_nav`、`api/`（含模板、静态文件、图标）、`tools/icons/`（仓库根目录）、`tests/web_support.py`、`tests/test_permission_matrix.py`、`tests/test_study_web.py`、`tests/test_study_page_service.py`、页面类的现有测试 |

端口：B 8111，C 8112。README 由协调者改。

## 8. 验收

- A：正常、空列表、登录页、验证码、密码错误、结构变化、分页、互评、越界跳转、跳转过多、超大响应、Cookie 不跨域、`repr` 与日志不含凭据。
- S：第 4 节表格逐行有测试；另有首次汇总一条、重复同步不重发、部分失败不误删、忽略后不复活、两个用户隔离、并发同步只跑一次、同步途中解绑或重新绑定、密码错误只发一条提醒并停止登录、超时关闭客户端。
- B：升降级往返与回填、每处来源判断、已完成不提醒、三种新推送与补发、摘要、导出不含凭据、旧测试全过。
- C：每种账号状态、三种布局、三个标签、课程筛选、无 JS 流程、CSRF、404 / 422、限频、别人的数据看不到、页面不含凭据、CSP 与减少动效的现有检查。桌面与手机宽度、明暗主题截图对照效果图。
