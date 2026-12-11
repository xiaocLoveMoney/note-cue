# 测试样例

`sample_events.jsonl` 与 `sample_notices.json` 是**手写的合成数据**，不是真实录制：群号、QQ 号、人名、内容均为虚构。
它们只按 OneBot 11 标准构造，用于单元测试与 `mock_onebot_server` 演示。接入层恢复后，用 M0 录制并经
`sanitize_fixture` 脱敏的真实事件校正字段细节。

- 群 `900000001`：班级群（full）
- 群 `900000002`：年级通知群（notice_only）
- 群 `900000003`：二手交易群（ignore）
- 登录账号（「我」）：`800000001`
