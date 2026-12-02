#!/usr/bin/env python3
"""并发更正与批次部分失败的真实 HTTP 试跑驱动（仅用标准库）。

对一个正在运行的 manhole 服务（建议与 Docker CMD 相同的
``gunicorn --workers 1 --threads 4 wsgi:app``）执行三类试跑：

1. 两个窗口同时对同一张生效单发起引导更正（钉住同一旧单号）：
   每轮必须恰好一个 302（胜者跳转新单）、一个 409（败者 JSON 指向胜者新单），
   任何 5xx 都算失败；
2. CSV 批次逐组提交（含一个幽灵街区失败组），同时另一窗口并发更正同组：
   批次必须 200 且逐组回报「3 笔已生效 / 1 笔失败」，并发引导只能是 302/409；
   另有一轮“同事先换单、批次随后更正”的确定性链路核对；
3. 批次处理期间，对其他街区并发提交更正：全部成功。

用法：
    python scripts/concurrency_check.py \
        --base http://127.0.0.1:18090 --db /tmp/manhole-fix/trial.db [--rounds 6]

退出码非 0 表示发现违反并发/失败语义的问题。
"""

from __future__ import annotations

import argparse
import http.client
import sqlite3
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


@dataclass
class HTTPResp:
    status: int
    location: Optional[str]
    body: str
    json: Optional[dict]


def http_request(method: str, url: str, *, body: bytes | None = None,
                 headers: Dict[str, str] | None = None, timeout: int = 30) -> HTTPResp:
    parsed = urllib.parse.urlparse(url)
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port or 80, timeout=timeout)
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    conn.request(method, path, body=body, headers=headers or {})
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    text = raw.decode("utf-8", errors="replace")
    payload = None
    if "application/json" in resp.getheader("Content-Type", ""):
        import json
        try:
            payload = json.loads(text)
        except ValueError:
            payload = None
    return HTTPResp(resp.status, resp.getheader("Location"), text, payload)


def form_post(base: str, path: str, fields: Dict[str, str], *,
              accept_json: bool = False) -> HTTPResp:
    body = urllib.parse.urlencode(fields).encode("utf-8")
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "Content-Length": str(len(body)),
    }
    if accept_json:
        headers["Accept"] = "application/json"
    return http_request("POST", base.rstrip("/") + path, body=body, headers=headers)


def multipart_post(base: str, path: str, fields: Dict[str, str],
                   files: Dict[str, Tuple[str, bytes, str]]) -> HTTPResp:
    boundary = "----manhole-cc-" + uuid.uuid4().hex
    chunks: List[bytes] = []
    for name, value in fields.items():
        chunks.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n".encode("utf-8")
        )
    for name, (filename, data, ctype) in files.items():
        chunks.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
            f"Content-Type: {ctype}\r\n\r\n".encode("utf-8")
        )
        chunks.append(data + b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(chunks)
    headers = {
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "Content-Length": str(len(body)),
    }
    return http_request("POST", base.rstrip("/") + path, body=body, headers=headers)


def active_sheet_id(db_path: str, round_no: int, district: str) -> int:
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        row = conn.execute(
            "SELECT id FROM sheets WHERE round_no=? AND district=? AND status='active'",
            (round_no, district),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise RuntimeError(f"数据库中找不到 {round_no} 轮 {district} 的生效单")
    return int(row[0])


def db_chain_check(db_path: str) -> List[str]:
    """返回数据库不变量问题列表（空=全部通过）。"""
    problems: List[str] = []
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        dup = conn.execute(
            "SELECT round_no, district, COUNT(*) c FROM sheets WHERE status='active' "
            "GROUP BY round_no, district HAVING c > 1"
        ).fetchall()
        if dup:
            problems.append(f"存在多个 active 单：{dup}")
        for row in conn.execute(
            "SELECT id, replaces_sheet_id, status FROM sheets ORDER BY round_no, district, id"
        ).fetchall():
            sid, repl, status = row
            if repl is not None:
                prev = conn.execute("SELECT status FROM sheets WHERE id=?", (repl,)).fetchone()
                if prev is None:
                    problems.append(f"单据 #{sid} 的 replaces_sheet_id=#{repl} 不存在")
                elif prev[0] == "active" and status == "active":
                    problems.append(f"替换链断裂：#{repl} 与 #{sid} 同时 active")
        return problems
    finally:
        conn.close()


def guided_correct(base: str, sid: int, covers: str, marker_note: str,
                   accept_json: bool = True) -> HTTPResp:
    return form_post(
        base, f"/sheets/{sid}/correct",
        {"fully_walked": "1", "covers": covers, "note": marker_note},
        accept_json=accept_json,
    )


def phase_same_sheet(base: str, db: str, rounds: int, violations: List[str]) -> None:
    print(f"\n== 阶段 1：两个窗口并发更正同一张单（{rounds} 轮） ==")
    last_pinned = 0
    for i in range(1, rounds + 1):
        sid = active_sheet_id(db, 2, "城北街区")
        last_pinned = sid
        barrier = threading.Barrier(2)
        box: Dict[str, HTTPResp] = {}

        def window(name: str, marker: str) -> None:
            barrier.wait(timeout=15)
            box[name] = guided_correct(
                base, sid,
                f"CB-001\nCB-002\nCX-003\nCC-{i}-{marker}",
                f"并发试跑轮次{i}窗口{name}",
            )

        t1 = threading.Thread(target=window, args=("A", "A"))
        t2 = threading.Thread(target=window, args=("B", "B"))
        t1.start(); t2.start(); t1.join(40); t2.join(40)

        resps = list(box.values())
        statuses = sorted(r.status for r in resps)
        ok302 = [r for r in resps if r.status == 302]
        c409 = [r for r in resps if r.status == 409]
        bad5 = [r for r in resps if r.status >= 500]
        winner_id = None
        if ok302 and ok302[0].location:
            winner_id = int(ok302[0].location.rstrip("/").split("/")[-1])
        ptr_ok = True
        ptr_detail = ""
        if c409:
            j = c409[0].json or {}
            ptr_detail = f"409 current=#{j.get('current_sheet_id')} url={j.get('current_correct_url')}"
            if j.get("current_sheet_id") != winner_id or j.get("requested_sheet_id") != sid:
                ptr_ok = False
        line = (f"  轮{i}: 钉住 #{sid} -> 状态 {statuses}；"
                f"胜者新单 #{winner_id}；败者 {ptr_detail}")
        print(line)
        if statuses != [302, 409] or bad5 or not ptr_ok or len(box) != 2:
            violations.append(f"阶段1轮{i} 不符合预期：{statuses} box={list(box)} ptr_ok={ptr_ok}")

    # HTML 形态的 409 指引页：旧单号 GET 必须 409 且链接到当前生效单
    current = active_sheet_id(db, 2, "城北街区")
    html = http_request("GET", f"{base}/sheets/{last_pinned}/correct")
    ok_html = (html.status == 409 and f'href="/sheets/{current}/correct"' in html.body
               and "对当前生效单" in html.body)
    print(f"  HTML 409 指引：GET /sheets/{last_pinned}/correct -> {html.status}，"
          f"指向当前 #{current} 的更正入口：{'OK' if ok_html else 'FAIL'}")
    if not ok_html:
        violations.append(f"阶段1 HTML 409 未指向当前单 #{current}（status={html.status}）")


BATCH_CSV_TEMPLATE = """﻿轮次,街区,是否走遍街区,井盖号
1,城东街区,是,CD-001
1,城东街区,是,CD-002
1,城东街区,是,CD-003
1,城东街区,是,CD-004
1,城东街区,是,CC-BATCH-{r}-E
2,城北街区,是,CB-001
2,城北街区,是,CB-002
2,城北街区,是,CX-003
2,城北街区,是,CC-BATCH-{r}-N
2,城西街区,是,CX-001
2,城西街区,是,CX-002
2,城西街区,是,WL-1002
2,城西街区,是,CC-BATCH-{r}-W
1,幽灵街区,是,G-9999-{r}
"""


def phase_batch_partial_and_race(base: str, db: str, rounds: int,
                                 violations: List[str]) -> None:
    print(f"\n== 阶段 2：CSV 逐组批次部分失败 + 同组并发换单（{rounds} 轮） ==")

    # 2a. 确定性“同事先换单，批次接着更正新生效单”
    sid = active_sheet_id(db, 2, "城北街区")
    colleague = guided_correct(base, sid, "CB-001\nCB-002\nCX-003\nCOLLEAGUE-FIRST",
                               "试跑：同事先更正城北R2")
    col_id = int(colleague.location.rstrip("/").split("/")[-1]) if colleague.status == 302 else None
    print(f"  2a 同事先更正：#{sid} -> {colleague.status} #{col_id}")
    csv_text = BATCH_CSV_TEMPLATE.format(r="DET")
    batch = multipart_post(
        base, "/sheets/upload", {"mode": "correct"},
        {"file": ("batch-det.csv", csv_text.encode("utf-8"), "text/csv")},
    )
    body = batch.body
    m_ok = "3 笔已生效" in body and "1 笔失败" in body and batch.status == 200
    # 结果页城北组必须显示以同事刚换的新单 #col_id 为实际旧单（真实替换链）
    north_section = body.split('data-group="2-城北街区"', 1)
    expected_chain_anchor = f'href="/sheets/{col_id}">#{col_id}</a>' if col_id else ""
    north_chain = bool(north_section and expected_chain_anchor
                       and expected_chain_anchor in north_section[1][:1500])
    print(f"  2a 批次结果 status={batch.status} 计数正确={m_ok}；"
          f"城北组实际替换旧单=#{col_id}：{'OK' if north_chain else 'FAIL'}")
    if not m_ok:
        violations.append(f"阶段2a 批次计数/状态异常 status={batch.status}")
    if not north_chain:
        violations.append("阶段2a 结果页城北组前后单号未对应同事先换的当前单")

    # 2b. 每轮：批次（含幽灵失败组）与并发引导更正同时打同一键
    for i in range(1, rounds + 1):
        sid = active_sheet_id(db, 2, "城北街区")
        csv_text = BATCH_CSV_TEMPLATE.format(r=f"R{i}")
        barrier = threading.Barrier(2)
        box: Dict[str, Any] = {}

        def batch_window() -> None:
            barrier.wait(timeout=15)
            box["batch"] = multipart_post(
                base, "/sheets/upload", {"mode": "correct"},
                {"file": (f"batch-r{i}.csv", csv_text.encode("utf-8"), "text/csv")},
            )

        def guided_window() -> None:
            barrier.wait(timeout=15)
            box["guided"] = guided_correct(
                base, sid, f"CB-001\nCB-002\nCX-003\nCC-GUIDED-{i}",
                f"批次并发引导轮次{i}",
            )

        tb = threading.Thread(target=batch_window)
        tg = threading.Thread(target=guided_window)
        tb.start(); tg.start(); tb.join(60); tg.join(60)
        b: HTTPResp = box.get("batch")
        g: HTTPResp = box.get("guided")
        b_ok = b is not None and b.status == 200 and "3 笔已生效" in b.body and "1 笔失败" in b.body
        g_ok = g is not None and g.status in (302, 409) and g.status < 500
        per_group = b.body.count('data-ok="1"') if b else 0
        per_group_fail = b.body.count('data-ok="0"') if b else 0
        print(f"  2b 轮{i}: 批次 status={b.status if b else 'NA'} "
              f"成功组标记={per_group} 失败组标记={per_group_fail}；"
              f"并发引导 status={g.status if g else 'NA'}")
        if not b_ok:
            violations.append(f"阶段2b轮{i} 批次异常：status={b.status if b else None} "
                              f"计数正确={('3 笔已生效' in b.body if b else False)}")
        if not g_ok:
            violations.append(f"阶段2b轮{i} 并发引导异常：{g.status if g else None}")
        if per_group != 3 or per_group_fail != 1:
            violations.append(f"阶段2b轮{i} 逐组标记数量不符 ok={per_group} fail={per_group_fail}")


def phase_other_districts_during_batch(base: str, db: str, rounds: int,
                                       violations: List[str]) -> None:
    print(f"\n== 阶段 3：批次处理期间并发更正其他街区（{rounds} 轮） ==")
    # 批次只碰第 1 轮四个街区；并发引导碰第 2 轮的不同街区，互不抢同一键。
    batch_csv = (
        "﻿轮次,街区,是否走遍街区,井盖号\n"
        "1,城东街区,是,CD-001\n1,城东街区,是,CD-002\n1,城东街区,是,CD-003\n1,城东街区,是,CD-004\n"
        "1,城北街区,是,CB-001\n"
        "1,城南街区,是,CN-001\n1,城南街区,是,CN-002\n"
        "1,城西街区,是,CX-001\n1,城西街区,是,CX-002\n1,城西街区,是,WL-1001\n"
    )
    other_keys = [(2, "城东街区"), (2, "城南街区"), (2, "城西街区")]
    for i in range(1, rounds + 1):
        ids = {d: active_sheet_id(db, r, d) for r, d in other_keys}
        barrier = threading.Barrier(len(other_keys) + 1)
        box: Dict[str, HTTPResp] = {}

        def batch_window() -> None:
            barrier.wait(timeout=15)
            box["batch"] = multipart_post(
                base, "/sheets/upload", {"mode": "correct"},
                {"file": (f"other-batch-{i}.csv", batch_csv.encode("utf-8"), "text/csv")},
            )

        def guided_window(key: Tuple[int, str]) -> None:
            rno, district = key
            barrier.wait(timeout=15)
            box[district] = guided_correct(
                base, ids[district], f"SCAN-{i}-{district}-X",
                f"批次期间其他街区更正 {district}",
            )

        threads = [threading.Thread(target=batch_window)]
        threads += [threading.Thread(target=guided_window, args=(k,)) for k in other_keys]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)

        b = box.get("batch")
        b_ok = (b is not None and b.status == 200 and "4 笔已生效" in b.body
                and b.body.count('data-ok="1"') == 4
                and b.body.count('data-ok="0"') == 0)
        guided_statuses = {d: box.get(d).status if box.get(d) else None for _, d in other_keys}
        guided_ok = all(s in (302, 409) for s in guided_statuses.values())
        print(f"  轮{i}: 批次(4组) status={b.status if b else 'NA'} 全生效={b_ok}；"
              f"其他街区并发引导状态={guided_statuses}")
        if not b_ok:
            violations.append(f"阶段3轮{i} 批次未全部生效：status={b.status if b else None}")
        if not guided_ok:
            violations.append(f"阶段3轮{i} 其他街区并发请求异常：{guided_statuses}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:18090")
    ap.add_argument("--db", required=True, help="服务使用的 SQLite 路径（用于读取当前单号）")
    ap.add_argument("--rounds", type=int, default=6)
    args = ap.parse_args()

    # 等服务健康
    for _ in range(40):
        try:
            h = http_request("GET", args.base + "/healthz", timeout=5)
            if h.status == 200:
                break
        except OSError:
            time.sleep(0.5)
    else:
        print("服务健康检查失败：", args.base)
        return 2
    print(f"目标服务 {args.base}；数据库 {args.db}；每阶段轮次 {args.rounds}")

    violations: List[str] = []
    phase_same_sheet(args.base, args.db, args.rounds, violations)
    phase_batch_partial_and_race(args.base, args.db, max(3, args.rounds // 2), violations)
    phase_other_districts_during_batch(args.base, args.db, max(2, args.rounds // 3), violations)

    print("\n== 数据库不变量核对 ==")
    problems = db_chain_check(args.db)
    if problems:
        for p in problems:
            print("  [DB-PROBLEM]", p)
        violations.extend(problems)
    else:
        print("  [OK] 每个 (轮次,街区) 至多一张 active；替换链 replaces_sheet_id 连续完整。")

    print("\n================ 试跑结论 ================")
    if violations:
        print(f"FAIL：发现 {len(violations)} 个问题：")
        for v in violations:
            print("  -", v)
        return 1
    print("PASS：并发同单更正、批次部分失败/跟随换单、跨街区并发全部符合预期，无 500。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
