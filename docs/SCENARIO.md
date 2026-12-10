# 流动诊室的多语口译回呼候选的操作演示

在工程根目录对新库运行 `python3 -m service --db state/demo.sqlite3 demo`。输出逐步列出结构化响应。使用 `python3 -m service actions` 获取其余操作，`rank-interpreter-callbacks` 是一个可单独调用的业务入口。按下表准备前置状态后，再执行该动作。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `stage-interpreter-coverage` | `accepted` |
| 2 | `publish-callback-roster` | `version` |
| 3 | `measure-interpretation-consent` | `revision`、`incident_count` |
| 4 | `rank-interpreter-callbacks` | `status`、`revision` |
| 5 | `measure-interpretation-consent` | `revision`、`opened` |
| 6 | `diagnose-incidents` | `incident_count` |
| 7 | `release-callback-list` | HTTP 409 |
| 8 | `rank-interpreter-callbacks` | `status`、`options` |
| 9 | `measure-interpretation-consent` | `revision`、`closed` |
| 10 | `compare-invariant-residuals` | `changed_rule_count` |
| 11 | `rank-interpreter-callbacks` | `status`、`revision` |
| 12 | `release-callback-list` | `status`、`revision` |
| 13 | `inspect-release` | `current_validity` |
| 14 | `diagnose-incidents` | `incident_count` |
