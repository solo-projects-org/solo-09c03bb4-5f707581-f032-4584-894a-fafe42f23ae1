"""核对分类引擎（纯读，结论每次都由当前生效清点单实时计算）。

分类规则（与需求逐条对应）：

1. 归区待核 cross：台账有此号，且在「非所属街区」的生效清点单中被扫到。
   附扫到的街区与轮次；优先级最高，即使同时满足疑失条件也归此类。
2. 疑失 missing：台账有此号；所属街区第 1、2 轮的生效单都标记“走遍”，
   且两轮（任何单据）都未扫到该号。
3. 漏编 unregistered：扫到的号在整份台账中不存在。
4. 资料不足 incomplete：台账号存在，但缺少某轮单据 / 某轮未走遍等，
   现有数据不足以判定疑失，单独列出供补报。
5. 已核对 ok：台账号在本街区被扫到，且不涉及跨区。

更正单生效后旧单立即变为 superseded，因此本引擎只读取 active 单，
清单天然反映每一笔已生效的更正。
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from datetime import datetime
from typing import Any, Dict, List

CATEGORY_META: Dict[str, Dict[str, str]] = {
    "missing": {
        "label": "疑失",
        "badge": "badge-danger",
        "rule": "所属街区两轮都走遍，且两轮都未扫到",
    },
    "cross": {
        "label": "归区待核",
        "badge": "badge-warning",
        "rule": "同号在非所属街区扫到，附街区与轮次，优先于疑失",
    },
    "unregistered": {
        "label": "漏编",
        "badge": "badge-info",
        "rule": "扫到但全台账无此号",
    },
    "incomplete": {
        "label": "资料不足",
        "badge": "badge-secondary",
        "rule": "缺轮次单据或街区未走遍，暂不能判定",
    },
    "ok": {
        "label": "已核对",
        "badge": "badge-success",
        "rule": "台账号在所属街区被扫到",
    },
}

# 待核清单默认展示的三类（养护队行动项）。
ACTION_CATEGORIES = ["missing", "cross", "unregistered"]


def round_label(round_no: int) -> str:
    return f"第{round_no}轮"


def location_text(locations: List[Dict[str, Any]]) -> str:
    parts = []
    for loc in locations:
        tag = "（跨区）" if loc["cross"] else "（本街区）"
        parts.append(f"{loc['district']}·{round_label(loc['round'])}{tag}")
    return "；".join(parts)


def build_reconciliation(conn: sqlite3.Connection) -> Dict[str, Any]:
    """计算全量核对结果。返回 ``rows``（逐号结论）与 ``summary``（计数）。"""
    ledger = conn.execute(
        "SELECT cover_no, district, note FROM ledger ORDER BY district, cover_no"
    ).fetchall()
    sheets = conn.execute(
        """
        SELECT id, round_no, district, kind, fully_walked, batch_id, note
        FROM sheets WHERE status = 'active'
        ORDER BY round_no, district, id
        """
    ).fetchall()

    # (轮次, 街区) -> 是否走遍
    walk: Dict[tuple[int, str], bool] = {}
    active_sheet_by_key: Dict[tuple[int, str], sqlite3.Row] = {}
    scan_refs: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    scan_count_by_sheet: Dict[int, int] = {}

    for sheet in sheets:
        key = (sheet["round_no"], sheet["district"])
        walk[key] = bool(sheet["fully_walked"])
        active_sheet_by_key[key] = sheet
        scans = conn.execute(
            "SELECT cover_no FROM scans WHERE sheet_id = ? ORDER BY position, id",
            (sheet["id"],),
        ).fetchall()
        scan_count_by_sheet[sheet["id"]] = len(scans)
        for sc in scans:
            scan_refs[sc["cover_no"]].append({
                "cover_no": sc["cover_no"],
                "district": sheet["district"],
                "round": sheet["round_no"],
                "sheet_id": sheet["id"],
                "kind": sheet["kind"],
                "cross": False,  # 拿到台账归属后再回填
            })

    ledger_map: Dict[str, str] = {row["cover_no"]: row["district"] for row in ledger}
    ledger_note: Dict[str, str] = {row["cover_no"]: row["note"] or "" for row in ledger}

    rows: List[Dict[str, Any]] = []
    counts = {k: 0 for k in CATEGORY_META}

    # ---- 台账中的号 ----
    for cover_no, home_district in ledger_map.items():
        refs = scan_refs.get(cover_no, [])
        for ref in refs:
            ref["cross"] = ref["district"] != home_district
        cross_refs = [r for r in refs if r["cross"]]
        home_refs = [r for r in refs if not r["cross"]]

        if cross_refs:
            category = "cross"
            cross_desc = "、".join(
                f"{r['district']}（{round_label(r['round'])}，单据#{r['sheet_id']}）"
                for r in sorted(cross_refs, key=lambda r: (r["round"], r["district"]))
            )
            other_desc = ""
            if home_refs:
                other_desc = "；本街区扫描记录：" + "、".join(
                    f"{r['district']}{round_label(r['round'])}"
                    for r in sorted(home_refs, key=lambda r: (r["round"], r["district"]))
                )
            basis = (
                f"台账归属「{home_district}」，但该号在别区被扫到：{cross_desc}。"
                f"按规则归为归区待核，优先于疑失判定{other_desc}。"
            )
        else:
            w1 = walk.get((1, home_district))
            w2 = walk.get((2, home_district))
            if w1 is True and w2 is True and not home_refs:
                category = "missing"
                basis = (
                    f"「{home_district}」第1轮、第2轮生效清点单均标记已走遍街区，"
                    f"且两轮扫描记录中均无 {cover_no}，符合疑失条件。"
                )
            elif home_refs:
                category = "ok"
                rounds = "、".join(
                    round_label(r["round"])
                    for r in sorted(home_refs, key=lambda r: r["round"])
                )
                basis = f"该号在所属街区「{home_district}」的 {rounds} 清点单中被扫到。"
            else:
                category = "incomplete"
                reasons: List[str] = []
                if (1, home_district) not in walk:
                    reasons.append(f"缺少{home_district}第1轮生效清点单")
                elif w1 is False:
                    reasons.append(f"{home_district}第1轮未标记走遍街区")
                if (2, home_district) not in walk:
                    reasons.append(f"缺少{home_district}第2轮生效清点单")
                elif w2 is False:
                    reasons.append(f"{home_district}第2轮未标记走遍街区")
                basis = "现有数据不足以判定疑失：" + "；".join(reasons) + "。"

        counts[category] += 1
        rows.append({
            "category": category,
            "category_label": CATEGORY_META[category]["label"],
            "cover_no": cover_no,
            "home_district": home_district,
            "ledger_note": ledger_note.get(cover_no, ""),
            "locations": refs,
            "location_text": location_text(refs) if refs else "两轮均无扫描记录",
            "basis": basis,
        })

    # ---- 扫到但台账没有的号：漏编 ----
    for cover_no in sorted(set(scan_refs) - set(ledger_map)):
        refs = scan_refs[cover_no]
        counts["unregistered"] += 1
        loc_desc = "、".join(
            f"{r['district']}（{round_label(r['round'])}，单据#{r['sheet_id']}）"
            for r in sorted(refs, key=lambda r: (r["round"], r["district"]))
        )
        rows.append({
            "category": "unregistered",
            "category_label": CATEGORY_META["unregistered"]["label"],
            "cover_no": cover_no,
            "home_district": None,
            "ledger_note": "",
            "locations": refs,
            "location_text": location_text(refs),
            "basis": f"该号在 {loc_desc} 被扫到，但整份台账中查无此号，列为漏编，需补登台账。",
        })

    # 排序：行动项按类别优先级，再按街区、井盖号；其余排在后面。
    category_order = {"missing": 0, "cross": 1, "unregistered": 2,
                       "incomplete": 3, "ok": 4}
    rows.sort(key=lambda r: (
        category_order[r["category"]],
        r["home_district"] or "～",
        r["cover_no"],
    ))

    correction_count = conn.execute(
        "SELECT COUNT(*) c FROM sheets WHERE kind='correction'"
    ).fetchone()["c"]
    superseded_count = conn.execute(
        "SELECT COUNT(*) c FROM sheets WHERE status='superseded'"
    ).fetchone()["c"]

    summary = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "ledger_total": len(ledger_map),
        "active_sheet_total": len(sheets),
        "correction_total": correction_count,
        "superseded_total": superseded_count,
        "scanned_cover_total": len(scan_refs),
        "counts": counts,
        "action_total": sum(counts[k] for k in ACTION_CATEGORIES),
    }
    return {"rows": rows, "summary": summary}


def filter_rows(result: Dict[str, Any], category: str) -> List[Dict[str, Any]]:
    if category in ("all", "", None):
        return result["rows"]
    if category == "todo":
        return [r for r in result["rows"] if r["category"] in ACTION_CATEGORIES]
    return [r for r in result["rows"] if r["category"] == category]
