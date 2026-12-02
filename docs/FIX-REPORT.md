# 更正入口并发与批次部分失败修复报告

日期：2026-12-02 · 环境：Debian 12 / Python 3.11.2 / Flask 3.0.3 / gunicorn 23.0.0（项目 `.venv`，依赖与 `requirements.txt` 完全一致）

## 一、任务与现象

修复现有两个更正入口在并发与批次场景下的缺陷：

1. **两个窗口同时更正同一张清点单**：有时一个已生效，另一个收到 **HTTP 500**。
2. **批量更正 CSV 碰上同事先换了其中一张单**：网页提示“本次未生效”，但实际
   **前面的组已经入库、后面的组还没处理**（整批请求被一个组的异常打断）。

业务要求：

- 指定旧单号的请求遇到该单已被换下 → **409** 并**指向当前生效单**；
- CSV 按「轮次 × 街区」逐组提交；同组先被换单 → **接着更正新生效的单**；
- 某组写入失败 → 保留该组原生效单，**其他组继续**，网页逐组报结果；
- 批次处理期间，**其他街区的更正可以同时提交**；
- 每笔更正的单据状态、扫描明细、结论快照**同事务一起生效**；结果页前后单号
  对应**实际替换关系**；旧单与历史快照仍可查；
- Docker Compose 启动、沿用现有网页入口演示；交付前核对并试跑。

## 二、根因（修复前代码实测确认）

基线代码（`manhole/services.py` 的 `apply_sheet_group`）的切换序列是：

1. 事务外/早期 `SELECT ... WHERE status='active'` 读到当前单 `#old`；
2. `with conn:` 内先 `UPDATE sheets SET status='superseded' WHERE id=? AND status='active'`
   ——**不检查 `rowcount`**；
3. 再 `INSERT` 一张 `status='active'` 新单，依赖部分唯一索引
   `ux_sheets_active_key (round_no, district) WHERE status='active'` 兜底。

两个并发更正读到同一旧单时，SQLite 写锁让后到者的 UPDATE 等先到者提交；
先到者已把旧单置失效并插入新 active，后到者的条件 UPDATE **影响 0 行**（被静默忽略），
随后 INSERT 撞唯一索引抛 `sqlite3.IntegrityError`。而路由层
（`manhole/app.py`）的引导更正与批量循环**只捕获 `ServiceError`**：

- 引导入口：`IntegrityError` 逃逸 → Flask 500 页（即现象 1）；
  即便服务层的 `expected_sheet_id` 版本守卫先触发，抛的是 `SheetConflict`，
  路由按 **400 表单错误**渲染，且旧的 409 分支把按钮指向**旧单自己**而非当前生效单。
- 批量入口：循环中某组抛 `IntegrityError`（或任何 `sqlite3.Error`）直接逃出视图 →
  整个请求 500；但此前各组是**各自独立事务已提交**，后续组根本没循环到，
  500 页文案却称“本次操作未生效”（即现象 2）。

修复前实测证据（均为本次真实执行，输出存档于 `docs/`）：

- 服务层双线程钉住 `#10` 并发：一胜（`#11` 生效），另一败者
  `IntegrityError: UNIQUE constraint failed: sheets.round_no, sheets.district`
  （会话内复现脚本 `/tmp/manhole-fix/repro_same_sheet.py` 的首次输出）。
- 对**未修改基线**启动与 Docker CMD 相同的 gunicorn（1 worker / 4 threads）后跑
  `scripts/concurrency_check.py`（`docs/before-fix-trial-output.txt`）：
  同单并发 3 轮全部 `[302, 500]`；旧单 GET 的 409 页不指向当前单（`FAIL`）；
  批次与并发引导竞速中引导请求 2/3 次 500。
- 6 个相同三组分批 CSV 并发打旧服务（`docs/before-batch-stress.txt`）：
  **3/6 批次 HTTP 500**，仅 3/6 完整生效。
- 确定性复现“前组已入库、后组未处理”（`docs/before-partial-deterministic.txt`）：
  在旧基线应用上向中间组注入与真实败者相同的 `IntegrityError`，旧批量路由调用顺序为
  `[(1,'城东街区'), (2,'城北街区')]` 后异常逃逸 → HTTP 500 错误页；
  早组标记 `OLD-PARTIAL-E` 已落入新单 `#11`，晚组标记 `OLD-PARTIAL-W` **未入库**，
  单据总数停在 11。
- 旧代码同事风暴期间产生 12–19 次 5xx/轮（`docs/before-partial-trace-runs.txt`、
  `docs/before-partial-trace.txt`），新代码同场景 **0 次**。

## 三、修复内容（逐条对照需求）

### 1. 服务层：写锁串行化 + 锁内权威重读 + 冲突分类
`manhole/services.py`

- 新增 `SheetReplaced(SheetConflict)`，携带 `current_sheet_id / requested_sheet_id /
  round_no / district`，用于入口映射 409 与当前单指引。
- `apply_sheet_group` 的切换改为显式 **`BEGIN IMMEDIATE`** 写锁事务，
  在锁内 `SELECT` 当前生效单后再做校验与切换；`UPDATE ... WHERE id=? AND status='active'`
  检查 `rowcount != 1` 的防御分支（抛 `SheetReplaced`）；
  成功路径仍在**同一事务**内完成旧单失效、新单插入、扫描明细、结论快照，
  `commit`；任何异常 `rollback` 后抛出。
  - 钉住 `expected_sheet_id` 的引导更正：锁内发现当前单不是所钉版本 →
    `SheetReplaced`（后到者拿到锁时先到者必已提交，读到的就是最新单，行为确定、
    不再依赖时序运气）。
  - 不钉版本的 CSV 逐组更正：锁内直接以**最新生效单**为替换对象，
    实现“同组先换单就接着更正新生效单”，且两个同键并发更正会串成连续版本链。
- 返回值新增 `old_kind`（被替换单是报送单/更正单），供结果页如实展示替换关系；
  `old_sheet_id` 即事务内实际置失效的单据，与新单 `replaces_sheet_id` 严格对应。
- 模块文档字符串更新为新的并发/失败语义。

> 已用实验确认本机 Python 3.11 sqlite3 下显式 `BEGIN IMMEDIATE` 与默认隔离级
> 混用正常：两个线程并发时后到者的 `BEGIN IMMEDIATE` 按 `busy_timeout=30s`
> 等待先到者提交（实测等待约 0.43s），随后读到新 active 并正确链式替换。

### 2. 网页入口：旧单号 → 409 且指向当前生效单
`manhole/app.py`

- 新增内部 helper `_replaced_response(requested, current, message)`：
  - 浏览器请求渲染升级后的 `manhole/templates/error.html`（HTTP 409）：
    展示“当前生效单 #N（轮次·街区·类型徽章）”卡片，主按钮
    **「对当前生效单 #N 发起更正」**（`/sheets/<current>/correct`），
    另有「查看当前生效单 #N」与「查看被替换的旧单 #id（旧清单与快照仍可查）」；
  - `Accept: application/json` 或 `?format=json` 返回
    `{error:"sheet_replaced", status:409, requested_sheet_id, current_sheet_id,
     current_detail_url, current_correct_url, ...}`。
- `GET /sheets/<sid>/correct`：路径单非 active 时由原来指向旧单自身的 409
  改为调用该 helper，指针落到当前 active 单。
- `POST /sheets/<sid>/correct`：路由级预检查到旧单已失效 → 同样 409 指引；
  服务层并发守卫抛 `SheetReplaced` 时捕获并取 `e.current_sheet_id` 对应行，
  渲染同一 409 页/JSON（并发败者不再 500）。其余 `ServiceError` 仍按原逻辑
  以 400 重渲染更正表单并保留已填内容。

### 3. CSV 批量：逐组独立事务、跟随最新单、单组失败不拖垮整批
`manhole/app.py` 的 `/sheets/upload`

- 每组处理前记录该键的 `pre_sheet_id`；服务层在写锁内权威重读后返回真实
  `old_sheet_id`；若二者不同（处理期间同事先换过），结果项置 `followed_newer=True`。
- 循环内依次捕获 `SheetReplaced`（兜底，带 `current_sheet_id`）、
  `ServiceError`（业务失败，如幽灵街区无原版）、以及兜底 `except Exception`
  （记录 `app.logger.exception`，把该组记为失败并注明“原有生效单已回滚保留”）。
  任何单组错误都**只影响该组**，循环继续，响应始终是逐组结果页（200），
  不再出现整批 500 与“假未生效”。
- 每组调用仍是独立事务（服务内 `BEGIN IMMEDIATE…commit/rollback`），
  组与组之间写锁释放，因此批次进行中其他街区请求可正常插入提交
  （WAL + `busy_timeout=30000` + gunicorn `--threads 4`）。

### 4. 结果页与错误页：真实替换关系与逐组回报
`manhole/templates/upload_result.html`、`manhole/templates/error.html`、
`manhole/templates/upload.html`、`manhole/static/style.css`

- 批量结果页顶部新增语义说明（逐组独立事务、失败仅回滚该组、跨街区可并发、
  同组先换则跟随最新单）；每个成功组展示
  **「实际替换：旧单 #old（含类型徽章）→ 新单 #new，快照 #snap 同事务生效」**；
  `followed_newer` 时新增蓝色提示条：
  「处理期间该组生效单已由 #pre 被同事更换为 #old；本批已自动接着新生效单 #old
  完成本次更正」，三个单号均为可点链接。
- 失败组若带 `current_sheet_id`，给出「该组当前生效单 #N，可对其发起更正」链接。
- `error.html` 重构为支持 409 冲突卡片与主/次/旧单操作区（通用 400/404/413/500
  错误页用法保持兼容）；`style.css` 追加 `.conflict-current` / `.error-actions` 样式。
- `/upload?mode=correct` 说明文案同步写明并发跟随与逐组失败隔离语义。

### 5. 回归测试与试跑工具
- `tests/test_workflow.py`：13 → **19 个用例**，新增 6 个：
  - `test_stale_correct_entry_returns_409_pointing_to_current`：
     sequential 更正后，旧单 GET/POST 均 409 且页面含
    `href="/sheets/<new>/correct"` 与主按钮文案；`?format=json` 与
    `Accept: application/json` 的 JSON 字段断言；陈旧提交不增单据。
  - `test_service_level_pinned_race_one_wins_one_replaced`：
    双线程 Barrier 同钉 `#10` → 一胜一 `SheetReplaced`，
    `conflict.current_sheet_id == 胜者新单`；败者标记扫描未入库；全库仅 +1 单。
  - `test_http_concurrent_posts_same_sheet_one_redirect_one_409`：
    两个 Flask test client 线程并发 POST → 状态恰为 `[302,409]`，
    409 JSON 指针等于 302 Location 中的新单；无重复 active；败者标记不落库。
  - `test_unpinned_concurrent_corrections_follow_newest_into_chain`：
    两个不钉版本的同键并发更正 → 均成功且边链
    `#sid → first新单 → second新单`，链上每张单 `replaces_sheet_id` 连续、
    仅一张 active、两个标记都在。
  - `test_batch_loop_continues_after_unexpected_group_write_error`：
    mock 中间组抛 `sqlite3.OperationalError` → 批次 200、
    「2 笔已生效 / 1 笔失败」、三组按序全部调用、失败组原生效单与版本数不变、
    成功两组真实替换、active 仍为 8。
  - `test_batch_upload_and_concurrent_guided_same_key_never_500`：
    批次（含幽灵失败组）与并发引导同键竞速 → 批次 200 且 2 成 1 败，
    引导状态只可能 302/409，版本链连续、无重复 active。
- 新增 `scripts/concurrency_check.py`（纯标准库 HTTP 驱动）：
  对运行中的服务执行三阶段试跑并做数据库不变量核对，违例退出码 1。

## 四、实测结果（本次实际执行）

| 验证 | 命令 | 结果 | 存档 |
|---|---|---|---|
| 单元/工作流测试 | `.venv/bin/python -m unittest discover -s tests -v` | **Ran 19 tests … OK**（原 13 个全部保持通过） | `docs/test-output-fix.txt` |
| HTTP 冒烟（与 Docker CMD 同入口 gunicorn） | `bash scripts/smoke.sh 18080` | **PASS=40 FAIL=0**；单据总数 13/active 8 等断言不变 | `docs/smoke-output-fix.txt` |
| 并发更正+批次部分失败试跑（修复后，1w/4t gunicorn :18090，干净种子库） | `.venv/bin/python scripts/concurrency_check.py --rounds 8` | **PASS**：阶段1 同单并发 8 轮均 `[302,409]` 且 JSON 指针正确，HTML 409 指向当前单 OK；阶段2a 同事先换后批次城北组实际旧单=#19 核对 OK；阶段2b 4 轮批次均 200（3 成功组标记/1 失败组标记），并发引导 302/409 无 500；阶段3 批次 4 组 + 3 个其他街区并发引导全部 302/全生效；DB 不变量 OK | `docs/concurrency-trial-output.txt` |
| 6 批次并发压力 修复后 | `batch_stress.py --n 6 --label AFTER`（:18092） | **6/6 批次 HTTP 200 且 3 组全落库（FULL），HTTP500=0，无重复 active** | `docs/after-batch-stress.txt` |
| 同事风暴部分提交痕迹 修复后 | `batch_partial_trace.py --label AFTER` | 主批次 200 三组全落库；**风暴 5xx=0** | `docs/after-partial-trace.txt` |
| 端口 8000 网页演示（Docker 同端口同 CMD，干净种子库） | `bash /tmp/manhole-fix/demo_walk.sh` | 初始 疑失1/归区2/漏编2；`#10` 双窗口并发 → B 302→`#11`、A 409 JSON 指向 `#11/correct`；GET `/sheets/10/correct` → 409 页含「对当前生效单 #11 发起更正」；三组分批 → 2 成 1 败（幽灵街区“没有已报送的清点单”）；样例 trial CSV 更正城北R2 → 1 笔生效、missing 1→0、CB-002→ok；旧单 `/sheets/10` 200 且标注旧版留存；最终 14 单/8 active/15 快照、无重复 active、链 `[6,10,11,14]` 连续 | `docs/demo-run-output.txt` |
| 编译 | `python -m compileall manhole tests scripts/concurrency_check.py wsgi.py` | 通过 | — |

修复前后对照（同一驱动/压力脚本、同一 gunicorn 并发模型）：

| 场景 | 修复前 | 修复后 |
|---|---|---|
| 同单双窗口并发（3–8 轮） | 每轮 `[302, 500]` | 每轮 `[302, 409]`，409 指向胜者新单 |
| 旧单 409 页指针 | 指向旧单自身（检查 FAIL） | 指向当前生效单的详情/更正入口 |
| 6 个同键分批 CSV 并发 | 3/6 整批 500 | 6/6 全部 200、逐组完整落库 |
| 中间组竞速异常对批次循环 | 异常逃逸、前组已提交后组未处理（确定性复现存档） | 单组记失败、其余组继续（单测 + mock 回归） |
| 同键同事风暴 | 每轮 12–19 次 5xx | 0 次 5xx |
| 其他街区批次期间并发 | 基线仅测两不同街区服务层线程 | HTTP 级批次+3 街区并发全部成功 |

## 五、Docker Compose 启动情况（如实说明）

本沙箱**没有任何容器运行时**：`docker`/`podman` 命令不存在、`/var/run/docker.sock`
不存在、无 `newuidmap`、当前用户 `node(uid=1000)` 无 sudo（已在默认与关闭沙箱两种
执行环境各检查一次），因此**未能实际执行 `docker compose up --build`**。

替代验证（与容器内完全同一入口与依赖版本）：

- 用 `python3 -m venv --without-pip` + get-pip 自建 `.venv`，安装
  `requirements.txt` 锁定的 **Flask==3.0.3 / gunicorn==23.0.0**（与 Dockerfile
  `python:3.11-slim` + `pip install -r requirements.txt` 一致；本地解释器同为 3.11.2）；
- 以 Dockerfile `CMD` 的同一参数启动：
  `gunicorn --bind 0.0.0.0:8000 --workers 1 --threads 4 --timeout 60 wsgi:app`
  （演示库 `MANHOLE_DB_PATH=/tmp/manhole-fix/demo.db`，经
  `python -m manhole.cli init-db --seed` 播种，与 `entrypoint.sh` 同一命令路径），
  全部网页/接口/并发试跑即针对该服务完成；`/healthz` 与 compose healthcheck 用法一致。

在有 Docker 的环境中，按 README 执行即可：

```bash
docker compose up --build        # 映射 http://localhost:8000，命名卷 manhole-data 持久化
# 重置：docker compose down -v && docker compose up --build
```

`Dockerfile`、`docker-compose.yml`、`entrypoint.sh` 本次**未改动**（端口、CMD、
healthcheck、首次播种逻辑均已被本地等价运行覆盖）；`.dockerignore` 已排除 `.venv/`、
`data/`、`docs/`、`tests/`。

## 六、改动文件清单

产品代码：

- `manhole/services.py`：`SheetReplaced` 异常；`apply_sheet_group` 改为
  `BEGIN IMMEDIATE` 锁内重读的原子切换、rowcount 防御、冲突携带当前单；返回 `old_kind`。
- `manhole/app.py`：`_replaced_response` 409（HTML+JSON）helper；
  引导更正 GET/POST 的 409 指针与 `SheetReplaced` 捕获；
  批量循环前置单号记录、三类异常逐组捕获与日志、`followed_newer` 标注。
- `manhole/templates/error.html`：409 冲突卡片与指向当前生效单的操作区。
- `manhole/templates/upload_result.html`：真实旧→新替换链、跟随换单提示、
  失败组当前单链接、并发语义说明。
- `manhole/templates/upload.html`：更正模式说明补充并发跟随/失败隔离。
- `manhole/static/style.css`：冲突页与操作区样式。
- `tests/test_workflow.py`：新增 6 个并发/冲突/批次韧性用例（共 19）。
- `scripts/concurrency_check.py`：新增真实 HTTP 并发试跑驱动（可重复用于验收）。
- `README.md`：更新更正语义、409/跟随/隔离说明、测试与试跑命令、Docker 受限说明、目录结构。

验证存档（本目录）：`test-output-fix.txt`、`smoke-output-fix.txt`、
`concurrency-trial-output.txt`、`demo-run-output.txt`、
`before-fix-trial-output.txt`、`before-batch-stress.txt`、
`before-partial-trace.txt`、`before-partial-trace-runs.txt`、
`before-partial-deterministic.txt`、`after-batch-stress.txt`、`after-partial-trace.txt`。

> 说明：仓库初始 git 索引处于“全部文件已从索引移除、工作区文件为未跟踪”的归档状态
> （`git ls-files` 为空，HEAD 仍为基线提交 `667a2a9`）。本次改动均在工作区，
> 未执行 `git commit`（按约定未经用户明确要求不提交）；可用
> `git diff HEAD -- <file>` 配合 `git show HEAD:<file>` 对照基线审阅。

## 七、未完成项 / 受限项（如实说明）

1. **未实际构建/运行 Docker Compose**：沙箱无容器运行时与 root 权限；
   已用相同 Python/依赖版本与相同 gunicorn CMD/端口做等价实测。
   在有 Docker 的环境首次 `docker compose up --build` 时若拉取基础镜像/PyPI 受限，
   需配置内网镜像源；镜像本身未经过真实 build。
2. 未做浏览器级 UI 自动化（无 Playwright/浏览器）；页面交互由 Flask 测试客户端、
   gunicorn + curl/HTTP 驱动覆盖，所有模板路由均有 200/409 断言。
3. 本轮并发试跑为本地单机 SQLite + 单 gunicorn 进程 4 线程；SQLite 单写者模型下
   写事务已尽量短（每组一个事务，快照在事务内计算）。若未来部署为多 gunicorn worker
   或多进程，WAL + `busy_timeout` + `BEGIN IMMEDIATE` 仍保证同键串行与冲突分类，
   但高写入吞吐下可能出现锁等待超时（当前 30s 超时远大于单组耗时，实测无超时）。
4. 沿用基线范围：仅 CSV 导入、无登录/权限、无 xlsx；这些不在本次需求内。
5. 演示用 gunicorn（:8000，库 `/tmp/manhole-fix/demo.db`）以后台任务运行于本沙箱，
   沙箱回收后进程不保证存活；复现演示可按 README「本地运行」或上面的 Docker 命令重新启动，
   验收脚本：
   `bash scripts/smoke.sh 18080` 与
   `.venv/bin/python scripts/concurrency_check.py --base http://127.0.0.1:8000 --db <演示库> --rounds 8`
   （对 :8000 运行前需用同一 `MANHOLE_DB_PATH` 启动服务并播种）。
