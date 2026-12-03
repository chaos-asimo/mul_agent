# -*- coding: utf-8 -*-
"""数据目录布局约定与一次性旧文件迁移。

多用户沙箱隔离约定：
- data/shared/   唯一会以只读方式挂载进用户沙箱的目录（公开只读数据，默认空）。
- data/private/  全部敏感数据（各 SQLite DB、会话密钥、飞书配置、脚本归档、
                 chroma 知识库、技能文件、聊天/易经历史等），绝不挂载进沙箱。
- data/ 根目录不再直接存放敏感文件（pip-cache、database-schema.md 等非敏感项除外）。

历史版本把上述敏感文件直接放在 data/ 根下，且沙箱曾将整个 data/ 只读挂载，
导致任一用户的沙箱脚本可读取全部用户数据与会话密钥（跨用户读泄露）。
本模块在服务启动早期（任何 DB 连接 / 密钥读取 / 知识库打开之前）把旧位置
资源一次性迁入 private/，配合沙箱仅挂载 shared/ 消除该泄露面。

零内部依赖（仅标准库），可被 web_server 在装配前安全 import。
"""
import glob
import os
import shutil

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
PRIVATE_DIR = os.path.join(DATA_DIR, "private")
SHARED_DIR = os.path.join(DATA_DIR, "shared")

# 旧位置（data/ 根下）资源名 → 迁入 data/private/<同名>
_LEGACY_FILES = (
    "lobster_mu.db", "memory.db", "rag_vectors.db", "cron.db",
    "scripts.db", "mul_agent.db", "mu_agent.db",
    ".session_secret", "feishu_config.json", "chroma_kb_active.txt",
)
_LEGACY_DIRS = (
    "scripts", "ai_chat_history", "chroma_kb",
    "mu_skill_files", "mu_skill_work", "yijing_history",
)


def _move(src, dst):
    """移动文件/目录；SQLite 的 -wal/-shm 随主库一起迁移，避免数据不一致。"""
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.move(src, dst)
    if os.path.isfile(dst):
        for suffix in ("-wal", "-shm"):
            if os.path.exists(src + suffix):
                shutil.move(src + suffix, dst + suffix)


def migrate_legacy(logger=None):
    """把 data/ 根下的旧敏感资源迁入 data/private/（幂等，可重复调用）。

    仅在旧位置存在且新位置不存在时移动，绝不覆盖新数据。
    必须在任何 DB 连接 / 会话密钥读取 / 知识库打开之前调用。
    返回本次迁移项名称列表。
    """
    os.makedirs(PRIVATE_DIR, exist_ok=True)
    os.makedirs(SHARED_DIR, exist_ok=True)
    targets = list(_LEGACY_FILES) + list(_LEGACY_DIRS)
    # chroma 重建残留目录（含向量数据）
    targets += [os.path.basename(p)
                for p in glob.glob(os.path.join(DATA_DIR, "chroma_kb_old_*"))]
    moved = []
    for name in targets:
        src = os.path.join(DATA_DIR, name)
        dst = os.path.join(PRIVATE_DIR, name)
        try:
            if os.path.exists(src) and not os.path.exists(dst):
                _move(src, dst)
                moved.append(name)
        except Exception as e:
            if logger:
                logger.warning("[data迁移] %s 迁移失败：%s", name, e)
    if moved and logger:
        logger.info("[data迁移] 已把 %d 类敏感资源迁入 data/private/：%s",
                    len(moved), ", ".join(moved))
    return moved
