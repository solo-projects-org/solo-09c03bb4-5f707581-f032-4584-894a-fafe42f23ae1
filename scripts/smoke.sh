#!/usr/bin/env bash
# 端到端 HTTP 冒烟：用 gunicorn 启动应用 + 临时播种库，
# 覆盖页面渲染、引导/批量更正、跨区扫码、失败保留、导出与 JSON 接口。
# 用法：bash scripts/smoke.sh [PORT]
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON_BIN="${PYTHON:-$ROOT/.venv/bin/python}"
PORT="${1:-18080}"
BASE="http://127.0.0.1:${PORT}"
WORK="$(mktemp -d /tmp/manhole-smoke-XXXXXX)"
export MANHOLE_DB_PATH="$WORK/smoke.db"
export SECRET_KEY="smoke-secret"

PASS=0; FAIL=0
ok()   { echo "  [PASS] $*"; PASS=$((PASS+1)); }
bad()  { echo "  [FAIL] $*"; FAIL=$((FAIL+1)); }

echo "== 1. 初始化并播种临时库：$MANHOLE_DB_PATH"
"$PYTHON_BIN" -m manhole.cli init-db --seed >"$WORK/seed.log" 2>&1 || { cat "$WORK/seed.log"; exit 1; }

echo "== 2. 启动 gunicorn（与 Docker CMD 相同的 WSGI 入口）"
( cd "$ROOT" && exec "$PYTHON_BIN" -m gunicorn --bind "127.0.0.1:${PORT}" \
    --workers 1 --threads 2 --timeout 30 wsgi:app >"$WORK/gunicorn.log" 2>&1 ) &
SERVER_PID=$!
cleanup() { kill "$SERVER_PID" 2>/dev/null || true; pkill -f "gunicorn.*${PORT}" 2>/dev/null || true; }
trap cleanup EXIT
for i in $(seq 1 40); do
  if curl -fsS "$BASE/healthz" >/dev/null 2>&1; then break; fi
  sleep 0.5
done
curl -fsS "$BASE/healthz" >"$WORK/health.json" || { echo "服务器未启动"; tail -30 "$WORK/gunicorn.log"; exit 1; }
ok "GET /healthz -> $(cat "$WORK/health.json")"

code() { curl -s -o "$WORK/out.body" -w '%{http_code}' "$@"; }

echo "== 3. 主要页面渲染检查"
for path in "/" "/checklist" "/checklist?cat=missing" "/checklist?cat=cross" \
            "/checklist?cat=unregistered" "/checklist?cat=incomplete" "/checklist?cat=ok" \
            "/checklist?cat=all" "/ledger" "/sheets" "/sheets?status=all" \
            "/sheets?round=1" "/sheets?district=城东街区" "/sheets/new" \
            "/upload?mode=report" "/upload?mode=correct" "/snapshots" "/snapshots/1" \
            "/sheets/1" "/sheets/10/correct" "/download/ledger-template" \
            "/download/sheet-template" "/samples/ledger.csv" "/checklist/export.csv?cat=todo"; do
  c="$(code "$BASE$path")"
  if [ "$c" = "200" ]; then ok "GET $path -> 200"; else bad "GET $path -> $c"; fi
done
c="$(code "$BASE/snapshots/999999")"; [ "$c" = "404" ] && ok "GET /snapshots/999999 -> 404" || bad "snapshot 404 期望，实际 $c"

echo "== 4. 初始样例结论（JSON）"
curl -fsS "$BASE/api/checklist.json" -o "$WORK/initial.json"
"$PYTHON_BIN" - "$WORK/initial.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
c = d["summary"]["counts"]
assert c["missing"] == 1 and c["cross"] == 2 and c["unregistered"] == 2, c
cats = {r["cover_no"]: r["category"] for r in d["rows"]}
assert cats["CB-002"] == "missing"
assert cats["CD-004"] == "cross" and cats["CX-003"] == "cross"
assert cats["WL-1001"] == "unregistered" and cats["WL-1002"] == "unregistered"
print("  [PASS] 初始：疑失 CB-002；归区 CD-004/CD? CX-003；漏编 WL-1001/1002")
PY
[ $? -eq 0 ] && PASS=$((PASS+1)) || FAIL=$((FAIL+1))

echo "== 5. 引导式整份更正（上传 trial CSV：城北第2轮补扫 CB-002）"
c="$(curl -s -o "$WORK/corr1.html" -w '%{http_code}' -X POST \
      -F "mode=correct" \
      -F "file=@$ROOT/samples/correction_trial_clear_cb002.csv;filename=correction_trial.csv" \
      "$BASE/sheets/upload")"
[ "$c" = "200" ] && ok "批量更正接口返回 200" || bad "更正接口返回 $c"
grep -q "1 笔已生效" "$WORK/corr1.html" && ok "结果页显示 1 笔已生效" || bad "结果页缺少生效提示"
grep -q "data-ok=\"1\"" "$WORK/corr1.html" && ok "结果项标记成功" || bad "缺少成功标记"

curl -fsS "$BASE/api/checklist.json" -o "$WORK/after_corr1.json"
"$PYTHON_BIN" - "$WORK/after_corr1.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
cats = {r["cover_no"]: r["category"] for r in d["rows"]}
c = d["summary"]["counts"]
assert cats["CB-002"] == "ok", cats["CB-002"]
assert c["missing"] == 0, c
assert cats["CX-003"] == "cross"
print("  [PASS] 更正后 CB-002 疑失消除；CX-003 跨区结论保留；missing=0")
PY
[ $? -eq 0 ] && PASS=$((PASS+1)) || FAIL=$((FAIL+1))

echo "== 6. 多街区同时更正 + 新跨区扫码 + 一组失败保留原版"
cat > "$WORK/live_batch.csv" <<'CSV'
﻿轮次,街区,是否走遍街区,井盖号
1,城南街区,是,CN-001
1,城南街区,是,CN-002
1,城南街区,是,CD-001
2,城西街区,是,CX-001
2,城西街区,是,CX-002
2,城西街区,是,WL-1002
2,城西街区,是,CB-001
1,幽灵街区,是,G-9999
CSV
# 去掉 heredoc 可能引入的 BOM 字符问题：文件首字符为 U+FEFF 是解析器支持的。
c="$(curl -s -o "$WORK/batch.html" -w '%{http_code}' -X POST \
      -F "mode=correct" \
      -F "file=@$WORK/live_batch.csv;filename=live_batch.csv" \
      "$BASE/sheets/upload")"
[ "$c" = "200" ] && ok "多街区批量更正返回 200" || bad "批量接口返回 $c"
grep -q "2 笔已生效" "$WORK/batch.html" && ok "两个街区更正生效" || bad "缺少 2 笔已生效"
grep -q "1 笔失败" "$WORK/batch.html" && ok "未知街区组失败并回报" || bad "缺少失败回报"
grep -q "没有已报送的清点单" "$WORK/batch.html" && ok "失败原因正确（无原版可更正）" || bad "失败原因不符"

curl -fsS "$BASE/api/checklist.json" -o "$WORK/after_batch.json"
"$PYTHON_BIN" - "$WORK/after_batch.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
by = {r["cover_no"]: r for r in d["rows"]}
assert by["CD-001"]["category"] == "cross", by["CD-001"]["category"]
loc = [(l["district"], l["round"]) for l in by["CD-001"]["locations"] if l["cross"]]
assert ("城南街区", 1) in loc, loc
assert by["CB-001"]["category"] == "cross", by["CB-001"]["category"]
loc2 = [(l["district"], l["round"]) for l in by["CB-001"]["locations"] if l["cross"]]
assert ("城西街区", 2) in loc2, loc2
cross = {r["cover_no"] for r in d["rows"] if r["category"] == "cross"}
assert {"CD-004", "CX-003", "CD-001", "CB-001"} <= cross, cross
print("  [PASS] 新跨区扫码 CD-001(城南R1)、CB-001(城西R2) 均列归区待核并附街区轮次")
PY
[ $? -eq 0 ] && PASS=$((PASS+1)) || FAIL=$((FAIL+1))

echo "== 7. 失败保留原版 + 旧清单可查"
# 非法走遍标记 → 整份文件被拒（400），库内单据数不变
printf '轮次,街区,是否走遍街区,井盖号\n1,城东街区,也许,XX-1\n' > "$WORK/bad.csv"
c="$(curl -s -o "$WORK/bad.html" -w '%{http_code}' -X POST \
      -F "mode=correct" -F "file=@$WORK/bad.csv;filename=bad.csv" \
      "$BASE/sheets/upload")"
[ "$c" = "400" ] && ok "非法 CSV 被拒（HTTP 400）" || bad "非法 CSV 状态 $c"
grep -q "文件未被接受" "$WORK/bad.html" && ok "错误页说明未写入" || bad "缺少未写入说明"
"$PYTHON_BIN" - "$WORK/smoke.db" <<'PY'
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
n = conn.execute("SELECT COUNT(*) FROM sheets").fetchone()[0]
# 种子10 + trial更正1 + 批量2 = 13；非法文件不新增
assert n == 13, n
active = conn.execute("SELECT COUNT(*) FROM sheets WHERE status='active'").fetchone()[0]
assert active == 8, active
print(f"  [PASS] 单据总数 {n}、生效单 {active}（非法上传未写入；8 个键各 1 张生效）")
PY
[ $? -eq 0 ] && PASS=$((PASS+1)) || FAIL=$((FAIL+1))

echo "== 8. 导出 CSV 含 BOM 与疑失/跨区内容"
curl -fsS "$BASE/checklist/export.csv?cat=cross" -o "$WORK/export.csv"
"$PYTHON_BIN" - "$WORK/export.csv" <<'PY'
import sys
raw = open(sys.argv[1], "rb").read()
assert raw.startswith(b"\xef\xbb\xbf"), "缺少 UTF-8 BOM"
text = raw.decode("utf-8-sig")
assert "归区待核" in text and "CD-001" in text and "CB-001" in text
print("  [PASS] 导出 CSV 带 BOM 且包含跨区记录")
PY
[ $? -eq 0 ] && PASS=$((PASS+1)) || FAIL=$((FAIL+1))

echo
echo "== 冒烟结果：PASS=$PASS FAIL=$FAIL（工作目录 $WORK）"
exit "$FAIL"
