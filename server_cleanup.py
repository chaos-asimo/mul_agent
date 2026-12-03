# -*- coding: utf-8 -*-
"""服务器一次性记忆库治理脚本（幂等，可重复运行）。

用法（在服务器项目根，用服务的 venv 执行）：
    .venv/bin/python server_cleanup.py

做的事（所有删除前先备份，可回滚）：
  1) 备份 data/lobster_mu.db / data/memory.db 整库文件 → *.bak.YYYYMMDD
  2) v3 mu_memories：触发 schema 迁移（content_hash 唯一索引 + FTS5 建表回填）
  3) v3：删除 type=long_term 且 content 以 "重要事实:" 开头的脏数据（先入备份表）
  4) v3：收敛 weight>5.0 → 5.0
  5) v3：对每个用户跑 cleanup_expired（TTL/容量清理 + FTS 孤儿清理）
  6) 旧版 data/memory.db：同样删脏长期 + 收敛权重
  7) 打印清理前后计数与 FTS 一致性
"""
import os
import sys
import shutil
import sqlite3
from datetime import datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
os.chdir(ROOT)
sys.path.insert(0, ROOT)

DATE = datetime.now().strftime("%Y%m%d")
DIRTY_PREFIX = "重要事实:"
WEIGHT_MAX = 5.0


def backup_file(path):
    if not os.path.isfile(path):
        return None
    bak = path + ".bak." + DATE
    if not os.path.exists(bak):
        shutil.copy2(path, bak)
        print(f"  [备份] {path} -> {os.path.basename(bak)}")
    else:
        print(f"  [备份已存在] {os.path.basename(bak)}，跳过文件备份")
    return bak


def cnt(cur, sql, args=()):
    return cur.execute(sql, args).fetchone()[0]


def clean_v3():
    print("\n==== v3: data/lobster_mu.db (mu_memories) ====")
    db_path = os.path.join(ROOT, "data", "private", "lobster_mu.db")
    if not os.path.isfile(db_path):
        print("  跳过：文件不存在")
        return
    backup_file(db_path)

    import lobster_mu.memory_store as ms
    import lobster_mu.db as db

    # 触发 schema 迁移：content_hash 列+回填+去重+唯一索引 + FTS5 建表回填（失败静默降级）
    ms._ensure_schema()

    conn = db.get_conn()
    try:
        before_total = cnt(conn, "SELECT COUNT(*) FROM mu_memories")
        before_dirty = cnt(conn, "SELECT COUNT(*) FROM mu_memories WHERE type='long_term' AND content LIKE ?", (DIRTY_PREFIX + "%",))
        before_over = cnt(conn, "SELECT COUNT(*) FROM mu_memories WHERE weight > ?", (WEIGHT_MAX,))
        print(f"  清理前: 总{before_total} 脏长期{before_dirty} 权重超封顶{before_over}")

        # 脏长期 → 备份表 → 删除
        if before_dirty:
            bak_tbl = f"mu_memories_bak_{DATE}"
            conn.execute(f"DROP TABLE IF EXISTS {bak_tbl}")
            conn.execute(
                f"CREATE TABLE {bak_tbl} AS SELECT * FROM mu_memories "
                "WHERE type='long_term' AND content LIKE ?", (DIRTY_PREFIX + "%",))
            conn.execute(
                "DELETE FROM mu_memories WHERE type='long_term' AND content LIKE ?",
                (DIRTY_PREFIX + "%",))
            print(f"  已备份 {before_dirty} 条到 {bak_tbl} 并删除")

        # 收敛权重
        if before_over:
            conn.execute("UPDATE mu_memories SET weight = ? WHERE weight > ?", (WEIGHT_MAX, WEIGHT_MAX))
            print(f"  已收敛 {before_over} 条权重到 {WEIGHT_MAX}")

        conn.commit()
    finally:
        conn.close()

    # 逐用户跑 TTL/容量 + FTS 孤儿清理（cleanup_expired 内部自带连接）
    conn = db.get_conn()
    try:
        uids = [r["user_id"] for r in conn.execute("SELECT DISTINCT user_id FROM mu_memories").fetchall()]
    finally:
        conn.close()
    for uid in uids:
        n = ms.cleanup_expired(uid)
        if n:
            print(f"  用户 {uid}: TTL/容量清理 {n} 条")

    # 校验 FTS 一致性
    conn = db.get_conn()
    try:
        main = cnt(conn, "SELECT COUNT(*) FROM mu_memories")
        fts_tbl = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='mu_memories_fts'").fetchone()
        if fts_tbl:
            fts = cnt(conn, "SELECT COUNT(*) FROM mu_memories_fts")
            orphans = cnt(conn, "SELECT COUNT(*) FROM mu_memories_fts WHERE id NOT IN (SELECT id FROM mu_memories)")
            print(f"  清理后: 主表{main} FTS{fts} 孤儿{orphans}")
        else:
            print(f"  清理后: 主表{main}（FTS5 不可用，已降级为 LIKE）")
    finally:
        conn.close()


def clean_legacy():
    print("\n==== 旧版: data/memory.db (memories) ====")
    db_path = os.path.join(ROOT, "data", "private", "memory.db")
    if not os.path.isfile(db_path):
        print("  跳过：文件不存在")
        return
    backup_file(db_path)

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        if "memories" not in tables:
            print(f"  跳过：未找到 memories 表（现有表: {tables}）")
            return
        cols = [r[1] for r in conn.execute("PRAGMA table_info(memories)").fetchall()]
        need = {"content", "type", "weight"}
        if not need.issubset(set(cols)):
            print(f"  跳过：memories 表缺少列 {need - set(cols)}")
            return

        before_total = cnt(conn, "SELECT COUNT(*) FROM memories")
        before_dirty = cnt(conn, "SELECT COUNT(*) FROM memories WHERE type='long_term' AND content LIKE ?", (DIRTY_PREFIX + "%",))
        before_over = cnt(conn, "SELECT COUNT(*) FROM memories WHERE weight > ?", (WEIGHT_MAX,))
        print(f"  清理前: 总{before_total} 脏长期{before_dirty} 权重超封顶{before_over}")

        if before_dirty:
            bak_tbl = f"memories_bak_{DATE}"
            conn.execute(f"DROP TABLE IF EXISTS {bak_tbl}")
            conn.execute(
                f"CREATE TABLE {bak_tbl} AS SELECT * FROM memories "
                "WHERE type='long_term' AND content LIKE ?", (DIRTY_PREFIX + "%",))
            conn.execute("DELETE FROM memories WHERE type='long_term' AND content LIKE ?", (DIRTY_PREFIX + "%",))
            print(f"  已备份 {before_dirty} 条到 {bak_tbl} 并删除")
        if before_over:
            conn.execute("UPDATE memories SET weight = ? WHERE weight > ?", (WEIGHT_MAX, WEIGHT_MAX))
            print(f"  已收敛 {before_over} 条权重到 {WEIGHT_MAX}")
        conn.commit()

        after_total = cnt(conn, "SELECT COUNT(*) FROM memories")
        print(f"  清理后: 总{after_total}")
    finally:
        conn.close()


def main():
    print(f"server_cleanup start @ {datetime.now().isoformat(timespec='seconds')}  date_tag={DATE}")
    clean_v3()
    clean_legacy()
    print("\n完成。备份表可用于回滚；确认无误后可在 sqlite 中 DROP 备份表释放空间。")


if __name__ == "__main__":
    main()
