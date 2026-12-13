# -*- coding: utf-8 -*-
"""统一工具注册表：把 6 个旧标记能力映射为 JSON Schema 工具。

每个 ToolSpec 绑定一个 executor，该 executor 接收解析后的参数，返回 observation 文本。
ReAct 循环会把 observation 以 role=tool 消息回灌给模型。
"""
import json
import re
import threading
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

# 子 Agent 取消事件注册表：cancel_token -> threading.Event
_SUB_AGENT_CANCEL_EVENTS: Dict[str, threading.Event] = {}
_SUB_AGENT_CANCEL_LOCK = threading.Lock()

# 工具执行进度上报（线程本地）：ReAct 循环在执行工具前注入 emitter，
# 执行器可通过 emit_progress() 把"脚本生成/沙箱执行"等过程事件实时推给前端
_PROGRESS_LOCAL = threading.local()


def set_progress_emitter(fn):
    _PROGRESS_LOCAL.emit = fn


def clear_progress_emitter():
    _PROGRESS_LOCAL.emit = None


def emit_progress(event: Dict[str, Any]):
    """执行器内部上报过程事件；无 emitter（非 ReAct 路径）时静默忽略。"""
    fn = getattr(_PROGRESS_LOCAL, "emit", None)
    if fn:
        try:
            fn(event)
        except Exception:
            pass


def current_emitter():
    """返回当前线程绑定的进度回调（已绑定函数，可在心跳等子线程中安全调用）。"""
    return getattr(_PROGRESS_LOCAL, "emit", None)


def register_sub_agent_cancel() -> str:
    """创建并注册一个子 Agent 取消事件，返回 cancel_token。"""
    token = uuid.uuid4().hex
    with _SUB_AGENT_CANCEL_LOCK:
        _SUB_AGENT_CANCEL_EVENTS[token] = threading.Event()
    return token


def cancel_sub_agent(token: str) -> bool:
    ev = _SUB_AGENT_CANCEL_EVENTS.pop(token, None)
    if ev:
        ev.set()
        return True
    return False


@dataclass
class ToolOutcome:
    """结构化工具结果：把"是否成功"与"观察内容"分开，供 ReAct 循环直接判断与回灌。

    成功返回 output，失败返回 error；artifacts 为可下载产物列表。
    """
    success: bool
    output: str = ""
    error: str = ""
    artifacts: List[Dict[str, Any]] = field(default_factory=list)

    def to_observation(self) -> str:
        """转成回灌给模型的观察文本（产物链接按提示词要求原样保留）。"""
        parts: List[str] = []
        if self.output:
            parts.append(self.output)
        if self.error:
            msg = self.error
            if not msg.startswith(("失败", "错误", "异常")):
                msg = f"失败：{msg}"
            parts.append(msg)
        if self.artifacts:
            lines = ["【生成的文件】（请原样保留下面这些链接，方便用户直接点击打开/下载）"]
            for f in self.artifacts:
                lines.append(f"- [{f.get('original_name') or f.get('name')}]({f.get('download_url')})")
            parts.append("\n".join(lines))
        if parts:
            return "\n".join(parts)
        return "（已完成，无输出）" if self.success else "失败：工具执行未返回结果"


@dataclass
class ToolSpec:
    name: str
    description: str
    schema: Dict[str, Any]
    executor: Callable[..., "ToolOutcome"]
    risk: str = "low"              # low / medium / high
    legacy_marker: str = ""        # 对应的旧标记（用于双轨过渡期的兼容提示）
    # HITL：medium 首次需确认；high 必须确认且仅管理员
    hitl_required: bool = False
    # 模型选择工具时的判断依据：适用/不适用场景 + 示例参数（拼进 function description）
    when_to_use: str = ""
    when_not_to_use: str = ""
    examples: List[Dict[str, Any]] = field(default_factory=list)


# ---------- 参数校验（P1：schema 校验失败时把错误回灌给模型重试）----------

_JSON_TYPES = {
    "string": str,
    "number": (int, float),
    "integer": int,
    "boolean": bool,
    "object": dict,
    "array": list,
}


def _coerce_args(schema: Dict[str, Any], args: Dict[str, Any]) -> None:
    """常见模型错误的就地自愈：把 JSON 字符串形式的 object/array 参数解析为对象。"""
    props = (schema or {}).get("properties") or {}
    for key, spec in props.items():
        if key not in args:
            continue
        val = args[key]
        typ = (spec or {}).get("type")
        if typ in ("object", "array") and isinstance(val, str):
            try:
                parsed = json.loads(val)
            except Exception:
                continue
            if (typ == "object" and isinstance(parsed, dict)) or (
                    typ == "array" and isinstance(parsed, list)):
                args[key] = parsed


def validate_args(spec: ToolSpec, args: Any) -> Optional[str]:
    """轻量参数校验：required 必填 + 顶层类型，返回错误文本；通过返回 None。

    只拦截会直接导致执行器报错的明显问题，不做完整 JSON Schema 实现；
    校验失败由循环回灌错误观察，允许模型修正参数后再试一次。
    """
    if not isinstance(args, dict):
        return "参数必须是 JSON 对象"
    _coerce_args(spec.schema, args)
    schema = spec.schema or {}
    props = schema.get("properties") or {}
    for req in schema.get("required") or []:
        val = args.get(req)
        if val is None or (isinstance(val, str) and not val.strip()):
            return f"缺少必填参数 {req}"
    for key, val in args.items():
        if val is None:
            continue
        typ = (props.get(key) or {}).get("type")
        expected = _JSON_TYPES.get(typ)
        if not expected:
            continue
        # bool 是 int 的子类，数值类型需先排除布尔值误判
        if typ in ("number", "integer") and isinstance(val, bool):
            return f"参数 {key} 应为 {typ}"
        if not isinstance(val, expected):
            return f"参数 {key} 应为 {typ}"
        if typ == "array":
            item_t = ((props.get(key) or {}).get("items") or {}).get("type")
            item_exp = _JSON_TYPES.get(item_t)
            if item_exp and not all(isinstance(x, item_exp) for x in val):
                return f"参数 {key} 的元素应为 {item_t}"
    return None


# ---------- 工具执行器（复用 chat_service / 各 service）----------

def _exec_run_python_script(user_id: int, args: Dict[str, Any]) -> ToolOutcome:
    task = args.get("task", "") or args.get("code", "")
    if not task:
        return ToolOutcome(False, error="缺少 task 参数")
    from lobster_mu import script_service
    try:
        def _status(payload):
            """脚本执行/依赖安装过程上报：字符串转状态行，dict 直接透传（含 pip 明细）。"""
            if isinstance(payload, dict):
                emit_progress(payload)
                return
            msg = str(payload)
            ev = {"stage": "executing", "text": msg[:300]}
            if "📦" in msg or "安装" in msg:
                ev["stage"] = "install"
                if msg.startswith("✅"):
                    ev["success"] = True
                elif msg.startswith("❌") or "失败" in msg:
                    ev["success"] = False
            emit_progress(ev)

        emit_progress({"stage": "generating", "text": "正在让模型编写脚本…"})
        # 用已绑定的回调（而非线程本地查找），保证心跳子线程也能上报进度
        code, name, desc = script_service.generate_script_code(
            task, progress_cb=current_emitter())
        if not code:
            emit_progress({"stage": "error", "text": "脚本生成失败：未获得有效代码"})
            return ToolOutcome(False, error="脚本生成失败：未获得有效代码")
        # 把生成的脚本推给前端展示（截断保护，完整代码已在产物文件中）
        emit_progress({
            "stage": "script",
            "name": name,
            "desc": desc,
            "code": code[:6000],
            "truncated": len(code) > 6000,
        })
        syntax = script_service.check_script_syntax(code)
        if not syntax.get("success"):
            emit_progress({"stage": "error", "text": f"语法错误：{syntax.get('error', '未知错误')[:200]}"})
            return ToolOutcome(False, error=f"脚本生成失败：语法错误 - {syntax.get('error', '未知错误')}")
        script_service.save_script_to_file(user_id, name, code)
        script_service.create_script(user_id, name, code, description=desc, is_approved=True)

        max_fix_rounds = 2
        gen_files = []
        for attempt in range(max_fix_rounds + 1):
            emit_progress({"stage": "executing", "text": f"正在沙箱中执行《{name}》…" if attempt == 0 else f"执行修复后的脚本（第 {attempt} 次）…"})
            res = script_service.execute_python_script(user_id, code, status_cb=_status)
            out = (res.get("result") or res.get("output") or "")[:8000]
            err = (res.get("error") or "")[:2000]
            ok = bool(res.get("success", True))
            gen_files = res.get("generated_files") or []

            if ok or attempt >= max_fix_rounds:
                emit_progress({
                    "stage": "output",
                    "success": ok,
                    "output": out[:4000],
                    "error": err,
                    "files": gen_files,
                })
                break

            # 执行失败：把报错回喂模型修复脚本，重试
            emit_progress({
                "stage": "fixing",
                "text": f"执行出错，正在让模型修复脚本（第 {attempt + 1}/{max_fix_rounds} 次）…",
                "error": err[:1000],
            })
            fixed = script_service.fix_script_code(
                code, err or out[-2000:], task, progress_cb=current_emitter())
            if not fixed or fixed == code:
                emit_progress({"stage": "output", "success": False, "output": out[:4000], "error": err})
                break
            syntax = script_service.check_script_syntax(fixed)
            if not syntax.get("success"):
                emit_progress({"stage": "output", "success": False, "output": out[:4000], "error": err})
                break
            code = fixed
            emit_progress({
                "stage": "script",
                "name": name,
                "desc": f"修复后的版本（第 {attempt + 1} 次修复）",
                "code": code[:6000],
                "truncated": len(code) > 6000,
            })
            script_service.save_script_to_file(user_id, name, code)

        # 产物文件以结构化字段返回，由循环统一拼成下载链接回灌给模型
        return ToolOutcome(
            success=bool(res.get("success", True)),
            output=f"脚本《{name}》执行结果：\n{out}".strip(),
            error=err,
            artifacts=gen_files,
        )
    except Exception as e:
        emit_progress({"stage": "error", "text": f"脚本执行失败：{str(e)[:300]}"})
        return ToolOutcome(False, error=f"脚本执行失败：{str(e)[:500]}")


def _exec_delegate_agent(user_id: int, args: Dict[str, Any]) -> ToolOutcome:
    agent_name = args.get("agent", "")
    task = args.get("task", "")
    if not agent_name or not task:
        return ToolOutcome(False, error="缺少 agent 或 task 参数")
    from lobster_mu import agent_store
    from lobster_mu.chat_service import _execute_sub_agent
    agents = agent_store.list_agents(user_id)
    target = next((a for a in agents if a.get("name") == agent_name), None)
    if not target:
        return ToolOutcome(False, error=f"未找到名为 {agent_name} 的 Agent")
    # 注册可取消事件（若需取消可通过 cancel_sub_agent(token) 触发）
    cancel_token = register_sub_agent_cancel()
    cancel_event = _SUB_AGENT_CANCEL_EVENTS.get(cancel_token)
    try:
        res = _execute_sub_agent(user_id, target, task, cancel_event=cancel_event)
    finally:
        _SUB_AGENT_CANCEL_EVENTS.pop(cancel_token, None)
    if not res.get("success"):
        return ToolOutcome(False, error=f"子Agent {agent_name} 执行失败：{res.get('error', '')}")
    suffix = "\n（已被用户取消，返回部分结果）" if res.get("cancelled") else ""
    return ToolOutcome(True, output=(res.get("result") or "")[:8000] + suffix)


def _exec_call_mcp_tool(user_id: int, args: Dict[str, Any]) -> ToolOutcome:
    server = args.get("server", "")
    tool = args.get("tool", "")
    arguments = args.get("arguments", {}) or {}
    if not server or not tool:
        return ToolOutcome(False, error="缺少 server 或 tool 参数")
    from lobster_mu import mcp_client
    res = mcp_client.call_tool(user_id, server, tool, arguments)
    if res.get("success"):
        return ToolOutcome(True, output=(res.get("result") or "")[:20000])
    return ToolOutcome(False, error=f"MCP 调用失败：{res.get('error', '未知错误')}")


def _exec_run_skill(user_id: int, args: Dict[str, Any]) -> ToolOutcome:
    skill_id = args.get("skill_id", "")
    params = args.get("params", {}) or {}
    if not skill_id:
        return ToolOutcome(False, error="缺少 skill_id 参数")
    from lobster_mu import skill_store
    obj = skill_store.resolve(user_id, skill_id)
    if not obj:
        return ToolOutcome(False, error=f"未找到技能 {skill_id}")
    try:
        result = skill_store.execute(user_id, skill_id, params)
        if isinstance(result, dict):
            return ToolOutcome(True, output=(result.get("output") or result.get("result") or str(result))[:20000])
        return ToolOutcome(True, output=str(result)[:20000])
    except Exception as e:
        return ToolOutcome(False, error=f"技能执行失败：{str(e)[:500]}")


def _exec_generate_ppt(user_id: int, args: Dict[str, Any]) -> ToolOutcome:
    topic = args.get("topic") or args.get("title", "")
    if not topic:
        return ToolOutcome(False, error="缺少 topic 参数")
    from lobster_mu import ppt_service
    try:
        result = ppt_service.generate_ppt(topic)
        if result.get("success"):
            return ToolOutcome(True, output=f"PPT 已生成：{result.get('filename', '')}，下载地址：{result.get('download_url', '')}")
        return ToolOutcome(False, error=f"PPT 生成失败：{result.get('error', '')}")
    except Exception as e:
        return ToolOutcome(False, error=f"PPT 生成失败：{str(e)[:500]}")


def _exec_web_search(user_id: int, args: Dict[str, Any]) -> ToolOutcome:
    query = args.get("query", "")
    if not query:
        return ToolOutcome(False, error="缺少 query 参数")
    try:
        import concurrent.futures as cf
        from search.search_manager import SearchManager
        sm = SearchManager()
        pool = cf.ThreadPoolExecutor(max_workers=1)
        fut = pool.submit(sm.search_sync, query, None, 5)
        results = fut.result(timeout=15)
        pool.shutdown(wait=False)
        if not results:
            return ToolOutcome(True, output="未搜索到有效结果")
        lines = []
        for i, r in enumerate(results, 1):
            title = getattr(r, "title", "")
            url = getattr(r, "url", "")
            snippet = getattr(r, "snippet", "")[:300]
            if not url and not snippet:
                continue
            lines.append(f"[{i}] {title}\n摘要: {snippet}\n来源: {url}")
        return ToolOutcome(True, output="\n\n".join(lines) if lines else "未搜索到有效结果")
    except Exception as e:
        return ToolOutcome(False, error=f"搜索失败：{str(e)[:200]}")


def _exec_update_plan(user_id: int, args: Dict[str, Any]) -> ToolOutcome:
    """更新计划并持久化到 mu_agent_plans；返回简要确认文本。"""
    import json
    from datetime import datetime
    from lobster_mu.db import get_conn

    title = args.get("title", "执行计划")
    steps = args.get("steps") or []
    if not isinstance(steps, list):
        steps = [str(steps)]
    steps_str = json.dumps(steps, ensure_ascii=False)
    try:
        conn = get_conn()
        now = datetime.now().isoformat(timespec="seconds")
        conn.execute(
            "INSERT INTO mu_agent_plans (user_id, agent_id, title, steps, status, created_at, updated_at) "
            "VALUES (?, 0, ?, ?, 'active', ?, ?)",
            (user_id, title, steps_str, now, now),
        )
        conn.commit()
    except Exception as e:
        return ToolOutcome(False, error=f"计划保存失败：{str(e)[:100]}")
    return ToolOutcome(True, output=f"计划已更新：共 {len(steps)} 步")


def _exec_wenshu_query(user_id: int, args: Dict[str, Any]) -> ToolOutcome:
    """问数（个人信息查询）：业务拒绝（查他人/无身份/未配置）不算工具失败，
    以成功观察原样回灌提示文案，避免触发连续失败禁用，模型按契约原样转述。

    边界映射：本地自增 user_id 只在这里出现一次，问数内部只认平台员工 userid
    （getUserInfoViaToken 返回值），没有平台身份则直接拒绝，绝不回退本地 id。
    """
    from lobster_mu import wenshu_service
    try:
        staff_userid = wenshu_service.staff_userid_of(user_id)
        if not staff_userid:
            trace = str((args or {}).get("trace_id") or "").strip()
            wenshu_service.trace_no_staff_id(user_id, trace or "-",
                                              str((args or {}).get("query") or ""))
            return ToolOutcome(True, output=wenshu_service.NO_STAFF_ID)
        res = wenshu_service.wenshu_query(staff_userid, args)
    except Exception as e:
        return ToolOutcome(False, error=f"问数工具执行失败：{str(e)[:300]}")
    if not res.get("ok"):
        return ToolOutcome(True, output=str(res.get("error") or "查询失败"))
    try:
        text = json.dumps(res, ensure_ascii=False)
    except (TypeError, ValueError):
        text = str(res)
    return ToolOutcome(True, output=text[:8000])


# ---------- 风险判定 ----------
# MCP 工具名里的破坏性动词：命中即视为高风险（仍需用户确认）
_MCP_HIGH_RISK_WORDS = {
    "delete", "remove", "drop", "truncate", "destroy", "update", "edit", "create",
    "insert", "add", "write", "upload", "send", "post", "put", "patch", "move",
    "rename", "execute", "exec", "run", "approve", "grant", "revoke", "pay",
    "transfer", "cancel", "close", "merge", "commit", "reset", "restart", "kill",
}


def classify_mcp_tool_risk(tool_name: str) -> str:
    """按 MCP 工具名判定风险：含破坏性动作 → high（需确认）；查询/读取类 → low（直接执行）。"""
    tokens = set(re.split(r"[_\-. ]+", (tool_name or "").lower()))
    return "high" if tokens & _MCP_HIGH_RISK_WORDS else "low"


# ---------- 注册表 ----------

from lobster_mu import wenshu_service as _wenshu_service

TOOL_REGISTRY: Dict[str, ToolSpec] = {
    "run_python_script": ToolSpec(
        name="run_python_script",
        description="当用户需要计算、数据处理、文件操作、系统检查或生成PDF时，生成并执行 Python 脚本完成任务",
        schema={"type": "object", "properties": {
            "task": {"type": "string", "description": "要完成的具体任务描述（会基于此自动生成脚本）"},
            "code": {"type": "string", "description": "可选：若已写好代码可直接提供"},
        }, "required": ["task"]},
        executor=_exec_run_python_script,
        risk="medium",
        legacy_marker="[NEED_SCRIPT]",
        when_to_use="需要计算统计、数据处理、读写文件、生成 PDF/图表/压缩包、验证代码逻辑时",
        when_not_to_use="只需常识性解释、简单口算、需要实时联网信息（用 web_search）、"
                        "需要操作外部系统（用 call_mcp_tool）时",
        examples=[{"task": "读取 data.csv，统计每个类别的销售额并画柱状图保存为 png"}],
    ),
    "delegate_agent": ToolSpec(
        name="delegate_agent",
        description="把可拆分的子任务分派给专属 Agent 协作完成（如写作、翻译、代码审查、数据分析）",
        schema={"type": "object", "properties": {
            "agent": {"type": "string", "description": "目标 Agent 的名称，必须是可用列表中的名称"},
            "task": {"type": "string", "description": "交给该 Agent 的具体任务描述，包含必要上下文"},
        }, "required": ["agent", "task"]},
        executor=_exec_delegate_agent,
        risk="low",
        legacy_marker="[AGENT_CALL]",
        when_to_use="任务可拆分且已有对应专长的 Agent（写作/翻译/代码审查/数据分析），需要多角色产出时",
        when_not_to_use="没有匹配名称的 Agent、任务很小可自己完成、子任务必须依赖当前会话细节时",
        examples=[{"agent": "代码审查专家", "task": "审查 utils.py 中的并发问题并给出修改建议"}],
    ),
    "call_mcp_tool": ToolSpec(
        name="call_mcp_tool",
        description="调用已配置的 MCP 外部工具获取数据或执行操作",
        schema={"type": "object", "properties": {
            "server": {"type": "string"},
            "tool": {"type": "string"},
            "arguments": {"type": "object", "description": "工具所需的参数"},
        }, "required": ["server", "tool"]},
        executor=_exec_call_mcp_tool,
        risk="high",
        hitl_required=True,
        legacy_marker="[MCP_CALL]",
        when_to_use="需要访问已配置 MCP 服务提供的外部系统数据或执行外部操作时",
        when_not_to_use="没有对应 server/tool、内置工具即可完成、仅查询公开网页信息时",
        examples=[{"server": "github", "tool": "search_repositories", "arguments": {"query": "react"}}],
    ),
    "run_skill": ToolSpec(
        name="run_skill",
        description="执行用户已配置的技能（多步骤自动化能力）",
        schema={"type": "object", "properties": {
            "skill_id": {"type": "string"},
            "params": {"type": "object", "description": "技能参数"},
        }, "required": ["skill_id"]},
        executor=_exec_run_skill,
        risk="medium",
        legacy_marker="[SKILL_CALL]",
        when_to_use="用户已配置对应技能，且请求明确匹配该技能的说明/用途时",
        when_not_to_use="技能列表中没有匹配项、用内置工具即可完成时",
        examples=[{"skill_id": "image-gen", "params": {"prompt": "一只柯基在草地上奔跑"}}],
    ),
    "generate_ppt": ToolSpec(
        name="generate_ppt",
        description="根据主题生成 PPT 文件并提供下载链接",
        schema={"type": "object", "properties": {
            "topic": {"type": "string", "description": "PPT 主题"},
        }, "required": ["topic"]},
        executor=_exec_generate_ppt,
        risk="low",
        legacy_marker="[PPT_GEN]",
        when_to_use="用户明确要求生成 PPT / 演示文稿 / 幻灯片文件时",
        when_not_to_use="只需要文字大纲或要点罗列、需要复杂数据分析报告时",
        examples=[{"topic": "2026 年 AI 行业趋势"}],
    ),
    "web_search": ToolSpec(
        name="web_search",
        description="联网搜索兜底：仅当技能/MCP 工具无法完成或调用失败/无结果时，用于获取最新外部信息，结果会附带来源 URL",
        schema={"type": "object", "properties": {
            "query": {"type": "string", "description": "搜索关键词"},
        }, "required": ["query"]},
        executor=_exec_web_search,
        risk="low",
        legacy_marker="[WEB_SEARCH]",
        when_to_use="没有适用的技能/MCP 工具、或它们已调用但失败/无结果，且确实需要最新外部事实、新闻、价格、版本发布、文档链接时",
        when_not_to_use="有匹配的技能或 MCP 工具可完成任务时（必须优先调用它们）、纯计算、写作润色、常识问答、已有资料足以回答时",
        examples=[{"query": "Python 3.13 新特性"}],
    ),
    "update_plan": ToolSpec(
        name="update_plan",
        description="更新当前任务的执行计划（步骤列表），供前端展示步骤条。参数 steps 为字符串数组。",
        schema={"type": "object", "properties": {
            "title": {"type": "string", "description": "计划标题"},
            "steps": {"type": "array", "items": {"type": "string"}, "description": "步骤描述列表"},
            "completed": {"type": "array", "items": {"type": "integer"},
                          "description": "已完成步骤的序号（从 1 开始），用于计划-执行一致性检查"},
        }, "required": ["steps"]},
        executor=_exec_update_plan,
        risk="low",
        when_to_use="任务需要 2 步以上工具调用或用户要求分步骤完成时；复杂任务必须先调用本工具",
        when_not_to_use="单步即可完成的小任务",
        examples=[{"title": "竞品分析", "steps": ["搜索竞品资料", "整理对比表", "输出结论"],
                   "completed": []}],
    ),
    "wenshu_query": ToolSpec(
        name="wenshu_query",
        description=_wenshu_service.WENSHU_TOOL_GUIDE,
        schema={"type": "object", "properties": {
            "query": {"type": "string", "description": "用户原始问题，原样传入（必填）"},
            "parsed": {"type": "string", "description": "语义拆解 JSON 字符串（可选，见工具规则）"},
            "trace_id": {"type": "string", "description": "追踪 id（可选）"},
        }, "required": ["query"]},
        executor=_exec_wenshu_query,
        risk="low",
        when_to_use="用户询问自己的职级/年假/考勤/打卡/餐费/日志等个人数据时",
        when_not_to_use="查他人或群体数据（工具会拒绝）、与个人数据无关的一般问题时",
        examples=[{"query": "我上个月出勤天数是多少",
                   "parsed": "{\"raw_query\": \"我上个月出勤天数是多少\", \"mentioned_people\": [],"
                             " \"time_expr\": \"上个月\", \"metric\": \"出勤天数\","
                             " \"group_hint\": false, \"self_reference\": true}"}],
    ),
}


def _tool_description(spec: ToolSpec) -> str:
    """把基础描述 + 适用/不适用场景 + 示例参数拼成 function description。"""
    parts = [spec.description]
    if spec.when_to_use:
        parts.append(f"适用场景：{spec.when_to_use}")
    if spec.when_not_to_use:
        parts.append(f"不适用：{spec.when_not_to_use}")
    if spec.examples:
        try:
            parts.append("示例参数：" + json.dumps(spec.examples, ensure_ascii=False))
        except Exception:
            parts.append(f"示例参数：{spec.examples}")
    return "\n".join(p for p in parts if p)


def get_tool_schema_list() -> List[Dict[str, Any]]:
    """把注册表转为 OpenAI function calling 需要的 tools 列表"""
    out = []
    for spec in TOOL_REGISTRY.values():
        out.append({
            "type": "function",
            "function": {
                "name": spec.name,
                "description": _tool_description(spec),
                "parameters": spec.schema,
            },
        })
    return out
