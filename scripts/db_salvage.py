"""Copy every readable row of a damaged SQLite DB into a fresh one (same schema).
Usage: python scripts/db_salvage.py src.db dst.db   Reads by rowid ranges and narrows down around bad pages."""
import sqlite3, sys
src, dst = sys.argv[1], sys.argv[2]
s = sqlite3.connect(src); d = sqlite3.connect(dst)
objs = s.execute("select type, name, sql from sqlite_master where sql is not null and name not like 'sqlite_%'").fetchall()
for t, n, q in objs:
    if t == "table": d.execute(q)
lost = {}
for t, n, q in objs:
    if t != "table": continue
    cols = [r[1] for r in s.execute(f'pragma table_info("{n}")')]
    ins = f'insert or ignore into "{n}" (rowid,{",".join(chr(34)+c+chr(34) for c in cols)}) values ({",".join("?" * (len(cols) + 1))})'
    try: lo, hi = s.execute(f'select min(rowid), max(rowid) from "{n}"').fetchone()
    except sqlite3.DatabaseError: lo, hi = 1, s.execute(f'select seq from sqlite_sequence where name=?', (n,)).fetchone()[0]
    if lo is None: continue
    def copy(a, b):
        try:
            rows = s.execute(f'select rowid, * from "{n}" where rowid between ? and ?', (a, b)).fetchall()
            d.executemany(ins, rows); return
        except sqlite3.DatabaseError:
            if a == b: lost[n] = lost.get(n, 0) + 1; return
            m = (a + b) // 2; copy(a, m); copy(m + 1, b)
    step = 5000
    for a in range(lo, hi + 1, step):
        copy(a, min(a + step - 1, hi))
    d.commit()
for t, n, q in objs:
    if t == "index":
        try: d.execute(q)
        except sqlite3.DatabaseError as e: print("index", n, e)
d.commit()
print("salvaged; unreadable rowids per table:", lost or "none")
