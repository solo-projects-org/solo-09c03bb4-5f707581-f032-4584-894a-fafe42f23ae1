"""Flask 应用：台账导入、清点单报送/整份更正、待核清单、历史快照。"""

from __future__ import annotations

import csv
import io
import json
import os
import sqlite3
from pathlib import Path
from typing import Any, Dict, List

from flask import (
    Flask, Response, abort, flash, jsonify, redirect, render_template,
    request, send_from_directory, url_for,
)

from . import config
from .db import close_db, get_db, init_db
from .parsing import (
    ParseError, decode_bytes, parse_cover_text, parse_ledger_csv,
    parse_sheet_csv,
)
from .reconcile import (
    ACTION_CATEGORIES, CATEGORY_META, build_reconciliation, filter_rows,
)
from .services import (
    ServiceError, SheetReplaced, apply_ledger_import, apply_sheet_group,
    new_batch_id,
)


def create_app(test_config: dict | None = None) -> Flask:
    app = Flask(
        __name__,
        template_folder="templates",
        static_folder="static",
    )
    app.config.update(
        SECRET_KEY=os.environ.get(
            "SECRET_KEY", "manhole-ledger-dev-key-change-in-production"
        ),
        MAX_CONTENT_LENGTH=config.MAX_UPLOAD_BYTES,
        JSON_AS_ASCII=False,
    )
    if test_config:
        app.config.update(test_config)

    # 让 /api/checklist.json 直接输出中文（默认会转义为 \uXXXX）。
    app.json.ensure_ascii = False
    app.jinja_env.filters["from_json"] = json.loads

    # 启动即确保表存在（幂等）；样例由 entrypoint / CLI 显式播种。
    init_db(app.config.get("DATABASE") or config.DB_PATH)
    app.teardown_appcontext(close_db)

    def _wants_json() -> bool:
        # 并发试跑/脚本可用 ?format=json 或 Accept: application/json 取得结构化 409。
        if request.args.get("format") == "json":
            return True
        return "application/json" in request.headers.get("Accept", "")

    def _current_active_for(sheet: sqlite3.Row) -> sqlite3.Row | None:
        return get_db().execute(
            "SELECT * FROM sheets WHERE round_no = ? AND district = ? AND status = 'active'",
            (sheet["round_no"], sheet["district"]),
        ).fetchone()

    def _replaced_response(requested: sqlite3.Row | None,
                          current: sqlite3.Row | None,
                          message: str | None = None) -> Any:
        """指定旧单号遇到该单已被换下：统一 409，并指向当前生效单（网页/JSON）。"""
        req_id = int(requested["id"]) if requested is not None else None
        cur_id = int(current["id"]) if current is not None else None
        if message is None:
            if current is not None:
                message = (
                    f"清点单 #{req_id} 已被同事的更正换下，不再是当前生效版本；"
                    f"第{current['round_no']}轮 · {current['district']} 当前生效单为 "
                    f"#{cur_id}。请打开当前生效单核对后再发起更正，本次请求未写入任何数据。"
                )
            else:
                message = (
                    f"清点单 #{req_id} 已不是生效版本，且该「轮次 × 街区」当前没有生效单；"
                    "本次请求未写入任何数据，如需重新登记请使用报送入口。"
                )
        if _wants_json():
            return jsonify({
                "error": "sheet_replaced",
                "status": 409,
                "requested_sheet_id": req_id,
                "current_sheet_id": cur_id,
                "round_no": current["round_no"] if current is not None else None,
                "district": current["district"] if current is not None else None,
                "current_detail_url": url_for("sheet_detail", sid=cur_id) if cur_id else None,
                "current_correct_url": url_for("sheet_correct_form", sid=cur_id) if cur_id else None,
                "message": message,
            }), 409
        return render_template(
            "error.html",
            code=409,
            icon="🔄",
            message=message,
            current_sheet=current,
            requested_sheet_id=req_id,
            primary_url=(url_for("sheet_correct_form", sid=cur_id) if cur_id
                         else url_for("upload_form", mode="correct")),
            primary_label=(f"对当前生效单 #{cur_id} 发起更正" if cur_id
                           else "前往 CSV 批量更正"),
            detail_url=(url_for("sheet_detail", sid=cur_id) if cur_id
                        else (url_for("sheet_detail", sid=req_id) if req_id
                              else url_for("sheets"))),
            detail_label=(f"查看当前生效单 #{cur_id}" if cur_id
                          else (f"查看旧单 #{req_id}（旧清单仍可查）" if req_id
                                else "返回单据列表")),
            old_url=url_for("sheet_detail", sid=req_id) if req_id else None,
            old_label=(f"查看被替换的旧单 #{req_id}（旧清单与历史快照仍可查）"
                       if req_id else None),
        ), 409

    # ------------------------------------------------------------------ 首页
    @app.get("/")
    def index() -> str:
        result = build_reconciliation(get_db())
        conn = get_db()
        recent_sheets = conn.execute(
            """
            SELECT s.*,
                   (SELECT COUNT(*) FROM scans sc WHERE sc.sheet_id = s.id) AS scan_count
            FROM sheets s ORDER BY s.id DESC LIMIT 8
            """
        ).fetchall()
        recent_snapshots = conn.execute(
            "SELECT * FROM snapshots ORDER BY id DESC LIMIT 5"
        ).fetchall()
        return render_template(
            "index.html",
            result=result,
            recent_sheets=recent_sheets,
            recent_snapshots=recent_snapshots,
            category_meta=CATEGORY_META,
        )

    # -------------------------------------------------------------- 台账管理
    @app.get("/ledger")
    def ledger() -> str:
        q = (request.args.get("q") or "").strip()
        conn = get_db()
        if q:
            like = f"%{q}%"
            items = conn.execute(
                "SELECT * FROM ledger WHERE cover_no LIKE ? OR district LIKE ? "
                "ORDER BY district, cover_no",
                (like, like),
            ).fetchall()
        else:
            items = conn.execute(
                "SELECT * FROM ledger ORDER BY district, cover_no"
            ).fetchall()
        districts = [
            r["district"] for r in conn.execute(
                "SELECT DISTINCT district FROM ledger ORDER BY district"
            ).fetchall()
        ]
        return render_template("ledger.html", items=items, q=q, districts=districts)

    @app.post("/ledger/import")
    def ledger_import() -> str:
        mode = request.form.get("mode", "upsert")
        upload = request.files.get("file")
        if upload is None or not upload.filename:
            return render_template("ledger.html", items=[], q="", districts=[],
                                  import_error="请选择要导入的台账 CSV 文件"), 400
        raw = upload.read()
        try:
            text = decode_bytes(raw, upload.filename)
            rows = parse_ledger_csv(text)
        except ParseError as e:
            conn = get_db()
            items = conn.execute("SELECT * FROM ledger ORDER BY district, cover_no").fetchall()
            districts = [r["district"] for r in conn.execute(
                "SELECT DISTINCT district FROM ledger ORDER BY district").fetchall()]
            return render_template(
                "ledger.html", items=items, q="", districts=districts,
                import_error=str(e), import_errors=e.errors,
                filename=upload.filename,
            ), 400

        try:
            stats = apply_ledger_import(
                get_db(), rows, mode=mode, source="csv-upload",
                filename=upload.filename,
            )
        except ServiceError as e:
            flash(f"台账导入失败，原台账未改动：{e}", "error")
            return redirect(url_for("ledger"))
        flash(
            f"台账导入完成（{ '整份替换' if mode == 'replace' else '追加/更新' }）："
            f"新增 {stats['inserted']} 条，更新 {stats['updated']} 条；"
            "待核清单已按新台账重新核对。",
            "success",
        )
        return redirect(url_for("ledger"))

    # ------------------------------------------------------------- 清点单列表
    @app.get("/sheets")
    def sheets() -> str:
        round_filter = request.args.get("round", "")
        district_filter = (request.args.get("district") or "").strip()
        status_filter = request.args.get("status", "active")

        sql = """
            SELECT s.*,
                   (SELECT COUNT(*) FROM scans sc WHERE sc.sheet_id = s.id) AS scan_count
            FROM sheets s
            WHERE 1=1
        """
        params: List[Any] = []
        if round_filter in ("1", "2"):
            sql += " AND s.round_no = ?"
            params.append(int(round_filter))
        if district_filter:
            sql += " AND s.district = ?"
            params.append(district_filter)
        if status_filter in ("active", "superseded", "all"):
            if status_filter != "all":
                sql += " AND s.status = ?"
                params.append(status_filter)
        sql += " ORDER BY s.round_no, s.district, s.id DESC"
        sheet_rows = get_db().execute(sql, params).fetchall()

        districts = [r["district"] for r in get_db().execute(
            "SELECT DISTINCT district FROM ledger ORDER BY district").fetchall()]
        sheet_districts = [r["district"] for r in get_db().execute(
            "SELECT DISTINCT district FROM sheets ORDER BY district").fetchall()]
        all_districts = sorted(set(districts) | set(sheet_districts))

        # 覆盖矩阵：每个街区 × 两轮的当前生效单状态（含扫描号数）
        active = get_db().execute(
            "SELECT * FROM sheets WHERE status='active'"
        ).fetchall()
        scan_counts = {
            r["sheet_id"]: r["c"] for r in get_db().execute(
                "SELECT sheet_id, COUNT(*) AS c FROM scans GROUP BY sheet_id"
            ).fetchall()
        }
        matrix: Dict[str, Dict[int, dict]] = {}
        for s in active:
            matrix.setdefault(s["district"], {})[s["round_no"]] = {
                "sheet": s,
                "scan_count": scan_counts.get(s["id"], 0),
            }

        return render_template(
            "sheets.html",
            sheet_rows=sheet_rows,
            all_districts=all_districts,
            round_filter=round_filter,
            district_filter=district_filter,
            status_filter=status_filter,
            matrix=matrix,
        )

    @app.get("/sheets/new")
    def sheet_new_form() -> str:
        districts = [r["district"] for r in get_db().execute(
            "SELECT DISTINCT district FROM ledger ORDER BY district").fetchall()]
        return render_template("sheet_form.html", districts=districts, form={},
                               error=None, mode="report")

    @app.post("/sheets/submit")
    def sheet_submit() -> Any:
        form = request.form
        districts = [r["district"] for r in get_db().execute(
            "SELECT DISTINCT district FROM ledger ORDER BY district").fetchall()]
        try:
            round_no = int(form.get("round", ""))
            if round_no not in (1, 2):
                raise ServiceError("轮次只能选择第 1 轮或第 2 轮")
            fully_walked = form.get("fully_walked") == "1"
            covers = parse_cover_text(form.get("covers", ""))
            result = apply_sheet_group(
                get_db(),
                round_no=round_no,
                district=form.get("district", ""),
                fully_walked=fully_walked,
                covers=covers,
                kind="report",
                source="manual",
                note=form.get("note", ""),
            )
        except (ServiceError, ValueError) as e:
            return render_template(
                "sheet_form.html", districts=districts, form=form,
                error=str(e), mode="report",
            ), 400
        flash(f"第{result['round']}轮 {result['district']} 报送单 #{result['sheet_id']} 已生效，"
              f"扫描 {result['cover_count']} 个井盖号，待核清单已同步。", "success")
        return redirect(url_for("sheet_detail", sid=result["sheet_id"]))

    @app.get("/sheets/<int:sid>")
    def sheet_detail(sid: int) -> str:
        conn = get_db()
        sheet = conn.execute("SELECT * FROM sheets WHERE id = ?", (sid,)).fetchone()
        if sheet is None:
            abort(404)
        scans = conn.execute(
            "SELECT sc.*, l.district AS ledger_district "
            "FROM scans sc LEFT JOIN ledger l ON l.cover_no = sc.cover_no "
            "WHERE sc.sheet_id = ? ORDER BY sc.position, sc.id",
            (sid,),
        ).fetchall()
        # 同键全部版本时间线
        versions = conn.execute(
            """
            SELECT s.*,
                   (SELECT COUNT(*) FROM scans sc WHERE sc.sheet_id = s.id) AS scan_count
            FROM sheets s
            WHERE s.round_no = ? AND s.district = ?
            ORDER BY s.id
            """,
            (sheet["round_no"], sheet["district"]),
        ).fetchall()
        current_active = conn.execute(
            "SELECT * FROM sheets WHERE round_no = ? AND district = ? AND status='active'",
            (sheet["round_no"], sheet["district"]),
        ).fetchone()
        # 该单扫描号在当前结论中的分类（用于行内标记）
        result = build_reconciliation(conn)
        cat_by_cover = {r["cover_no"]: r["category"] for r in result["rows"]}
        return render_template(
            "sheet_detail.html",
            sheet=sheet, scans=scans, versions=versions,
            current_active=current_active, cat_by_cover=cat_by_cover,
            category_meta=CATEGORY_META,
        )

    @app.get("/sheets/<int:sid>/correct")
    def sheet_correct_form(sid: int) -> Any:
        conn = get_db()
        sheet = conn.execute("SELECT * FROM sheets WHERE id = ?", (sid,)).fetchone()
        if sheet is None:
            abort(404)
        if sheet["status"] != "active":
            # 指定的旧单已被换下：409，并把入口指向当前生效单。
            return _replaced_response(sheet, _current_active_for(sheet))
        covers = [r["cover_no"] for r in conn.execute(
            "SELECT cover_no FROM scans WHERE sheet_id=? ORDER BY position, id", (sid,)
        ).fetchall()]
        return render_template(
            "sheet_correct.html", sheet=sheet, covers=covers,
            form=None, error=None,
        )

    @app.post("/sheets/<int:sid>/correct")
    def sheet_correct_submit(sid: int) -> Any:
        conn = get_db()
        sheet = conn.execute("SELECT * FROM sheets WHERE id = ?", (sid,)).fetchone()
        if sheet is None:
            abort(404)
        if sheet["status"] != "active":
            # 提交时该单已被其他窗口/同事换下：409 并指向当前生效单。
            return _replaced_response(sheet, _current_active_for(sheet))
        covers = parse_cover_text(request.form.get("covers", ""))
        fully_walked = request.form.get("fully_walked") == "1"
        try:
            result = apply_sheet_group(
                conn,
                round_no=sheet["round_no"],
                district=sheet["district"],
                fully_walked=fully_walked,
                covers=covers,
                kind="correction",
                source="manual",
                note=request.form.get("note", ""),
                expected_sheet_id=sid,
            )
        except SheetReplaced as e:
            # 并发窗口先一步生效：本请求回滚未写，返回 409 与当前生效单指引。
            current = None
            if e.current_sheet_id is not None:
                current = conn.execute(
                    "SELECT * FROM sheets WHERE id = ?", (e.current_sheet_id,)
                ).fetchone()
            if current is None:
                current = _current_active_for(sheet)
            return _replaced_response(sheet, current, message=str(e))
        except ServiceError as e:
            old_covers = [r["cover_no"] for r in conn.execute(
                "SELECT cover_no FROM scans WHERE sheet_id=? ORDER BY position, id", (sid,)
            ).fetchall()]
            return render_template(
                "sheet_correct.html", sheet=sheet, covers=old_covers,
                form=request.form, error=str(e),
                submitted_covers=request.form.get("covers", ""),
                submitted_walked=request.form.get("fully_walked", "1"),
            ), 400
        flash(
            f"整份更正单 #{result['sheet_id']} 已与新结论一并生效"
            f"（替代旧单 #{result['old_sheet_id']}），待核清单已反映本次更正；"
            "旧清单保留在版本历史中可随时查阅。",
            "success",
        )
        return redirect(url_for("sheet_detail", sid=result["sheet_id"]))

    # ------------------------------------------------------- CSV 批量报送/更正
    @app.get("/upload")
    def upload_form() -> str:
        mode = request.args.get("mode", "report")
        if mode not in ("report", "correct"):
            mode = "report"
        return render_template("upload.html", mode=mode, error=None)

    @app.post("/sheets/upload")
    def sheets_upload() -> Any:
        mode = request.form.get("mode", "report")
        if mode not in ("report", "correct"):
            mode = "report"
        upload = request.files.get("file")
        if upload is None or not upload.filename:
            return render_template("upload.html", mode=mode,
                                   error="请选择要上传的 CSV 文件"), 400
        try:
            text = decode_bytes(upload.read(), upload.filename)
            groups = parse_sheet_csv(text)
        except ParseError as e:
            return render_template(
                "upload_result.html", mode=mode, filename=upload.filename,
                fatal=str(e), parse_errors=e.errors, results=[], batch_id=None,
            ), 400

        batch_id = new_batch_id("SHEET")
        # 页面/表单模式用词 report|correct，服务层单据类型用词 report|correction。
        kind = "correction" if mode == "correct" else "report"
        results: List[Dict[str, Any]] = []
        for group in groups:
            # 记录进入本组前该键的生效单；服务层在写锁内会再权威重读一次。
            # 若二者不同，说明处理期间同事先换过单——结果页如实标注
            # “本批已接着更正新生效单”，且前后单号对应真实替换链。
            pre_active = get_db().execute(
                "SELECT id FROM sheets WHERE round_no = ? AND district = ? "
                "AND status = 'active'",
                (group.round_no, group.district),
            ).fetchone()
            pre_sheet_id = int(pre_active["id"]) if pre_active is not None else None
            try:
                r = apply_sheet_group(
                    get_db(),
                    round_no=group.round_no,
                    district=group.district,
                    fully_walked=group.fully_walked,
                    covers=group.covers,
                    kind=kind,
                    source="csv-upload",
                    filename=upload.filename,
                    batch_id=batch_id,
                    note=f"CSV 批量{('更正' if mode == 'correct' else '报送')}",
                )
                followed_newer = bool(
                    kind == "correction"
                    and pre_sheet_id is not None
                    and r.get("old_sheet_id") != pre_sheet_id
                )
                results.append({"ok": True, **r,
                                "duplicate_covers": group.duplicate_covers,
                                "pre_sheet_id": pre_sheet_id,
                                "followed_newer": followed_newer})
            except SheetReplaced as e:
                # 批量按 (轮次,街区) 跟当前生效单，服务层锁内重读后正常不会抛；
                # 兜底：仅本组记失败并附当前单指引，后续组继续处理。
                results.append({
                    "ok": False,
                    "round": group.round_no,
                    "district": group.district,
                    "kind": kind,
                    "cover_count": len(group.covers),
                    "error": str(e),
                    "duplicate_covers": group.duplicate_covers,
                    "current_sheet_id": e.current_sheet_id,
                })
            except ServiceError as e:
                results.append({
                    "ok": False,
                    "round": group.round_no,
                    "district": group.district,
                    "kind": kind,
                    "cover_count": len(group.covers),
                    "error": str(e),
                    "duplicate_covers": group.duplicate_covers,
                })
            except Exception as e:  # noqa: BLE001 - 批次边界：单组意外失败只回滚该组
                app.logger.exception(
                    "批量上传第 %s 轮 %s 组写入失败，已保留该组原生效单",
                    group.round_no, group.district,
                )
                results.append({
                    "ok": False,
                    "round": group.round_no,
                    "district": group.district,
                    "kind": kind,
                    "cover_count": len(group.covers),
                    "error": (f"本组写入失败，原有生效单已回滚保留，其他组不受影响："
                              f"{type(e).__name__}: {e}"),
                    "duplicate_covers": group.duplicate_covers,
                })
        applied = sum(1 for r in results if r["ok"])
        failed = len(results) - applied
        return render_template(
            "upload_result.html", mode=mode, filename=upload.filename,
            fatal=None, parse_errors=[], results=results, batch_id=batch_id,
            applied=applied, failed=failed,
        )

    # --------------------------------------------------------------- 待核清单
    @app.get("/checklist")
    def checklist() -> str:
        cat = request.args.get("cat", "todo")
        if cat not in ("todo", "all", *ACTION_CATEGORIES, "incomplete", "ok"):
            cat = "todo"
        result = build_reconciliation(get_db())
        rows = filter_rows(result, cat)
        return render_template(
            "checklist.html", result=result, rows=rows, cat=cat,
            category_meta=CATEGORY_META, action_categories=ACTION_CATEGORIES,
        )

    @app.get("/checklist/export.csv")
    def checklist_export() -> Response:
        cat = request.args.get("cat", "todo")
        result = build_reconciliation(get_db())
        rows = filter_rows(result, cat)
        buf = io.StringIO()
        buf.write("﻿")  # UTF-8 BOM，Excel 直接打开不乱码
        writer = csv.writer(buf)
        writer.writerow(["类别", "井盖号", "所属街区", "扫到街区/轮次", "判定依据"])
        for r in rows:
            loc = "；".join(
                f"{loc['district']}第{loc['round']}轮"
                + ("（跨区）" if loc["cross"] else "")
                for loc in r["locations"]
            ) or "无扫描记录"
            writer.writerow([
                r["category_label"], r["cover_no"], r["home_district"] or "（台账无）",
                loc, r["basis"],
            ])
        stamp = result["summary"]["generated_at"].replace(":", "").replace(" ", "-")
        return Response(
            buf.getvalue(),
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition":
                     f"attachment; filename=manhole-checklist-{cat}-{stamp}.csv"},
        )

    @app.get("/api/checklist.json")
    def api_checklist() -> Response:
        return jsonify(build_reconciliation(get_db()))

    # ------------------------------------------------------------- 历史快照
    @app.get("/snapshots")
    def snapshots() -> str:
        rows = get_db().execute(
            """
            SELECT sn.*, s.round_no AS sheet_round, s.district AS sheet_district,
                   s.kind AS sheet_kind, s.status AS sheet_status
            FROM snapshots sn LEFT JOIN sheets s ON s.id = sn.sheet_id
            ORDER BY sn.id DESC
            """
        ).fetchall()
        return render_template("snapshots.html", snapshots=rows)

    @app.get("/snapshots/<int:sid>")
    def snapshot_detail(sid: int) -> Any:
        snap = get_db().execute(
            "SELECT * FROM snapshots WHERE id = ?", (sid,)
        ).fetchone()
        if snap is None:
            abort(404)
        rows = json.loads(snap["rows_json"])
        summary = json.loads(snap["summary_json"])
        return render_template(
            "snapshot_detail.html", snap=snap, rows=rows, summary=summary,
            category_meta=CATEGORY_META,
        )

    # ------------------------------------------------------------- 样例/模板
    @app.get("/samples/<path:filename>")
    def sample_file(filename: str) -> Any:
        if not filename.endswith(".csv") or "/" in filename or ".." in filename:
            abort(404)
        path = config.SAMPLE_DIR / filename
        if not path.is_file():
            abort(404)
        return send_from_directory(config.SAMPLE_DIR, filename, as_attachment=False)

    @app.get("/download/ledger-template")
    def ledger_template() -> Response:
        content = "﻿井盖号,所属街区,备注\nGJ-0101,示例街区,模板示例行（可删除）\n"
        return Response(
            content, mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition":
                     "attachment; filename=ledger-template.csv"},
        )

    @app.get("/download/sheet-template")
    def sheet_template() -> Response:
        content = (
            "﻿轮次,街区,是否走遍街区,井盖号\n"
            "1,示例街区,是,GJ-0101\n"
            "1,示例街区,是,GJ-0102\n"
            "2,示例街区,是,GJ-0101\n"
        )
        return Response(
            content, mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition":
                     "attachment; filename=sheet-template.csv"},
        )

    @app.get("/healthz")
    def healthz() -> Response:
        try:
            get_db().execute("SELECT 1").fetchone()
            return jsonify(ok=True, service="manhole-ledger")
        except Exception as exc:  # noqa: BLE001
            return jsonify(ok=False, error=str(exc)), 500

    # ------------------------------------------------------------- 错误页
    @app.errorhandler(400)
    def bad_request(_e: Any) -> Any:
        return render_template("error.html", code=400,
                               message="请求格式有误或上传内容不符合要求。"), 400

    @app.errorhandler(404)
    def not_found(_e: Any) -> Any:
        return render_template("error.html", code=404,
                               message="页面或记录不存在。"), 404

    @app.errorhandler(413)
    def too_large(_e: Any) -> Any:
        return render_template("error.html", code=413,
                               message="上传文件过大（上限 8MB）。"), 413

    @app.errorhandler(500)
    def server_error(_e: Any) -> Any:
        return render_template("error.html", code=500,
                               message="服务器内部错误，本次操作未生效；请查看日志后重试。"), 500

    return app


# gunicorn / flask 直接使用的 WSGI 对象。
app = create_app()
