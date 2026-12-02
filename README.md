# 市政井盖台账 × 两轮现场清点核对系统

Flask + SQLite 网页应用，供市政档案员导入井盖台账、报送/整份更正两轮街区清点单，
自动为养护队生成**待核清单**。支持 Docker Compose 一键启动并自带样例数据。

## 判定规则（与业务口径一致）

| 结论 | 条件 | 清单展示 |
|---|---|---|
| **疑失** | 台账号所属街区在第 1、2 轮的生效清点单都标记「已走遍」，且两轮所有扫描记录中都没有该号 | 红色徽章 + 判定依据 |
| **归区待核** | 台账号在**非所属街区**的生效单中被扫到；附扫到的街区与轮次（含单据号） | 橙色徽章，**优先级高于疑失** |
| **漏编** | 扫到的井盖号在整份台账中不存在 | 蓝色徽章 + 扫到位置 |
| **资料不足** | 缺某轮单据、或某轮未走遍等，现有数据不足以判定疑失 | 灰色徽章，提示补报 |
| **已核对** | 台账号在所属街区被扫到且无跨区 | 绿色徽章 |

清单每次都从**当前生效**的清点单实时计算；更正单生效后旧单立即转为 `superseded`
但永不删除，因此清单天然反映每一笔已生效的更正。

## 数据模型（SQLite）

- `ledger(cover_no PK, district, note, updated_at)`：台账井盖号与所属街区。
- `sheets(id, round_no 1|2, district, kind report|correction, status active|superseded,
  fully_walked 0|1, source, filename, batch_id, note, replaces_sheet_id, 时间戳)`：
  一张单 = 「一轮 × 一个街区」的整份清点结果；
  部分唯一索引 `(round_no, district) WHERE status='active'` 保证每键只有一张生效单。
- `scans(sheet_id, cover_no, position, UNIQUE(sheet_id, cover_no))`：单内全部扫描号。
- `snapshots(...)`：每次台账导入/报送/更正同事务保存的完整结论 JSON，可回看历史清单。

## 快速开始（Docker Compose，推荐）

```bash
docker compose up --build
```

启动后打开 <http://localhost:8000>。容器首次启动会自动建表并导入 `samples/` 样例
（命名卷 `manhole-data` 持久化数据库）。

- 重置样例：`docker compose down -v` 后重新 `up --build`（删除数据卷）。
- 健康检查：<http://localhost:8000/healthz>
- JSON 清单：<http://localhost:8000/api/checklist.json>

> 本仓库在无 Docker 运行时的开发沙箱中（无 `docker`/`podman`、无 sudo、无
> `/var/run/docker.sock`），已用同一套依赖（Flask 3.0.3 / gunicorn 23.0.0，
> Python 3.11）按 Dockerfile 的同一 CMD
> `gunicorn --bind 0.0.0.0:8000 --workers 1 --threads 4 --timeout 60 wsgi:app`
> 本地在 8000 端口跑通全部页面、并发更正与批次部分失败试跑（见 `docs/FIX-REPORT.md`）；
> Dockerfile 与 docker-compose.yml 未在该沙箱实际构建，在有 Docker 的环境执行
> `docker compose up --build` 即可按上述同一入口启动。

## 本地运行（不用 Docker）

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
export MANHOLE_DB_PATH="$PWD/data/manhole.db"
.venv/bin/python -m manhole.cli init-db --seed     # 建表 + 导入样例
.venv/bin/gunicorn --bind 0.0.0.0:8000 wsgi:app   # 或 .venv/bin/flask --app manhole.app run
```

也可用 CLI 直接看结论：

```bash
.venv/bin/python -m manhole.cli checklist --cat todo
.venv/bin/python -m manhole.cli checklist --cat cross --json
```

## CSV 格式

### 台账（`/ledger` 页导入）

表头必需 `井盖号,所属街区`，可选 `备注`；编码支持 UTF-8（含 BOM）与 GB18030。
导入方式可选「追加/更新」（同号更新街区）或「整份替换」（事务内先清空再写入）。
格式错误逐行报错并**整份拒绝**，原台账不变。

```csv
井盖号,所属街区,备注
CD-001,城东街区,
```

### 清点单（`/sheets/new` 手工单张，或 `/upload` CSV 批量）

表头必需 `轮次,街区,是否走遍街区,井盖号`，每行一个扫描号；同一「轮次×街区」分组的
走遍标记必须一致。一个文件可含多个街区、两轮的分组：

```csv
轮次,街区,是否走遍街区,井盖号
1,城东街区,是,CD-001
1,城东街区,是,CD-002
2,城南街区,是,CD-004
```

- 轮次接受 `1/2、第一轮/第二轮、r1` 等；走遍标记接受 `是/否、已走遍/未走遍、true/false、1/0`。
- 页面可下载空白模板，`samples/` 下有完整样例。

### 报送 vs 整份更正

- **报送**：该「轮次×街区」尚无生效单时使用；已有生效单会被拒绝并引导走更正。
- **整份更正**：提交的是该键的**完整新清单**（不是差异）。服务层在一个事务内完成
  「旧单置失效 → 新单生效 → 写扫描号 → 写结论快照」；任一步失败整体回滚，**原版保留**。
  - 并发安全：更正切换以 `BEGIN IMMEDIATE` 写锁串行化并在锁内重读当前生效单，
    两个窗口同时更正**同一张单**时，先生效者正常跳转新单，后提交者收到
    **HTTP 409**（网页显示当前生效单卡片与「对当前生效单 #N 发起更正」入口；
    `Accept: application/json` 或 `?format=json` 返回 `current_sheet_id` 等字段），
    不再出现败者撞唯一索引导致的 500。
  - 引导式更正：`/sheets/<id>/correct`，页面并排展示旧清单；对已失效旧单
    （GET 表单或 POST 提交）一律返回 409 并**指向当前生效单**。
  - 批量更正：`/upload?mode=correct` 上传含多街区分组的 CSV，按「轮次 × 街区」
    **逐组独立事务**提交，结果页逐组回报「已生效 #新单（实际替换旧单 #旧单）/ 失败原因」。
    若某组处理时同组单已被同事先换，批次自动以**最新生效单**为基准接着更正，
    结果页会标注「已由 #旧预读 更换为 #实际旧单，已接着新生效单更正」；
    某组写入失败只回滚该组、其原生效单保留，其他组继续；批次处理期间其他街区
    的更正可同时提交。任何单组的意外数据库错误也只判该组失败并记录日志，
    不会再让整批请求变成 500（此前“前面组已入库、后面组未处理而页面称未生效”
    的缺陷即由此修复）。
  - 每笔更正的单据状态、扫描明细与结论快照同事务生效；结果页前后单号取自
    真实替换链（`sheets.replaces_sheet_id`）；旧单与全部历史快照永不删除、可查。

## 样例数据覆盖的场景

`samples/` 由种子流程按与页面完全相同的解析/服务路径导入；种子本身包含一笔
**城东第1轮 + 城北第2轮同批更正**（`correction_batch.csv`，已生效并留有版本与快照）：

- 疑失：`CB-002`（城北两轮走遍、从未扫到）；
- 归区待核：`CD-004`（台账城东，城南第2轮扫到）、`CX-003`（台账城西，城北第2轮更正单扫到）；
- 漏编：`WL-1001`（城西第1轮）、`WL-1002`（城西第2轮）。

可在运行的网页上上传 `samples/correction_trial_clear_cb002.csv`（城北第2轮整份补入 CB-002）
观察疑失消失、快照留痕；或按 `docs/VERIFICATION.md` 运行自动化试跑。

## 测试与试跑

```bash
.venv/bin/python -m unittest discover -s tests -v   # 19 个用例
bash scripts/smoke.sh 18080                          # gunicorn + 40 项 HTTP 冒烟
.venv/bin/python scripts/concurrency_check.py \
    --base http://127.0.0.1:18090 --db /tmp/manhole-fix/trial.db --rounds 8
```

测试覆盖：三类结论与优先级、引导更正原子生效与旧单留存、多街区批量更正部分失败、
解析失败整份拒绝且原版不变、台账 upsert/替换/坏文件、CSV 导出、快照、
两个线程并发更正不同街区，以及本轮新增的：**两个线程/两个 HTTP 窗口钉住同一张单
并发更正 → 一胜一 409 且 JSON 指向胜者新单**、**旧单号 GET/POST 的 409 网页与
JSON 指针**、**不钉版本的同键并发更正链式跟随最新单**、**批量循环中某组抛出
意外数据库错误时其余组继续并逐组回报**、**批次与并发引导同键/跨键竞速无 500**。

本轮修复的复现、实测输出与结论见 `docs/FIX-REPORT.md`；原始试跑存档：
`docs/test-output-fix.txt`、`docs/smoke-output-fix.txt`、
`docs/concurrency-trial-output.txt`、`docs/demo-run-output.txt`。

## 目录结构

```
manhole/            # Flask 应用
  app.py            # 路由与应用工厂
  db.py             # SQLite schema/连接
  parsing.py        # CSV 解析与字段规范化
  reconcile.py      # 分类引擎（纯读）
  services.py       # 事务化导入/更正/快照/播种
  cli.py            # init-db / seed / checklist
  templates/ static/
samples/            # 样例 CSV（种子与页面下载）
tests/              # unittest 端到端工作流（19 个用例，含并发竞速）
scripts/smoke.sh    # HTTP 冒烟脚本（gunicorn + 40 项检查）
scripts/concurrency_check.py  # 真实 HTTP 并发同单/批次部分失败/跨街区并发试跑驱动
Dockerfile docker-compose.yml entrypoint.sh wsgi.py
docs/VERIFICATION.md  docs/FIX-REPORT.md  # 基线核对报告 / 本轮并发修复报告与试跑存档
```
