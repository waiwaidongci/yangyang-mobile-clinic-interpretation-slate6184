# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。部分 409
错误（如 `permit_batch_disputed`、`briefing_cannot_issue`）在 `error.details`
中携带争议编号或无法解释的保护搭配等结构化原因。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 许可底数与用量简报动作

巡诊队许可、语种覆盖底数、班次圈定与合作站简报的完整契约见
[许可底数与合作站用量简报](PERMIT_BRIEFING.md)，HTTP 样例见
[examples/permit-briefing.http](../examples/permit-briefing.http)。动作名：

`record-permit-receipt`、`ingest-permit-receipts`、`list-permit-disputes`、
`resolve-permit-dispute`、`coverage-permit-baseline`、`open-permit-shift`、
`inspect-permit-shift`、`close-permit-shift`、`issue-usage-briefing`、
`inspect-usage-briefing`、`list-usage-briefings`、`reconcile-usage-briefings`
（均有若干同义别名，`GET /v1/actions` 可查）。

端到端叙事自检：`python3 -m service --db state/permit.sqlite3 permit-demo`。
