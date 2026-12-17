# -*- coding: utf-8 -*-
"""一次性: 清理模拟盘测试残留账户 (2026-12-17 用户确认执行)。

用法: python -X utf8 _i19_paper_cleanup.py <db路径> [保留id,逗号分隔]
先用 sqlite backup API 备份同目录 .bak_20261217, 再级联删
paper_trade / paper_position / paper_account。
"""
import sqlite3
import sys

db = sys.argv[1]
keep = [int(x) for x in sys.argv[2].split(",")] if len(sys.argv) > 2 else []
bak = db + ".bak_20261217"

src = sqlite3.connect(db)
dst = sqlite3.connect(bak)
src.backup(dst)
dst.close()
print("backup ->", bak)

ph = ",".join("?" * len(keep)) if keep else "-1"
rows = src.execute(
    f"SELECT id,name,strategy,created_at FROM paper_account "
    f"WHERE id NOT IN ({ph}) ORDER BY id", keep).fetchall()
print("将删除", len(rows), "个账户:")
for r in rows:
    print("  ", r)
ids = [r[0] for r in rows]
if ids:
    iph = ",".join("?" * len(ids))
    for t in ("paper_trade", "paper_position"):
        try:
            n = src.execute(f"DELETE FROM {t} WHERE account_id IN ({iph})",
                            ids).rowcount
            print(f"  {t}: 删 {n} 行")
        except sqlite3.OperationalError as e:
            print(f"  {t}: 跳过 ({e})")
    src.execute(f"DELETE FROM paper_account WHERE id IN ({iph})", ids)
    src.commit()
left = src.execute("SELECT id,name,status FROM paper_account ORDER BY id").fetchall()
print("剩余账户:", left)
src.close()
