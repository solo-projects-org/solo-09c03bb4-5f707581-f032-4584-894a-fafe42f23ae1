# 收尾核对与试跑报告

> **2026-12-02 并发修复续报**：本报告为基线版本的核对记录。针对“两窗口并发更正同一张单
> 偶发 500”与“批量 CSV 同组被先换单后整批 500、前组已入库后组未处理”两个缺陷的
> 根因、修复与前后对比实测，见 **[`FIX-REPORT.md`](FIX-REPORT.md)**
> （测试已增至 19 个用例，冒烟仍为 40/40，并发试跑 PASS）。

日期：2026-12-02 · 环境：Debian 12 / Python 3.11.2 / Flask 3.0.3 / gunicorn 23.0.0（venv）

## 一、改动清单（`git status` 视角的新增文件）

```
Dockerfile  docker-compose.yml  entrypoint.sh  requirements.txt  wsgi.py
.gitignore  .dockerignore  README.md
manhole/  (__init__.py config.py db.py parsing.py reconcile.py services.py cli.py app.py
          templates/base.html index.html ledger.html checklist.html sheets.html
          sheet_detail.html sheet_form.html sheet_correct.html upload.html
          upload_result.html snapshots.html snapshot_detail.html error.html
          _macros.html  static/style.css)
samples/  (ledger.csv round1_report.csv round2_report.csv
           correction_batch.csv correction_trial_clear_cb002.csv)
tests/test_workflow.py
scripts/smoke.sh
docs/VERIFICATION.md docs/test-output.txt docs/smoke-output.txt
```

本地验证用虚拟环境 `.venv/` 与运行库 `data/` 均已被 `.gitignore` 忽略，不进入交付。

## 二、已实现（对照需求逐条）

1. **Flask 网页 + SQLite**：台账（井盖号、所属街区、备注）；清点单按「轮次(1/2)×街区」
   保存全部扫到的井盖号与 `fully_walked` 是否走遍标记。见 `manhole/db.py` schema。
2. **导入台账**：`/ledger` 上传 CSV（中英表头、UTF-8-BOM/GB18030、逐行校验），
   支持追加更新与整份替换，单事务；失败回滚、原台账不变。
3. **报送 / 整份更正清点单**：
   - 手工单张报送 `/sheets/new` + `POST /sheets/submit`；
   - CSV 批量报送 `/upload?mode=report`（一个文件多街区分组）；
   - 引导式整份更正 `/sheets/<id>/correct`（旧清单并排展示、旧单详情/版本时间线可查）；
   - CSV 批量整份更正 `/upload?mode=correct`（多街区同批，逐组事务、逐组回报）。
4. **判定口径**（`manhole/reconcile.py`，每次由 active 单实时计算）：
   - 疑失：所属街区两轮 active 单均 `fully_walked=1` 且该号两轮无任何扫描；
   - 归区待核：同号在非所属街区被扫到，附街区+轮次+单据号，**分支优先于疑失**；
   - 漏编：扫描号不在台账；
   - 额外「资料不足」类别处理缺单/未走遍，避免误判；另有「已核对」视图。
5. **更正语义**：
   - 每张单是整份替换；`(round,district)` 部分唯一索引保证仅一张 active；
   - 切换在一个事务内完成「旧单 superseded + 新单 active + scans + 结论快照」，
     异常回滚即**失败保留原版**；对已失效旧单的更正请求返回 409；
   - 旧单与全部历史版本不删除，详情页有版本时间线；每次生效保存完整结论快照
     （`/snapshots`、`/snapshots/<id>`），更正时可查旧清单与旧结论；
   - 批量按组独立事务：不同街区可同时更正，结果页逐笔显示生效/失败；
     清单 JSON/页面始终从 active 重算，反映每笔已生效更正。
6. **Docker Compose 带样例**：`Dockerfile`（python:3.11-slim + 固定依赖 + gunicorn）、
   `docker-compose.yml`（端口 8000、命名卷 `manhole-data`、healthcheck、环境变量）、
   `entrypoint.sh` 首次 `init-db --seed`；样例经与页面相同的解析/服务路径播种，
   自带一笔两街区同批更正历史，覆盖全部三类行动结论。
7. **附加**：待核清单分类筛选、CSV 导出（UTF-8 BOM）、`/api/checklist.json`、
   `/healthz`、模板下载、样例文件下载、中文界面与空状态/错误页。

## 三、已验证（实际执行，输出存档于 docs/）

### 1. 单元/工作流测试：13 个用例全部通过

命令：`.venv/bin/python -m unittest discover -s tests -v`
结果：`Ran 13 tests ... OK`（完整输出 `docs/test-output.txt`）。

覆盖：
- `test_sample_covers_all_three_action_categories`：种子态
  疑失=1（CB-002）、归区=2（CD-004 城南R2跨区；CX-003 城北R2跨区）、漏编=2（WL-1001/1002）；
- `test_cross_takes_priority_over_missing`：CD-004 不进疑失；
- `test_checklist_page_and_json`、`test_all_primary_pages_render`（20 条路由）；
- `test_guided_correction_applies_atomically_and_keeps_old`：
  引导更正城北R2补入 CB-002 → 新单 #11 生效、旧单 #10 superseded 且扫描内容不变；
  CB-002 转 ok、疑失归零、更正计数 +1、快照生成；对旧单重复 POST 返回 409 且不新增单据；
- `test_multi_district_batch_partial_failure_reflected`：
  一个 CSV 含城东R1、城北R2两组更正 + 幽灵街区失败组 → 页面「2 笔已生效 / 1 笔失败」；
  两组旧单被替代、每键仍仅一张 active；失败组无单据；API 出现新跨区
  CN-002@城东R1、CB-002 疑失消除、跨区集合正确；
- `test_parse_failure_rejects_whole_file_and_keeps_original`：非法走遍值 → 400，
  原生效单 ID 与扫描数不变、总单据数不变；缺列同样 400；
- `test_upsert_and_replace` / `test_bad_ledger_file_keeps_ledger`：台账 upsert（11→12 行）、
  整份替换为 2 行、坏文件 400 且仍 11 行；
- `test_export_missing_csv`：导出含 BOM、「疑失」、CB-002；
- `test_snapshot_detail_matches_stored_rows` 与 404；
- `test_concurrent_corrections_on_different_districts`：两个线程各自连接
  同时更正城西R2/城南R2 → 均成功、无重复 active、新号落库。

### 2. 真实 WSGI HTTP 冒烟：40 项检查全部 PASS

命令：`bash scripts/smoke.sh 18082`（脚本用 gunicorn `wsgi:app` 启动，
与 Docker CMD 同一入口；临时库播种；完整输出 `docs/smoke-output.txt`）。

关键试跑链路（覆盖**更正 + 跨区扫码**）：
- 24 个页面/下载/接口路径全部 200，不存在快照/单据返回 404；
- 初始 JSON 断言：疑失 CB-002；归区 CD-004、CX-003；漏编 WL-1001/1002；
- 上传 `correction_trial_clear_cb002.csv` 更正城北第2轮（补扫 CB-002）→
  结果页「1 笔已生效」，随后 JSON `missing=0`、CB-002=ok、CX-003 仍 cross；
- 上传自定义三组分批 CSV：更正城南R1（加入跨区号 CD-001）、更正城西R2（加入跨区号 CB-001）、
  幽灵街区更正失败 → 「2 笔已生效 / 1 笔失败」且原因为「没有已报送的清点单」；
  JSON 验证 CD-001 归区待核附 `城南街区·第1轮(跨区)`、CB-001 附 `城西街区·第2轮(跨区)`；
- 非法 CSV → 400「文件未被接受」；直连 SQLite 核对单据总数 13（种子10+更正1+批量2）、
  active=8，非法上传零写入；
- 跨区视图导出 CSV 带 UTF-8 BOM 且含新跨区记录。

### 3. 其他核对

- `python -m compileall manhole tests wsgi.py` 通过；
- CLI 实跑 `python -m manhole.cli init-db --seed` 与 `checklist --cat todo`，
  终端输出与设计的样例结论一致；
- 过程中修复的真实缺陷：种子/上传路由误用 `SheetGroup.round`（应为 `round_no`）、
  批量模式 `correct→correction` 映射缺失、`/sheets` SQL 误选不存在的 `p.cover_no`
  （500，已由新增页面渲染测试回归覆盖）、宏未传入 `category_meta`、
  对失效旧单 POST 未在路由层拦截（现 409）。

## 四、未完成 / 受限项（如实说明）

1. **未在本机实际执行 `docker compose up --build`**：该沙箱没有 Docker/containerd
   运行时（无 `docker` 命令、无 `/var/run/docker.sock`、无 sudo/apt 权限）。
   Dockerfile/compose 按标准编写并经 YAML/命令人工核对；镜像内依赖版本与本地验证
   完全一致（Flask 3.0.3、gunicorn 23.0.0，基础镜像 python:3.11-slim 对应本地
   Python 3.11），WSGI 入口已用 gunicorn 实测。在有 Docker 的环境执行
   `docker compose up --build` 应可直接起服务；如构建期拉取 PyPI/镜像受限需配内网源。
2. 未做浏览器级 UI 自动化（无 Playwright/浏览器）；页面交互通过 Flask 测试客户端 +
   gunicorn + curl 覆盖，模板渲染全部路径已 200 验证。
3. 导入格式仅实现 CSV（含中文编码兼容）；未实现 .xlsx 上传（需求未指定格式，
   CSV 模板与样例已满足台账/清点单导入；如档案员坚持 Excel 可后续加 openpyxl）。
4. 未做用户登录/权限与多角色；本系统定位为内网档案员/养护队工具，compose 暴露端口
   且 `SECRET_KEY` 可经环境变量覆盖；生产部署应置于反向代理与访问控制之后。
5. 数据备份/导出仅提供清单 CSV；SQLite 文件位于命名卷 `/data/manhole.db`，
   可用卷备份或 `sqlite3 .backup`。
