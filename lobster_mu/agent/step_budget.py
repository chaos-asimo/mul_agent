# -*- coding: utf-8 -*-
"""按任务内容动态决定 ReAct 循环步数预算。

设计目标（对应用户需求）：
1. 轻量模型分类：优先多调一次轻量模型判断任务复杂度并给出步数；失败/超时/未配置
   时降级为确定性启发式，绝不阻塞主流程。
2. 放开复杂任务：步数由内容决定，仅受全局 [min, max] 硬边界钳制，不再固定一个值。
3. 每用户每任务独立：缓存键 = (user_id, 内容哈希)，不同内容必然得到独立预算；
   同内容命中缓存保持稳定，且不会写回任何全局配置。

对外主入口：resolve_max_steps(...) -> (steps: int, meta: dict)
"""
import hashlib
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as _FutTimeout
from typing import Any, Dict, List, Optional, Tuple

# 启发式信号（与轻量模型并行存在，作为降级兜底）
_MULTI_STEP = re.compile(r"先.{0,20}(再|然后|接着|最后)|然后|接着|分别|逐个|逐条|批量|依次")
_ANALYSIS = re.compile(r"对比|比较|分析|梳理|总结|拆解|逐步|详细|全面|深度")
_SIMPLE = re.compile(r"简单|一句话|快速|直接|简单说|大概|简要")
_ENUM = re.compile(r"[①②③④⑤⑥⑦⑧⑨⑩]|\b[1-9][\.、]")
# 循环/批量信号：这类任务的轮数由数据条数决定，只加 1~2 分必然中途被截断，
# 需要按并列实体数放大步数预算（每轮至少「取数 + 处理」两步）。
_LOOP = re.compile(r"逐个|逐条|逐项|逐一|挨个|依次|循环|遍历|批量|每个|每条|每项|每份|每个文件|分别")
# 循环任务单轮额外加步的上限，避免一个长句把预算抬到无意义的大值
_LOOP_STEP_CAP = 10

# 续做指令：用户用"继续""接着做"等极短输入承接上一轮未完成的工作。
# 按字面长度/关键词估算会被判成 simple（2~3 步），但真实工作量是上一轮剩下的
# 全部步骤，于是每次都在半路被 max_steps 截断——表现为"工具调用经常中断"。
# 这里给一个预算下限（仍允许其他信号继续抬高），上限由全局 hi 钳制。
_CONTINUE = re.compile(
    r"^\s*(继续|接着|接续|接着做|继续做|继续执行|接着执行|接着往下|继续往下|"
    r"接着干|继续吧|继续下去|按上面|按上述|按刚才|照上面|"
    r"continue|go on|keep going|resume)",
    re.IGNORECASE,
)
_CONTINUE_STEPS = 12

_INTENT_BONUS: Dict[Optional[str], int] = {
    "script_create": 2,
    "script_execute": 2,
    "search": 1,
    "generate_pdf": 1,
}

# 轻量模型超时专用线程池（与 ReAct 工具池隔离）
_classifier_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="step-budget")

# 每用户每任务预算缓存：key -> (steps, meta, expire_ts)
_BUDGET_CACHE: Dict[str, Tuple[int, Dict[str, Any], float]] = {}
_CACHE_LOCK = threading.Lock()
_CACHE_TTL = 3600.0       # 1 小时
_CACHE_MAX = 2000         # 上限，超出清空最旧批次

_CLASSIFY_PROMPT = """你是一个任务复杂度分析器。请判断下面用户问题需要多少步工具调用/思考才能完成，并只输出一个 JSON 对象，不要输出任何其他文字或 Markdown 标记。

JSON 字段：
- complexity: "simple" | "medium" | "complex"
- steps: 2 到 {hi} 之间的整数（simple 建议 2-3，medium 建议 4-6，complex 建议 7-{hi}）
- reason: 不超过 30 字的中文理由

判定参考：
- 简单寒暄、一句话事实问答、无需调用工具 → simple（2-3 步）
- 需要 1-2 次工具（单次检索/读文件/生成）或轻微推理 → medium（4-6 步）
- 多步骤串联（先查再算再写）、多子问题、对比分析、写代码并执行调试 → complex
- 需要循环/批量处理多条数据（逐个、逐条、遍历、批量、每个）→ complex，步数按数据条数给足

用户问题：
{message}
"""


def _content_hash(text: str) -> str:
    return hashlib.md5((text or "").encode("utf-8", errors="ignore")).hexdigest()


def estimate_heuristic(message: str, intent_tool: Optional[str] = None) -> int:
    """确定性启发式估算（降级兜底）。仅依赖问题内容，天然每任务独立。

    循环/批量任务按并列实体数放大预算：这类任务每一步通常只能推进一个实体，
    只加 1~2 分会让多轮循环在跑到一半时被 max_steps 截断。
    步数给多是安全的（模型做完就停），给少才会截断，所以宁可高估。
    """
    msg = message or ""
    score = 3
    n = len(msg)
    if n > 500:
        score += 2
    elif n > 200:
        score += 1
    if _MULTI_STEP.search(msg):
        score += 1
    if len(_MULTI_STEP.findall(msg)) >= 2:
        score += 1
    if _ANALYSIS.search(msg):
        score += 1
    subs = len(re.findall(r"[?？;；]", msg)) + len(_ENUM.findall(msg))
    score += subs // 2
    if _LOOP.search(msg):
        entities = [x for x in _ENTITY_SPLIT.split(msg) if len(x.strip()) >= 2]
        # 数据条数不可知时（「遍历目录下所有文件」）至少按 3 轮估，避免只给 1 轮额度
        loops = max(len(entities), len(_ENUM.findall(msg)), 3)
        score += min(_LOOP_STEP_CAP, 2 * loops)
    score += _INTENT_BONUS.get(intent_tool, 0)
    if intent_tool is None and _SIMPLE.search(msg):
        score -= 1
    if _CONTINUE.match(msg.strip()):
        # 续做指令：预算下限抬高，避免上一轮的大任务被"继续"两个字压成 2~3 步
        score = max(score, _CONTINUE_STEPS)
    return score


def _complexity_to_steps(complexity: Optional[str], hi: int = 8) -> Optional[int]:
    """复杂度标签 → 步数。complex 随全局上限放大，否则配置了 20 步也用不上。"""
    level = (complexity or "").lower()
    if level == "simple":
        return 3
    if level == "medium":
        return min(5, hi)
    if level == "complex":
        return min(hi, max(7, hi // 2 + 2))
    return None


_ENTITY_SPLIT = re.compile(r"[、,，;；]")


def requires_planning(message: str, complexity: Optional[str] = None) -> bool:
    """判断复杂任务是否需要强制先规划（P2）。

    依据：复杂度分类结果、步骤连接词数量、并列实体数/枚举项数。
    只有明确的多步/多实体任务才返回 True，避免给简单问答增加规划开销。
    """
    msg = (message or "").strip()
    if not msg:
        return False
    if (complexity or "").lower() == "complex":
        return True
    if len(_MULTI_STEP.findall(msg)) >= 2:
        return True
    if _MULTI_STEP.search(msg) and len(msg) >= 40:
        return True
    # 实体数：顿号/逗号分隔的并列项，或枚举序号（①② / 1.）
    entities = [x for x in _ENTITY_SPLIT.split(msg) if len(x.strip()) >= 2]
    if len(entities) >= 4 or len(_ENUM.findall(msg)) >= 3:
        return True
    return False


def _parse_json_answer(text: str) -> Optional[Dict[str, Any]]:
    """从模型输出中鲁棒提取 JSON 对象。"""
    if not text:
        return None
    # 去掉可能的 markdown 代码围栏
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    # 找第一个 { 到最后一个 }
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _call_cheap_model(adapter, message: str, intent_tool: Optional[str],
                      timeout: float, hi: int = 8) -> Optional[Dict[str, Any]]:
    """用轻量模型做一次分类；成功返回解析后的 dict，失败/超时返回 None。"""
    if adapter is None or not hasattr(adapter, "chat"):
        return None

    def _run():
        _prompt = _CLASSIFY_PROMPT.format(message=message or "", hi=hi)[:4000]
        msgs = [{"role": "user", "content": _prompt}]
        try:
            resp = adapter.chat(msgs, temperature=0.2)
        except Exception:
            return None
        content = getattr(resp, "content", "") or ""
        if not content or content.lower().startswith("error"):
            return None
        obj = _parse_json_answer(content)
        if not obj:
            return None
        return obj

    fut = _classifier_pool.submit(_run)
    try:
        return fut.result(timeout=timeout)
    except _FutTimeout:
        return None
    except Exception:
        return None


def _clamp(v: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, v))


def _cache_get(key: str) -> Optional[Tuple[int, Dict[str, Any]]]:
    with _CACHE_LOCK:
        item = _BUDGET_CACHE.get(key)
        if not item:
            return None
        steps, meta, expire = item
        if time.time() > expire:
            _BUDGET_CACHE.pop(key, None)
            return None
        return steps, dict(meta)


def _cache_put(key: str, steps: int, meta: Dict[str, Any]) -> None:
    with _CACHE_LOCK:
        if len(_BUDGET_CACHE) >= _CACHE_MAX:
            # 清空最旧的一半（按过期时间近似）
            old_keys = sorted(_BUDGET_CACHE, key=lambda k: _BUDGET_CACHE[k][2])[: _CACHE_MAX // 2]
            for k in old_keys:
                _BUDGET_CACHE.pop(k, None)
        _BUDGET_CACHE[key] = (steps, dict(meta), time.time() + _CACHE_TTL)


def resolve_max_steps(
    user_id: int,
    message: str,
    intent_tool: Optional[str] = None,
    lo: int = 2,
    hi: int = 8,
    cheap_adapter=None,
    timeout: float = 6.0,
    use_cache: bool = True,
) -> Tuple[int, Dict[str, Any]]:
    """计算本次任务的 ReAct 步数预算。

    - 每 (user_id, 内容) 独立缓存，保证不同任务步数不同、同任务稳定。
    - 优先轻量模型分类；不可用时降级启发式；最终钳制到 [lo, hi]。
    - 绝不写回全局配置。
    返回 (steps, meta)，meta 含 source/complexity/reason/cached 供日志观测。
    """
    lo = int(lo)
    hi = int(hi)
    if hi < lo:
        lo, hi = hi, lo

    key = f"{user_id}:{_content_hash(message)}"
    if use_cache:
        hit = _cache_get(key)
        if hit is not None:
            steps, meta = hit
            meta["cached"] = True
            return _clamp(steps, lo, hi), meta

    meta: Dict[str, Any] = {"source": "heuristic", "complexity": None, "reason": ""}
    steps: Optional[int] = None
    heuristic = estimate_heuristic(message, intent_tool)

    obj = _call_cheap_model(cheap_adapter, message, intent_tool, timeout, hi) if cheap_adapter else None
    if obj:
        raw_steps = obj.get("steps")
        try:
            steps = int(raw_steps) if raw_steps is not None else None
        except (TypeError, ValueError):
            steps = None
        complexity = obj.get("complexity")
        if steps is None:
            steps = _complexity_to_steps(complexity, hi)
        if steps is not None:
            meta["source"] = "llm"
            meta["complexity"] = complexity
            meta["reason"] = str(obj.get("reason", ""))[:60]
            # 循环/批量任务：模型容易只看问句表面低估轮数，用启发式抬到足够步数
            if _LOOP.search(message or "") and steps < heuristic:
                steps = heuristic
                meta["source"] = "llm+loop_floor"

    if steps is None:
        steps = heuristic
        # 启发式也映射一个复杂度标签便于观测
        meta["complexity"] = "simple" if steps <= 3 else ("medium" if steps <= 5 else "complex")

    steps = _clamp(steps, lo, hi)
    if use_cache:
        _cache_put(key, steps, meta)
    meta_out = dict(meta)
    meta_out["cached"] = False
    return steps, meta_out
