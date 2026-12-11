# -*- coding: utf-8 -*-
"""多用户龙虾Claw子项目 - 记忆存储（mu_memories，user_id 隔离；分词复用 MemoryManager.extract_keywords）"""
import hashlib
import json
import sqlite3
from datetime import datetime, timedelta

from lobster_mu.db import get_conn

# 仅为分词复用（该实例不用于存取，memory.db 不归 mu 管）
_kw_manager = None

# ===== 生命周期与权重约束（P0 修复）=====
# 短期记忆 TTL：超过天数自动清理；长期记忆不过期，仅受容量上限约束
SHORT_TERM_TTL_DAYS = 14
SHORT_TERM_MAX_ROWS = 200
LONG_TERM_MAX_ROWS = 500
# 权重封顶：防止反复命中/合并导致权重无限膨胀、旧记忆永久霸榜
WEIGHT_MIN = 0.5
WEIGHT_MAX = 5.0

_schema_ready = False


def _now() -> str:
    return datetime.now().isoformat(sep=" ", timespec="seconds")


def _clamp_weight(w) -> float:
    try:
        return max(WEIGHT_MIN, min(WEIGHT_MAX, float(w)))
    except Exception:
        return 1.0


def _content_hash(content: str) -> str:
    """内容归一化哈希（精确去重用）：去除首尾空白并压缩内部空白后取 SHA1。"""
    if not content:
        return ""
    normalized = " ".join(str(content).split())
    return hashlib.sha1(normalized.encode("utf-8")).hexdigest()


def _cutoff_iso(days: int) -> str:
    return (datetime.now() - timedelta(days=days)).isoformat(sep=" ", timespec="seconds")


# ===== FTS5 全文检索（P1-3）=====
# 用 extract_keywords 把中文切成 bigram 后空格存入 FTS，查询同样分词，
# 避免依赖 FTS 自带分词器对中文的逐字拆分；FTS 不可用时检索自动降级为 LIKE。
_FTS_TABLE = "mu_memories_fts"


def _ensure_fts(conn) -> None:
    """创建 FTS5 虚拟表并回填存量（幂等、容错；失败则检索降级为 LIKE）。"""
    try:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (_FTS_TABLE,)
        ).fetchone()
        if not exists:
            conn.execute(
                f"CREATE VIRTUAL TABLE {_FTS_TABLE} USING fts5(id UNINDEXED, tokens, tokenize='unicode61')"
            )
        # 存量回填：FTS 为空时全量同步（之后由 store/delete 实时维护）
        if conn.execute(f"SELECT COUNT(*) FROM {_FTS_TABLE}").fetchone()[0] == 0:
            for r in conn.execute("SELECT id, content, keywords FROM mu_memories").fetchall():
                conn.execute(
                    f"INSERT INTO {_FTS_TABLE}(id, tokens) VALUES (?, ?)",
                    (r["id"], _fts_tokens(r["content"], r["keywords"])),
                )
        conn.commit()
    except Exception:
        conn.rollback()  # FTS5 不可用或建表失败：不阻塞，检索走 LIKE 降级


def _fts_tokens(content: str, keywords=None) -> str:
    """把内容+关键词切成 bigram 后空格拼接，供 FTS5 按 token 索引。"""
    toks, seen = [], set()
    for t in extract_keywords(content or "", max_keywords=20):
        t = (t or "").strip()
        if t and t not in seen:
            seen.add(t); toks.append(t)
    kw_list = []
    if keywords:
        try:
            kw_list = json.loads(keywords) if isinstance(keywords, str) else keywords
        except Exception:
            kw_list = keywords if isinstance(keywords, list) else []
    for t in kw_list:
        t = (t or "").strip()
        if t and t not in seen:
            seen.add(t); toks.append(t)
    return " ".join(toks)


def _fts_query_expr(tokens: list) -> str:
    """构造 FTS5 MATCH 表达式：双引号包裹每个 token，OR 连接；无可用 token 返回 None。"""
    safe = []
    for t in tokens or []:
        t = (t or "").strip().replace('"', "")
        if t:
            safe.append(f'"{t}"')
    return " OR ".join(safe) if safe else None


def _fts_upsert(conn, mem_id: int, tokens: str) -> None:
    try:
        conn.execute(f"DELETE FROM {_FTS_TABLE} WHERE id = ?", (mem_id,))
        conn.execute(f"INSERT INTO {_FTS_TABLE}(id, tokens) VALUES (?, ?)", (mem_id, tokens or ""))
    except Exception:
        pass  # FTS 不可用时静默降级


def _fts_delete(conn, mem_id: int) -> None:
    try:
        conn.execute(f"DELETE FROM {_FTS_TABLE} WHERE id = ?", (mem_id,))
    except Exception:
        pass


def _fts_cleanup_orphans(conn) -> None:
    """清理批量 DELETE（cleanup_expired / clear_memories）遗留的 FTS 孤儿行。"""
    try:
        conn.execute(f"DELETE FROM {_FTS_TABLE} WHERE id NOT IN (SELECT id FROM mu_memories)")
    except Exception:
        pass


def _ensure_schema() -> None:
    """惰性补齐 mu_memories 新列、回填并去重 content_hash、建唯一索引（幂等）。"""
    global _schema_ready
    if _schema_ready:
        return
    conn = get_conn()
    try:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(mu_memories)").fetchall()}
        if "created_at" not in cols:
            conn.execute("ALTER TABLE mu_memories ADD COLUMN created_at TEXT")
        if "content_hash" not in cols:
            conn.execute("ALTER TABLE mu_memories ADD COLUMN content_hash TEXT")
        if "source" not in cols:
            conn.execute("ALTER TABLE mu_memories ADD COLUMN source TEXT DEFAULT 'auto'")
        conn.execute("UPDATE mu_memories SET created_at = timestamp WHERE created_at IS NULL")
        # content_hash 回填 + 精确去重：同 (user_id, type, 归一化内容) 只保留 id 最大（最新）一条
        rows = conn.execute("SELECT id, user_id, type, content FROM mu_memories").fetchall()
        keep = {}
        for r in rows:
            key = (r["user_id"], r["type"], _content_hash(r["content"]))
            if key not in keep or r["id"] > keep[key]:
                keep[key] = r["id"]
        keep_ids = set(keep.values())
        for r in rows:
            if r["id"] in keep_ids:
                conn.execute("UPDATE mu_memories SET content_hash = ? WHERE id = ?",
                             (_content_hash(r["content"]), r["id"]))
            else:
                conn.execute("DELETE FROM mu_memories WHERE id = ?", (r["id"],))
        conn.commit()
        # 唯一索引：保证并发下精确去重不产生重复行（store() 依赖它做冲突合并）
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_mu_mem_hash_uniq ON mu_memories(user_id, type, content_hash)")
        conn.commit()
        _ensure_fts(conn)  # FTS5 建表 + 存量回填（失败静默降级，不影响主流程）
        _schema_ready = True
    except Exception as _e:
        # 迁移失败不阻塞主流程：降级为无唯一索引运行（去重退化为单连接 SELECT→WRITE）
        print(f"[WARN] memory_store schema migration 降级: {_e}")
        _schema_ready = True
    finally:
        conn.close()


def cleanup_expired(user_id: int, memory_type: str = None) -> int:
    """清理过期短期记忆，并按容量上限删除最旧记忆；返回删除条数。"""
    _ensure_schema()
    cutoff = _cutoff_iso(SHORT_TERM_TTL_DAYS)
    conn = get_conn()
    removed = 0
    try:
        # 1) TTL：过期短期记忆删除（created_at 缺失视为已过期）
        cur = conn.execute(
            "DELETE FROM mu_memories WHERE user_id = ? AND type = 'short_term'"
            " AND (created_at IS NULL OR created_at < ?)",
            (user_id, cutoff),
        )
        removed += cur.rowcount
        # 2) 容量上限：超额部分删除最旧（按 timestamp）
        for t, cap in (("short_term", SHORT_TERM_MAX_ROWS), ("long_term", LONG_TERM_MAX_ROWS)):
            if memory_type and memory_type != t:
                continue
            cnt = conn.execute(
                "SELECT COUNT(*) AS c FROM mu_memories WHERE user_id = ? AND type = ?",
                (user_id, t),
            ).fetchone()["c"]
            if cnt > cap:
                excess = cnt - cap
                cur2 = conn.execute(
                    "DELETE FROM mu_memories WHERE id IN ("
                    " SELECT id FROM mu_memories WHERE user_id = ? AND type = ?"
                    " ORDER BY timestamp ASC LIMIT ?)",
                    (user_id, t, excess),
                )
                removed += cur2.rowcount
        _fts_cleanup_orphans(conn)  # 批量删除后同步清理 FTS 孤儿行
        conn.commit()
    finally:
        conn.close()
    return removed


def extract_keywords(text: str, max_keywords: int = 8) -> list:
    global _kw_manager
    if _kw_manager is None:
        from memory import MemoryManager
        _kw_manager = MemoryManager()
    try:
        return _kw_manager.extract_keywords(text, max_keywords=max_keywords)
    except Exception:
        return []


def store(user_id: int, memory_type: str, content: str, keywords: list = None,
          session_id: str = None, weight: float = 1.0, source: str = "auto") -> int:
    """写入记忆。先按内容哈希精确去重，再按相似度近重复；命中则以新内容覆盖旧内容
    （修正而非强化）并封顶累加权重；SELECT→INSERT/UPDATE 在同一连接事务内完成，
    降低并发重复插入概率；写入前后做 TTL 与容量清理。

    source 标记来源：auto=对话/任务自动沉淀（默认），manual=用户手动添加。"""
    if memory_type not in ("short_term", "long_term"):
        raise ValueError("memory_type must be 'short_term' or 'long_term'")
    _ensure_schema()
    cleanup_expired(user_id, memory_type)
    weight = _clamp_weight(weight)
    now = _now()
    chash = _content_hash(content)
    kw_str = json.dumps(keywords, ensure_ascii=False) if keywords else None
    fts_tok = _fts_tokens(content, keywords)
    conn = get_conn()
    try:
        existing = None
        existing_weight = 1.0
        # 1) 精确去重：内容归一化哈希命中即视为同一条（走索引，快速）
        row = conn.execute(
            "SELECT id, content, weight FROM mu_memories WHERE user_id = ? AND type = ? AND content_hash = ? LIMIT 1",
            (user_id, memory_type, chash),
        ).fetchone()
        if row:
            existing = row["id"]
            existing_weight = float(row["weight"] or 1.0)
        # 2) 近似去重：在前两个关键词的近期候选中找相似度≥0.7 的（候选池扩到 LIMIT 5）
        if not existing:
            kws = keywords or extract_keywords(content, max_keywords=5)
            for k in kws[:2]:
                cand = conn.execute(
                    "SELECT id, content, weight FROM mu_memories WHERE user_id = ? AND type = ?"
                    " AND (content LIKE ? OR keywords LIKE ?) ORDER BY timestamp DESC LIMIT 5",
                    (user_id, memory_type, f"%{k}%", f"%{k}%"),
                ).fetchall()
                for r in cand:
                    if _similarity(content, r["content"]) >= 0.7:
                        existing = r["id"]
                        existing_weight = float(r["weight"] or 1.0)
                        break
                if existing:
                    break
        if existing:
            # 修正语义：新内容覆盖旧内容，权重封顶累加
            new_weight = _clamp_weight(existing_weight + weight)
            conn.execute(
                "UPDATE mu_memories SET content = ?, content_hash = ?, keywords = ?, session_id = ?,"
                " weight = ?, access_count = access_count + 1, timestamp = ? WHERE id = ?",
                (content, chash, kw_str, session_id, new_weight, now, existing),
            )
            _fts_upsert(conn, existing, fts_tok)
            conn.commit()
            cleanup_expired(user_id, memory_type)
            return existing
        # 3) 插入；并发竞态（另一连接已先插入同哈希）触发唯一约束冲突时，改走合并更新
        try:
            cur = conn.execute(
                "INSERT INTO mu_memories (user_id, type, content, keywords, session_id, weight, access_count,"
                " timestamp, created_at, content_hash, source) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)",
                (user_id, memory_type, content, kw_str, session_id, weight, now, now, chash, source),
            )
            new_id = cur.lastrowid
            _fts_upsert(conn, new_id, fts_tok)
            conn.commit()
        except sqlite3.IntegrityError:
            row = conn.execute(
                "SELECT id, weight FROM mu_memories WHERE user_id = ? AND type = ? AND content_hash = ? LIMIT 1",
                (user_id, memory_type, chash),
            ).fetchone()
            if not row:
                raise
            new_weight = _clamp_weight(float(row["weight"] or 1.0) + weight)
            conn.execute(
                "UPDATE mu_memories SET content = ?, keywords = ?, session_id = ?,"
                " weight = ?, access_count = access_count + 1, timestamp = ? WHERE id = ?",
                (content, kw_str, session_id, new_weight, now, row["id"]),
            )
            _fts_upsert(conn, row["id"], fts_tok)
            conn.commit()
            new_id = row["id"]
        cleanup_expired(user_id, memory_type)
        return new_id
    finally:
        conn.close()


def _similarity(text1: str, text2: str) -> float:
    if not text1 or not text2:
        return 0.0
    w1 = set(extract_keywords(text1, max_keywords=20)) | {w.lower() for w in text1.split() if len(w) > 1}
    w2 = set(extract_keywords(text2, max_keywords=20)) | {w.lower() for w in text2.split() if len(w) > 1}
    if not w1 or not w2:
        return 0.0
    inter = w1 & w2
    union = w1 | w2
    return len(inter) / len(union) if union else 0.0


def _memory_score(mem: dict, query_keywords: list) -> float:
    """统一相关性评分：关键词重合度为主，辅以权重/访问量/新鲜度（7 天半衰期）。"""
    hits = int(mem.get("_hits") or 0)
    content = (mem.get("content") or "").lower()
    kw_overlap = sum(1 for k in query_keywords if k and k.lower() in content)
    weight = float(mem.get("weight") or 1.0)
    access = int(mem.get("access_count") or 0)
    try:
        ts = (mem.get("timestamp") or "").replace(" ", "T")
        age_days = max(0.0, (datetime.now() - datetime.fromisoformat(ts)).total_seconds() / 86400.0)
    except Exception:
        age_days = 365.0
    recency = 1.0 / (1.0 + age_days / 7.0)
    return hits * 10.0 + kw_overlap * 5.0 + weight * 0.7 + access * 0.3 + recency * 2.0


def retrieve_by_keywords(user_id: int, keywords: list, memory_type: str = None, limit: int = 10) -> list:
    if not keywords:
        return []
    _ensure_schema()
    cutoff = _cutoff_iso(SHORT_TERM_TTL_DAYS)
    q_kws = [k for k in keywords[:5] if k]
    if not q_kws:
        return []
    # P1-3：优先 FTS5 召回（全文索引，快），失败降级 LIKE；合并去重后统一评分排序。
    pool = max(limit * 2, 10)
    conn = get_conn()
    by_id = {}
    try:
        candidate_ids = []
        # 查询关键词也切成 bigram 再构造 FTS 表达式：兼容传入整词/短语（如"苏州园林"），
        # 与内容侧的 bigram 索引对齐；LIKE 降级路径对整词原生匹配，无需处理。
        fts_q = _fts_query_expr(extract_keywords(" ".join(q_kws), max_keywords=15))
        use_fts = False
        if fts_q:
            try:
                sql = ("SELECT m.id FROM mu_memories m JOIN " + _FTS_TABLE + " f ON f.id = m.id"
                       " WHERE m.user_id = ? AND " + _FTS_TABLE + " MATCH ?")
                params = [user_id, fts_q]
                if memory_type:
                    sql += " AND m.type = ?"; params.append(memory_type)
                sql += " AND (m.type != 'short_term' OR m.created_at >= ?)"
                params.append(cutoff)
                sql += " ORDER BY (m.weight * 0.7 + m.access_count * 0.3) DESC, m.timestamp DESC LIMIT ?"
                params.append(pool)
                candidate_ids = [r["id"] for r in conn.execute(sql, params).fetchall()]
                use_fts = True
            except Exception:
                candidate_ids = []
        if not use_fts:
            # LIKE 降级：每个关键词取候选，合并去重
            for kw in q_kws:
                sql = ("SELECT id FROM mu_memories WHERE user_id = ? AND (content LIKE ? OR keywords LIKE ?)")
                params = [user_id, f"%{kw}%", f"%{kw}%"]
                if memory_type:
                    sql += " AND type = ?"; params.append(memory_type)
                sql += " AND (type != 'short_term' OR created_at >= ?)"
                params.append(cutoff)
                sql += " ORDER BY (weight * 0.7 + access_count * 0.3) DESC, timestamp DESC LIMIT ?"
                params.append(pool)
                for r in conn.execute(sql, params).fetchall():
                    if r["id"] not in candidate_ids:
                        candidate_ids.append(r["id"])
        # 取完整行并计算命中数（统一，FTS 与 LIKE 路径一致）
        if candidate_ids:
            placeholders = ",".join("?" * len(candidate_ids))
            for r in conn.execute(
                f"SELECT * FROM mu_memories WHERE id IN ({placeholders})", candidate_ids
            ).fetchall():
                d = _row_to_dict(r)
                d["_hits"] = sum(1 for k in q_kws if k and k in (d.get("content") or ""))
                by_id[d["id"]] = d
            # 去重集合统一更新访问计数（每条只 +1，不在检索路径累加权重）
            conn.executemany(
                "UPDATE mu_memories SET access_count = access_count + 1 WHERE id = ?",
                [(i,) for i in by_id],
            )
            conn.commit()
    finally:
        conn.close()
    results = list(by_id.values())
    for r in results:
        r["score"] = _memory_score(r, q_kws)
        r.pop("_hits", None)
    results.sort(key=lambda x: x["score"], reverse=True)
    return results[:limit]


def _row_to_dict(r) -> dict:
    d = dict(r)
    try:
        d["keywords"] = json.loads(d["keywords"]) if d.get("keywords") else []
    except Exception:
        d["keywords"] = []
    return d


def list_memories(user_id: int, memory_type: str = None, limit: int = 100) -> list:
    _ensure_schema()
    cutoff = _cutoff_iso(SHORT_TERM_TTL_DAYS)
    conn = get_conn()
    try:
        sql = "SELECT * FROM mu_memories WHERE user_id = ?"
        params = [user_id]
        if memory_type:
            sql += " AND type = ?"
            params.append(memory_type)
        sql += " AND (type != 'short_term' OR created_at >= ?)"
        params.append(cutoff)
        sql += " ORDER BY timestamp DESC LIMIT ?"
        params.append(limit)
        return [_row_to_dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def add_memory(user_id: int, memory_type: str, content: str, session_id: str = None) -> int:
    return store(user_id, memory_type, content,
                 keywords=extract_keywords(content, max_keywords=8),
                 session_id=session_id, weight=1.0, source="manual")


def delete_memory(user_id: int, memory_id: int) -> bool:
    conn = get_conn()
    try:
        cur = conn.execute("DELETE FROM mu_memories WHERE id = ? AND user_id = ?", (memory_id, user_id))
        _fts_delete(conn, memory_id)
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def search_memories(user_id: int, query: str, memory_type: str = None, limit: int = 20) -> list:
    _ensure_schema()
    cutoff = _cutoff_iso(SHORT_TERM_TTL_DAYS)
    conn = get_conn()
    try:
        rows = []
        got = False
        fts_q = _fts_query_expr(extract_keywords(query, max_keywords=10))
        if fts_q:
            try:
                sql = ("SELECT m.* FROM mu_memories m JOIN " + _FTS_TABLE + " f ON f.id = m.id"
                       " WHERE m.user_id = ? AND " + _FTS_TABLE + " MATCH ?")
                params = [user_id, fts_q]
                if memory_type:
                    sql += " AND m.type = ?"; params.append(memory_type)
                sql += " AND (m.type != 'short_term' OR m.created_at >= ?)"
                params.append(cutoff)
                sql += " ORDER BY (m.weight * 0.7 + m.access_count * 0.3) DESC, m.timestamp DESC LIMIT ?"
                params.append(limit)
                rows = conn.execute(sql, params).fetchall()
                got = True
            except Exception:
                rows = []
        if not got:
            sql = "SELECT * FROM mu_memories WHERE user_id = ? AND (content LIKE ? OR keywords LIKE ?)"
            params = [user_id, f"%{query}%", f"%{query}%"]
            if memory_type:
                sql += " AND type = ?"; params.append(memory_type)
            sql += " AND (type != 'short_term' OR created_at >= ?)"
            params.append(cutoff)
            sql += " ORDER BY (weight * 0.7 + access_count * 0.3) DESC, timestamp DESC LIMIT ?"
            params.append(limit)
            rows = conn.execute(sql, params).fetchall()
        results = [_row_to_dict(r) for r in rows]
    finally:
        conn.close()
    # 评分排序（复制原版 _score_results 逻辑）
    q_lower = query.lower()
    q_words = set(q_lower.split())
    for r in results:
        score = 0
        c_lower = r["content"].lower()
        if q_lower in c_lower:
            score += 5
        for w in q_words:
            if w and w in c_lower:
                score += 2
        for kw in r.get("keywords") or []:
            if kw.lower() in q_lower:
                score += 3
        r["score"] = score
    results.sort(key=lambda x: x["score"], reverse=True)
    return results


def clear_memories(user_id: int, memory_type: str = None) -> int:
    conn = get_conn()
    try:
        if memory_type:
            cur = conn.execute("DELETE FROM mu_memories WHERE user_id = ? AND type = ?", (user_id, memory_type))
        else:
            cur = conn.execute("DELETE FROM mu_memories WHERE user_id = ?", (user_id,))
        _fts_cleanup_orphans(conn)  # 清空后同步清理 FTS 孤儿行
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()
