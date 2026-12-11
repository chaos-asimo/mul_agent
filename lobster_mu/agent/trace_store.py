# -*- coding: utf-8 -*-
"""Agent 执行轨迹持久化（mu_agent_traces 表）。"""
from datetime import datetime
from typing import Optional

from lobster_mu.db import get_conn

_TRACE_COLS_READY = False


def _ensure_columns(conn) -> None:
    """惰性补齐 reasoning/duration_ms/tokens 列（幂等；init_db 已迁移时直接跳过）。"""
    global _TRACE_COLS_READY
    if _TRACE_COLS_READY:
        return
    try:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(mu_agent_traces)").fetchall()}
        for col, ddl in (("reasoning", "TEXT NOT NULL DEFAULT ''"),
                         ("duration_ms", "INTEGER NOT NULL DEFAULT 0"),
                         ("tokens", "INTEGER NOT NULL DEFAULT 0")):
            if col not in cols:
                conn.execute(f"ALTER TABLE mu_agent_traces ADD COLUMN {col} {ddl}")
        conn.commit()
    except Exception:
        pass
    _TRACE_COLS_READY = True


def log_trace(user_id: int, session_id: str, step: int, role: str,
              tool_name: str = "", arguments: str = "", content: str = "",
              status: str = "ok", reasoning: str = "",
              duration_ms: int = 0, tokens: int = 0) -> None:
    """记录一步执行轨迹（异步上下文需注意 SQLite 写锁，串行写入更安全）。

    reasoning 为当步推理摘要，duration_ms/tokens 为单步耗时与 token 增量；
    旧库缺少这些列时自动退化为仅写入基础字段，绝不阻断主流程。
    """
    base = (user_id, session_id or "", step, role, tool_name[:100], arguments[:20000],
            content[:20000], status, datetime.now().isoformat(timespec="seconds"))
    try:
        conn = get_conn()
        try:
            _ensure_columns(conn)
            conn.execute(
                "INSERT INTO mu_agent_traces (user_id, session_id, step, role, tool_name, arguments,"
                " content, status, reasoning, duration_ms, tokens, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                base[:-1] + ((reasoning or "")[:3000], int(duration_ms or 0),
                             int(tokens or 0), base[-1]),
            )
            conn.commit()
        except Exception:
            # 列尚未迁移：退回基础字段写入，保证轨迹不丢
            conn.execute(
                "INSERT INTO mu_agent_traces (user_id, session_id, step, role, tool_name, arguments,"
                " content, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                base,
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        # 轨迹记录失败不影响主流程
        pass


def list_traces(user_id: Optional[int] = None, session_id: Optional[str] = None,
                page: int = 1, page_size: int = 50):
    """分页查询执行轨迹。page 从 1 开始，返回 (traces, total)。"""
    page = max(1, int(page))
    page_size = max(1, min(500, int(page_size)))
    offset = (page - 1) * page_size
    conn = get_conn()
    _ensure_columns(conn)
    base_where, base_params = [], []
    if user_id is not None:
        base_where.append("user_id = ?")
        base_params.append(user_id)
    if session_id:
        base_where.append("session_id = ?")
        base_params.append(session_id)
    where_sql = (" WHERE " + " AND ".join(base_where)) if base_where else ""

    cur = conn.execute(f"SELECT COUNT(*) FROM mu_agent_traces{where_sql}", base_params)
    total = cur.fetchone()[0]

    sql = ("SELECT id, user_id, session_id, step, role, tool_name, arguments, content, status,"
           " reasoning, duration_ms, tokens, created_at "
           f"FROM mu_agent_traces{where_sql} ORDER BY id DESC LIMIT ? OFFSET ?")
    cur = conn.execute(sql, base_params + [page_size, offset])
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()], total


def delete_traces(trace_id: Optional[int] = None, session_id: Optional[str] = None) -> int:
    """删除执行轨迹：按 trace_id 删单条，或按 session_id 删整个会话。返回删除行数。"""
    if trace_id is not None:
        conn = get_conn()
        cur = conn.execute("DELETE FROM mu_agent_traces WHERE id = ?", (int(trace_id),))
        conn.commit()
        return cur.rowcount
    if session_id:
        conn = get_conn()
        cur = conn.execute("DELETE FROM mu_agent_traces WHERE session_id = ?", (session_id,))
        conn.commit()
        return cur.rowcount
    return 0
