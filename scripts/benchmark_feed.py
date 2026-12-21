"""Run python -m scripts.benchmark_feed from the repository root. Uses only in-memory data."""
from statistics import median
from time import perf_counter

from app.db import DB


def main():
    db = DB(":memory:")
    ids = [db.add_kol("xueqiu", str(i), str(i)) for i in range(10)]
    db._execute("""
        WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM n WHERE x<5000)
        INSERT INTO posts(kol_id, platform, external_id, title, content, url, published_at, fetched_at)
        SELECT k.id, 'xueqiu', k.id||'-'||x, 't', hex(zeroblob(200)), 'u',
               datetime('now', '-'||x||' minutes'), 'now'
        FROM kols k, n
    """)
    for count, offset in [(2, 0), (10, 0), (10, 100), (10, 1000)]:
        times = []
        for _ in range(12):
            start = perf_counter()
            rows = db.list_feed_posts(ids[:count], limit=50, offset=offset, exclude_platforms=["twitter"])
            times.append(1000 * (perf_counter() - start))
            assert len(rows) == 50
        print(f"accounts={count} offset={offset} median={median(times[1:]):.2f} ms")


if __name__ == "__main__":
    main()
