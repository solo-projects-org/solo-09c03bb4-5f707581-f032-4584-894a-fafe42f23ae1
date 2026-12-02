"""业务服务层：台账导入、清点单报送/整份更正、结论快照、样例播种。

事务与失败语义：
- 解析/校验在调用本层之前完成；本层每个单据组在一个 SQLite 事务内完成
  “旧单置失效 → 新单生效 → 写入扫描号 → 写入结论快照”。
- 更正切换使用 ``BEGIN IMMEDIATE`` 写锁并在锁内重读当前生效单，
  同一 (轮次, 街区) 的并发更正串行化：钉住旧单号的引导更正遇到版本变化
  抛 ``SheetReplaced``（入口映射 409 并指向当前生效单）；CSV 逐组更正
  不钉版本，自动以最新生效单为基准继续替换。
- 任一步失败即回滚，旧版本原样保留；批量上传按单据组各自独立事务，
  因此某组失败不影响其他组，不同街区也可在批次处理期间同时更正。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from . import config
from .parsing import LedgerRow, SheetGroup, parse_ledger_csv, parse_sheet_csv
from .reconcile import build_reconciliation


class ServiceError(Exception):
    """业务校验失败（如重复报送、更正不存在的原单）。"""


class SheetConflict(ServiceError):
    """版本冲突 / 已有生效单。"""


class NoOriginal(ServiceError):
    """更正时找不到可替换的原版清点单。"""


class SheetReplaced(SheetConflict):
    """请求指定的旧单号在处理时已被其他更正换下（路由映射为 HTTP 409）。

    携带 ``current_sheet_id``：同一 ``(轮次, 街区)`` 当前真正生效的单据，
    路由据此把用户引导到当前生效单，而不是停留在已失效的旧单上。
    """

    def __init__(
        self,
        message: str,
        *,
        current_sheet_id: Optional[int] = None,
        requested_sheet_id: Optional[int] = None,
        round_no: Optional[int] = None,
        district: Optional[str] = None,
    ):
        super().__init__(message)
        self.current_sheet_id = current_sheet_id
        self.requested_sheet_id = requested_sheet_id
        self.round_no = round_no
        self.district = district


def new_batch_id(prefix: str = "B") -> str:
    return f"{prefix}-{datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:8]}"


def _create_snapshot(conn: sqlite3.Connection, *, batch_id: Optional[str],
                      sheet_id: Optional[int], trigger: str, title: str) -> int:
    """在当前事务内计算并保存一份完整结论快照（与单据生效同提交）。"""
    result = build_reconciliation(conn)
    cur = conn.execute(
        """
        INSERT INTO snapshots (batch_id, sheet_id, trigger, title, summary_json, rows_json)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            batch_id,
            sheet_id,
            trigger,
            title,
            json.dumps(result["summary"], ensure_ascii=False),
            json.dumps(result["rows"], ensure_ascii=False),
        ),
    )
    return int(cur.lastrowid)


def apply_ledger_import(
    conn: sqlite3.Connection,
    rows: Sequence[LedgerRow | tuple[str, str, str]],
    *,
    mode: str = "upsert",
    source: str = "csv-upload",
    filename: Optional[str] = None,
    batch_id: Optional[str] = None,
) -> Dict[str, Any]:
    """导入台账。

    mode='upsert'：按井盖号插入或更新所属街区/备注（默认，追加式）；
    mode='replace'：先清空台账再整份写入（一个事务，失败回滚）。
    """
    if mode not in ("upsert", "replace"):
        raise ServiceError(f"未知台账导入模式：{mode}")

    clean: List[tuple[str, str, str]] = []
    seen: Dict[str, str] = {}
    for item in rows:
        if isinstance(item, LedgerRow):
            cover, district, note = item.cover_no, item.district, item.note
        else:
            cover, district, note = (list(item) + ["", ""])[:3]
        cover = str(cover).strip()
        district = str(district).strip()
        note = str(note or "").strip()
        if not cover or not district:
            raise ServiceError("台账存在缺少井盖号或所属街区的行")
        if cover in seen and seen[cover] != district:
            raise ServiceError(f"井盖号 {cover} 在导入数据中对应多个街区")
        seen[cover] = district
        clean.append((cover, district, note))
    if not clean:
        raise ServiceError("台账没有可导入的数据行")

    batch_id = batch_id or new_batch_id("LEDGER")
    with conn:
        if mode == "replace":
            conn.execute("DELETE FROM ledger")
        inserted = updated = 0
        for cover, district, note in clean:
            existed = conn.execute(
                "SELECT 1 FROM ledger WHERE cover_no = ?", (cover,)
            ).fetchone() is not None
            conn.execute(
                """
                INSERT INTO ledger (cover_no, district, note, updated_at)
                VALUES (?, ?, ?, datetime('now','localtime'))
                ON CONFLICT(cover_no) DO UPDATE SET
                    district = excluded.district,
                    note = excluded.note,
                    updated_at = datetime('now','localtime')
                """,
                (cover, district, note),
            )
            if existed:
                updated += 1
            else:
                inserted += 1
        snapshot_id = _create_snapshot(
            conn, batch_id=batch_id, sheet_id=None,
            trigger=f"ledger-import:{source}",
            title=f"台账导入（{ '整份替换' if mode == 'replace' else '追加更新' }，{len(clean)} 行）后的待核清单",
        )

    return {
        "batch_id": batch_id,
        "mode": mode,
        "filename": filename,
        "inserted": inserted,
        "updated": updated,
        "total": len(clean),
        "snapshot_id": snapshot_id,
    }


def apply_sheet_group(
    conn: sqlite3.Connection,
    *,
    round_no: int,
    district: str,
    fully_walked: bool,
    covers: Sequence[str],
    kind: str,
    source: str = "manual",
    filename: Optional[str] = None,
    batch_id: Optional[str] = None,
    note: str = "",
    expected_sheet_id: Optional[int] = None,
) -> Dict[str, Any]:
    """报送或整份更正一个 (轮次, 街区) 的清点单。

    kind='report'     ：该键必须尚无生效单；
    kind='correction' ：该键必须已有生效单；若给了 expected_sheet_id，
                        则当前生效单必须正是该版本（防止覆盖他人刚做的更正）。
    """
    if kind not in ("report", "correction"):
        raise ServiceError(f"未知单据类型：{kind}")
    try:
        round_no = int(round_no)
    except (TypeError, ValueError):
        raise ServiceError(f"轮次必须是 1 或 2，收到 {round_no!r}")
    if round_no not in (1, 2):
        raise ServiceError(f"轮次只能是第 1 轮或第 2 轮，收到 {round_no}")
    district = str(district or "").strip()
    if not district:
        raise ServiceError("街区不能为空")
    fully_walked = bool(fully_walked)

    clean_covers: List[str] = []
    seen: set[str] = set()
    for c in covers:
        c = str(c or "").strip()
        if c and c not in seen:
            seen.add(c)
            clean_covers.append(c)
    if len(clean_covers) > 5000:
        raise ServiceError("单张清点单扫描号超过 5000 个，请拆分后导入")

    batch_id = batch_id or new_batch_id(kind.upper())
    kind_label = "整份更正" if kind == "correction" else "报送"

    # 并发安全的切换单元。先以 BEGIN IMMEDIATE 取得 SQLite 写锁，再在锁内
    # 重读当前生效单——同一 (轮次, 街区) 的两个更正会在写锁上串行：
    # 先到者在一个事务内完成「旧单失效 → 新单生效 → 扫描明细 → 结论快照」
    # 并提交；后到者拿到锁后读到的必然是最新版本：
    #   * 钉住 expected_sheet_id 的引导更正：版本不符 → SheetReplaced，
    #     路由返回 409 并指向当前生效单（不再让败者撞部分唯一索引而 500）；
    #   * 不钉版本的 CSV 逐组更正：直接以最新生效单为基准继续整份替换，
    #     即“同组先被同事换单，本批接着更正新生效的单”。
    conn.execute("BEGIN IMMEDIATE")
    try:
        active = conn.execute(
            "SELECT * FROM sheets WHERE round_no = ? AND district = ? AND status = 'active'",
            (round_no, district),
        ).fetchone()

        if kind == "report" and active is not None:
            raise SheetConflict(
                f"{district} 第{round_no}轮已有生效清点单 #{active['id']}"
                f"（{active['kind'] == 'correction' and '更正单' or '报送单'}）；"
                "重复报送请改用「整份更正清点单」"
            )
        if kind == "correction":
            if active is None:
                raise NoOriginal(
                    f"{district} 第{round_no}轮没有已报送的清点单，无法整份更正；请先报送原单"
                )
            if expected_sheet_id is not None and int(active["id"]) != expected_sheet_id:
                raise SheetReplaced(
                    f"您指定的清点单 #{expected_sheet_id} 已被替换："
                    f"{district} 第{round_no}轮当前生效的是 #{active['id']}。"
                    "请打开当前生效单核对后再提交，避免覆盖最新更正。",
                    current_sheet_id=int(active["id"]),
                    requested_sheet_id=expected_sheet_id,
                    round_no=round_no,
                    district=district,
                )

        old_id = int(active["id"]) if active is not None else None
        old_kind = active["kind"] if active is not None else None

        if old_id is not None:
            sup = conn.execute(
                "UPDATE sheets SET status = 'superseded' "
                "WHERE id = ? AND status = 'active'",
                (old_id,),
            )
            if sup.rowcount != 1:
                # 写锁内已重读，正常不可达；防御性兜底：回滚并按版本已变化
                # 抛出带当前单的冲突，由入口给出 409 指引。
                latest = conn.execute(
                    "SELECT id FROM sheets WHERE round_no = ? AND district = ? "
                    "AND status = 'active'",
                    (round_no, district),
                ).fetchone()
                raise SheetReplaced(
                    f"清点单 #{old_id} 在写入瞬间已不是当前生效版本"
                    + (f"（当前为 #{latest['id']}）" if latest is not None else "（当前无生效单）")
                    + "，本次未写入，请刷新后以当前生效单为准。",
                    current_sheet_id=int(latest["id"]) if latest is not None else None,
                    requested_sheet_id=old_id,
                    round_no=round_no,
                    district=district,
                )

        # 单个单据组的原子生效单元：旧版失效 + 新版生效 + 明细 + 快照一起提交。
        cur = conn.execute(
            """
            INSERT INTO sheets
                (round_no, district, kind, status, fully_walked, source,
                 filename, batch_id, note, replaces_sheet_id)
            VALUES (?, ?, ?, 'active', ?, ?, ?, ?, ?, ?)
            """,
            (
                round_no,
                district,
                kind,
                1 if fully_walked else 0,
                source,
                filename,
                batch_id,
                note.strip(),
                old_id,
            ),
        )
        new_id = int(cur.lastrowid)
        conn.executemany(
            "INSERT INTO scans (sheet_id, cover_no, position) VALUES (?, ?, ?)",
            [(new_id, cover, pos) for pos, cover in enumerate(clean_covers)],
        )
        snapshot_id = _create_snapshot(
            conn,
            batch_id=batch_id,
            sheet_id=new_id,
            trigger=f"{kind}:{source}",
            title=f"{district}·第{round_no}轮{kind_label}单 #{new_id} 生效后的待核清单",
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    return {
        "sheet_id": new_id,
        "old_sheet_id": old_id,
        "old_kind": old_kind,
        "snapshot_id": snapshot_id,
        "batch_id": batch_id,
        "round": round_no,
        "district": district,
        "kind": kind,
        "fully_walked": fully_walked,
        "cover_count": len(clean_covers),
    }


def seed_sample(conn: sqlite3.Connection, sample_dir: Optional[str | Path] = None) -> Dict[str, Any]:
    """从 samples/ 目录读取样例 CSV 并走与页面完全相同的导入路径播种。

    样例最终状态（含一笔两街区同时更正的批次）覆盖全部三类待核结论：
    - 疑失：CB-002（城北两轮走遍、从未扫到）；
    - 归区待核：CD-004（城东台账，城南第2轮扫到）、
                CX-003（城西台账，城北第2轮更正单扫到）；
    - 漏编：WL-1001、WL-1002（城西扫到但台账无号）。
    """
    sdir = Path(sample_dir) if sample_dir else config.SAMPLE_DIR
    stats: Dict[str, Any] = {}

    ledger_rows = parse_ledger_csv((sdir / "ledger.csv").read_text(encoding="utf-8-sig"))
    stats["ledger"] = apply_ledger_import(
        conn, ledger_rows, mode="replace", source="seed", filename="samples/ledger.csv",
        batch_id="SEED-LEDGER",
    )

    for fname in ("round1_report.csv", "round2_report.csv"):
        groups: List[SheetGroup] = parse_sheet_csv(
            (sdir / fname).read_text(encoding="utf-8-sig")
        )
        created = []
        for g in groups:
            created.append(apply_sheet_group(
                conn,
                round_no=g.round_no, district=g.district, fully_walked=g.fully_walked,
                covers=g.covers, kind="report", source="seed", filename=f"samples/{fname}",
            ))
        stats[fname] = created

    corr_groups = parse_sheet_csv(
        (sdir / "correction_batch.csv").read_text(encoding="utf-8-sig")
    )
    corr_batch = new_batch_id("SEED-CORR")
    stats["correction_batch"] = [
        apply_sheet_group(
            conn,
            round_no=g.round_no, district=g.district, fully_walked=g.fully_walked,
            covers=g.covers, kind="correction", source="seed",
            filename="samples/correction_batch.csv", batch_id=corr_batch,
            note="样例：城北第2轮、城东第1轮同时整份更正",
        )
        for g in corr_groups
    ]
    stats["correction_batch_id"] = corr_batch
    return stats
