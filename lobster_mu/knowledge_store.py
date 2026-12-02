# -*- coding: utf-8 -*-
"""多用户龙虾Claw子项目 - RAG 知识库（内容寻址共享存储）

设计：
- 相同文件内容（SHA-256）全局只切块 + embedding 一次，存 kb_content / kb_content_vectors
- 用户文档 mu_knowledge_docs 仅存一行引用（user_id → content_hash）
- 检索时 JOIN 共享向量池，余弦相似度计算不变
- 删除用户文档只删引用，共享内容保留（其他用户可能还在用）

切块复用 rag.text_chunker.TextChunker（chunk_size=500/overlap=100），
embedding 调用方式照抄 rag/knowledge_base.py 的 _get_embedding_adapter，
向量以 JSON 数组存 SQLite。
"""
import hashlib
import json
import logging
import math
from datetime import datetime
from typing import Dict, List, Optional
from uuid import uuid4

from lobster_mu.db import get_conn

logger = logging.getLogger(__name__)


def _now() -> str:
    return datetime.now().isoformat()


def _content_hash(content: str) -> str:
    """文件内容 SHA-256（内容寻址 key）"""
    return hashlib.sha256((content or "").encode("utf-8")).hexdigest()


# 本地 BGE 等 embedding 模型加载耗时（首次数十秒），按签名缓存适配器实例
_adapter_cache: Dict[tuple, object] = {}
_adapter_cache_lock = None


def _get_adapter_cache_lock():
    global _adapter_cache_lock
    if _adapter_cache_lock is None:
        import threading
        _adapter_cache_lock = threading.Lock()
    return _adapter_cache_lock


def _get_embedding_adapter():
    """取第一个启用的 embedding 模型并缓存适配器（避免每次调用重复加载本地模型）"""
    try:
        from models.model_manager import ModelManager
        from engine.agent_worker import create_embedding_adapter

        model_manager = ModelManager()
        for model_config in model_manager.get_all():
            if not getattr(model_config, "enabled", False):
                continue
            if getattr(model_config, "model_type", "") != "embedding":
                continue
            # 本地模型（api_type=="local"，如 BGE）不需要 api_key；只有远程模型才校验 key。
            # 之前这里一律要求非空 api_key，会把本地 embedding 模型过滤掉，导致适配器为 None、
            # 知识库入库报错且检索恒为空——多用户环境下知识库完全失效的根因。
            if getattr(model_config, "api_type", "") != "local" and not getattr(model_config, "api_key", ""):
                continue
            signature = (
                getattr(model_config, "api_type", ""),
                getattr(model_config, "model_name", ""),
                getattr(model_config, "api_url", ""),
            )
            cached = _adapter_cache.get(signature)
            if cached is not None:
                return cached
            try:
                adapter = create_embedding_adapter(model_config)
            except Exception as e:
                logger.error(f"[mu-kb] 创建 embedding adapter 失败: {e}")
                continue
            if adapter is not None:
                with _get_adapter_cache_lock():
                    _adapter_cache[signature] = adapter
                return adapter
    except Exception as e:
        logger.error(f"[mu-kb] 获取 embedding 模型失败: {e}")
    return None


def _index_new_doc(doc_id: str, user_id: int, filename: str, c_hash: str,
                   chunks: List[Dict], embeddings: List[List[float]]) -> None:
    """新内容入库后同步写 Chroma 索引（embedding 已算好，直接复用）"""
    try:
        from lobster_mu import vector_index
        items = [
            {"chunk_index": c["chunk_index"], "content": c["content"], "vector": emb}
            for c, emb in zip(chunks, embeddings)
        ]
        vector_index.upsert_doc(doc_id, user_id, False, c_hash, filename, items)
    except Exception as e:
        logger.warning(f"[mu-kb] Chroma 索引写入失败（可由后台同步补齐）doc={doc_id}: {e}")


def _index_shared_doc(conn, doc_id: str, user_id: int, filename: str,
                      c_hash: str, is_public: bool) -> None:
    """共享内容被新用户引用时，从 SQLite 复用已有向量写该引用的索引条目（不重新 embedding）"""
    try:
        from lobster_mu import vector_index
        rows = conn.execute(
            "SELECT chunk_index, content, vector FROM kb_content_vectors WHERE content_hash = ?",
            (c_hash,),
        ).fetchall()
        items = []
        for r in rows:
            try:
                vec = json.loads(r["vector"])
            except Exception:
                continue
            items.append({"chunk_index": r["chunk_index"], "content": r["content"] or "",
                          "vector": vec})
        if items:
            vector_index.upsert_doc(doc_id, user_id, is_public, c_hash, filename, items)
    except Exception as e:
        logger.warning(f"[mu-kb] Chroma 共享索引写入失败 doc={doc_id}: {e}")


def add_document(user_id: int, filename: str, file_size: int, content: str, stored_name: str = "") -> Dict:
    """上传知识库文档（内容寻址去重 + 共享向量池）

    流程：
    1. 计算 content = SHA-256(文件内容)
    2. 若 kb_content 已有该 hash → 跳过切块+embedding，仅插一行用户引用（毫秒级）
    3. 否则 → 切块 + embedding + 写入 kb_content / kb_content_vectors（首次，~10-30s）
    4. 在 mu_knowledge_docs 插入用户引用行

    Raises:
        ValueError: 未配置 embedding 模型（与原版 KnowledgeBase 行为一致）
    """
    from rag.text_chunker import TextChunker

    c_hash = _content_hash(content)
    created_at = _now()

    conn = get_conn()
    try:
        # 查重：全局是否已有该内容
        existing = conn.execute(
            "SELECT content_hash, chunk_count FROM kb_content WHERE content_hash = ?",
            (c_hash,),
        ).fetchone()

        if existing:
            # 命中：跳过切块+embedding，直接引用
            chunk_count = existing["chunk_count"]
            doc_id = f"mu{user_id}_{uuid4().hex[:12]}"
            conn.execute(
                "INSERT INTO mu_knowledge_docs (id, user_id, filename, stored_name, file_size, chunk_count,"
                " content_hash, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (doc_id, user_id, filename, stored_name, file_size, chunk_count, c_hash, created_at),
            )
            conn.commit()
            logger.info(f"[mu-kb] user={user_id} 文件 {filename} 命中共享内容 (hash={c_hash[:16]}...)，跳过 embedding")
            _index_shared_doc(conn, doc_id, user_id, filename, c_hash, is_public=False)
            return {"doc_id": doc_id, "filename": filename, "chunk_count": chunk_count,
                    "file_size": file_size, "shared": True}

        # 未命中：切块 + embedding + 写入共享池
        chunks = TextChunker().chunk(content or "")
        logger.info(f"[mu-kb] user={user_id} 文件 {filename} 新内容，分块 {len(chunks)} 块，开始 embedding")

        if not chunks:
            # 空文档：只记元数据
            conn.execute(
                "INSERT OR IGNORE INTO kb_content (content_hash, filename, file_size, chunk_count, created_at)"
                " VALUES (?, ?, ?, 0, ?)",
                (c_hash, filename, file_size, created_at),
            )
            doc_id = f"mu{user_id}_{uuid4().hex[:12]}"
            conn.execute(
                "INSERT INTO mu_knowledge_docs (id, user_id, filename, stored_name, file_size, chunk_count,"
                " content_hash, created_at) VALUES (?, ?, ?, ?, ?, 0, ?, ?)",
                (doc_id, user_id, filename, stored_name, file_size, c_hash, created_at),
            )
            conn.commit()
            return {"doc_id": doc_id, "filename": filename, "chunk_count": 0,
                    "file_size": file_size, "shared": False}

        adapter = _get_embedding_adapter()
        if adapter is None:
            raise ValueError("未配置embedding模型，请先在模型配置中添加embedding类型的模型")

        embeddings = adapter.embeddings([chunk["content"] for chunk in chunks])

        # 写入共享内容表
        conn.execute(
            "INSERT OR IGNORE INTO kb_content (content_hash, filename, file_size, chunk_count, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (c_hash, filename, file_size, len(chunks), created_at),
        )
        # 批量写入共享向量池
        conn.executemany(
            "INSERT OR IGNORE INTO kb_content_vectors (content_hash, chunk_index, content, vector)"
            " VALUES (?, ?, ?, ?)",
            [(c_hash, chunk["chunk_index"], chunk["content"], json.dumps(emb))
             for chunk, emb in zip(chunks, embeddings)],
        )

        # 插入用户引用
        doc_id = f"mu{user_id}_{uuid4().hex[:12]}"
        conn.execute(
            "INSERT INTO mu_knowledge_docs (id, user_id, filename, stored_name, file_size, chunk_count,"
            " content_hash, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (doc_id, user_id, filename, stored_name, file_size, len(chunks), c_hash, created_at),
        )
        conn.commit()
        logger.info(f"[mu-kb] user={user_id} 文件 {filename} 已入库 (hash={c_hash[:16]}..., {len(chunks)} chunks)")
        # 写入 Chroma HNSW 索引（失败不影响入库事实，后台 sync 会补齐）
        _index_new_doc(doc_id, user_id, filename, c_hash, chunks, embeddings)
        return {"doc_id": doc_id, "filename": filename, "chunk_count": len(chunks),
                "file_size": file_size, "shared": False}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def warmup() -> bool:
    """预热 embedding 模型（后台调用）：真正加载一次模型并缓存，避免首次搜索时长时间加载；返回是否成功"""
    adapter = _get_embedding_adapter()
    if adapter is None:
        return False
    try:
        adapter.embed_query("预热")
        return True
    except Exception as e:
        logger.debug(f"[mu-kb] warmup 失败: {e}")
        return False


def is_model_ready() -> bool:
    """embedding 模型是否已在内存中加载（本地 BGE 的 _model 已初始化）"""
    adapter = _get_embedding_adapter()
    if adapter is None:
        return False
    return getattr(adapter, "_model", None) is not None


def warmup_sync(timeout: int = 120) -> bool:
    """同步预热（阻塞）：有知识库文档的用户聊天时首次调用，之后秒级返回；返回是否成功"""
    if is_model_ready():
        return True
    return warmup()


def user_has_docs(user_id: int) -> bool:
    """用户是否需要预热知识库检索（自己有文档，或存在公共文档）"""
    try:
        conn = get_conn()
        try:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM mu_knowledge_docs WHERE user_id = ? OR is_public = 1",
                (user_id,),
            ).fetchone()
            return bool(row and row["c"] > 0)
        finally:
            conn.close()
    except Exception as e:
        logger.debug(f"[mu-kb] user_has_docs 失败: {e}")
        return False


def _cosine(a: List[float], b: List[float]) -> float:
    """纯 Python 余弦相似度（避免额外依赖）"""
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for x, y in zip(a, b):
        dot += x * y
        norm_a += x * x
        norm_b += y * y
    if norm_a <= 0 or norm_b <= 0:
        return 0.0
    return dot / (math.sqrt(norm_a) * math.sqrt(norm_b))


def search(user_id: int, query: str, top_k: int = 5, threshold: float = 0.3) -> List[Dict]:
    """在该用户所有文档的共享向量池做余弦相似度检索，返回 [{filename, content, score}]

    流程：
    1. 查出该用户所有 content_hash（通过 mu_knowledge_docs）
    2. 从 kb_content_vectors 批量取出对应向量
    3. 逐条计算余弦相似度，返回 top_k
    """
    if not query:
        return []
    adapter = _get_embedding_adapter()
    if adapter is None:
        logger.warning("[mu-kb] 检索中止：未配置 embedding 模型")
        return []
    try:
        query_embedding = adapter.embed_query(query)
    except Exception as e:
        logger.error(f"[mu-kb] 查询向量化失败: {e}")
        return []

    # 优先走 Chroma HNSW 索引（元数据预过滤 + 近似最近邻）；不可用/异常时回退暴力检索
    try:
        from lobster_mu import vector_index
        indexed = vector_index.query(user_id, query_embedding, top_k=top_k,
                                     threshold=threshold)
        if indexed is not None:
            return indexed
    except Exception as e:
        logger.warning(f"[mu-kb] Chroma 检索失败，回退暴力检索: {e}")

    conn = get_conn()
    try:
        # 1. 该用户的文档引用 + 所有公共文档（公共文档任何用户都可检索命中）
        docs = conn.execute(
            "SELECT id, filename, content_hash FROM mu_knowledge_docs"
            " WHERE user_id = ? OR is_public = 1",
            (user_id,),
        ).fetchall()
        if not docs:
            return []

        # 2. 批量查共享向量池
        # content_hash -> filename（同一内容可能被多文档引用，取第一个即可）
        hash_to_name = {}
        for d in docs:
            h = d["content_hash"]
            if h and h not in hash_to_name:
                hash_to_name[h] = d["filename"] or "未知文档"
        hashes = [d["content_hash"] for d in docs if d["content_hash"]]
        if not hashes:
            # 兼容存量未迁移数据：回退到旧表 mu_knowledge_vectors（含 filename 列）
            rows = conn.execute(
                "SELECT v.content, v.vector, d.filename AS filename FROM mu_knowledge_vectors v"
                " LEFT JOIN mu_knowledge_docs d ON v.doc_id = d.id"
                " WHERE v.user_id = ?",
                (user_id,),
            ).fetchall()
        else:
            # 用 IN 查询（hash 数量 = 用户文档数，通常 < 100）；含 content_hash 列，无 filename
            placeholders = ",".join("?" * len(hashes))
            rows = conn.execute(
                f"SELECT v.content, v.vector, v.content_hash AS content_hash"
                f" FROM kb_content_vectors v"
                f" WHERE v.content_hash IN ({placeholders})",
                hashes,
            ).fetchall()

    finally:
        conn.close()

    def _row_col(row, key, default=None):
        """安全取 sqlite3.Row 的列：列不存在时返回 default（不抛 IndexError）"""
        try:
            return row[key]
        except Exception:
            return default

    scored = []
    for row in rows:
        try:
            vec = json.loads(row["vector"])
        except Exception:
            continue
        score = _cosine(query_embedding, vec)
        if score >= threshold:
            # 确定 filename：新表走 content_hash 映射，旧表直接取 filename 列
            rh = _row_col(row, "content_hash")
            filename = hash_to_name.get(rh) if rh else None
            if not filename:
                filename = _row_col(row, "filename") or "未知文档"
            scored.append((score, filename, row["content"] or ""))

    scored.sort(key=lambda x: x[0], reverse=True)
    return [{"filename": fn, "content": content, "score": round(score, 4)}
            for score, fn, content in scored[:top_k]]


def list_documents(user_id: int) -> List[Dict]:
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT id, filename, file_size, chunk_count, created_at, content_hash, stored_name"
            " FROM mu_knowledge_docs WHERE user_id = ? ORDER BY created_at DESC",
            (user_id,),
        ).fetchall()
    finally:
        conn.close()
    out = []
    for r in rows:
        d = dict(r)
        # 是否留存原始文件：有则可完整预览（PDF/Office/图片），无则只能看提取文本
        d["has_raw"] = bool(d.pop("stored_name", ""))
        out.append(d)
    return out


def delete_document(user_id: int, doc_id: str) -> Optional[int]:
    """删除用户文档引用（不删共享内容，其他用户可能还在用）

    返回删除的 chunk 数（用于前端展示）；文档不存在返回 None。
    共享内容 kb_content / kb_content_vectors 保留，由 GC 定期清理无引用孤儿。
    """
    conn = get_conn()
    try:
        doc = conn.execute(
            "SELECT id, chunk_count, content_hash FROM mu_knowledge_docs WHERE id = ? AND user_id = ?",
            (doc_id, user_id),
        ).fetchone()
        if not doc:
            return None
        conn.execute(
            "DELETE FROM mu_knowledge_docs WHERE id = ? AND user_id = ?",
            (doc_id, user_id),
        )
        # 兼容：若旧表还有该用户的向量（未迁移），一并清理
        conn.execute(
            "DELETE FROM mu_knowledge_vectors WHERE doc_id = ? AND user_id = ?",
            (doc_id, user_id),
        )
        conn.commit()
        # 同步删除该引用的 Chroma 索引条目（共享内容本体保留，其他用户引用不受影响）
        try:
            from lobster_mu import vector_index
            vector_index.delete_doc(doc_id)
        except Exception as e:
            logger.warning(f"[mu-kb] Chroma 索引删除失败 doc={doc_id}: {e}")
        return doc["chunk_count"]
    finally:
        conn.close()


def admin_delete_user_knowledge(user_id: int) -> Optional[Dict]:
    """管理员删除某用户的整个知识库（删除该用户全部文档引用）

    仅删用户引用与对应的 Chroma 索引条目；共享内容池 kb_content / kb_content_vectors
    保留，由 gc_orphaned_content 清理无引用孤儿，不影响其他用户的引用。
    该用户没有文档时返回 None。
    """
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT id, chunk_count FROM mu_knowledge_docs WHERE user_id = ?",
            (user_id,),
        ).fetchall()
        if not rows:
            return None
        doc_ids = [r["id"] for r in rows]
        total_chunks = sum((r["chunk_count"] or 0) for r in rows)
        conn.execute("DELETE FROM mu_knowledge_docs WHERE user_id = ?", (user_id,))
        # 兼容：若旧表还有该用户的向量（未迁移），一并清理
        conn.execute("DELETE FROM mu_knowledge_vectors WHERE user_id = ?", (user_id,))
        conn.commit()
    finally:
        conn.close()

    # 同步删除该用户各文档在 Chroma 索引中的条目（其他用户的引用条目独立存在）
    try:
        from lobster_mu import vector_index
        for doc_id in doc_ids:
            vector_index.delete_doc(doc_id)
    except Exception as e:
        logger.warning(f"[mu-kb] 管理员删除用户知识库索引失败 user={user_id}: {e}")
    logger.info(f"[mu-kb] 管理员删除用户 {user_id} 的知识库：{len(doc_ids)} 篇 / {total_chunks} 块")
    return {"user_id": user_id, "documents": len(doc_ids), "chunks": total_chunks}


def gc_orphaned_content() -> int:
    """清理无用户引用的孤儿共享内容（可由 cron 定期调用）

    返回删除的 content_hash 数量。
    """
    conn = get_conn()
    try:
        # 找出没有任何用户引用的 content_hash
        orphans = conn.execute(
            "SELECT c.content_hash FROM kb_content c"
            " WHERE NOT EXISTS ("
            "   SELECT 1 FROM mu_knowledge_docs d WHERE d.content_hash = c.content_hash"
            " )"
        ).fetchall()
        if not orphans:
            return 0
        hashes = [r["content_hash"] for r in orphans]
        placeholders = ",".join("?" * len(hashes))
        conn.execute(f"DELETE FROM kb_content_vectors WHERE content_hash IN ({placeholders})", hashes)
        conn.execute(f"DELETE FROM kb_content WHERE content_hash IN ({placeholders})", hashes)
        conn.commit()
        # 同步清理 Chroma 索引（正常情况下引用删除时条目已随 doc 删除，这里兜底）
        try:
            from lobster_mu import vector_index
            vector_index.delete_by_content_hashes(hashes)
        except Exception as e:
            logger.warning(f"[mu-kb] Chroma 孤儿索引清理失败: {e}")
        logger.info(f"[mu-kb] GC 清理孤儿内容 {len(hashes)} 个")
        return len(hashes)
    finally:
        conn.close()


def stats(user_id: int) -> Dict:
    conn = get_conn()
    try:
        documents = conn.execute(
            "SELECT COUNT(*) AS c FROM mu_knowledge_docs WHERE user_id = ?", (user_id,)
        ).fetchone()["c"]
        # 该用户文档涉及的 chunk 总数（通过共享池统计）
        row = conn.execute(
            "SELECT COALESCE(SUM(d.chunk_count), 0) AS total"
            " FROM mu_knowledge_docs d WHERE d.user_id = ?", (user_id,)
        ).fetchone()
        chunks = row["total"]
    finally:
        conn.close()
    return {"documents": documents, "chunks": chunks}


def admin_all_users_knowledge() -> Dict:
    """管理员查看所有用户的知识库情况（含共享文档统计）

    返回:
    {
        "users": [
            {
                "user_id": int,
                "username": str,
                "display_name": str,
                "documents": int,
                "total_chunks": int,
                "shared_docs": int,       # 引用了共享内容（≥2用户）的文档数
                "docs": [{id, filename, file_size, chunk_count, content_hash, shared, shared_by}]
            }
        ],
        "summary": {
            "total_users": int,
            "users_with_docs": int,
            "total_documents": int,
            "total_unique_contents": int,   # kb_content 行数
            "total_shared_vectors": int,    # kb_content_vectors 行数
            "shared_content_list": [{content_hash, filename, ref_count, chunk_count}]
        }
    }
    """
    conn = get_conn()
    try:
        # 每个有文档的用户
        user_rows = conn.execute(
            "SELECT d.user_id, u.username, u.display_name,"
            " COUNT(*) AS documents,"
            " COALESCE(SUM(d.chunk_count), 0) AS total_chunks"
            " FROM mu_knowledge_docs d"
            " LEFT JOIN users u ON d.user_id = u.id"
            " GROUP BY d.user_id, u.username, u.display_name"
            " ORDER BY d.user_id"
        ).fetchall()

        # 共享内容引用计数（≥2 个用户引用 = 共享）
        shared_counts = {}
        for r in conn.execute(
            "SELECT content_hash, COUNT(DISTINCT user_id) AS ref_count"
            " FROM mu_knowledge_docs WHERE content_hash != ''"
            " GROUP BY content_hash HAVING ref_count >= 2"
        ).fetchall():
            shared_counts[r["content_hash"]] = r["ref_count"]

        users = []
        for ur in user_rows:
            docs = conn.execute(
                "SELECT id, filename, file_size, chunk_count, content_hash, created_at, is_public"
                " FROM mu_knowledge_docs WHERE user_id = ? ORDER BY created_at DESC",
                (ur["user_id"],),
            ).fetchall()
            doc_list = []
            shared_docs = 0
            for d in docs:
                is_shared = d["content_hash"] in shared_counts
                if is_shared:
                    shared_docs += 1
                doc_list.append({
                    "id": d["id"],
                    "filename": d["filename"],
                    "file_size": d["file_size"],
                    "chunk_count": d["chunk_count"],
                    "content_hash": d["content_hash"],
                    "created_at": d["created_at"],
                    "is_public": bool(d["is_public"]),
                    "shared": is_shared,
                    "shared_by": shared_counts.get(d["content_hash"], 1),
                })
            users.append({
                "user_id": ur["user_id"],
                "username": ur["username"] or str(ur["user_id"]),
                "display_name": ur["display_name"] or "",
                "documents": ur["documents"],
                "total_chunks": ur["total_chunks"],
                "shared_docs": shared_docs,
                "docs": doc_list,
            })

        # 全局共享内容列表
        shared_content_list = []
        for ch, rc in shared_counts.items():
            row = conn.execute(
                "SELECT content_hash, filename, chunk_count FROM kb_content WHERE content_hash = ?",
                (ch,),
            ).fetchone()
            if row:
                shared_content_list.append({
                    "content_hash": row["content_hash"],
                    "filename": row["filename"],
                    "ref_count": rc,
                    "chunk_count": row["chunk_count"],
                })
        shared_content_list.sort(key=lambda x: x["ref_count"], reverse=True)

        # 汇总
        total_unique = conn.execute("SELECT COUNT(*) AS c FROM kb_content").fetchone()["c"]
        total_vectors = conn.execute("SELECT COUNT(*) AS c FROM kb_content_vectors").fetchone()["c"]

        return {
            "users": users,
            "summary": {
                "total_users": len(users),
                "users_with_docs": len(users),
                "total_documents": sum(u["documents"] for u in users),
                "total_unique_contents": total_unique,
                "total_shared_vectors": total_vectors,
                "shared_content_list": shared_content_list,
            },
        }
    finally:
        conn.close()


def set_public(doc_id: str, is_public: bool, admin_user_id: int = None) -> Optional[Dict]:
    """管理员设置/取消某知识库文档为公共（所有用户检索可命中）。

    安全加固：
    - 从 private→public（开启共享）时，会额外记录审计日志（admin_user_id, 操作时间），
      便于事后追踪。防止管理员误点。
    - 从 public→private（撤回共享）时直接执行。
    - 文档不存在返回 None。
    """
    conn = get_conn()
    try:
        doc = conn.execute(
            "SELECT id, user_id, filename, is_public FROM mu_knowledge_docs WHERE id = ?",
            (doc_id,),
        ).fetchone()
        if not doc:
            return None
        old_public = doc["is_public"]
        if not old_public and is_public:
            logger.warning(
                "[mu-kb-SEC] doc %s (uid=%s, %s) 从 private → public 开启共享! admin=%s",
                doc_id, doc["user_id"], doc["filename"], admin_user_id
            )
        conn.execute(
            "UPDATE mu_knowledge_docs SET is_public = ? WHERE id = ?",
            (1 if is_public else 0, doc_id),
        )
        conn.commit()
        # 同步翻转 Chroma 元数据（其他用户立即可检索）
        try:
            from lobster_mu import vector_index
            vector_index.set_doc_public(doc_id, is_public)
        except Exception as e:
            logger.warning(f"[mu-kb] Chroma 公共标记同步失败 doc={doc_id}: {e}")
        return {"id": doc_id, "filename": doc["filename"], "is_public": bool(is_public)}
    finally:
        conn.close()


def get_user_doc_file(user_id: int, doc_id: str) -> Optional[Dict]:
    """取某用户名下知识库文档的原始文件信息，返回 {filename, stored_name}；
    文档不存在、不属于该用户或未留存原文件（stored_name 为空）时返回 None。"""
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT filename, stored_name FROM mu_knowledge_docs WHERE id = ? AND user_id = ?",
            (doc_id, user_id),
        ).fetchone()
        if not row or not row["stored_name"]:
            return None
        return {"filename": row["filename"] or "", "stored_name": row["stored_name"]}
    finally:
        conn.close()


def get_user_doc_content(user_id: int, doc_id: str) -> Optional[Dict]:
    """读取某用户名下知识库文档的提取文本（拼接各分块）。
    返回 {filename, file_size, content}；文档不存在或不属于该用户返回 None。"""
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT filename, file_size, content_hash FROM mu_knowledge_docs WHERE id = ? AND user_id = ?",
            (doc_id, user_id),
        ).fetchone()
        if not row:
            return None
        c_hash = row["content_hash"] or ""
        content = ""
        if c_hash:
            chunks = conn.execute(
                "SELECT content FROM kb_content_vectors WHERE content_hash = ? ORDER BY chunk_index",
                (c_hash,),
            ).fetchall()
            content = "\n".join((c["content"] or "") for c in chunks)
        return {
            "filename": row["filename"] or "",
            "file_size": row["file_size"] or 0,
            "content": content,
        }
    finally:
        conn.close()


def admin_get_doc_file(doc_id) -> Optional[Dict]:
    """管理员取某知识库文档的原始文件信息，返回 {user_id, filename, stored_name}；
    文档不存在或未留存原文件（stored_name 为空）返回 None。"""
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT user_id, filename, stored_name FROM mu_knowledge_docs WHERE id = ?",
            (doc_id,),
        ).fetchone()
        if not row or not row["stored_name"]:
            return None
        return {"user_id": row["user_id"], "filename": row["filename"] or "", "stored_name": row["stored_name"]}
    finally:
        conn.close()


def admin_get_doc_content(doc_id) -> Optional[Dict]:
    """管理员读取某知识库文档的提取文本（拼接各分块）。
    返回 {filename, file_size, content}；文档不存在返回 None。"""
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT filename, file_size, content_hash FROM mu_knowledge_docs WHERE id = ?",
            (doc_id,),
        ).fetchone()
        if not row:
            return None
        c_hash = row["content_hash"] or ""
        content = ""
        if c_hash:
            chunks = conn.execute(
                "SELECT content FROM kb_content_vectors WHERE content_hash = ? ORDER BY chunk_index",
                (c_hash,),
            ).fetchall()
            content = "\n".join((c["content"] or "") for c in chunks)
        return {
            "filename": row["filename"] or "",
            "file_size": row["file_size"] or 0,
            "content": content,
        }
    finally:
        conn.close()


def admin_get_doc_chunks(doc_id) -> Optional[Dict]:
    """管理员按块读取某知识库文档的分块内容（用于共享情况页逐块查看）。
    返回 {filename, chunk_count, chunks: [{chunk_index, content}]}；文档不存在返回 None。"""
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT filename, chunk_count, content_hash FROM mu_knowledge_docs WHERE id = ?",
            (doc_id,),
        ).fetchone()
        if not row:
            return None
        c_hash = row["content_hash"] or ""
        chunks = []
        if c_hash:
            rows = conn.execute(
                "SELECT chunk_index, content FROM kb_content_vectors WHERE content_hash = ? ORDER BY chunk_index",
                (c_hash,),
            ).fetchall()
            chunks = [
                {"chunk_index": r["chunk_index"], "content": r["content"] or ""}
                for r in rows
            ]
        return {
            "filename": row["filename"] or "",
            "chunk_count": row["chunk_count"] or 0,
            "chunks": chunks,
        }
    finally:
        conn.close()
