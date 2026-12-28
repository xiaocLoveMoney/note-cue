# B 完成报告：事务来源、已完成状态、推送与摘要

**结果**：契约第 5 节全部实现；我跑过的测试里只剩 3 条不过，都由 C 新增的导航入口与计数引起（见「要别人配合」）。

**改动**
- 推送：`notify_service.py` 三个新方法、补发、撤销、汇总后的提醒静默、摘要的「近期作业」；`mail_template_service.py`、`mail_templates/notice.html`；`notification_dao.py` 加 `list_queued_by_kind`、`get_latest_sent_at`。
- 新文件 `service/study_notice.py`（契约没列）：汇总、账号提醒、近期作业的正文，纯函数。
- 来源与已完成：`item_dao`、`feedback_dao`、`agenda`、`dashboard_service`（`ItemDetail.is_done`、`_is_overdue`）、`bulk_service`、`calendar_service`、`manual_item_service`；`item_state_service`、`feedback_service` 只改说明。
- 导出版本 3；`seed_demo.py` 加两个平台的演示账号与 10 份作业（`next_sync_at` 为空，跑起来不会自动连平台）；`compose_consts` 的 `MANUAL_SOURCE_*` 换成 `ITEM_SOURCE_FIELD`。
- 经协调者同意：`CalendarSyncState.DONE`、`SYNC_LABELS`、`test_board_web.py` 的两个 seed_demo 用例。
- `tests/e2e/world.py` 的 `BASE_REVISION` 要跟着改，已改为 `a5c8d2e7f914`。
- 测试：新增 `test_study_notify`（37 条）、`test_study_migration`、`test_item_origin`；更新隔离、导出、手动、日程、状态用例。

**验证**
- 相关的现有与新增测试分组跑过（SQLite），除下面 3 条外全过；`ruff check`、`ruff format --check` 通过。
- 用 `git archive HEAD` 的旧代码与新代码各渲染 10 条群消息 / 手动新建的推送与邮件（标题、正文、主题、纯文本、HTML），逐字节一致。

**没验证**：PostgreSQL（没设 `TEST_DATABASE_URL`）；e2e 升级演练；真实邮箱里的显示；全量测试。

**要别人配合**
- C：`test_query_performance.py` 的 `NAV_QUERIES` 2→3 与 `MAX_DETAIL_QUERIES`（`_count_nav` 多查一次作业数）；`test_web.py::test_shell_keeps_every_entry…` 的导航清单。请确认多一次查询可接受后再改数字。
- 协调者，README：邮件类型加「退回重做」「作业汇总」「平台账号」；字段「来源」的取值加「学习通」「U校园」；后两种新邮件只有 环境、类型、标题、来源（账号提醒另有 需要做、摘要），没有事务编号；汇总后接 `--- 还没交的作业 ---`，每行 `[截止时间] 课程 · 作业`。
- 协调者，README：每日摘要末尾可能多一段 `--- 7 天内截止、还没交的作业 ---`，主题变为「N 条，近期作业 M 份」或「近期作业 M 份」；已归档含「已完成」；导出版本 3（`origin`、`study`）。

**契约没写、我定下的**
- 用户忽略过的作业不进汇总与近期作业；两处最多列 20 份，标题写真实总数。
- 对「全部事务」「已加星标」点「全部确认」时跳过已完成的，否则交过的作业会重新提醒；在「已归档」点恢复、或专门筛出已完成的才包括。
- 纠正已完成的事务，保持已完成。
- 汇总只让发过它的渠道静默，且只管汇总发出前已有的作业；解绑后重新绑定的，旧汇总撤销。
- 退回按紧急推送，汇总与账号提醒不按紧急。
- 整封都是平台内容的 HTML 邮件换了页脚；其余邮件页脚不变。
