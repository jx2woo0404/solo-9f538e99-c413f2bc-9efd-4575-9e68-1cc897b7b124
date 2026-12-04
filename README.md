# 纽约 01:30 CronJob 补跑演练（FastAPI + SQLite + Docker Compose）

控制器恢复后，值班员需要补跑**纽约当地每天 01:30** 的 Kubernetes 巡检。
本仓库用 FastAPI + SQLite 在本地做了一个可反复演练的 CronJob 补跑台：

- 在 `/docs` 填写**停摆区间**与**补跑时限**，然后**推进虚拟时钟**；
- 正确处理 2026 年纽约秋季拨回日（**2026-11-01**）的**两个 01:30**，它们对应
  两个不同的 UTC 瞬间，分别建一个 Job；
- 每个计划时刻**最多建一个 Job**（确定性命名 + 数据库唯一键 + 先查后建对账）；
- 超过补跑时限仍未建成的计划点**跳过**；
- 可注入两类故障并重启控制器：
  1. 创建请求**未落库就断开**；
  2. Job **建成后丢失回执**；
- 恢复按**轮（round）**进行，每轮可设 **API Server 调用额度**，查询与创建都扣额度，
  用尽即停、下一轮继续；
- **受限巡检（可选）**：轮次可指定 Job 所用 ServiceAccount、目标命名空间与**独立的
  授权核查次数上限**；控制器通过 HTTP 发 SubjectAccessReview 核查 pods/events 的
  list 授权（集群级允许覆盖全部目标命名空间；集群拒绝后逐命名空间降级核查），
  无获准项暂缓建单、有获准项才创建只巡检获准资源的受限 Job；
- 查询接口展示**各计划点是否实际建成**以及**每一轮的逐次调用台账**（含授权核查）。

---

## 一、做成了什么（交付内容）

### 1. 双 01:30 的时区建模（本题核心）

美国夏令时在 11 月第一个周日 02:00（EDT, UTC-4）拨回 01:00（EST, UTC-5）。
2026-11-01 当天纽约挂钟 `01:30` 出现两次，`app/timeplan.py` 用标准库 `zoneinfo`
（PEP 495 `fold`）把它们映射为两个不同的 UTC 瞬间：

| 纽约本地 01:30 | 时区 | UTC 偏移 | fold | 对应 UTC 瞬间 | 稳定 Job 名 |
|---|---|---|---|---|---|
| 第一次（拨回前） | EDT | UTC-4（-240 分钟） | 0 | **2026-11-01 05:30:00Z** | `inspect-ny-20261101t0530z` |
| 第二次（拨回后） | EST | UTC-5（-300 分钟） | 1 | **2026-11-01 06:30:00Z** | `inspect-ny-20261101t0630z` |

每个瞬间生成稳定的 `slot_uid`（如 `0130-20261101T0530Z`）与 Job 名；
多日计划（如 `2026-10-31 / 11-01 / 11-02`）共 4 个时刻，相邻日偏移也正确
（10-31 仍 EDT 05:30Z，11-02 已是 EST 06:30Z）。

### 2. 两个 FastAPI 服务、两个 SQLite 库（对应“控制器 ↔ API Server”）

| 服务 | 入口 | 端口 | 数据库 | 职责 |
|---|---|---|---|---|
| `api`（模拟 Kubernetes API Server） | `app/api_server.py` | 8001 | `/data/k8s_api.db` | 实现 Batch/v1 Job 的 `GET 列表（labelSelector）/ POST 创建 / GET 单个`；Job 表 `name` 主键 + `drill/slot-uid` 唯一；记录 API 请求日志；提供 `/sim/jobs`、`/sim/requests`、`/sim/reset` |
| `controller`（演练控制器） | `app/main.py` | 8000 | `/data/controller.db` | `/docs` 操作面；场景配置、虚拟时钟、故障注入、轮次执行、重启、全部查询与 Markdown 报告 |

控制器通过真实 HTTP（`httpx`）调用 API 服务，Compose 内地址为
`http://api:8001`，本地双进程为 `http://127.0.0.1:8001`。
**控制器重启不触碰 API 库**——这是“建成后丢回执，重启后靠查询对账去重”的基础。

控制器 SQLite 表：`config`（场景参数）、`clock_state`（虚拟时钟）、
`schedule_slots`（计划点与状态）、`rounds`（轮次与额度用量）、
`api_calls`（逐次调用台账：查询/创建、HTTP 状态、结果、是否实际发出、扣费）、
`fault_state`（故障武装状态）、`controller_events`（启动/重启/配置/时钟事件）。
所有状态落盘，进程重启后完整恢复。

### 3. 轮次、额度与过期规则（`app/reconcile.py`）

每轮 `POST /api/controller/round {"quota": N}`：

1. **过期清扫（本地决策，不扣 API 额度）**：已到点但未建成、且当前虚拟时钟
   `now > catchup_deadline` 的计划点标记 `skipped_expired`；尚未到点的不处理。
2. 按 UTC 顺序取到点且可重试（`scheduled/failed/uncertain`）的计划点。
3. 每个计划点**先查询**（按 `drill/slot-uid` 标签）：
   - 查到 Job → 直接对账为 `created`（`reconciled_by_query`），不再创建；
   - 查不到 → **再创建**；
   - 每次查询/创建尝试都扣 1 额度（失败调用也记录、也扣费）；
   - 每次调用前检查额度，用尽立即结束本轮，轮次状态 `quota_exhausted`，
     未完成动作下一轮（可设新额度）继续。

### 4. 两类故障注入与重启恢复（`app/k8s_client.py`）

| 故障模式 | 精确语义 | 控制器状态流转 | 重启后行为 |
|---|---|---|---|
| `disconnect_before_write` | 下一次创建在**发出请求之前**模拟连接断开（台账 `request_sent=0`）；API 收不到请求、无 Job、无 POST 日志 | 该点 `failed` | 重启后下轮查询为空 → 重新创建成功；API 中最终只有 2 个 Job，无重复 |
| `drop_response_after_commit` | 下一次创建的 POST **真实到达 API 并 201 落库**，但成功回执被丢弃，客户端抛“回执丢失”（台账保留 `http_status=201`） | 该点 `uncertain` | 重启后下轮只发 1 次查询即 `ok_found` → 对账 `created`；**不再 POST**，每时刻仍只有 1 个 Job |

重启方式有两种，状态都在 SQLite：

- `/docs` 调 `POST /api/controller/restart`（进程内重载运行时并写事件）；
- 真实进程重启：`docker compose restart controller`（或自测脚本在本地
  kill 并重新拉起控制器 uvicorn 进程，已实测）。

### 5. 查询视图

- `GET /api/overview`：配置 + 时钟/停摆状态 + 各状态计数 + 全部计划点 + 轮次 + 故障 + 事件；
- `GET /api/slots`：每个计划点的 UTC 瞬间、时区缩写/fold、Job 名、状态、实际 Job、所属轮次；
- `GET /api/rounds` 与 `GET /api/rounds/{id}`：每轮额度、已用调用数、查询/创建分项、逐次台账；
- `GET /api/calls?round_id=&slot_uid=`：全部 API 调用明细；
- `GET /api/report`：直接返回中文 Markdown 演练报告（计划点表 + 每轮调用表）；
- 模拟 API 侧 `GET http://localhost:8001/sim/jobs`、`/sim/requests` 可独立核对“是否真的建成/请求是否到达”。

### 6. 受限巡检与授权核查（本次新增）

值班员在 `/docs` 的 `POST /api/controller/round` 请求体中可选填写 `inspection`：

```json
{
  "quota": 20,
  "note": "受限巡检轮",
  "inspection": {
    "service_account": "inspector-sa",
    "target_namespaces": ["team-a", "team-b"],
    "auth_check_quota": 6
  }
}
```

- `service_account`：补跑 Job 使用的 ServiceAccount（位于 Job 所在命名空间，
  即演练配置中的 `namespace`，默认 `inspection`）；
- `target_namespaces`：本轮要巡检的命名空间（自动去重、排序，RFC1123 校验）；
- `auth_check_quota`：本轮**授权核查（SubjectAccessReview）次数上限**，
  按实发次数**单独计数**，与 Job 查询/创建的 `quota` 互不占用；额度用尽而未发出的
  核查项结论为 `unverified`（未核实），不计入实发次数。

**模拟 Kubernetes API 的 RBAC 配置**（`http://localhost:8001/docs`，标签「RBAC 模拟」）：

```bash
# 集群级允许（覆盖全部目标命名空间）
curl -X POST localhost:8001/sim/rbac -H 'Content-Type: application/json' -d '{
  "subject":{"namespace":"inspection","name":"inspector-sa"},
  "scope":"cluster","resource":"pods","verb":"list","allowed":true}'
# 命名空间级允许（仅对该命名空间生效）
curl -X POST localhost:8001/sim/rbac -H 'Content-Type: application/json' -d '{
  "subject":{"namespace":"inspection","name":"inspector-sa"},
  "scope":"namespace","namespace":"team-a","resource":"events",
  "verb":"list","allowed":true}'
# 查看/清空：GET /sim/rbac、POST /sim/rbac/reset
```

**核查编排（`app/authz.py`，资源固定 pods、events，动词固定 list）**：

1. 每个资源先发起一次**集群级** SAR（`resourceAttributes.namespace` 为空）；
2. 集群级 **allowed** 即覆盖所有目标命名空间，该资源不再发命名空间级 SAR；
3. 集群级 **denied**（或未核实）后，仍对每个目标命名空间单独发**命名空间级** SAR；
4. 每项最终结论三态：`allowed` / `denied` / `unverified`，回包逐项列出并附
   `source`（cluster_allow / namespace_sar）、是否实发、原因；`requests` 按发出
   顺序列出每一次实际核查请求。

**建单决策（`app/reconcile.py`）**：

- **至少一项 allowed**：创建使用该 ServiceAccount 的 Job
  （`spec.template.spec.serviceAccountName`），巡检脚本去掉全集群 `-A` 扫描，
  改为**逐命名空间**只执行获准资源的 `kubectl get pods/events -n <ns>`；
  未获准命名空间只打印 skip；授权矩阵写入注解 `drill/authz-snapshot`。
- **没有任何 allowed**（全 denied 或额度不足全 unverified）：本轮候选计划点
  置为新状态 `held_authorization`（可重试，非终态），**不发任何 Job API 调用、
  不建 Job**，回包与计划点 `last_error` 说明原因（含实发 SAR 计数）；
  调整 RBAC 或追加核查额度后重跑轮次即可继续。
- 授权核查每轮基于当前策略重新执行；SAR 与 Job 调用在同一台账中以
  `kind=authz/query/create` 区分，全轮 `seq` 连续，`/api/report` 含授权矩阵小节。

---

## 二、用 Docker Compose 启动（推荐交付方式）

前置：安装 Docker Engine 与 Compose v2（`docker compose` 子命令）。

```bash
# 在仓库根目录 /workspace
docker compose up --build          # 首次构建并启动 api(:8001) + controller(:8000)
```

启动后：

- 控制器演练台（**值班员操作入口**）：<http://localhost:8000/docs>
- 模拟 Kubernetes API 的 Swagger：<http://localhost:8001/docs>
- 健康检查：`curl http://localhost:8000/api/health`（控制器会顺带检查 api 可达性）

常用运维命令：

```bash
docker compose logs -f controller   # 看控制器日志
docker compose restart controller  # 真实重启控制器（SQLite 卷 drill-data 保留状态）
docker compose down                # 停止；数据卷保留
docker compose down -v             # 停止并删除演练数据库（彻底重置）
```

两个服务共用同一个镜像（`Dockerfile`，基于 `python:3.11-slim` + 锁版本依赖），
仅启动命令不同；两个 SQLite 文件都在命名卷 `drill-data` 的 `/data` 下
（`controller.db` 与 `k8s_api.db` 分离）。`api` 配置了 healthcheck，
`controller` 通过 `depends_on: condition: service_healthy` 等待 API 就绪。

---

## 三、没有 Docker 时的本地运行（本仓库自测采用的方式）

需要 Python 3.11+（系统自带 3.11 即可，时区数据用系统 `zoneinfo`）。

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

**方式 A：一键端到端自测（推荐先跑这个）**——脚本会自动用当前 Python 拉起
模拟 API 与控制器两个 uvicorn 进程（临时 SQLite 目录、随机端口），
并在故障场景中**真实 kill/重启控制器进程**：

```bash
.venv/bin/python scripts/self_test.py
# 可选：--docker 改用 docker compose；--base-url/--api-base 对接已运行的栈
```

**方式 B：手动起双进程，再按第四节在 /docs 操作**：

```bash
PYTHON=.venv/bin/python ./scripts/run_local.sh
# 控制器 http://127.0.0.1:8000/docs ，模拟 API http://127.0.0.1:8001
```

随后可对常驻栈跑远程模式自测（重启走 `/api/controller/restart` 端点）：

```bash
.venv/bin/python scripts/self_test.py --base-url http://127.0.0.1:8000 \
    --api-base http://127.0.0.1:8001 --report /tmp/selftest-remote.md
```

单元/逻辑测试（不依赖网络与 Docker，用临时 SQLite + 内存 Fake API）：

```bash
PYTHONPATH=. .venv/bin/python -m pytest tests/ -q
```

---

## 四、在 `/docs` 里的值班操作剧本（逐步）

打开 <http://localhost:8000/docs>（本地方式为对应端口的 `/docs`）。
`POST /api/drill/config` 的请求体已内置两个 Swagger 示例，默认示例就是
2026-11-01 拨回双时刻场景，可直接 Execute，也可改停摆区间与补跑时限。

### 步骤 1：填停摆区间与补跑时限，生成计划

`POST /api/drill/config`（默认值如下，等价于 Swagger 预填示例）：

```json
{
  "timezone": "America/New_York",
  "local_time": "01:30",
  "dates": ["2026-11-01"],
  "initial_clock": "2026-11-01T04:00:00Z",
  "outage_start": "2026-11-01T05:00:00Z",
  "outage_end": "2026-11-01T07:30:00Z",
  "catchup_deadline": "2026-11-01T12:00:00Z",
  "namespace": "inspection"
}
```

- `outage_start/outage_end`：控制器停摆区间（UTC），覆盖两个计划点
  （05:30Z、06:30Z）；
- `catchup_deadline`：补跑时限（UTC 绝对截止时刻）；
- 提交后返回两个 `slots`，含各自 UTC、`tz_abbr`、`fold` 与 Job 名；
  同时会清空上一轮演练在模拟 API 中的残留 Job。

> 若要演示“过期未建跳过”，把 `catchup_deadline` 改成早于恢复时刻，
> 例如 `2026-11-01T06:00:00Z`（Swagger 第二个示例）。

### 步骤 2：推进时钟到恢复时刻

`POST /api/clock/advance`：

```json
{ "to": "2026-11-01T07:30:00Z" }
```

也可用 `{"minutes": 120}` 相对推进。返回会提示是否跨过 `outage_end`、
哪些计划点变为到点。**时钟未到 `outage_end` 时跑轮次会被 409 拒绝**
（控制器仍在停摆区间）。

### 步骤 3（可选）：注入故障

- 模拟“创建请求未落库就断开”：`POST /api/fault`
  `{"mode": "disconnect_before_write", "one_shot": true}`
- 模拟“建成后丢回执”：`{"mode": "drop_response_after_commit", "one_shot": true}`
- 关闭：`{"mode": "off"}`

故障是一次性的，只作用于下一次创建；`GET /api/fault` 可查武装状态。

### 步骤 4：按额度跑恢复轮次

`POST /api/controller/round`，例如 `{"quota": 2, "note": "恢复第一轮"}`。
响应包含 `round`（状态、`calls_used`、摘要）、`calls`（逐次调用）、
`outcomes`（每个计划点的动作与结果）。

推荐节奏（与自测 S1 一致）：

1. 先 `quota=2` 跑第一轮：第一个时刻的“查询 + 创建”恰好用满 2 次，
   轮次 `quota_exhausted`，第二个时刻未开始；
2. 再 `quota=2` 跑第二轮：第二个时刻建成；
3. `GET /api/slots` 确认两个 `created`；`GET /api/overview` 看全貌；
   或直接 `GET /api/report` 看 Markdown 报告。

### 步骤 5：故障演练中的重启与补跑

- **断开场景**：武装 `disconnect_before_write` → 跑 `quota=4`
  （第一个点查询成功、创建断开记 `failed`；第二个点正常建成）→
  `POST /api/controller/restart`（或 `docker compose restart controller`）→
  再跑 `quota=2`：查询发现第一个点无 Job → 创建补跑成功。
- **丢回执场景**：武装 `drop_response_after_commit` → 跑 `quota=4`
  （第一个点 `uncertain`，但 API 侧 Job 已存在）→ 重启控制器 →
  跑 `quota=3`：只发 1 次查询即对账命中，不重复创建。

### 步骤 6：核对

```bash
curl -s http://localhost:8000/api/slots | python -m json.tool
curl -s http://localhost:8000/api/rounds | python -m json.tool
curl -s http://localhost:8000/api/rounds/1 | python -m json.tool
curl -s http://localhost:8000/api/report        # Markdown
curl -s http://localhost:8001/sim/jobs         # 模拟 API 中实际建成的 Job
curl -s http://localhost:8001/sim/requests     # API 收到的请求日志（佐证断开的 POST 未到达）
```

### 步骤 7（可选）：受限巡检轮

1. 在模拟 API 侧给 `inspection/inspector-sa` 配置授权（见上文「6. 受限巡检」的
   `/sim/rbac` 示例）；
2. `POST /api/controller/round` 携带 `inspection` 字段（Swagger 已内置
   `restricted_inspection`、`restricted_quota_one` 两个示例）；
3. 回包 `authorization.items` 逐项给出允许/拒绝/未核实，`authorization.requests`
   列出实际发出的 SAR；
4. 想演示**核查额度=1**：`auth_check_quota` 填 1，只会发出首个集群级 SAR，
   其余项全部 `unverified`，计划点 `held_authorization`；再到模拟 API 补授权后重跑；
5. 想演示**局部授权**：集群级显式 `allowed:false`，仅给某命名空间配命名空间级允许，
   观察降级核查与 Job 脚本中只出现获准的 `kubectl get ... -n <ns>` 命令。

---

## 五、实测结果（本环境真实执行）

实测环境：Linux 7.0（x86_64）、Python 3.11.2、FastAPI 0.115.6、
Uvicorn 0.34.0、httpx 0.28.1、Pydantic 2.10.4、pytest 8.3.4；
系统带 `America/New_York` 时区数据。

### 1. 自动化测试

- `pytest tests/ -q`：**20 passed**
  - `tests/test_timeplan.py`（7 项）：拨回日双瞬间/偏移/fold、Job 名稳定、
    相邻日偏移、多日排序、2025 年拨回同样双时刻、ISO 解析；
  - `tests/test_reconcile.py`（6 项）：双时刻额度跨轮、额度 1 卡在查询后、
    断开+重启+补跑、丢回执+重启对账去重、过期跳过、分阶段时钟部分过期；
  - `tests/test_authz.py`（7 项，本次新增）：集群级允许覆盖且少发 SAR、
    集群拒绝后逐命名空间降级、**核查额度=1 只发首个集群 SAR 其余未核实**、
    无获准项 held 后补授权重试、SAR 额度与 Job 额度独立计数、
    局部授权 Job 清单只含获准命令、不带 inspection 时旧行为不变。
  - 其中“重启”用关闭并重新打开同一 SQLite 文件模拟进程重启，
    内存 Fake API 跨重启保留 Job。

### 2. 端到端自测（真实 HTTP + 真实进程重启）

`scripts/self_test.py` 默认 `spawn-local` 模式自动拉起两个 uvicorn 进程，
**81/81 项检查全部通过**（退出码 0），覆盖 S0–S9：

| 场景 | 验证点 | 结果 |
|---|---|---|
| S0 | `/docs` 200 且含 Swagger；控制器与模拟 API 的 `/openapi.json` 含全部端点（含 SAR、`/sim/rbac`） | ✅ |
| S1 | 双 01:30 = 05:30Z(EDT,-240,f0)/06:30Z(EST,-300,f1)；额度 2 两轮续跑；API 恰 2 Job；重复轮次 0 调用不重建 | ✅ 15 项 |
| S2 | 截止 06:00、07:30 恢复：两点均 `skipped_expired`，0 调用、0 Job | ✅ |
| S3 | 截止 06:15/06:20 恢复：05:30 点过期跳过、06:30 点未到点保持 scheduled；推进后第二个也过期 | ✅ |
| S4 | **断开未落库**：台账 `request_sent=0`、API 仅 1 Job、POST 日志仅 1 条；**真实 kill 控制器进程并重启**；重启后状态恢复；补跑先 `ok_empty` 再 `ok`；最终 2 Job 无重复 | ✅ 13 项 |
| S5 | **建成丢回执**：失败调用保留 HTTP 201；API 侧已有 2 Job、2 条 POST；**真实重启**；对账轮仅 1 次 `query/ok_found`；第一点全程仅 1 次创建调用 | ✅ 11 项 |
| S6 | 三日 4 时刻；每轮额度 3 经 4 轮（3/3/3/2 次调用）全部建成；Job 名含 `20261031t0530z / 20261101t0530z / 20261101t0630z / 20261102t0630z`；每轮不超额度 | ✅ |
| S7 | **受限巡检·集群覆盖+额度1**：`auth_check_quota=1` 时实发 SAR 恰 1 次（首个集群级），4 项全 `unverified`、0 Job、计划点 `held_authorization`；补集群级授权后仅 2 次集群 SAR 即覆盖两命名空间，held 点重试建成 2 个带 `serviceAccountName=inspector-sa` 的受限 Job（无 `-A` 扫描）；台账 2 authz+2 query+2 create 且 seq 连续 | ✅ 11 项 |
| S8 | **受限巡检·局部授权**：集群级 pods/events 均拒绝 → 降级实发 6 次 SAR（2 集群+4 命名空间）；结论 2 允许/2 拒绝；`team-a=pods、team-b=events`；建成的 2 个 Job 脚本**只含获准命令**、注解含授权快照；模拟 API 请求日志 6 条 SAR 可独立核对 | ✅ 10 项 |
| S9 | **受限巡检·无获准项**：目标账号无任何策略时全 denied、轮次 `held_authorization`、0 Job，回包逐项说明原因；授权按主体隔离（无关账号的策略不生效）；非 SA 主体的 SAR 被 422 拒绝 | ✅ 4 项 |

证据文件：

- 逐项结果表（脚本生成）：[`docs/selftest-report.md`](docs/selftest-report.md)
- 完整控制台输出（含两次真实重启的 PID 与全部 PASS 明细、S7–S9 受限巡检明细）：
  [`docs/selftest-console.log`](docs/selftest-console.log)
- 另起常驻双进程做了**手工 HTTP 实测**（与 Compose 同构，仅地址换 127.0.0.1）：
  核查额度 1 的完整回包（1 实发 + 5 未核实、held 原因）、局部授权下两个 Job 的
  完整清单（SA、标签、注解、逐命名空间脚本）、模拟 API 侧 7 条 SAR 实收记录、
  控制器重启后授权快照从 SQLite 完整恢复，均已核对通过。
- 手工边界检查：错误停摆顺序/空推进/`quota=0`/非法故障模式均 422，
  未到恢复时刻跑轮次 409，未知轮次 404；非法 SA 名/`auth_check_quota=0`/
  SAR 非法资源/RBAC 集群策略误带 namespace 等均 422；
  `GET /api/report` 返回含授权矩阵的中文 Markdown；
  旧版 rounds 表（无授权列）经轻量 `ALTER TABLE` 迁移后可正常读写；
  `docker-compose.yml` 通过 YAML 解析与服务/依赖/环境变量结构校验。

**题目点名的两项自测均已实测通过**：双时刻分别建成（S1/S6），
断开后重启补跑且不重复（S4）；丢回执重启对账（S5）为额外加固验证。

---

## 六、交付文件清单与改动核对

```
/workspace
├── Dockerfile                  # python:3.11-slim + requirements；两服务共用镜像
├── docker-compose.yml          # api + controller 两服务、健康检查、depends_on、命名卷
├── requirements.txt            # fastapi/uvicorn[standard]/httpx/pydantic（实测版本锁定）
├── requirements-dev.txt        # pytest
├── .dockerignore / .gitignore
├── README.md                   # 本说明（做成 / 实测 / 待补）
├── app/
│   ├── settings.py             # 环境变量与默认演练场景
│   ├── timeplan.py             # 纽约 DST 双 01:30 -> UTC 瞬间（含往返校验）
│   ├── schemas.py              # /docs 请求模型与校验（含 RestrictedInspectionIn）
│   ├── controller_db.py        # 控制器 SQLite（config/clock/slots/rounds/calls/fault/events，含旧库迁移）
│   ├── k8s_store.py            # 模拟 API SQLite（k8s_jobs + rbac_policies + 请求日志）
│   ├── k8s_client.py           # httpx 客户端、故障注入、SAR 调用、受限/普通 Job 清单构造
│   ├── authz.py                # 【新】授权核查引擎：集群优先/降级/独立额度/三态结论
│   ├── reconcile.py            # 轮次引擎：过期清扫/额度/先查后建/受限核查与暂缓建单
│   ├── api_server.py           # 模拟 K8s API FastAPI（:8001，含 SAR 与 /sim/rbac）
│   └── main.py                 # 控制器 FastAPI（:8000，/docs 与全部查询端点）
├── scripts/
│   ├── self_test.py            # 81 项 E2E（S0–S9，spawn 双进程+真实重启 / remote / --docker）
│   └── run_local.sh            # 本地双进程一键启动
├── tests/
│   ├── test_timeplan.py        # 7 项时区测试
│   ├── test_reconcile.py       # 6 项轮次/故障/重启测试
│   └── test_authz.py           # 【新】7 项授权核查/受限建单/额度隔离测试
└── docs/
    ├── selftest-report.md      # 最近一次 E2E 逐项报告
    └── selftest-console.log    # 最近一次 E2E 完整控制台日志
```

交付前已核对：`python -m compileall` 与两应用导入均通过；
`pytest` 20/20；E2E 81/81；工作区无残留测试进程与临时数据库
（自测数据在 `/tmp/cron-drill-selftest-*`，仓库内不产生 `data/`）。

---

## 七、待补事项与已知限制（如实说明）

1. **Docker Compose 未在本沙箱实际执行**：该环境没有 `docker`/`docker-compose`
   二进制、当前用户非 root 且无 sudo，`unshare -Ur` 被内核拒绝
   （无法 rootless Docker）。因此 `docker compose up --build` 尚未在此机器实跑；
   已完成的等价验证是：用与 Compose 完全相同的 uvicorn 启动命令、相同的
   环境变量语义（仅 API 地址由容器名 `api:8001` 换为 `127.0.0.1:端口`）
   跑通双进程全链路与真实进程重启；`docker-compose.yml` 已通过 YAML 与结构校验，
   依赖版本与本地实测安装一致。在有 Docker 的环境请执行
   `docker compose up --build` 后运行
   `.venv/bin/python scripts/self_test.py --docker`（脚本的 Docker 模式已实现，
   会自动 `compose up --build -d` 并用 `docker compose restart controller`
   做重启，但该路径在本机未能验证）。
2. **故障是确定性的传输层模拟**：`disconnect_before_write` 采用“不发出请求 +
   抛出模拟断连”的方式（台账与 API 请求日志可证明未到达/未落库），
   没有制造真实 TCP RST、半开连接或网络分区；`drop_response_after_commit`
   则是真实 HTTP 提交成功后丢弃客户端回执。若需要更强保真，可在模拟 API 侧
   加断连中间件或引入 toxiproxy。
3. **虚拟时钟手动推进、轮次显式触发**：这是题目“推进时钟 + 每轮设额度”的
   演练形态，没有后台定时 worker 自动跑轮；接入真实 CronJob 控制器时，
   `run_round` 的对账逻辑可直接复用，时钟换成真实时间与 `startingDeadlineSeconds`。
4. **模拟 K8s API 只覆盖最小表面**：Batch/v1 Job（list/create/get + 等值标签选择器、
   K8s 风格 409/404 响应）与 authorization.k8s.io/v1 的 SubjectAccessReview
   （仅 pods/events、list、ServiceAccount 主体），不执行容器、不涉及 etcd/
   真实 CronJob 控制器/准入 Webhook；RBAC 是显式登记的扁平策略表，未模拟
   Role/RoleBinding 对象与用户组、聚合规则等；Job 清单中的 `bitnami/kubectl`
   巡检命令不会真正拉取执行。
5. **受限巡检的演练边界**：授权核查每轮按当前策略重新执行、不跨轮缓存；
   `held_authorization` 是可重试状态而非终态，若 Job 额度在建单中途耗尽，
   已建与未建计划点的授权快照来自同一轮（下轮会重新核查）；SAR 传输失败按
   “已发出”扣费并记 `unverified`，不会自动重试。
6. 未配置 ruff/mypy/CI；未做浏览器级 Swagger 点击自动化（已校验 `/docs`
   返回 200、OpenAPI 含端点与预填示例）。
7. 默认剧本固定在 **2026-11-01**（2026 年拨回日）；`timezone/local_time/dates`
   均已参数化，其他年份/时区可在配置中直接改；春季跳变日 01:30 等边界由
   `timeplan` 的 UTC 往返校验处理（01:30 本身在春令跳变 02:00 之前，不受缺失小时影响）。
8. 本次改动按惯例保留在工作区未自动提交 git；如需落库可在确认后提交。
