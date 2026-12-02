"""端到端工作流测试：样例核对结论、引导更正、多街区批量更正、
跨区扫码优先级、解析失败保留原版、台账导入、导出与并发更正。

运行：.venv/bin/python -m unittest discover -s tests -v
"""

from __future__ import annotations

import io
import os
import sqlite3
import tempfile
import threading
import unittest
import uuid
from pathlib import Path

# 必须在导入 manhole.config 之前指定一个隔离的默认库路径。
_TMP_ROOT = Path(tempfile.mkdtemp(prefix="manhole-unittest-"))
os.environ["MANHOLE_DB_PATH"] = str(_TMP_ROOT / "default.db")
os.environ["SEED_SAMPLE"] = "0"

from manhole.db import init_db  # noqa: E402
from manhole.reconcile import build_reconciliation  # noqa: E402
from manhole.services import apply_sheet_group, seed_sample  # noqa: E402
from manhole.app import create_app  # noqa: E402


def _connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def _seeded_app() -> tuple[Path, object, object]:
    """创建一个全新的已播种数据库与 Flask 测试客户端。"""
    db_path = _TMP_ROOT / f"case-{uuid.uuid4().hex[:10]}.db"
    init_db(db_path)
    conn = _connect(db_path)
    seed_sample(conn)
    conn.close()
    app = create_app({"TESTING": True, "DATABASE": str(db_path)})
    client = app.test_client()
    return db_path, app, client


def _category_rows(result: dict, category: str) -> list[dict]:
    return [r for r in result["rows"] if r["category"] == category]


def _active_sheet_id(db_path: Path, round_no: int, district: str) -> int:
    conn = _connect(db_path)
    try:
        row = conn.execute(
            "SELECT id FROM sheets WHERE round_no=? AND district=? AND status='active'",
            (round_no, district),
        ).fetchone()
        assert row is not None, f"缺少生效单 {round_no}/{district}"
        return int(row["id"])
    finally:
        conn.close()


class SeedClassificationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db_path, self.app, self.client = _seeded_app()
        conn = _connect(self.db_path)
        self.result = build_reconciliation(conn)
        conn.close()

    def test_sample_covers_all_three_action_categories(self) -> None:
        summary = self.result["summary"]
        self.assertEqual(summary["counts"]["missing"], 1)
        self.assertEqual(summary["counts"]["cross"], 2)
        self.assertEqual(summary["counts"]["unregistered"], 2)
        self.assertEqual(summary["counts"]["incomplete"], 0)

        missing = _category_rows(self.result, "missing")
        self.assertEqual([r["cover_no"] for r in missing], ["CB-002"])
        self.assertIn("两轮", missing[0]["basis"])

        cross = {r["cover_no"]: r for r in _category_rows(self.result, "cross")}
        self.assertEqual(set(cross), {"CD-004", "CX-003"})
        cd4_locs = [(l["district"], l["round"], l["cross"]) for l in cross["CD-004"]["locations"]]
        self.assertIn(("城南街区", 2, True), cd4_locs)
        cx3_locs = [(l["district"], l["round"], l["cross"]) for l in cross["CX-003"]["locations"]]
        self.assertIn(("城北街区", 2, True), cx3_locs)

        unreg = {r["cover_no"] for r in _category_rows(self.result, "unregistered")}
        self.assertEqual(unreg, {"WL-1001", "WL-1002"})

    def test_cross_takes_priority_over_missing(self) -> None:
        # CD-004 虽然在城东第2轮未扫到（且城东两轮走遍），但因城南跨区扫码，
        # 必须归入归区待核而不是疑失。
        all_missing = {r["cover_no"] for r in _category_rows(self.result, "missing")}
        self.assertNotIn("CD-004", all_missing)
        cd4 = next(r for r in self.result["rows"] if r["cover_no"] == "CD-004")
        self.assertEqual(cd4["category"], "cross")

    def test_checklist_page_and_json(self) -> None:
        resp = self.client.get("/checklist?cat=todo")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn("CB-002", body)
        self.assertIn("CD-004", body)
        self.assertIn("WL-1001", body)
        self.assertIn("归区待核", body)

        api = self.client.get("/api/checklist.json")
        self.assertEqual(api.status_code, 200)
        data = api.get_json()
        self.assertEqual(data["summary"]["counts"]["missing"], 1)
        # 中文不被转义
        self.assertIn("城南街区", api.get_data(as_text=True))

        health = self.client.get("/healthz")
        self.assertEqual(health.status_code, 200)
        self.assertTrue(health.get_json()["ok"])

    def test_all_primary_pages_render(self) -> None:
        paths = [
            "/", "/ledger", "/sheets", "/sheets?status=all", "/sheets?round=1",
            "/sheets?district=城东街区", "/sheets?round=2&status=active",
            "/sheets/new", "/upload?mode=report", "/upload?mode=correct",
            "/snapshots", "/snapshots/1", "/sheets/1", "/sheets/10",
            "/sheets/10/correct", "/download/ledger-template",
            "/download/sheet-template", "/samples/ledger.csv",
            "/checklist/export.csv?cat=all",
        ]
        for path in paths:
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 200, f"{path} -> {resp.status_code}")
        self.assertEqual(self.client.get("/snapshots/999999").status_code, 404)
        self.assertEqual(self.client.get("/sheets/999999").status_code, 404)


class GuidedCorrectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db_path, self.app, self.client = _seeded_app()
        # 种子中城北第2轮的当前生效单是样例更正单 #10（动态查询，不写死）。
        self.cb_r2_id = _active_sheet_id(self.db_path, 2, "城北街区")

    def test_guided_correction_applies_atomically_and_keeps_old(self) -> None:
        # 更正表单页能看到旧清单
        page = self.client.get(f"/sheets/{self.cb_r2_id}/correct")
        self.assertEqual(page.status_code, 200)
        self.assertIn("CX-003", page.get_data(as_text=True))
        self.assertIn("旧清单", page.get_data(as_text=True))

        # 整份更正：补上 CB-002，并保留 CB-001 / CX-003
        resp = self.client.post(
            f"/sheets/{self.cb_r2_id}/correct",
            data={
                "fully_walked": "1",
                "covers": "CB-001\nCB-002\nCX-003",
                "note": "测试：复核补扫 CB-002",
            },
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("更正单 #", resp.get_data(as_text=True))

        conn = _connect(self.db_path)
        new_id = None
        try:
            old = conn.execute("SELECT * FROM sheets WHERE id=?", (self.cb_r2_id,)).fetchone()
            self.assertEqual(old["status"], "superseded")
            new = conn.execute(
                "SELECT * FROM sheets WHERE round_no=2 AND district='城北街区' AND status='active'"
            ).fetchone()
            self.assertIsNotNone(new)
            new_id = int(new["id"])
            self.assertNotEqual(new_id, self.cb_r2_id)
            self.assertEqual(new["replaces_sheet_id"], self.cb_r2_id)
            new_covers = {r["cover_no"] for r in conn.execute(
                "SELECT cover_no FROM scans WHERE sheet_id=?", (new_id,))}
            self.assertEqual(new_covers, {"CB-001", "CB-002", "CX-003"})
            snap = conn.execute(
                "SELECT COUNT(*) c FROM snapshots WHERE sheet_id=?", (new_id,)
            ).fetchone()["c"]
            self.assertEqual(snap, 1)
        finally:
            conn.close()

        # CB-002 已在本街区第2轮扫到，疑失消除；CX-003 的跨区结论仍在
        api = self.client.get("/api/checklist.json").get_json()
        cats = {r["cover_no"]: r["category"] for r in api["rows"]}
        self.assertEqual(cats["CB-002"], "ok")
        self.assertEqual(cats["CX-003"], "cross")
        self.assertEqual(api["summary"]["counts"]["missing"], 0)
        self.assertEqual(api["summary"]["correction_total"], 3)  # 种子2笔 + 本次1笔

        # 旧单详情仍可访问且保留旧内容（无 CB-002）
        old_page = self.client.get(f"/sheets/{self.cb_r2_id}")
        self.assertEqual(old_page.status_code, 200)
        old_body = old_page.get_data(as_text=True)
        self.assertIn("已被更正", old_body)
        # 旧单 #10 自己的扫描表只有 CB-001 / CX-003，不含 CB-002
        self.assertIn('font-size:15px;">CB-001</td>', old_body)
        self.assertIn('font-size:15px;">CX-003</td>', old_body)
        self.assertNotIn('font-size:15px;">CB-002</td>', old_body)
        conn = _connect(self.db_path)
        try:
            old_covers = {r["cover_no"] for r in conn.execute(
                "SELECT cover_no FROM scans WHERE sheet_id=?", (self.cb_r2_id,))}
            self.assertEqual(old_covers, {"CB-001", "CX-003"})
        finally:
            conn.close()

        # 对已失效旧单再次发起更正 → 409，且不产生新版本
        stale = self.client.post(f"/sheets/{self.cb_r2_id}/correct",
                                 data={"fully_walked": "1", "covers": "CB-001"})
        self.assertEqual(stale.status_code, 409)
        conn = _connect(self.db_path)
        try:
            total = conn.execute("SELECT COUNT(*) c FROM sheets").fetchone()["c"]
            self.assertEqual(total, 11)  # 种子10 + 引导更正1；陈旧提交未写入
        finally:
            conn.close()

        # 快照列表包含本次更正生成的快照
        snaps = self.client.get("/snapshots")
        self.assertEqual(snaps.status_code, 200)
        self.assertIn(f"更正单 #{new_id} 生效后的待核清单", snaps.get_data(as_text=True))


class BatchCorrectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db_path, self.app, self.client = _seeded_app()

    def test_multi_district_batch_partial_failure_reflected(self) -> None:
        csv_text = (
            "﻿轮次,街区,是否走遍街区,井盖号\n"
            "1,城东街区,是,CD-001\n"
            "1,城东街区,是,CD-002\n"
            "1,城东街区,是,CD-003\n"
            "1,城东街区,是,CD-004\n"
            "1,城东街区,是,CN-002\n"          # 新跨区扫码：城南的号在城东第1轮
            "2,城北街区,是,CB-001\n"
            "2,城北街区,是,CB-002\n"          # 补扫疑失号
            "2,城北街区,是,CX-003\n"          # 保留既有跨区扫码（整份更正须含全部现扫号）
            "1,东海新区,是,X-9001\n"          # 该街区从无报送单 → 更正必失败
        )
        resp = self.client.post(
            "/sheets/upload",
            data={"mode": "correct",
                  "file": (io.BytesIO(csv_text.encode("utf-8")), "correction-batch.csv")},
            content_type="multipart/form-data",
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn("2 笔已生效", body)
        self.assertIn("1 笔失败", body)
        self.assertIn('data-ok="1"', body)
        self.assertIn('data-ok="0"', body)
        self.assertIn("东海新区", body)
        self.assertIn("没有已报送的清点单", body)

        conn = _connect(self.db_path)
        try:
            # 每个键仍只有一张生效单，且两张旧单被替代
            active_keys = conn.execute(
                "SELECT round_no, district, COUNT(*) c FROM sheets WHERE status='active' "
                "GROUP BY round_no, district HAVING c > 1"
            ).fetchall()
            self.assertEqual(active_keys, [])
            self.assertEqual(
                conn.execute("SELECT COUNT(*) c FROM sheets WHERE district='东海新区'").fetchone()["c"],
                0,
            )
            east_r1 = conn.execute(
                "SELECT id FROM sheets WHERE round_no=1 AND district='城东街区' AND status='active'"
            ).fetchone()
            east_covers = {r["cover_no"] for r in conn.execute(
                "SELECT cover_no FROM scans WHERE sheet_id=?", (east_r1["id"],))}
            self.assertIn("CN-002", east_covers)
            north_r2 = conn.execute(
                "SELECT id FROM sheets WHERE round_no=2 AND district='城北街区' AND status='active'"
            ).fetchone()
            north_covers = {r["cover_no"] for r in conn.execute(
                "SELECT cover_no FROM scans WHERE sheet_id=?", (north_r2["id"],))}
            self.assertIn("CB-002", north_covers)
            # 失败组没有留下任何单据或快照关联
            self.assertEqual(
                conn.execute("SELECT COUNT(*) c FROM sheets WHERE batch_id LIKE 'SHEET-%'").fetchone()["c"],
                2,
            )
        finally:
            conn.close()

        # 清单实时反映两笔更正：新跨区 + 疑失消除
        api = self.client.get("/api/checklist.json").get_json()
        cats = {r["cover_no"]: r for r in api["rows"]}
        self.assertEqual(cats["CB-002"]["category"], "ok")
        self.assertEqual(cats["CN-002"]["category"], "cross")
        east_loc = [l for l in cats["CN-002"]["locations"]
                    if l["district"] == "城东街区" and l["round"] == 1]
        self.assertEqual(len(east_loc), 1)
        self.assertTrue(east_loc[0]["cross"])
        self.assertEqual(api["summary"]["counts"]["missing"], 0)
        cross_covers = {r["cover_no"] for r in _category_rows(api, "cross")}
        self.assertEqual(cross_covers, {"CD-004", "CX-003", "CN-002"})

    def test_parse_failure_rejects_whole_file_and_keeps_original(self) -> None:
        before_id = _active_sheet_id(self.db_path, 1, "城西街区")
        conn = _connect(self.db_path)
        before_count = conn.execute(
            "SELECT COUNT(*) c FROM scans WHERE sheet_id=?", (before_id,)).fetchone()["c"]
        total_before = conn.execute("SELECT COUNT(*) c FROM sheets").fetchone()["c"]
        conn.close()
        self.assertEqual(before_count, 4)
        self.assertEqual(total_before, 10)

        bad = (
            "﻿轮次,街区,是否走遍街区,井盖号\n"
            "1,城西街区,也许走遍,XX-1\n"
        )
        resp = self.client.post(
            "/sheets/upload",
            data={"mode": "correct",
                  "file": (io.BytesIO(bad.encode("utf-8")), "bad.csv")},
            content_type="multipart/form-data",
        )
        self.assertEqual(resp.status_code, 400)
        body = resp.get_data(as_text=True)
        self.assertIn("文件未被接受", body)
        self.assertIn("是否走遍街区", body)

        conn = _connect(self.db_path)
        try:
            after_id = _active_sheet_id(self.db_path, 1, "城西街区")
            self.assertEqual(after_id, before_id)  # 原版仍是同一张生效单
            after_count = conn.execute(
                "SELECT COUNT(*) c FROM scans WHERE sheet_id=?", (before_id,)).fetchone()["c"]
            self.assertEqual(after_count, 4)
            self.assertEqual(conn.execute("SELECT COUNT(*) c FROM sheets").fetchone()["c"], 10)
        finally:
            conn.close()

    def test_missing_column_rejected(self) -> None:
        bad = "井盖号,街区\nX-1,城东街区\n"
        resp = self.client.post(
            "/sheets/upload",
            data={"mode": "report",
                  "file": (io.BytesIO(bad.encode("utf-8")), "no-round.csv")},
            content_type="multipart/form-data",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("轮次", resp.get_data(as_text=True))


class LedgerImportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db_path, self.app, self.client = _seeded_app()

    def test_upsert_and_replace(self) -> None:
        csv_text = "﻿井盖号,所属街区,备注\nCD-001,城东新区,改区\nZZ-001,城北街区,新增\n"
        resp = self.client.post(
            "/ledger/import",
            data={"mode": "upsert",
                  "file": (io.BytesIO(csv_text.encode("utf-8")), "ledger-new.csv")},
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        page = self.client.get("/ledger").get_data(as_text=True)
        self.assertIn("城东新区", page)
        self.assertIn("ZZ-001", page)

        conn = _connect(self.db_path)
        try:
            row = conn.execute("SELECT district FROM ledger WHERE cover_no='CD-001'").fetchone()
            self.assertEqual(row["district"], "城东新区")
            self.assertEqual(conn.execute("SELECT COUNT(*) c FROM ledger").fetchone()["c"], 12)
        finally:
            conn.close()

        # 整份替换
        replace_csv = "﻿井盖号,所属街区\nONLY-1,某街区\nONLY-2,某街区\n"
        resp = self.client.post(
            "/ledger/import",
            data={"mode": "replace",
                  "file": (io.BytesIO(replace_csv.encode("utf-8")), "ledger-replace.csv")},
            content_type="multipart/form-data",
        )
        self.assertEqual(resp.status_code, 302)
        conn = _connect(self.db_path)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) c FROM ledger").fetchone()["c"], 2)
            self.assertEqual(
                conn.execute("SELECT district FROM ledger WHERE cover_no='ONLY-1'").fetchone()["district"],
                "某街区",
            )
        finally:
            conn.close()

    def test_bad_ledger_file_keeps_ledger(self) -> None:
        bad = "﻿井盖号,所属街区\n,无号街区\n"
        resp = self.client.post(
            "/ledger/import",
            data={"mode": "upsert",
                  "file": (io.BytesIO(bad.encode("utf-8")), "bad-ledger.csv")},
            content_type="multipart/form-data",
        )
        self.assertEqual(resp.status_code, 400)
        conn = _connect(self.db_path)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) c FROM ledger").fetchone()["c"], 11)
        finally:
            conn.close()


class ExportAndSnapshotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db_path, self.app, self.client = _seeded_app()

    def test_export_missing_csv(self) -> None:
        resp = self.client.get("/checklist/export.csv?cat=missing")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/csv", resp.content_type)
        text = resp.get_data(as_text=True)
        self.assertIn("疑失", text)
        self.assertIn("CB-002", text)
        self.assertTrue(text.lstrip("﻿").startswith("类别"))

    def test_snapshot_detail_matches_stored_rows(self) -> None:
        # 种子最后一笔更正生成的快照（直接取最新快照）
        conn = _connect(self.db_path)
        snap_id = conn.execute("SELECT MAX(id) m FROM snapshots").fetchone()["m"]
        conn.close()
        resp = self.client.get(f"/snapshots/{snap_id}")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("清单快照", resp.get_data(as_text=True))
        self.assertEqual(self.client.get(f"/snapshots/999999").status_code, 404)


class ConcurrencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db_path, self.app, self.client = _seeded_app()

    def test_concurrent_corrections_on_different_districts(self) -> None:
        errors: list[Exception] = []
        results: list[dict] = []

        def correct(key_round: int, district: str, covers: list[str]) -> None:
            try:
                conn = _connect(self.db_path)
                try:
                    r = apply_sheet_group(
                        conn, round_no=key_round, district=district,
                        fully_walked=True, covers=covers, kind="correction",
                        source="concurrency-test",
                    )
                    results.append(r)
                finally:
                    conn.close()
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        t1 = threading.Thread(target=correct, args=(2, "城西街区",
                                                    ["CX-001", "CX-002", "WL-1002", "NEW-A1"]))
        t2 = threading.Thread(target=correct, args=(2, "城南街区",
                                                    ["CN-001", "CN-002", "CD-004", "NEW-B1"]))
        t1.start(); t2.start(); t1.join(30); t2.join(30)

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        conn = _connect(self.db_path)
        try:
            dup = conn.execute(
                "SELECT round_no, district, COUNT(*) c FROM sheets WHERE status='active' "
                "GROUP BY round_no, district HAVING c > 1"
            ).fetchall()
            self.assertEqual(dup, [])
            self.assertEqual(conn.execute("SELECT COUNT(*) c FROM sheets").fetchone()["c"], 12)
            for cover, district in (("NEW-A1", "城西街区"), ("NEW-B1", "城南街区")):
                row = conn.execute(
                    "SELECT s.id FROM scans sc JOIN sheets s ON s.id=sc.sheet_id "
                    "WHERE sc.cover_no=? AND s.district=? AND s.status='active'",
                    (cover, district),
                ).fetchone()
                self.assertIsNotNone(row, f"{cover} 未在 {district} 生效单中")
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
