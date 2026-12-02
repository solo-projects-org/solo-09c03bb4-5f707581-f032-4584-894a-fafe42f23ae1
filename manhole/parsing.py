"""CSV 文本解析与字段规范化。

支持中文/英文表头、UTF-8(含 BOM) 与 GB18030 编码；解析阶段只做校验，
不触碰数据库，因此格式错误的文件不会造成任何数据变更（失败保留原版）。
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from typing import List, Optional

ROUND_MAP = {
    "1": 1, "一": 1, "第1轮": 1, "第一轮": 1, "1轮": 1, "r1": 1,
    "round1": 1, "round 1": 1, "first": 1,
    "2": 2, "二": 2, "第2轮": 2, "第二轮": 2, "2轮": 2, "r2": 2,
    "round2": 2, "round 2": 2, "second": 2,
}

WALK_TRUE = {
    "是", "已走遍", "走遍", "已全部走遍", "全部走遍", "完整", "已完成",
    "yes", "y", "true", "t", "1", "✓", "√", "对",
}
WALK_FALSE = {
    "否", "未走遍", "没走遍", "未全部走遍", "不完整", "未完成",
    "no", "n", "false", "f", "0", "×", "x", "错",
}

HEADER_ALIASES = {
    # 轮次
    "round": "round", "round_no": "round", "roundno": "round", "轮次": "round",
    "第几轮": "round", "轮": "round", "r": "round",
    # 街区
    "district": "district", "district_name": "district", "街区": "district",
    "所属街区": "district", "街区名称": "district", "所在街区": "district",
    "area": "district", "block": "district", "neighborhood": "district",
    # 是否走遍
    "walked": "walked", "fully_walked": "walked", "is_walked": "walked",
    "walk_complete": "walked", "complete": "walked", "是否走遍街区": "walked",
    "是否走遍": "walked", "是否已走遍": "walked", "走遍街区": "walked",
    "走遍": "walked", "是否完整": "walked",
    # 井盖号
    "cover": "cover", "cover_no": "cover", "coverid": "cover", "manhole_no": "cover",
    "manhole_id": "cover", "manhole": "cover", "no": "cover", "number": "cover",
    "井盖号": "cover", "井盖编号": "cover", "井盖号码": "cover", "井盖": "cover",
    "编号": "cover", "号码": "cover",
    # 备注
    "note": "note", "remark": "note", "remarks": "note", "comments": "note",
    "备注": "note", "说明": "note",
}


class ParseError(ValueError):
    """文件解析失败；``errors`` 保留逐行问题以便页面展示。"""

    def __init__(self, message: str, errors: Optional[List[str]] = None):
        super().__init__(message)
        self.errors = errors or []


@dataclass
class SheetGroup:
    """同一个 (轮次, 街区) 的整份清点单。"""

    round_no: int
    district: str
    fully_walked: bool
    covers: List[str] = field(default_factory=list)
    duplicate_covers: List[str] = field(default_factory=list)
    walked_provided: bool = False


@dataclass
class LedgerRow:
    cover_no: str
    district: str
    note: str = ""


def decode_bytes(raw: bytes, filename: str = "") -> str:
    """按 UTF-8-SIG → GB18030 顺序解码上传文件。"""
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    raise ParseError(f"文件 {filename or ''} 编码无法识别，请另存为 UTF-8 CSV".strip())


def _norm_header(name: object) -> str:
    if name is None:
        return ""
    s = str(name).strip().lstrip("﻿")
    s = s.replace("　", "").replace(" ", "").replace("_", "").replace("-", "")
    return s.lower()


def _map_headers(fieldnames) -> dict:
    """返回 {列下标: 规范字段名}；无法识别的列忽略。"""
    mapping: dict[int, str] = {}
    seen: set[str] = set()
    for idx, raw in enumerate(fieldnames or []):
        canon = HEADER_ALIASES.get(_norm_header(raw))
        if canon and canon not in seen:
            mapping[idx] = canon
            seen.add(canon)
    return mapping


def normalize_round(value: object, line_no: int = 0) -> int:
    s = str(value if value is not None else "").strip()
    key = s.lower().replace(" ", "")
    if key in ROUND_MAP:
        return ROUND_MAP[key]
    m = re.search(r"[12]", s)
    if m and ("轮" in s or s in ("1", "2")):
        return int(m.group(0))
    where = f"第 {line_no} 行：" if line_no else ""
    raise ParseError(f"{where}轮次无法识别（只接受 1/2、第一轮/第二轮），收到 {s!r}")


def normalize_walked(value: object, line_no: int = 0) -> bool:
    s = str(value if value is not None else "").strip()
    key = s.lower()
    if key in WALK_TRUE or s in WALK_TRUE:
        return True
    if key in WALK_FALSE or s in WALK_FALSE:
        return False
    where = f"第 {line_no} 行：" if line_no else ""
    raise ParseError(
        f"{where}“是否走遍街区”无法识别（接受 是/否、已走遍/未走遍、true/false、1/0），收到 {s!r}"
    )


def parse_cover_text(text: str) -> List[str]:
    """把手工录入的多行/逗号分隔井盖号拆成去重后的列表（保序）。"""
    parts = re.split(r"[\s,，;；、|]+", str(text or ""))
    covers: List[str] = []
    seen: set[str] = set()
    for p in parts:
        c = p.strip()
        if c and c not in seen:
            seen.add(c)
            covers.append(c)
    return covers


def parse_ledger_csv(text: str) -> List[LedgerRow]:
    """解析台账 CSV。必须含井盖号、所属街区两列。"""
    reader = csv.reader(io.StringIO(text))
    rows = list(reader)
    if not rows:
        raise ParseError("台账文件为空")
    header = [h.strip() for h in rows[0]]
    col = _map_headers(header)
    canon_cols = set(col.values())
    if "cover" not in canon_cols or "district" not in canon_cols:
        raise ParseError(
            "台账表头必须包含「井盖号」和「所属街区」列（可下载模板核对格式）",
        )
    cover_idx = next(i for i, c in col.items() if c == "cover")
    district_idx = next(i for i, c in col.items() if c == "district")
    note_idx = next((i for i, c in col.items() if c == "note"), None)

    result: List[LedgerRow] = []
    seen: dict[str, str] = {}
    errors: List[str] = []
    for line_no, row in enumerate(rows[1:], start=2):
        if not any((v or "").strip() for v in row):
            continue
        cover = row[cover_idx].strip() if cover_idx < len(row) else ""
        district = row[district_idx].strip() if district_idx < len(row) else ""
        note = row[note_idx].strip() if note_idx is not None and note_idx < len(row) else ""
        if not cover or not district:
            errors.append(f"第 {line_no} 行缺少井盖号或所属街区")
            continue
        if cover in seen and seen[cover] != district:
            errors.append(
                f"第 {line_no} 行：井盖号 {cover} 在文件内对应多个街区"
                f"（{seen[cover]} / {district}）"
            )
            continue
        seen[cover] = district
        result.append(LedgerRow(cover, district, note))
    if errors:
        raise ParseError("台账文件存在以下问题，已整份拒绝导入（原台账保持不变）", errors)
    if not result:
        raise ParseError("台账文件没有有效数据行")
    return result


def parse_sheet_csv(text: str) -> List[SheetGroup]:
    """解析清点单 CSV，按 (轮次, 街区) 聚合成若干整份单据。

    一个文件可同时包含多个街区/轮次的单据（用于批量报送或批量更正）。
    """
    reader = csv.DictReader(io.StringIO(text))
    if reader.fieldnames is None:
        raise ParseError("清点单文件为空或缺少表头")
    col = _map_headers(reader.fieldnames)
    canon_cols = set(col.values())
    missing = [name for name, key in (("轮次", "round"), ("街区", "district"),
                                      ("是否走遍街区", "walked"), ("井盖号", "cover"))
               if key not in canon_cols]
    if missing:
        raise ParseError(
            "清点单表头缺少必需列：" + "、".join(missing)
            + "（需要：轮次, 街区, 是否走遍街区, 井盖号；可下载模板）"
        )
    idx_round = next(i for i, c in col.items() if c == "round")
    idx_district = next(i for i, c in col.items() if c == "district")
    idx_walked = next(i for i, c in col.items() if c == "walked")
    idx_cover = next(i for i, c in col.items() if c == "cover")

    groups: dict[tuple[int, str], SheetGroup] = {}
    errors: List[str] = []

    def cell(row: dict, idx: int) -> str:
        # DictReader 的键是原始表头；按映射位置取值需要用 reader.fieldnames
        raw_name = reader.fieldnames[idx] if idx < len(reader.fieldnames or []) else None
        return str(row.get(raw_name) or "").strip()

    for line_no, row in enumerate(reader, start=2):
        if not any((v or "").strip() for v in row.values() if isinstance(v, str)):
            continue
        round_raw = cell(row, idx_round)
        district = cell(row, idx_district)
        walked_raw = cell(row, idx_walked)
        cover = cell(row, idx_cover)

        if not round_raw and not district and not cover and not walked_raw:
            continue
        try:
            round_no = normalize_round(round_raw, line_no) if round_raw else None
        except ParseError as e:
            errors.append(str(e))
            continue
        if not district:
            errors.append(f"第 {line_no} 行缺少街区")
            continue
        try:
            walked = normalize_walked(walked_raw, line_no) if walked_raw else None
        except ParseError as e:
            errors.append(str(e))
            continue

        key = (round_no, district) if round_no else (None, district)
        group = groups.get(key)
        if group is None:
            group = SheetGroup(round_no=round_no or 0, district=district,
                               fully_walked=False)
            groups[key] = group
        if walked is not None:
            if group.walked_provided and group.fully_walked != walked:
                errors.append(
                    f"第 {line_no} 行：{district} 第{round_no or '?'}轮的"
                    f"“是否走遍街区”标记互相矛盾（既有 {group.fully_walked} 又有 {walked}）"
                )
            group.fully_walked = walked
            group.walked_provided = True
        if cover:
            if cover in group.covers:
                if cover not in group.duplicate_covers:
                    group.duplicate_covers.append(cover)
            else:
                group.covers.append(cover)

    if errors:
        raise ParseError("清点单文件存在以下问题，已整份拒绝（未写入任何单据，原版保持不变）",
                         errors)

    result: List[SheetGroup] = []
    for key, group in groups.items():
        if key[0] is None or key[0] not in (1, 2):
            raise ParseError(f"街区 {group.district} 存在无法确定轮次的行")
        if not group.walked_provided:
            raise ParseError(
                f"{group.district} 第{group.round_no}轮缺少“是否走遍街区”标记"
                "（每行都应填写 是/否）"
            )
        result.append(group)
    result.sort(key=lambda g: (g.round_no, g.district))
    return result
