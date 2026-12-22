"""Administrator-only maintenance for the active V Push database."""

import gzip
import sqlite3
from contextlib import closing
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryFile

from fastapi import Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from . import backup, db_ops


class Export(BaseModel):
    start: date | None = None
    end: date | None = None
    kol_id: list[int] = Field(default_factory=list, max_length=500)
    name: str | None = None


class Cleanup(BaseModel):
    table: str
    before: date
    prompts_only: bool = False
    apply: bool = False
    expected: dict | None = None
    backup: None = None


def register(router, db, require_admin, audit):
    def run(operation, write=False):
        def execute():
            mode = "rw" if write else "ro"
            path = Path(db.path).resolve()
            with closing(
                sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True)
            ) as conn:
                return operation(conn)

        try:
            return backup.with_lock(execute)
        except backup.BackupError as exc:
            raise HTTPException(exc.status, exc.message) from exc
        except (sqlite3.Error, OSError) as exc:
            raise HTTPException(
                503, "数据库操作失败，请检查磁盘空间和服务日志，重新预览后再试"
            ) from exc

    @router.get("/admin/database", dependencies=[Depends(require_admin)])
    def overview():
        def read(conn):
            result = db_ops.stats(conn, Path(db.path))
            result["kols"] = list(
                conn.execute("SELECT id,name,platform FROM kols ORDER BY name")
            )
            return result

        return run(read)

    @router.get("/admin/database/distribution", dependencies=[Depends(require_admin)])
    def distribution():
        return run(lambda conn: db_ops.distribution(conn, 20))

    @router.post("/admin/database/export")
    def download(body: Export, admin: dict = Depends(require_admin)):
        if body.start and body.end and body.start > body.end:
            raise HTTPException(422, "起始日期不能晚于结束日期")

        def prepare(conn):
            temp = TemporaryFile()  # noqa: SIM115 - response owns this handle
            try:
                with gzip.GzipFile(fileobj=temp, mode="wb") as out:
                    for line in db_ops.messages(conn, body):
                        out.write(line)
                temp.seek(0)
                audit(
                    admin,
                    "database_export",
                    "posts",
                    f"{body.start} ~ {body.end}, kol_ids={body.kol_id}",
                )
                return temp
            except BaseException:
                temp.close()
                raise

        file = run(prepare)
        return StreamingResponse(
            iter(lambda: file.read(262144), b""),
            media_type="application/gzip",
            headers={
                "Content-Disposition": "attachment; filename=posts.jsonl.gz",
                "Cache-Control": "no-store",
            },
            background=BackgroundTask(file.close),
        )

    @router.post("/admin/database/cleanup")
    def cleanup(body: Cleanup, admin: dict = Depends(require_admin)):
        if body.table not in db_ops.LOGS or (
            body.prompts_only and body.table != "ai_analysis_logs"
        ):
            raise HTTPException(422, "无效的清理范围")
        if body.before > datetime.now(db_ops.BJ).date():
            raise HTTPException(422, "截止日期不能晚于今天")

        changed = 0
        snapshot = None

        def progress(total):
            nonlocal changed
            changed = total

        def guard(plan):
            nonlocal snapshot
            if not plan["count"] or plan != body.expected:
                raise HTTPException(409, "匹配记录已变化，请重新预览")
            path = backup.snapshot(db)
            snapshot = path.name
            audit(
                admin,
                "database_cleanup_start",
                body.table,
                f"before={body.before} prompts_only={body.prompts_only} snapshot={path.name}",
            )

        try:
            result = run(lambda conn: db_ops.prune(conn, body, guard, progress), body.apply)
        except HTTPException as exc:
            if snapshot is None:
                raise
            raise HTTPException(
                exc.status_code,
                f"清理中断，已提交 {changed} 条。备份文件 {snapshot}，请重新预览后再试",
            ) from exc
        if body.apply:
            audit(admin, "database_cleanup_done", body.table, str(result["changed"]))
        return result
