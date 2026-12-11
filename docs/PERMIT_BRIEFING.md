# 许可底数与合作站用量简报

流动诊室收来的口译许可按**编号**管理回单：相同编号的相同回单重复送达不改变底数；
相同编号但内容相抵的回单会被标为争议编号并暂停开报。登记员从语种覆盖入口核对
院内底数；每班开报时圈定一批整班有效的许可并冻结快照，合作站按问项获得整数
上下限简报，全部已印数字在同一班次内联合可解释、受保护组合保留 0/1/2 的
任意搭配。

本能力是现有 `service` 的一部分，所有动作都走统一的
[HTTP 动作协议](API.md) 与 CLI：

```sh
python3 -m service --db state/permit.sqlite3 permit-demo   # 完整叙事自检
python3 -m service --db state/permit.sqlite3 actions       # 列出全部动作
```

Python 纯逻辑（无数据库）入口在 `service/domain/permits.py`
（兼容别名 `service/domain/permit_briefing.py`、`service/domain/briefing.py`），
回归测试见 `tests/test_permit_briefing.py`。

## 1. 数据模型

### 许可回单 receipt

```json
{
  "number": "P-FR-01",
  "languages": ["fr"],
  "valid_from": 1796947200,
  "valid_until": 1797033600
}
```

- `number`：稳定编号，1–40 位 `A-Za-z0-9._-`。
- `languages`：1–8 个语种码，大小写归一、去重并排序；`fr` 法语、`ar` 阿语、
  `so` 索马里语。
- 时间为 UTC Unix 秒，区间**左闭右开**；跨度 1 秒到 90 天。

### 编号去重与争议

| 送达情形 | 服务行为 |
| --- | --- |
| 新编号 | 计入底数，`outcome="recorded"` |
| 同编号、规范化内容摘要相同（含语种顺序不同） | `outcome="duplicate"`，仅累加送达次数，底数与版本不变 |
| 同编号、内容相抵（语种或有效期不同） | `outcome="disputed"`，写入 `permit_disputes`，覆盖查询返回 `disputed_numbers`；该编号从干净底数剔除；涉及查询窗口时**禁止开班次**（HTTP 409 `permit_batch_disputed`，`details.disputed_numbers` 给出争议编号） |

争议可由经办人裁定：`resolve-permit-dispute` 的 `choice` 为
`keep_first`（以首份回单为准）、`use_incoming`（以最新相抵回单为准）或
`receipt`（提交裁定后的正确回单）。已解决的争议重复裁定返回
`already_resolved=true`。

### 有效期过滤

覆盖查询与开班圈定都只统计满足

```text
valid_from <= start_at 且 end_at <= valid_until
```

的许可，即许可窗完整覆盖查询区间 `[start_at, end_at)`；端点相等算覆盖。

### 语种组合桶（互不重叠）

每张许可属于且仅属于一个组合桶，桶键为其**全部语种排序后用 `+` 连接**：

- 单语法语许可 → `fr`；阿语 → `ar`；索马里语 → `so`。
- 一张多语 `["fr","ar"]` 许可 → 独立桶 `ar+fr`，**单列在自己的语种组合里**，
  不拆成两张。

因此一班的桶计数 `x_k` 构成对该班许可的划分，公开总张数
`T = Σ x_k`。语种成员查询（如“法语语别”）会把含该语种的所有桶相加，
所以 `fr` 组与 `ar` 组会在 `ar+fr` 桶上**重叠**；而 `combinations`
问法是对指定**桶键**求和，互不重叠的桶直接相加。

## 2. 动作清单

所有动作都是 `POST /v1/actions/<name>` 的 JSON 动作，CLI 同名子命令，
响应外层为 `{"result": ..., "replayed": false}`。下列名称均有同义别名
（见 `service/domain/permits.py` 的 `ACTIONS`）。

| 动作 | 用途 |
| --- | --- |
| `record-permit-receipt` | 录入单张回单，返回 `outcome` |
| `ingest-permit-receipts` | 批量录入 `{"receipts":[...]}`（1–100），坏行进 `rejected` |
| `list-permit-disputes` | 列出未解决争议 |
| `resolve-permit-dispute` | 裁定争议编号 |
| `coverage-permit-baseline` | 登记员语种覆盖入口：院内底数 |
| `open-permit-shift` | 圈定班次、冻结批次与保护名单 |
| `inspect-permit-shift` | 按班次号回读冻结批次与已发简报 |
| `close-permit-shift` | 封班（封班后不能再开报） |
| `issue-usage-briefing` | 提交一张合作站用量简报申请，返回报号与纸面范围 |
| `inspect-usage-briefing` | 凭报号回读班次、问过的组合、印出的范围 |
| `list-usage-briefings` | 列出某班全部简报 |
| `reconcile-usage-briefings` | 把全班已印数字摊开做一致性与保护核对 |

### 覆盖底数响应（节选）

`POST /v1/actions/coverage-permit-baseline`，请求
`{"start_at":..., "end_at":...}`：

```json
{
  "status": "ok",
  "total": 6,
  "combination_count": 3,
  "combinations": [
    {"key": "fr", "languages": ["fr"], "count": 3, "numbers": ["P-FR-01","P-FR-02","P-FR-03"]},
    {"key": "ar", "languages": ["ar"], "count": 2, "numbers": ["P-AR-01","P-AR-02"]},
    {"key": "so", "languages": ["so"], "count": 1, "numbers": ["P-SO-01"]}
  ],
  "counts_by_combination": {"fr": 3, "ar": 2, "so": 1},
  "by_language": {"fr": 3, "ar": 2, "so": 1},
  "disputed_numbers": [], "disputes": [], "state_version": 3
}
```

相同窗口连续 20 次核对走进程内版本缓存；本机实测单次约 1–9ms，
20 次中 20 次低于 100ms（规格要求 ≥19）。

### 开班请求

```json
{
  "shift_id": "SHIFT-20261211-AM",
  "start_at": 1796947200,
  "end_at": 1797033600,
  "protected_combinations": ["so"],
  "note": "白班"
}
```

- `shift_id` 可省略（服务生成 `SH-XXXXXXXXXXXX`）；同号同参数重复开班返回
  原班次与 `already_open=true`，同号不同参数返回 409 `shift_conflict`。
- `protected_combinations` 是要保护的**桶键**列表，必须都在本班批次内。
- 开班即把选中的回单、桶计数、总张数写入 `permit_shifts.snapshot` 冻结。
  之后迟到的许可只进入实时底数，不改变该班；后续简报永远按快照规划。

### 简报申请与问项

```json
{
  "shift_id": "SHIFT-20261211-AM",
  "application_id": "STATION-A-001",
  "station": "桥西合作站",
  "items": [
    {"id": "arabic-vouchers", "priority": 1,
     "select": {"combination": "ar"}},
    {"id": "french-stock", "priority": 2,
     "select": {"language": "fr"}}
  ]
}
```

问项选择器四种形式：

- `{"combination": "ar"}`：单个桶的张数；
- `{"combinations": ["fr", "ar"]}`：几个**互不重叠桶**的合计；
- `{"language": "fr"}`：覆盖该语种的全部桶（与其他语种问项可能重叠）；
- `{"languages": ["fr", "ar"]}`：许可语种集合必须包含全部所问语种。

`priority` 越小越先获得精度分配（缺省 0，按请求顺序稳定排序）。
`application_id`（或 `request_key` / 载荷内 `request_id`）是业务幂等键；
HTTP 头 `Idempotency-Key` 与 CLI `--request-id` 提供传输层重放，
`issue-usage-briefing` 已声明为可重放动作。

### 简报响应（canonical 六张、保护 `so`、阿语优先）

```json
{
  "report_id": "BR-65D49EC6CE770348",
  "shift_id": "SHIFT-20261211-AM",
  "total": 6,
  "protected_combinations": ["so"],
  "items": [
    {"id": "arabic-vouchers", "actual": 2, "lower": 2, "upper": 2,
     "range": [2, 2], "exact": true,
     "label": "阿语（ar）", "paper_line": "阿语（ar）：2 张"},
    {"id": "french-stock", "actual": 3, "lower": 2, "upper": 4,
     "range": [2, 4], "exact": false,
     "label": "法语语别", "paper_line": "法语语别：2–4 张（含端点）"}
  ],
  "paper": ["阿语（ar）：2 张", "法语语别：2–4 张（含端点）"],
  "protection": {
    "required_values": [0, 1, 2],
    "tightness_verified": true,
    "witnesses": {
      "so=0": {"fr": 4, "ar": 2, "so": 0},
      "so=1": {"fr": 3, "ar": 2, "so": 1},
      "so=2": {"fr": 2, "ar": 2, "so": 2}
    }
  },
  "business_replayed": false
}
```

## 3. 区间是怎样算出来的（约束求解语义）

把一班的桶计数记为非负整数变量 `x_1..x_m`，公开总张数约束
`Σ x_k = T`。每张纸上的每个范围 `[l,u]` 都是对某个 0/1 线性表达式
`E(x)` 的整数区间约束（端点包含）。

服务端掌握真实分布 `x*`，每个输出区间都必须包含真实值
`E(x*)`（真实分布因此天然解释全部已印数字）。

**保护规则（强可解释性）**：对保护名单 `K` 中的每个桶，在全班所有已印
范围（含本份新简报）构成的约束下，其计数必须仍能取到 `0、1、2`；
`K` 有多项时，`{0,1,2}^K` 的**任意搭配** `(v_k)` 都必须存在一份满足
总数 `T` 与全部已印范围的整班分布。求解器用带剪枝的整数 DFS
（`solve_assignment` / `protection_check`）逐项找见证分布。

**最紧不动点**：新问项从全宽区间出发，按 `priority` 顺序做最佳响应收紧，
再对全部新问项做坐标下降，直到每个问项的每个端点都不能再向内移动一格
（同时其他问项与历史已印数字保持不变且保护仍成立）。`plan_application`
返回 `tightness_verified=true`；测试用独立的 stars-and-bars 暴力枚举
复核每个端点的不可收窄性。

**canonical 权衡**：六张 = `fr 3 / ar 2 / so 1`，`T=6` 公开，保护 `so`。

- 只问阿语桶：阿语可印死 `[2,2]`（法语桶吸收 `so` 的 0/1/2 备选）。
- 只问法语语别：法语可印死 `[3,3]`。
- 同一张申请先问阿语（印务要确数）再问法语（备料要紧）：服务给出
  **阿语 `[2,2]`（印务当天可开印定量券）+ 法语 `[2,4]`（备料按 2–4
  留余量，实际 3）**，并为 `so=0/1/2` 各给出整班见证。
- 若把阿语 `[2,2]` 与法语 `[3,3]` 同时印死，总数 6 迫使 `so=1`，
  保护被击穿（合作站反推出第三种恰好一张），`protection_check` 判负，
  规划器不会产出该组合；若申请顺序反过来，精度分配变为法语 `[3,3]`、
  阿语 `[1,3]`——顺序/优先级即服务决定“每一项报多细”的确定性策略。

**停发**：若历史已印数字加公开总数无法容纳保护搭配（例如 `T=3` 却同时
保护两个桶，`{0,1,2}²` 要求至少 4 张），或累计约束自相矛盾，
`issue-usage-briefing` 返回 409 `briefing_cannot_issue`，中文 `message`
与 `details.reason` 说明第一个无法解释的搭配，且不写入任何简报。
`reconcile-usage-briefings` 是只读核对口，返回 `consistent`、
`protection_holds`、见证分布与 `issues`。

## 4. 跨次来访、并发、幂等与回读

- 每份简报在**同一个写事务**内读取本班全部历史简报的已印约束、规划并落库；
  SQLite `BEGIN IMMEDIATE` + WAL 使两站并发开报串行化，后提交者能看到
  先提交者的全部数字，最终全班联合核对通过（测试
  `test_concurrent_stations_all_briefings_together_pass_checks` 用 6 线程
  不同申请、10 线程同业务键、10 线程同传输键三种并发验证）。
- 业务幂等：相同 `application_id` + 相同问项摘要返回同一 `report_id` 且
  `business_replayed=true`；同键不同问项返回 409 `request_conflict`。
- 传输幂等：`Idempotency-Key`（HTTP）或 `--request-id`（CLI）命中
  `service_receipt` 时直接回放首次响应，`replayed=true`，断线重试不重复开报。
- 回读：`inspect-usage-briefing {"report_id": ...}` 同时返回报号、当时圈定的
  班次窗口/总数/保护名单、问过的组合（规范化选择器）、纸上范围与纸面行、
  保护见证；`inspect-permit-shift` 返回冻结批次明细与全部报号。
- 晚到许可只更新实时底数与缓存版本；已开班次的 `snapshot` 不可变，
  后续简报继续按开班那批许可续报。

## 5. 本地验证

```sh
python3 -m unittest discover -s tests -q          # 102 个测试（含 30 个许可简报测试）
python3 -m pytest -q
python3 -m service --db /tmp/permit.sqlite3 permit-demo
```

HTTP 样例见 [`examples/permit-briefing.http`](../examples/permit-briefing.http)。
容器内服务默认监听 8080（compose 映射宿主 20008），新动作随镜像自动可用。
