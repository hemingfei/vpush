"""Standalone V Push SQLite maintenance. See docs/db-ops.md."""

import argparse
import gzip
import json
import os
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, time, timedelta, timezone
from pathlib import Path

BJ = timezone(timedelta(hours=8))
LOGS = ("push_logs", "error_logs", "source_events", "admin_logs", "ai_analysis_logs")


def midnight(day):
    return (
        datetime.combine(day, time.min, BJ)
        .astimezone(UTC)
        .strftime("%Y-%m-%d %H:%M:%S")
    )


def quote(name):
    return '"' + name.replace('"', '""') + '"'


def sizes(db, tables, page):
    try:
        return list(
            db.execute("""
            SELECT coalesce(s.tbl_name,d.name),
                   sum(CASE WHEN s.type='index' THEN 0 ELSE d.pgsize END),
                   sum(CASE WHEN s.type='index' THEN d.pgsize ELSE 0 END)
            FROM dbstat d LEFT JOIN sqlite_master s ON d.name=s.name
            GROUP BY 1 ORDER BY sum(d.pgsize) DESC
        """)
        )
    except sqlite3.OperationalError as exc:
        if "no such table: dbstat" not in str(exc):
            raise
    # Windows SQLite often lacks dbstat. Measure freed pages on a private copy.
    if db.execute("PRAGMA page_count").fetchone()[0] * page > 256 * 1024**2:
        print("dbstat unavailable, use Linux Python for per-table bytes")
        return []
    with closing(sqlite3.connect(":memory:")) as copy:
        db.backup(copy)
        copy.execute("PRAGMA foreign_keys=OFF")
        copy.execute("PRAGMA auto_vacuum=NONE")
        if copy.execute("PRAGMA auto_vacuum").fetchone()[0]:
            return []
        rows = []
        for name in tables:
            before = copy.execute("PRAGMA freelist_count").fetchone()[0]
            copy.execute("DROP TABLE " + quote(name))
            after = copy.execute("PRAGMA freelist_count").fetchone()[0]
            rows.append((name, (after - before) * page, None))
        print("dbstat unavailable, combined table + index bytes from memory copy")
        return sorted(rows, key=lambda r: -r[1])


def stats(db, path):
    db.execute("BEGIN")
    page, count, free = [
        db.execute("PRAGMA " + key).fetchone()[0]
        for key in ("page_size", "page_count", "freelist_count")
    ]
    files = {}
    for suffix in ("", "-wal", "-shm", "-journal"):
        file = Path(str(path) + suffix)
        if file.exists():
            files[file.name] = file.stat().st_size
    tables = [
        r[0]
        for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND rootpage>0 AND name NOT LIKE 'sqlite_%'"
        )
    ]
    rows = sizes(db, tables, page)
    result = []
    for name, data, idx in rows or [(t, None, None) for t in tables]:
        n = (
            db.execute("SELECT count(*) FROM " + quote(name)).fetchone()[0]
            if name in tables
            else "-"
        )
        result.append(
            [
                name,
                n,
                data + (idx or 0) if data is not None else None,
                data if idx is not None else None,
                idx,
            ]
        )
    return {"logical": page * count, "free": free * page, "files": files, "tables": result}


def report(db, path):
    data = stats(db, path)
    print("logical_bytes=", data["logical"], "free_bytes=", data["free"])
    for name, size in data["files"].items():
        print(name, size)
    print("name rows total_bytes table_bytes index_bytes")
    for row in data["tables"]:
        print(*["-" if v is None else v for v in row])


def payload(db, table, alias="", only=None):
    fields = [
        f"coalesce(length(cast({alias}{quote(name)} as blob)),0)"
        for _, name, kind, *_ in db.execute("PRAGMA table_info(" + quote(table) + ")")
        if (name == only if only else kind.upper() in ("TEXT", "BLOB"))
    ]
    return "+".join(fields) or "0"


def distribution(db, limit):
    db.execute("BEGIN")
    months = []
    for table, column in [
        ("posts", "fetched_at"),
        ("ai_analysis_logs", "created_at"),
        ("news_articles", "fetched_at"),
        *[(t, "created_at") for t in LOGS if t != "ai_analysis_logs"],
    ]:
        if column not in {r[1] for r in db.execute("PRAGMA table_info(" + table + ")")}:
            continue
        for month, n, size in db.execute(
            f"SELECT strftime('%Y-%m',{column},'+8 hours'),count(*),sum({payload(db, table)}) "
            f"FROM {table} GROUP BY 1 ORDER BY 1 DESC"
        ):
            months.append([month, table, n, size])
    authors = list(
        db.execute(
            f"SELECT p.kol_id,count(*),sum({payload(db, 'posts', 'p.')}),k.name "
            "FROM posts p LEFT JOIN kols k ON k.id=p.kol_id GROUP BY p.kol_id ORDER BY 3 DESC LIMIT ?",
            (limit,),
        )
    )
    return {"months": months, "authors": authors}


def breakdown(db, limit):
    result = distribution(db, limit)
    for key, title in [
        ("months", "month_BJ table rows payload_bytes"),
        ("authors", "kol_id rows payload_bytes name"),
    ]:
        print(title)
        for row in result[key]:
            print(*row)


def reserve(path):
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb")


def backup(db, path):
    reserve(path).close()
    try:
        with closing(sqlite3.connect(path)) as dest:
            db.backup(dest, pages=512)
            if dest.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise RuntimeError("backup failed quick_check")
    except BaseException:
        path.unlink()
        raise
    print("verified backup", path)


def messages(db, args):
    clauses, params = [], []
    if args.kol_id:
        clauses.append("p.kol_id IN (" + ",".join("?" for _ in args.kol_id) + ")")
        params.extend(args.kol_id)
    if args.name:
        clauses.append("k.name=?")
        params.append(args.name)
    if args.start or args.end:
        stamp = (
            "CASE WHEN p.published_at='' THEN datetime(p.fetched_at,'+8 hours') "
            "WHEN substr(p.published_at,12) GLOB '*[Z+-]*' THEN datetime(p.published_at,'+8 hours') "
            "ELSE p.published_at END"
        )
        for day, op in [(args.start, ">="), (args.end, "<=")]:
            if day:
                clauses.append(f"date({stamp}) {op} ?")
                params.append(day.isoformat())
    sql = (
        "SELECT p.*, k.name AS kol_name FROM posts p LEFT JOIN kols k ON k.id=p.kol_id"
    )
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    cursor = db.execute(sql + " ORDER BY p.id", params)
    keys = [col[0] for col in cursor.description]
    for row in cursor:
        yield (json.dumps(dict(zip(keys, row)), ensure_ascii=False) + "\n").encode()


def export(db, args):
    count = 0
    raw = reserve(args.out)
    try:
        with (
            raw,
            (
                gzip.GzipFile(fileobj=raw, mode="wb")
                if args.out.suffix == ".gz"
                else raw
            ) as out,
        ):
            for line in messages(db, args):
                out.write(line)
                count += 1
    except BaseException:
        args.out.unlink()
        raise
    print("exported", count)


def prune(db, args, guard=None, progress=None):
    cutoff = midnight(args.before)
    table = args.table
    if table not in LOGS or (args.prompts_only and table != "ai_analysis_logs"):
        raise ValueError("invalid log target")
    where = "created_at < ? AND datetime(created_at) < ?"
    if table == "ai_analysis_logs":
        where += " AND completed_at IS NOT NULL AND status IN ('success','failed')"
    if args.prompts_only:
        where += " AND prompt_text IS NOT NULL AND prompt_text != ''"
    params = (cutoff, cutoff)
    expr = payload(db, table, only="prompt_text" if args.prompts_only else None)
    n, size, last = db.execute(
        f"SELECT count(*),coalesce(sum({expr}),0),max(id) FROM {table} WHERE {where}",
        params,
    ).fetchone()
    action = "clear prompts" if args.prompts_only else "delete rows"
    print(table, action, "before UTC", cutoff, "matched", n, "payload_bytes", size)
    plan = {"count": n, "size": size, "last": last}
    if not args.apply:
        return plan
    if guard:
        guard(plan)
    if n and args.backup:
        backup(db, args.backup)
    change = (
        "UPDATE ai_analysis_logs SET prompt_text=NULL"
        if args.prompts_only
        else f"DELETE FROM {table}"
    )
    total = 0
    while total < n:
        with db:
            removed = db.execute(
                f"{change} WHERE id IN (SELECT id FROM {table} WHERE {where} AND id<=? ORDER BY id LIMIT ?)",
                (*params, last, min(1000, n - total)),
            ).rowcount
        if not removed:
            break
        total += removed
        if progress:
            progress(total)
    print("prompts cleared" if args.prompts_only else "deleted", total)
    return dict(plan, changed=total)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=os.getenv("DB_PATH", "data/dav.db"))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("stats")
    commands.add_parser("breakdown").add_argument("--top", type=int, default=10)
    commands.add_parser("backup").add_argument("--out", type=Path, required=True)
    exp = commands.add_parser("export")
    exp.add_argument("--start", type=date.fromisoformat)
    exp.add_argument("--end", type=date.fromisoformat)
    exp.add_argument("--kol-id", type=int, action="append")
    exp.add_argument("--name")
    exp.add_argument("--out", type=Path, required=True)
    clean = commands.add_parser("prune")
    clean.add_argument("--table", required=True, choices=LOGS)
    clean.add_argument("--before", required=True, type=date.fromisoformat)
    clean.add_argument("--apply", action="store_true")
    clean.add_argument("--prompts-only", action="store_true")
    clean.add_argument("--backup", type=Path)
    args = parser.parse_args(argv)
    if args.command == "export" and args.start and args.end and args.start > args.end:
        parser.error("start must be <= end")
    if args.command == "prune" and args.before > datetime.now(BJ).date():
        parser.error("future cutoff")
    if (
        args.command == "prune"
        and args.prompts_only
        and args.table != "ai_analysis_logs"
    ):
        parser.error("--prompts-only requires ai_analysis_logs")
    mode = "rw" if getattr(args, "apply", False) else "ro"
    path = args.db.resolve(strict=True)
    if (
        args.command == "stats"
        and not sqlite3.connect(":memory:")
        .execute("SELECT sqlite_compileoption_used('ENABLE_DBSTAT_VTAB')")
        .fetchone()[0]
    ):
        try:
            import apsw
        except ImportError:
            pass
        else:
            with closing(
                apsw.Connection(str(path), flags=apsw.SQLITE_OPEN_READONLY)
            ) as db:
                return report(db, path)
    with closing(sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True)) as db:
        if args.command == "stats":
            report(db, path)
        elif args.command == "breakdown":
            breakdown(db, args.top)
        elif args.command == "backup":
            backup(db, args.out)
        elif args.command == "export":
            export(db, args)
        else:
            prune(db, args)


if __name__ == "__main__":
    main()
