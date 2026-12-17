# -*- coding: utf-8 -*-
"""ReAct 循环：Thought(Action) → Observation → 循环直到**目标达成**。

设计要点：
- 调用方传入已配置 tools 的 adapter；每轮调用 chat_stream_with_tools()
- 流式正文直接通过 step_emit 回调转发（虚拟单流）
- 工具执行结果以 role=tool 消息回灌（结构化结果 + 观察预算裁剪）
- 终止：无 tool_calls（且验收通过）、或用户在弹窗中叫停
- 步数用尽只是**检查点**：弹窗询问用户是否续期，不再强制截断任务
"""
import json
import os
import queue
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait, TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

# 观察预算：单条观察最多 8k 字符，整轮累计 24k 字符，超限压缩，避免上下文被工具输出挤爆
OBS_SINGLE_LIMIT = 8000
OBS_TOTAL_LIMIT = 24000
# 失败升级：同一工具失败 2 次禁用该工具，3 次直接收尾
TOOL_FAIL_DISABLE = 2
TOOL_FAIL_FATAL = 3
# 预算续期粒度：步数用尽时不直接截断，而是弹窗询问是否再给这么多步
# （用户明确要求：不设硬性上限，靠"无进展熔断 + 人工确认"兜底）
BUDGET_EXTENSION = 20
# 计划工具名称：复杂任务强制先规划、计划-执行一致性检查都依赖它
PLAN_TOOL = "update_plan"


@dataclass
class ReActResult:
    final_text: str = ""
    steps: int = 0
    tool_calls_count: int = 0
    truncated: bool = False
    token_stats: Dict[str, int] = field(default_factory=dict)
    # 本轮是否用过高风险工具（供结果自检开关判断）
    high_risk_used: bool = False
    # 本轮关键工具观察摘要（任务结束后写入短期记忆）
    key_observations: List[str] = field(default_factory=list)


class ReActLoop:
    # 全局工具执行线程池（low 风险工具并行）；写库工具串行执行避免 SQLite 锁竞争
    _executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="react-tool")
    # 每用户工具占用信号量，避免单用户占满全局池
    _user_tool_sems: Dict[int, threading.BoundedSemaphore] = {}
    _user_tool_lock = threading.Lock()

    def __init__(
        self,
        adapter,
        tools: List[Dict[str, Any]],
        registry: Dict[str, Any],
        user_id: int,
        ctx: Dict[str, Any],
        max_steps: int = 3,
        on_status: Optional[Callable[[str], None]] = None,
        on_confirm: Optional[Callable[[str, Dict[str, Any]], bool]] = None,
        require_plan: bool = False,
        verify_spec: Optional[Dict[str, Any]] = None,
        budget_extension: int = BUDGET_EXTENSION,
        task_message: str = "",
        intent_tool: Optional[str] = None,
    ):
        self.adapter = adapter
        self.tools = tools
        self.registry = registry
        self.user_id = user_id
        self.ctx = ctx
        self.max_steps = max_steps
        # 预算续期：步数用尽是检查点而非终止条件，由用户在弹窗里决定是否继续
        self.budget_extension = max(1, int(budget_extension or BUDGET_EXTENSION))
        self.budget_extensions = 0
        # 确定性验收规则：任务是否真的达成目标，由可验证事实判定而非步数
        # 支持 {"files": [...], "tools": [...], "text_contains": [...]}
        self.verify_spec: Dict[str, Any] = dict(verify_spec or {})
        # 适用条件：when.intent / when.keywords 命中时才启用验收，
        # 避免"要求跑过 Python 脚本"这类规则误伤纯问答、纯 MCP 查询任务。
        self._verify_when: Dict[str, Any] = dict(self.verify_spec.get("when") or {})
        self.task_message = task_message or ""
        self.intent_tool = intent_tool or ""
        self._verify_ok: Optional[bool] = None
        self._verify_detail = ""
        # 无进展检测：记录最近若干轮的 (工具签名, 结果指纹)，用于识别原地打转
        self._recent_rounds: List[tuple] = []
        self._stall_asked = 0
        # 验收闸门最多纠正几次，避免模型反复"声称完成"导致死循环
        self._verify_nudges = 0
        # 成功执行过的工具名（供验收规则判定）
        self._observed_tools_ok: set = set()
        # 复杂任务：强制先调用 update_plan 再执行其他工具
        self.require_plan = require_plan
        # on_status 回调：把状态文本写入队列，由 run() 生成器消费并 yield 给前端
        self._status_queue: List[str] = []
        self.on_status = on_status or (lambda s: self._status_queue.append(s))
        # on_confirm(summary, meta) -> bool: 是否批准执行（HITL 安全闸）
        self.on_confirm = on_confirm or (lambda summary, meta: True)
        self.tool_calls_count = 0
        self.token_stats = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        # 工具执行过程事件队列（工作线程生产，run() 生成器消费后实时推给前端）
        self._progress_queue: "queue.Queue[Dict[str, Any]]" = queue.Queue()
        self._last_tool_results: List[Any] = []
        # 当前执行计划（update_plan 写入，后续步骤回灌给模型）
        self._plan: Optional[Dict[str, Any]] = None
        # 计划中已标记完成的步骤序号（1 起）；_plan_completed_used 记录模型是否用过该字段
        self._plan_completed: set = set()
        self._plan_completed_used = False
        self._plan_nudged = False
        # 已成功执行的有效工具轮数（计划-执行一致性检查用）
        self._executed_rounds = 0
        # 重复动作检测：调用签名 -> 次数
        self._call_counts: Dict[str, int] = {}
        # 同一工具累计失败次数 / 已禁用工具
        self._tool_fail_counts: Dict[str, int] = {}
        self._disabled_tools: set = set()
        # 已回灌观察的总字符数（观察预算用）
        self._obs_chars = 0
        # 结果自检标记 & 关键观察摘要
        self._high_risk_used = False
        self._key_obs: List[str] = []

    @classmethod
    def _user_tool_sem(cls, user_id: int) -> threading.BoundedSemaphore:
        with cls._user_tool_lock:
            sem = cls._user_tool_sems.get(user_id)
            if sem is None:
                sem = threading.BoundedSemaphore(2)
                cls._user_tool_sems[user_id] = sem
            return sem

    def _flush_status(self):
        """把 on_status 回调积压的状态文本作为 status 事件 yield 出去。"""
        while self._status_queue:
            text = self._status_queue.pop(0)
            yield {"type": "status", "text": text}

    def _fill_result(self, result: ReActResult, steps: int) -> None:
        """统一回填运行结果字段（含自检标记与关键观察摘要）。"""
        result.steps = steps
        result.tool_calls_count = self.tool_calls_count
        result.token_stats = self.token_stats
        result.high_risk_used = self._high_risk_used
        result.key_observations = list(self._key_obs)

    def _should_nudge_plan(self, step: int) -> bool:
        """是否需要做一次计划-执行一致性提醒（每个任务最多一次）。"""
        if self._plan_nudged or not self.require_plan or not self._plan:
            return False
        steps = self._plan.get("steps") or []
        if len(steps) < 2:
            return False
        if len(self._plan_completed) >= len(steps):
            return False
        # 模型用过 completed 就以其标记为准；未用过则退化为"执行轮数是否覆盖计划步数"
        if not self._plan_completed_used and self._executed_rounds >= len(steps):
            return False
        if step + 1 >= getattr(self, "_budget", self.max_steps):
            return False
        return True

    def _active_tools(self) -> List[Dict[str, Any]]:
        """过滤掉因连续失败被禁用的工具。"""
        if not self._disabled_tools:
            return self.tools
        return [
            t for t in self.tools
            if (t.get("function") or {}).get("name") not in self._disabled_tools
        ]

    def _plan_block(self) -> str:
        """当前计划的回灌文本：只在本次模型调用注入，不写入历史。"""
        if not self._plan:
            if self.require_plan:
                return ("（系统提示：这是复杂任务，必须先调用 update_plan 制定分步计划，"
                        "再调用其他工具执行；完成一步后可用 completed 标记已完成步骤。）")
            return ""
        steps = self._plan.get("steps") or []
        if not steps:
            return ""
        lines = []
        for i, s in enumerate(steps, 1):
            mark = "✅" if i in self._plan_completed else "○"
            lines.append(f"{mark} {i}. {s}")
        return ("（系统提示：当前执行计划如下，请按计划推进，已完成的步骤不要重复执行；"
                "每完成一步请再次调用 update_plan 并用 completed 标记已完成步骤的序号，"
                "如需调整计划也可再次调用 update_plan）\n" + "\n".join(lines))

    def _fit_observation(self, text: str) -> str:
        """控制回灌观察的体积：单条超限截断，累计超预算后压缩为头尾片段。"""
        text = text or ""
        if len(text) > OBS_SINGLE_LIMIT:
            head = OBS_SINGLE_LIMIT * 3 // 4
            tail = OBS_SINGLE_LIMIT - head
            text = text[:head] + "\n…（中间内容已省略）…\n" + text[-tail:]
        if self._obs_chars + len(text) > OBS_TOTAL_LIMIT:
            text = text[:1200] + "\n…（累计观察已超预算，仅保留关键片段）…\n" + text[-400:]
        self._obs_chars += len(text)
        return text

    @staticmethod
    def _safe_tool_arguments(raw: Any) -> str:
        """把工具参数规整为合法 JSON 字符串。

        模型偶尔会输出被截断/残缺的参数（如缺少结尾括号），若原样写入
        assistant.tool_calls 历史，下一轮回灌会让上游直接 400
        （Expecting ',' delimiter），整个任务中断。不合法时降级为 {}，
        由执行侧参数校验把"缺参数"回灌给模型，让它重新生成。
        """
        if isinstance(raw, dict):
            try:
                return json.dumps(raw, ensure_ascii=False)
            except Exception:
                return "{}"
        s = str(raw or "").strip()
        if not s:
            return "{}"
        try:
            json.loads(s)
            return s
        except Exception:
            return "{}"

    @staticmethod
    def _call_key(name: str, args: Dict[str, Any]) -> str:
        """工具调用签名：用于识别完全相同参数导致的重复动作。"""
        try:
            return f"{name}:{json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)}"
        except Exception:
            return f"{name}:{args}"

    def _final_summary(self, working: List[Dict[str, Any]]):
        """不带工具的收尾总结：要求模型基于已有观察给出结论，避免半成品输出。"""
        prompt = ("（系统提示：本轮任务现在必须结束，不要再调用任何工具。"
                  "请基于以上已有结果直接给出最终回答：已完成什么、未完成什么、原因及建议。）")
        messages = list(working) + [{"role": "user", "content": prompt}]
        try:
            for chunk in self.adapter.chat_stream(messages):
                if not isinstance(chunk, str) or not chunk:
                    continue
                s = chunk.lstrip()
                if s.startswith('{"__stats__') or s.startswith('{"__think__'):
                    continue
                yield {"type": "content", "content": chunk}
        except Exception as e:
            yield {"type": "content", "content": f"\n\n⚠️ 收尾总结失败：{str(e)[:200]}\n"}

    @staticmethod
    def _needs_confirm(spec, args: Dict[str, Any]) -> bool:
        """是否需要用户确认：只有高风险工具才确认，中低风险直接执行。

        MCP 工具按工具名动态判定（删除/写入/发送等破坏性动作 → 高风险），
        查询、读取类直接执行；脚本执行(run_python_script)属中风险，直接执行。
        """
        risk = spec.risk
        if spec.name == "call_mcp_tool":
            from lobster_mu.agent.tool_registry import classify_mcp_tool_risk
            risk = classify_mcp_tool_risk(str((args or {}).get("tool", "")))
        return risk == "high"

    @staticmethod
    def _format_confirm_summary(tool_name: str, args_raw: str) -> str:
        """把工具参数格式化为可读的确认摘要文本。

        按工具类型提取关键参数，避免直接展示原始 JSON。
        """
        # 解析参数
        try:
            args = json.loads(args_raw) if isinstance(args_raw, str) else (args_raw or {})
        except (json.JSONDecodeError, TypeError):
            args = {}

        lines = []
        if tool_name == "run_python_script":
            task = args.get("task", "")
            code = args.get("code", "")
            if task:
                lines.append(f"任务：{task}")
            if code:
                lines.append(f"代码：{code[:200]}{'…' if len(code) > 200 else ''}")
        elif tool_name == "call_mcp_tool":
            server = args.get("server", "")
            mcp_tool = args.get("tool", "")
            mcp_args = args.get("arguments", {})
            if server:
                lines.append(f"MCP 服务：{server}")
            if mcp_tool:
                lines.append(f"工具：{mcp_tool}")
            if mcp_args:
                try:
                    arg_str = json.dumps(mcp_args, ensure_ascii=False, indent=2)
                except (TypeError, ValueError):
                    arg_str = str(mcp_args)
                lines.append(f"参数：{arg_str[:300]}{'…' if len(arg_str) > 300 else ''}")
        elif tool_name == "run_skill":
            skill_id = args.get("skill_id", "")
            params = args.get("params", {})
            if skill_id:
                lines.append(f"技能 ID：{skill_id}")
            if params:
                try:
                    param_str = json.dumps(params, ensure_ascii=False, indent=2)
                except (TypeError, ValueError):
                    param_str = str(params)
                lines.append(f"参数：{param_str[:300]}{'…' if len(param_str) > 300 else ''}")
        else:
            # 通用回退：展示所有参数
            if args:
                try:
                    arg_str = json.dumps(args, ensure_ascii=False, indent=2)
                except (TypeError, ValueError):
                    arg_str = str(args)
                lines.append(f"参数：{arg_str[:400]}{'…' if len(arg_str) > 400 else ''}")
            else:
                lines.append("（无参数）")

        return "\n".join(lines) if lines else "（无参数）"

    # ---------------- 目标驱动 / 续期 / 熔断 ----------------

    def _hitl_confirm(self, summary: str, meta: Dict[str, Any], timeout: float = 1800.0):
        """通用人工确认：yield confirm 事件并阻塞等待回调，return 用户是否同意。

        复用前端已有的确认弹窗与 POST /chat/confirm 回调，无需新增交互通道。
        """
        from lobster_mu.agent.hitl import confirm_manager
        rid = confirm_manager.request()
        try:
            yield {
                "type": "confirm",
                "request_id": rid,
                "summary": summary,
                "meta": meta,
            }
            approved = confirm_manager.wait(rid, timeout=timeout)
        finally:
            confirm_manager.resolve(rid, False)
        return approved

    def _verify_applicable(self) -> bool:
        """验收规则是否适用于本次任务。

        - 未配置 when：始终适用（向后兼容）
        - when.intent：本次意图工具在列表中即适用
        - when.keywords：用户原话包含任一关键词即适用
        都不命中 → 本次任务不做验收（视为不适用，不阻断结束）。
        """
        when = self._verify_when
        if not when:
            return True
        intents = [str(x) for x in (when.get("intent") or []) if x]
        if self.intent_tool and self.intent_tool in intents:
            return True
        msg = self.task_message or ""
        for kw in (when.get("keywords") or []):
            if kw and str(kw) in msg:
                return True
        return False

    def _check_verify(self) -> bool:
        """按确定性规则判定任务是否真的达成目标，而不是由模型"感觉"完成。

        规则来源（self.verify_spec，全部可选）：
        - when: 适用条件 {intent: [...], keywords: [...]}，不命中则本条规则不生效
        - files: 产物文件名列表，必须存在于用户产物目录
        - tools: 工具名列表，必须成功执行过
        - text_contains: 关键词列表，必须出现在本轮关键观察里

        无规则或规则不适用时返回 True（不阻断）；有规则且未通过返回 False。
        """
        spec = self.verify_spec
        if not spec:
            self._verify_ok = None
            self._verify_detail = ""
            return False

        if not self._verify_applicable():
            self._verify_ok = None
            self._verify_detail = ""
            return True

        missing: List[str] = []

        for fname in spec.get("files") or []:
            try:
                from lobster_mu.paths import files_dir
                base = files_dir(int(self.user_id))
                candidate = os.path.join(base, str(fname).lstrip("/\\"))
                if not os.path.isfile(candidate):
                    missing.append(f"缺少产物文件 {fname}")
            except Exception:
                pass

        for tool in spec.get("tools") or []:
            if str(tool) not in self._observed_tools_ok:
                missing.append(f"未成功执行 {tool}")

        blob = "\n".join(self._key_obs)
        for kw in spec.get("text_contains") or []:
            if str(kw) and str(kw) not in blob:
                missing.append(f"结果未包含「{kw}」")

        self._verify_ok = not missing
        self._verify_detail = "；".join(missing)
        return self._verify_ok

    def _progress_stalled(self) -> bool:
        """最近 3 轮工具签名 + 结果指纹完全一致 → 判定原地打转。"""
        if len(self._recent_rounds) < 3:
            return False
        return len(set(self._recent_rounds[-3:])) == 1

    def _budget_summary(self, step: int, budget: int) -> str:
        lines = [
            f"任务：已执行 {step} 步（本轮预算 {budget} 步），尚未检测到完成",
        ]
        if self._verify_detail:
            lines.append(f"验收：未通过 —— {self._verify_detail}")
        elif self.verify_spec:
            lines.append("验收：未通过")
        if self._plan:
            total = len(self._plan.get("steps") or [])
            done = len(self._plan_completed)
            if total:
                lines.append(f"计划：已完成 {done}/{total} 步")
        lines.append(f"继续将再追加 {self.budget_extension} 步；拒绝则立即整理当前结论")
        return "\n".join(lines)

    def run(self, messages: List[Dict[str, Any]]):
        """生成器：yield {"type":"content"|"status"|"confirm"|"plan"|"done", ...}"""
        from lobster_mu.agent.hitl import confirm_manager
        from lobster_mu.agent.trace_store import log_trace

        result = ReActResult()
        working = list(messages)
        final_text = ""
        consecutive_failures = 0
        session_id = str(self.ctx.get("session_id", ""))

        step = 0
        budget = max(1, int(self.max_steps))
        self._budget = budget
        while True:
            # 预算检查点：步数用尽只弹窗询问是否续期，绝不直接截断任务
            if step >= budget:
                _sum = self._budget_summary(step, budget)
                approved = yield from self._hitl_confirm(
                    _sum, {"kind": "budget", "risk": "low",
                           "step": step, "extension": self.budget_extension})
                if not approved:
                    yield {"type": "status", "text": "用户选择结束，正在整理已完成的结论…"}
                    break
                budget += self.budget_extension
                self.budget_extensions += 1
                self._budget = budget
                yield {"type": "status",
                       "text": f"已续期：本轮预算增至 {budget} 步，继续执行…"}

            yield {"type": "status", "text": f"第 {step + 1}/{budget} 步思考中…"}
            # 单步耗时/token 计量（P1：trace 补全）
            _step_t0 = time.time()
            _tok_before = int(self.token_stats.get("total_tokens", 0) or 0)

            # 错误恢复：连续失败 ≥2 次时注入 retry_hint
            if consecutive_failures >= 2:
                hint = ("（系统提示：前面的工具调用连续失败。请检查参数是否正确，"
                        "或换一种思路/工具，必要时直接用文字回答用户。）\n")
                working.append({"role": "user", "content": hint})
                consecutive_failures = 0

            # 无进展熔断：连续 3 轮工具签名与结果完全一致 → 弹窗让人介入
            if self._progress_stalled():
                self._stall_asked += 1
                _s = ("任务：检测到连续 3 轮重复同样的操作且结果没有变化（原地打转）\n"
                      f"步数：第 {step + 1} 步\n"
                      "继续将提示模型更换策略；拒绝则立即整理当前结论")
                _go = yield from self._hitl_confirm(
                    _s, {"kind": "stall", "risk": "low", "stall": self._stall_asked})
                if not _go:
                    yield {"type": "status", "text": "用户选择结束，正在整理已完成的结论…"}
                    break
                self._recent_rounds.clear()
                working.append({"role": "user", "content": (
                    "（系统提示：检测到你在重复同样的操作且结果没有变化。请换一种思路、"
                    "换用其他工具或调整参数，不要再重复刚才的调用。）")})

            # 计划回灌：仅在本次调用注入，不写入历史，避免上下文无限累积
            call_messages = working
            plan_block = self._plan_block()
            if plan_block:
                call_messages = working + [{"role": "user", "content": plan_block}]

            # 已禁用工具（连续失败）从本轮可用工具中剔除；全部禁用则直接收尾
            active_tools = self._active_tools()
            if self.tools and not active_tools:
                yield {"type": "status", "text": "可用工具均已失败禁用，正在整理结论…"}
                for ev in self._final_summary(working):
                    if ev.get("type") == "content":
                        final_text += ev.get("content", "")
                    yield ev
                result.final_text = final_text
                self._fill_result(result, step)
                yield {"type": "done", "result": result}
                return

            try:
                resp = self.adapter.chat_stream_with_tools(call_messages, active_tools, include_reasoning=True)
            except TypeError:
                # 适配器不支持 include_reasoning 参数时退回普通调用
                resp = self.adapter.chat_stream_with_tools(call_messages, active_tools)
            except Exception as e:
                yield {"type": "content", "content": f"\n⚠️ 模型调用失败：{str(e)[:200]}\n"}
                result.final_text = final_text
                self._fill_result(result, step)
                yield {"type": "done", "result": result}
                return

            # 边读边 yield content 事件，实现真正的流式输出。
            # 流结束后检查 tool_calls：有工具调用时把已发的 content 标记为 thinking（前端修正）
            content_chunks: List[str] = []
            reasoning_chunks: List[str] = []
            for chunk in resp:
                kind = chunk.get("type") if isinstance(chunk, dict) else None
                if kind == "reasoning":
                    # 思考模型的推理过程：作为 thinking 事件推给前端折叠展示
                    rc = chunk.get("content", "")
                    if rc:
                        reasoning_chunks.append(rc)
                        yield {"type": "thinking", "content": rc}
                elif kind == "content":
                    txt = chunk.get("content", "")
                    if txt and not txt.startswith("{\"__stats__\""):
                        content_chunks.append(txt)
                        yield {"type": "content", "content": txt}
                elif kind == "stats":
                    self._merge_stats(chunk.get("stats", {}))

            tool_calls = self._extract_tool_calls(resp)
            # 补全 id：assistant.tool_calls 与 role=tool 消息必须引用同一个 id
            for _i, _tc in enumerate(tool_calls):
                if not _tc.get("id"):
                    _tc["id"] = f"call_{self.tool_calls_count}_{_i}"
            # 中间步骤（有工具调用）：把已发的 content 修正为 thinking
            if tool_calls:
                yield {"type": "reclassify", "from": "content", "to": "thinking"}
            text_so_far = "".join(content_chunks)
            final_text += text_so_far
            # 单步耗时/token 与推理摘要一并落 trace，便于回溯模型当步决策依据
            _step_ms = int((time.time() - _step_t0) * 1000)
            _step_tokens = int(self.token_stats.get("total_tokens", 0) or 0) - _tok_before
            log_trace(self.user_id, session_id, step + 1, "assistant", content=text_so_far[:2000],
                      reasoning="".join(reasoning_chunks)[:1500],
                      duration_ms=_step_ms, tokens=_step_tokens)

            if not tool_calls:
                # 计划-执行一致性检查（仅复杂任务、仅一次）：计划还有步骤未完成且执行轮数不足时，
                # 先让模型自查是否遗漏，避免直接交付半成品；确认完成则下一轮直接终答。
                if self._should_nudge_plan(step):
                    self._plan_nudged = True
                    # 已输出的"过早结论"折叠为思考过程，避免前端出现两段终答
                    if text_so_far.strip():
                        yield {"type": "reclassify", "from": "content", "to": "thinking"}
                    yield {"type": "status", "text": "正在核对计划完成情况…"}
                    working.append({"role": "user", "content": (
                        "（系统提示：你制定的计划中仍有步骤未标记完成。若确实都已完成，请直接给出最终回答；"
                        "若还有未完成步骤，请继续执行，或在 update_plan 的 completed 中标记已完成步骤序号。）")})
                    continue

                # 验收闸门：有确定性规则且未通过时，不接受"模型自称完成"，
                # 让它继续执行（最多纠正 2 次，避免无谓循环）。
                if self.verify_spec and self._verify_nudges < 2 and not self._check_verify():
                    self._verify_nudges += 1
                    if text_so_far.strip():
                        yield {"type": "reclassify", "from": "content", "to": "thinking"}
                    yield {"type": "status", "text": f"验收未通过：{self._verify_detail}，继续执行…"}
                    working.append({"role": "user", "content": (
                        f"（系统验收未通过：{self._verify_detail}。请继续完成任务，"
                        "完成后再给出最终回答。）")})
                    continue

                result.final_text = final_text
                self._fill_result(result, step + 1)
                yield {"type": "done", "result": result}
                return

            working.append({
                "role": "assistant",
                "content": text_so_far or None,
                # 回灌给模型时必须使用 OpenAI 标准结构：function 为嵌套对象
                "tool_calls": [
                    {
                        "id": tc.get("id"),
                        "type": "function",
                        "function": {
                            "name": tc.get("name", ""),
                            "arguments": self._safe_tool_arguments(tc.get("arguments")),
                        },
                    }
                    for tc in tool_calls
                ],
            })

            # HITL：只有高风险工具才发确认事件并等待用户回调；
            # 脚本执行、技能等中低风险工具直接执行，不打断流程。
            for tc in tool_calls:
                spec = self.registry.get(tc.get("name", ""))
                if not spec:
                    continue
                try:
                    _args = json.loads(tc.get("arguments") or "{}")
                except Exception:
                    _args = {}
                if self._needs_confirm(spec, _args):
                    rid = confirm_manager.request()
                    try:
                        args_raw = tc.get("arguments", "{}")
                        summary = self._format_confirm_summary(spec.name, args_raw)
                        yield {
                            "type": "confirm",
                            "request_id": rid,
                            "summary": summary,
                            "meta": {"tool": spec.name, "risk": "high", "hitl": spec.hitl_required},
                        }
                        approved = confirm_manager.wait(rid, timeout=300)
                    finally:
                        confirm_manager.resolve(rid, False)
                    tc["_approved"] = approved

            # 执行工具前：把积压的状态文本（如"执行工具 X…"）推给前端
            yield from self._flush_status()
            # 流式执行工具：执行期间持续转发过程事件（脚本生成/沙箱执行进度等）
            for _ev in self._execute_tool_calls_stream(tool_calls):
                yield _ev
                yield from self._flush_status()
            observations = self._last_tool_results
            # 工具执行完毕后再 flush 一次，确保状态全部送出
            yield from self._flush_status()

            step_all_failed = True
            fatal_tool = ""
            round_effective = False
            for tc, obs in zip(tool_calls, observations):
                name = tc.get("name", "")
                args = tc.get("arguments", "")
                ok = bool(getattr(obs, "success", True))
                obs_text = obs.to_observation() if hasattr(obs, "to_observation") else str(obs)
                # 工具参数完整落 trace（含脚本代码等），便于事后复盘模型实际下发的参数
                log_trace(self.user_id, session_id, step + 1, "tool", tool_name=name,
                          arguments=args if isinstance(args, str) else json.dumps(args, ensure_ascii=False),
                          content=obs_text[:2000], status="ok" if ok else "fail")
                if ok:
                    step_all_failed = False
                    self._tool_fail_counts.pop(name, None)
                    self._observed_tools_ok.add(name)
                    if name != PLAN_TOOL:
                        round_effective = True
                    # 关键观察摘要：本轮成功后留存，任务结束写入短期记忆
                    if name != PLAN_TOOL and len(self._key_obs) < 3:
                        brief = " ".join(obs_text.split())[:300]
                        if brief:
                            self._key_obs.append(f"[{name}] {brief}")
                    # 高风险工具被实际执行 → 标记供结果自检判断
                    spec = self.registry.get(name)
                    if spec is not None:
                        try:
                            _a = json.loads(args) if isinstance(args, str) else (args or {})
                        except Exception:
                            _a = {}
                        if self._needs_confirm(spec, _a):
                            self._high_risk_used = True
                else:
                    cnt = self._tool_fail_counts.get(name, 0) + 1
                    self._tool_fail_counts[name] = cnt
                    if cnt >= TOOL_FAIL_FATAL:
                        fatal_tool = name
                    elif cnt >= TOOL_FAIL_DISABLE and name not in self._disabled_tools:
                        self._disabled_tools.add(name)
                        yield {"type": "status", "text": f"工具 {name} 连续失败，后续步骤不再使用"}
                # update_plan 工具：保存计划并回灌给后续步骤，同时推前端步骤条
                if name == PLAN_TOOL and ok:
                    try:
                        a = json.loads(args) if isinstance(args, str) else (args or {})
                        steps = a.get("steps", []) or []
                        self._plan = {"title": a.get("title", "执行计划"), "steps": steps}
                        # completed 只在模型显式提供时覆盖，避免只更新步骤时清空已完成进度
                        if "completed" in a:
                            self._plan_completed_used = True
                            parsed_done = set()
                            for x in (a.get("completed") or []):
                                try:
                                    parsed_done.add(int(x))
                                except (TypeError, ValueError):
                                    pass
                            self._plan_completed = parsed_done
                        yield {"type": "plan", "title": self._plan["title"], "steps": steps}
                    except Exception:
                        pass
                working.append({
                    "role": "tool",
                    "tool_call_id": tc.get("id") or f"{name}-{self.tool_calls_count}",
                    "content": self._fit_observation(obs_text),
                })
            if round_effective:
                self._executed_rounds += 1

            # 失败升级：同一工具连续失败达阈值 → 弹窗让人决定，而不是直接终止任务
            if fatal_tool:
                _s = (f"工具：{fatal_tool} 已连续失败 {TOOL_FAIL_FATAL} 次\n"
                      f"步数：第 {step + 1} 步\n"
                      "继续将重置该工具失败计数并重新尝试（可换参数/换思路）；拒绝则立即整理当前结论")
                _go = yield from self._hitl_confirm(
                    _s, {"kind": "tool_fail", "risk": "low", "tool": fatal_tool})
                if not _go:
                    yield {"type": "status", "text": "用户选择结束，正在整理已完成的结论…"}
                    for ev in self._final_summary(working):
                        if ev.get("type") == "content":
                            final_text += ev.get("content", "")
                        yield ev
                    result.final_text = final_text
                    self._fill_result(result, step + 1)
                    yield {"type": "done", "result": result}
                    return
                # 用户同意继续：清零失败计数并解除禁用
                self._tool_fail_counts[fatal_tool] = 0
                self._disabled_tools.discard(fatal_tool)
                working.append({"role": "user", "content": (
                    f"（系统提示：用户已允许继续，但工具 {fatal_tool} 已连续失败多次。"
                    "请检查参数或换用其他工具，不要重复同样的调用。）")})

            consecutive_failures = consecutive_failures + 1 if step_all_failed and observations else 0

            # 记录本轮指纹（工具签名 + 结果指纹），供无进展熔断判定
            _sig = tuple(sorted(
                f"{tc.get('name','')}:{hash(str(tc.get('arguments','')))}"
                for tc in tool_calls))
            _res = tuple(hash(
                (getattr(o, "to_observation", lambda: str(o))() or "")[:500]
            ) for o in observations)
            self._recent_rounds.append((_sig, _res))
            if len(self._recent_rounds) > 6:
                self._recent_rounds.pop(0)

            step += 1

        # 预算被用户拒绝 / 熔断叫停：整理结论
        yield {"type": "status", "text": "正在整理已完成的结论…"}
        for ev in self._final_summary(working):
            if ev.get("type") == "content":
                final_text += ev.get("content", "")
            yield ev
        # 只有"配了验收规则但未通过"才提示不完整；无规则时属于用户主动结束
        _incomplete = bool(self.verify_spec) and not self._check_verify()
        result.final_text = final_text + (
            "\n\n⚠️ 任务在未通过验收的情况下结束，结果可能不完整。" if _incomplete else "")
        result.truncated = _incomplete
        self._fill_result(result, step)
        yield {"type": "done", "result": result}

    def _drain_progress(self):
        """取空进度事件队列（工作线程由工具执行器写入）。"""
        evs = []
        while True:
            try:
                evs.append(self._progress_queue.get_nowait())
            except queue.Empty:
                break
        return evs

    def _execute_tool_calls_stream(self, tool_calls: List[Dict[str, Any]]):
        """生成器：执行一批工具调用（low 并行，medium/high 串行），执行期间
        持续 yield tool_progress / status 事件，结果写入 self._last_tool_results。

        这样"模型编写脚本 → 沙箱执行 → 输出"的整个过程能实时显示在前端，
        而不是等工具全部跑完才一次性返回。
        """
        self._last_tool_results = []
        if not tool_calls:
            return

        from lobster_mu.agent.tool_registry import ToolOutcome, validate_args

        results: List[Any] = [None] * len(tool_calls)
        parsed: List[Dict[str, Any]] = []
        for tc in tool_calls:
            raw = tc.get("arguments", "{}")
            try:
                args = json.loads(raw) if isinstance(raw, str) else (raw or {})
            except Exception:
                args = {}
            parsed.append({"name": tc.get("name", ""), "args": args})

        # HITL：仅高风险工具已在 run() 中询问用户，读取 tc["_approved"]
        for i, p in enumerate(parsed):
            spec = self.registry.get(p["name"])
            if not spec:
                results[i] = ToolOutcome(False, error=f"未知工具：{p['name']}")
                continue
            # 已因连续失败被禁用的工具：不再真正执行，避免反复烧步数
            if p["name"] in self._disabled_tools:
                results[i] = ToolOutcome(
                    False, error=f"工具 {p['name']} 已因连续失败被禁用，请改用其他工具或直接回答")
                continue
            # 强制规划：复杂任务在首次制定计划前只允许调用 update_plan
            if self.require_plan and self._plan is None and p["name"] != PLAN_TOOL:
                results[i] = ToolOutcome(
                    False,
                    error=f"这是复杂任务，请先调用 {PLAN_TOOL} 制定分步计划，再执行其他工具")
                continue
            # 参数 schema 校验：失败不执行，把错误回灌让模型修正参数后重试
            _verr = validate_args(spec, p["args"])
            if _verr:
                results[i] = ToolOutcome(
                    False, error=f"参数校验未通过：{_verr}。请修正参数后重试。")
                continue
            # 重复动作检测：相同工具 + 相同参数且上次成功时跳过执行，避免 ReAct 死循环烧步数
            key = self._call_key(p["name"], p["args"])
            if self._call_counts.get(key):
                results[i] = ToolOutcome(
                    True,
                    output=(f"⚠️ 该工具（{p['name']}）已用完全相同的参数成功执行过，"
                            "本次重复调用已跳过。请基于上一步的观察继续，或改用其他方法。"),
                )
                continue
            if self._needs_confirm(spec, p["args"]):
                if not tool_calls[i].get("_approved", False):
                    results[i] = ToolOutcome(True, output=f"用户未确认执行工具 {p['name']}，已跳过")

        # 分组：low 且未确认跳过的 → 并行；其余 → 串行
        low_indices = [
            i for i, p in enumerate(parsed)
            if results[i] is None and self.registry[p["name"]].risk == "low"
        ]
        serial_indices = [
            i for i, p in enumerate(parsed)
            if results[i] is None and self.registry[p["name"]].risk != "low"
        ]

        # 并行执行 low 风险（受每用户 2 并发限制），轮询期间转发过程事件
        user_sem = self._user_tool_sem(self.user_id)
        futures = {}
        for i in low_indices:
            spec = self.registry[parsed[i]["name"]]
            if not user_sem.acquire(timeout=5):
                results[i] = ToolOutcome(True, output=f"工具 {spec.name} 资源繁忙，已跳过，请稍后重试")
                continue
            self.tool_calls_count += 1
            self.on_status(f"执行工具 {spec.name}…")
            fut = self._executor.submit(self._safe_exec, spec, parsed[i]["args"], user_sem)
            futures[fut] = i

        t0 = time.time()
        last_hb = t0
        while futures:
            done, _ = wait(list(futures), timeout=0.4)
            for ev in self._drain_progress():
                yield {"type": "tool_progress", **ev}
            for f in done:
                results[futures.pop(f)] = f.result()
            now = time.time()
            if futures and now - last_hb >= 5:
                last_hb = now
                names = "、".join(sorted({parsed[i]["name"] for i in futures.values()}))
                yield {"type": "status", "text": f"执行工具 {names} 中… {int(now - t0)}s"}

        # 串行执行 medium/high 风险：提交到线程池后轮询，保证过程事件实时流出
        for i in serial_indices:
            spec = self.registry[parsed[i]["name"]]
            self.tool_calls_count += 1
            self.on_status(f"执行工具 {spec.name}…")
            fut = self._executor.submit(self._safe_exec, spec, parsed[i]["args"], None)
            t0 = time.time()
            last_hb = t0
            while True:
                try:
                    results[i] = fut.result(timeout=0.4)
                    break
                except FutureTimeout:
                    for ev in self._drain_progress():
                        yield {"type": "tool_progress", **ev}
                    now = time.time()
                    if now - last_hb >= 5:
                        last_hb = now
                        yield {"type": "status", "text": f"执行工具 {spec.name} 中… {int(now - t0)}s"}
            for ev in self._drain_progress():
                yield {"type": "tool_progress", **ev}

        # 收尾清空队列，避免遗漏尾部事件
        for ev in self._drain_progress():
            yield {"type": "tool_progress", **ev}

        self._last_tool_results = [r if r is not None else "" for r in results]

        # 只记录成功执行过的调用签名：失败结果允许模型用相同参数重试一次
        for i, p in enumerate(parsed):
            if getattr(results[i], "success", False):
                key = self._call_key(p["name"], p["args"])
                self._call_counts[key] = self._call_counts.get(key, 0) + 1

    def _safe_exec(self, spec, args: Dict[str, Any], user_sem):
        from lobster_mu.agent.tool_registry import (
            ToolOutcome, set_progress_emitter, clear_progress_emitter,
        )
        set_progress_emitter(self._progress_queue.put)
        try:
            out = spec.executor(self.user_id, args)
            if isinstance(out, ToolOutcome):
                return out
            # 兼容旧执行器：字符串结果按前缀/异常字样判断成败
            text = str(out)
            failed = text.startswith(("失败", "错误", "❌")) or "执行异常" in text[:40]
            if failed:
                return ToolOutcome(False, error=text)
            return ToolOutcome(True, output=text)
        except Exception as e:
            return ToolOutcome(False, error=f"工具 {spec.name} 执行异常：{str(e)[:300]}")
        finally:
            clear_progress_emitter()
            if user_sem is not None:
                try:
                    user_sem.release()
                except Exception:
                    pass

    @staticmethod
    def _extract_tool_calls(resp) -> List[Dict[str, Any]]:
        """从 adapter 的流式响应中提取 tool_calls 列表。"""
        # adapter 应在响应结束时提供 tool_calls 聚合；若为可迭代且有 .tool_calls 属性
        tc = getattr(resp, "tool_calls", None)
        if tc:
            return tc
        # 否则从 chunks 中扫描（兼容某些实现把 tool_call 作为 chunk 发出）
        out: List[Dict[str, Any]] = []
        for c in resp._chunks if hasattr(resp, "_chunks") else []:
            if isinstance(c, dict) and c.get("type") in ("tool_call", "tool_calls"):
                out.extend(c.get("tool_calls", []))
        return out

    def _merge_stats(self, stats: Dict[str, Any]):
        for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
            self.token_stats[k] = self.token_stats.get(k, 0) + int(stats.get(k, 0) or 0)
