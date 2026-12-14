# -*- coding: utf-8 -*-
"""问数工具（wenshu-toolkit 的 mul_agent 移植版），以 MCP 原生工具形式暴露。

与 octop 版的依赖替换：
  * 身份：MCP 请求 Bearer token → user_id → users.display_name/username（服务端解析，
    不经过模型、不接受模型传入的姓名字段）；解析不到真实姓名时 fail-closed。
  * 配置：mu_config 的 wenshu_text2sql_base_url / wenshu_vanna_session_id /
    wenshu_timeout / wenshu_model_spec（Dashboard 配置项，不再硬编码会话 cookie）。
  * 时间规范化 LLM：复用 chat_service.get_default_llm_adapter；失败保留原问题。

安全模型（在 octop v0.1.11 基础上加固，fail-closed）：
  * 本地确定性人名候选**始终计算**，模型拆解(parsed)的人名线索只能**追加**候选，
    不能替代本地校验——模型漏报人名不会导致放行。
  * 时间规范化后，对最终问题**无条件重跑**群体词/拼音/本地人名检查，堵住
    「LLM 规范化输出被改写引入他人姓名」的二阶注入。
  * 群体词、拼音/英文等确定性高危信号始终独立拦截，不依赖模型。
  * 授权仍依赖下游 text2sql 按问题中的姓名过滤；建议服务端再配合行级权限。
"""
from __future__ import annotations

import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

logger = logging.getLogger("wenshu.tool")
LOG_PREFIX = "[WENSHU]"

DENY_OTHERS = "仅支持查询本人数据（不允许查询他人信息）"
NO_IDENTITY = "未获取到您的登录信息，请联系技术支持"
NO_CONFIG = "问数工具未配置 text2sql 服务地址，请联系管理员"
NO_DX_03_ID = "未获取到您的员工唯一标识（dx_03_id），请通过统一门户重新登录后再查询"

# 问数技能行为契约（SKILL.md 移植版，MCP 工具描述与 ReAct 工具共用）。
# 已去掉 octop 专有内容（网关身份提示、_from_user_name 参数、$OCTOP_HOME 日志路径）。
WENSHU_TOOL_GUIDE = (
    "问数（个人信息查询）：查询当前登录用户本人的职级、员工信息、剩余/过期年假、调休、"
    "出勤工时、打卡记录、考勤、餐费余额/充值/消费、工作日志、缺卡/补卡次数等个人数据。\n"
    "使用规则：\n"
    "1) 问题属于上述范围时必须调用本工具，禁止自己编造查询结果；也不要自行拒答——"
    "是否允许由工具裁决。工具返回「仅支持查询本人数据」「未获取到您的登录信息，请联系技术支持」"
    "或同名员工消歧提示时，只原样转述该句，禁止追加分析、原因推测或再次调用。\n"
    "2) query 原样传入用户问题，不得改写；只调用一次。\n"
    "3) parsed（可选）传语义拆解 JSON 字符串：{\"raw_query\": 原话, "
    "\"mentioned_people\": [问题原文中明确出现的具体人名，没有则 []], "
    "\"time_expr\": 相对时间原词, \"metric\": 查询指标, "
    "\"group_hint\": 是否群体/他人范围查询, \"self_reference\": 是否我/本人/自己自指}。"
    "业务词与时间词（发放/金额/总和/余额/时长/至今/月份等）不是人名，不要填入；"
    "不要填推断出来的人名；严禁输出 has_permission/is_self/allowed 等权限字段。"
    "parsed 仅用于补充拦截线索，工具始终独立做本地安全校验。\n"
    "4) 身份由服务端按登录用户裁决，不要也不能传入姓名参数。\n"
    "5) 成功返回 JSON（含 query/from_user_name/data）：把 data 完整渲染为 Markdown 表格，"
    "一条都不能遗漏；时间戳字段转可读日期；结合原问题做简要分析；数据为空如实说明，不要发挥。"
    "trace_id 仅用于日志排查，不展示给用户。"
)

# ---------------------------------------------------------------------------
# 本地确定性人名识别：只认「姓氏开头的 2~3 字 + 明确姓名句式」。
# 本词表作为负例词表使用：落在这里的业务词/动词/角色词永远不会被当成人名，
# 因此词表不需要穷举（漏收录的词也不再产生误判）。
# ---------------------------------------------------------------------------
_KNOWN_NON_NAME_TERMS = [
    # 查询动词 / 请求话术
    "帮我查询一下", "帮我查一下", "请帮我查询", "请帮我查", "我想查询", "我想查一下",
    "请帮我查询一下", "帮忙查一下", "我要查一下", "我要查询",
    "查询一下", "查一下", "查询下", "查下", "查查", "看看", "看下", "看一下", "帮我查询",
    "帮我查", "帮我看一下", "请查询", "请查一下", "请查", "麻烦查询", "麻烦查", "我想查", "我要查",
    "想知道", "想查", "查询", "查", "看", "请", "帮我", "帮忙", "麻烦", "我想", "我要", "想",
    # 代词 / 助词 / 连接词
    "我们", "我的", "本人", "自己", "你的", "他的", "她的", "他们", "它们", "咱们",
    "这个", "那个", "这些", "那些", "什么", "多少", "怎么", "如何", "以及", "关于",
    "并且", "同时", "分别", "所有", "全部", "共计", "总共", "还有", "还剩",
    "一下", "的", "了", "吗", "呢", "啊", "吧", "呀", "我", "你", "他", "她",
    "和", "跟", "与", "或", "在", "是", "有", "把", "给", "对", "从", "到",
    # 时间词
    "上星期", "上礼拜", "这个星期", "本星期", "这星期", "上个月", "这个月", "本月度",
    "最近三天", "最近七天", "最近三个月", "最近半年", "最近一年", "前天", "昨天",
    "今日", "今天", "明日", "明天", "后天", "前年", "去年", "今年", "明年",
    "上周", "本周", "这周", "上月", "本月", "全年", "年度", "季度", "半年",
    "三个月", "七天", "三天", "最近", "当前", "现在", "期间", "以来", "之前",
    "之后", "以内", "天数", "日期", "时间", "每年", "每月", "每周",
    "年", "月", "日", "号", "周", "天",
    # 业务词 / 数据词 / 量词
    "员工信息", "员工", "职级", "过期年假", "剩余年假", "年假", "调休", "出勤天数", "出勤情况",
    "出勤", "工作时长", "工时", "打卡记录", "打卡情况", "打卡", "考勤记录",
    "考勤信息", "考勤", "餐费余额", "餐费消费", "餐费充值", "用餐消费", "用餐",
    "餐费", "工作日志", "日志", "用餐信息", "用餐记录",
    "缺卡", "补卡", "余额", "充值", "消费", "记录", "明细", "详情", "统计",
    "汇总", "列表", "报告", "情况", "信息", "数据", "剩余", "请假", "加班",
    "薪资", "工资", "绩效", "小时", "次数", "次", "元", "块", "笔", "条", "个",
    "人", "是多少", "有多少", "多少天", "几次",
    # 统计/聚合口径词
    "总和", "总计", "总数", "总量", "求和", "之和", "累计", "合计", "共计",
    "平均", "均值", "最多", "最少", "最高", "最低", "最大", "最小",
    "异常", "占比", "比例", "同比", "环比", "总", "时长",
    # HR / 考勤字段词
    "节假日", "节假", "正常", "上班", "下班", "入职", "离职", "部门", "岗位",
    "邮箱", "电话", "手机", "工号", "姓名", "性别", "年龄", "工龄", "学历", "职称",
    "本季度", "上季度", "下季度", "上半年", "下半年", "本年度", "上年度",
    "本自然年", "上半月", "下半月", "出勤率", "连续", "率",
    # 时间范围/跨度词
    "本年至今", "年度至今", "年初至今", "本年度至今", "迄今为止", "今年以来",
    "到目前为止", "截止目前", "截至现在", "截至今日", "至今",
    "近期", "这段时间", "这段期间", "这几个月", "最近几个月", "近几个月",
    "上年同期", "去年同期", "同期", "年初", "年末", "月底", "月末", "季度初",
    "本年", "当年", "历年", "近一周", "近两周", "近一个月", "近一年", "近三天",
    "截至", "为止", "到现在", "到今天", "从年初",
    # 月份/年份等时间单位
    "月份", "年份", "日份", "周份",
    # 薪酬/财务字段词
    "发放", "金额", "实发", "应发", "税前", "税后", "工资条", "薪酬",
    # 项目/任务类业务字段词：未收录时「项目」「参与」「负责」会被残留拆块，
    # 当成他人姓名误拒（如「我参与的项目有哪些」被拒成「不允许查询他人信息」）
    "参与项目", "所属项目", "所在项目", "项目名称", "项目信息", "项目列表",
    "项目成员", "项目进度", "项目角色", "项目阶段", "项目", "任务", "工作项",
    "事项", "工单", "需求", "迭代", "里程碑",
    "参与", "参加", "负责", "主持", "跟进", "协作", "配合",
    # 通用动作动词：未收录时「发起」「提交」等两字动词会被当成人名，
    # 如「我本月发起了多少笔任务？」被拒成「不允许查询他人信息」
    "发起", "提交", "申请", "创建", "新增", "录入", "上报", "填报",
    "处理", "办理", "审批", "审核", "完成", "关闭", "撤销", "撤回",
    "指派", "分配", "转办", "承办", "协办", "跟踪", "催办", "安排", "计划",
    "发起人", "提交人", "处理人", "审批人", "经办人", "负责人",
    "列出", "显示", "展示",
    # 疑问/范围词
    "哪些", "哪个", "哪几个", "哪一些",
    # 统计口径/消费场景补充词（「笔数」「总额」等残留单字曾被判为他人姓名）
    "笔数", "频次", "频数", "总额", "费用", "支出", "开支", "花费", "花销",
    "趋势", "变化", "各月", "各周", "各年", "按月", "按周", "按年",
    "逐月", "逐周", "逐年", "食堂", "餐厅",
    "还有多少钱", "有多少钱", "多少钱", "几块钱", "多少块", "多少元",
]

_GROUP_QUERY_WORDS = (
    "所有人", "全部人", "全体员工", "全部员工", "所有员工", "每个员工", "每位员工",
    "员工们", "所有同事", "全部同事", "其他同事", "其它同事", "别的同事", "其他人",
    "其它人", "别人", "他人", "大家", "大伙", "任何人", "全体", "全员", "各位",
    "全公司", "各部门", "所有部门", "全部部门", "咱们", "我们", "员工", "同事",
    "领导", "团队成员", "全体成员", "各位同事", "师傅", "老板", "主管", "经理",
)

# 常见姓氏：人名候选必须以此开头（即使业务词漏收录，也不会被误当人名）。
_COMMON_SURNAMES = set(
    "王李张刘陈杨黄赵吴周徐孙马朱胡郭何高林罗郑梁谢宋唐许韩冯邓曹彭曾肖田董袁潘蒋蔡余杜"
    "叶程苏魏吕丁任沈姚卢姜崔钟谭陆汪范金石廖贾夏韦付方白邹孟熊秦邱侯江尹薛闫段雷龙史"
    "陶黎贺顾毛郝龚邵万钱严覃武戴莫孔向汤"
)

_LATIN_ALLOW = {"id", "oa", "hr", "app", "api", "vip"}

_TIME_PROMPT = """你是中文时间规范化助手。只输出一个 JSON 对象，不要任何解释、不要 markdown 代码块。

任务：把「用户输入」中的相对时间词按「当前时间」换算为具体日期或年月（上周/本周/
上个月/今年/最近三个月/去年/本月等），其余内容**原样保留**，包括其中的人名，
不要删除、不要改写任何人名。上周=上一个自然周（周一到周日），本周=本自然周。

当前时间：{now}

输出格式：{{"normalized_query": "查询任贺康2026年11月的打卡记录"}}

用户输入：{query}
"""


def _short(value: Any, limit: int = 300) -> str:
    text = str(value if value is not None else "").replace("\n", " ").replace("\r", " ").strip()
    return text if len(text) <= limit else text[:limit] + "…"


def _log(component: str, event: str, trace: str, **fields: Any) -> None:
    extra = " ".join(f"{k}={_short(v)}" for k, v in fields.items())
    logger.info("%s component=%s event=%s trace=%s %s", LOG_PREFIX, component, event, trace or "-", extra)


def _cfg(key: str, default: str = "") -> str:
    from lobster_mu.db import get_config
    val = get_config(f"wenshu_{key}", None)
    return str(val).strip() if val is not None else default


def _identity_by_dx_03_id(dx_03_id: str) -> tuple[str, int]:
    """按员工唯一标识 dx_03_id 反查姓名与同名账号数。

    与平台交互的员工身份一律用 dx_03_id 表示（即下游员工表唯一键 /
    getUserInfoViaToken 的 userid），不接收本地自增 user_id。
    """
    try:
        from lobster_mu import user_store
        row = user_store.get_by_dx_03_id(dx_03_id)
        if not row:
            return "", 0
        name = str(row["display_name"] or row["username"] or "").strip()
        same_name = user_store.count_display_name(name) if name else 0
        return name, same_name
    except Exception as exc:  # noqa: BLE001
        _log("tool", "identity_source", "-", source="user_store_error", reason=type(exc).__name__)
        return "", 0


def dx_03_id_of(local_user_id: int) -> str:
    """MCP 入口边界：把鉴权得到的本地 user_id 换成员工唯一标识 dx_03_id。

    这是唯一接触本地 id 的位置；转换结果为空表示账号未经统一门户登录、无平台身份，
    问数应直接拒绝，绝不回退使用本地 id。
    """
    try:
        from lobster_mu import user_store
        row = user_store.get_by_id(int(local_user_id))
        return str(row["dx_03_id"] or "").strip() if row else ""
    except Exception:  # noqa: BLE001
        return ""


def _http_json(url: str, *, method: str = "GET", data: bytes | None = None,
               headers: dict[str, str] | None = None, timeout: int = 60) -> tuple[int, str]:
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")
    except Exception as exc:  # noqa: BLE001
        return 0, str(exc)


def _detect_group_query(query: str) -> str:
    """群体/范围查询必然涉及他人数据；归一化只留汉字，堵分隔符绕过。

    「员工信息」是本人档案字段（工具明确支持查询），先把该整体词挖掉，
    避免其中的「员工」二字触发群体误判；「全体员工信息」仍会命中「全体」。
    同名消歧主体「员工ID为xxx的姓名」在只留汉字后变成「员工为」，同样先挖掉，
    否则会被「员工」群体词误拒；「所有员工/全体员工」等仍正常拦截。
    """
    norm = (re.sub(r"[^\u4e00-\u9fa5]", "", str(query or ""))
            .replace("员工信息", "").replace("员工为", ""))
    for word in _GROUP_QUERY_WORDS:
        if word in norm:
            return word
    return ""


def _detect_latin_name(query: str) -> str:
    """2 个及以上连续英文字母视为疑似英文人名/拼音，直接拒绝（白名单极窄）。"""
    for token in re.findall(r"[A-Za-z]+", str(query or "")):
        if len(token) >= 2 and token.lower() not in _LATIN_ALLOW:
            return token
    return ""


# 高置信他人姓名句式（A 方案）：只认「姓氏开头的 2~3 字 + 明确姓名语境」。
# 旧实现「挖掉业务词后残留汉字即人名」依赖词表穷举，任何未收录的业务词/动词
# （发起、项目、笔数…）都会被当成人名误拒，词表永远补不完。改为只认明确句式后，
# 业务词不再产生候选，误拒从根上消失；漏判由 D 方案的 dx_03_id 强制主体兜底。
_NAME_BIZ_TAIL = (
    "打卡记录|打卡情况|打卡|考勤记录|考勤信息|考勤|年假|调休|工时|出勤|餐费|余额|充值|"
    "消费|工资|薪资|奖金|报销|请假|加班|项目|任务|员工信息|职级|日志|记录|信息|数据|"
    "明细|情况|统计|汇总|列表|报告"
)
_NAME_VERBS = (
    "帮我查询一下|帮我查一下|查询一下|查一下|查询下|查下|查询|查查|查|看一下|看下|看看|"
    "统计一下|统计|列出|显示|展示"
)
_OTHER_NAME_RES = (
    # 「查一下李四的考勤」「统计王亚雯的项目」
    re.compile(rf"(?P<name>[\u4e00-\u9fa5]{{2,3}})的(?:{_NAME_BIZ_TAIL})"),
    # 「查一下李四」「看下张三本月打卡」
    re.compile(rf"(?:{_NAME_VERBS})(?P<name>[\u4e00-\u9fa5]{{2,3}})"
               rf"(?=的|$|[\s，,。；;、!?！？]|\d|(?:本月|上月|下月|今年|去年|明年|本周|上周|"
               rf"这周|今天|昨天|明天|当月|当期|最近|截至))"),
    # 「王亚雯本月打卡多少天」：姓名 + 时间词 + 业务词（没有查询动词、也没有「的」）
    re.compile(rf"(?P<name>[\u4e00-\u9fa5]{{2,3}})(?=(?:本月|上月|下月|今年|去年|明年|本周|上周|"
               rf"这周|今天|昨天|明天|当月|最近)(?:{_NAME_BIZ_TAIL}))"),
)
_NON_NAME_TERM_SET = set(_KNOWN_NON_NAME_TERMS)

# 人名里几乎不会出现的虚词/方位/量词字：用于压制「余下」「这个」这类被句式误抓的词。
_NON_NAME_CHARS = set("下上些个们的地得着过吗呢吧啊呀么怎哪这那还又再只没不都很太更最里外前后中间")


def _looks_like_name(token: str) -> bool:
    """高置信人名：2~3 个汉字、首字是常见姓氏、不含虚词、不是已收录的业务/动词词。"""
    text = re.sub(r"[^\u4e00-\u9fa5]", "", str(token or ""))
    if not 2 <= len(text) <= 3 or text[0] not in _COMMON_SURNAMES or text in _NON_NAME_TERM_SET:
        return False
    if any(ch in _NON_NAME_CHARS for ch in text):
        return False
    return not any(len(term) >= 2 and term != text and term in text
                   for term in _KNOWN_NON_NAME_TERMS)


def _extract_name_candidates(query: str, self_name: str) -> list[str]:
    """本地确定性人名候选：只从高置信句式里取「姓氏开头」的名字。

    句式一「姓名的 + 业务词」（李四的考勤）；句式二「查询动词 + 姓名 + 边界」。
    业务词、统计词、动作动词不再产生候选，不再依赖词表穷举。
    先挖掉本人姓名：数字被归一化去掉后「罗俊11月」会粘成「罗俊月」，不挖会误判成他人。
    """
    text = re.sub(r"[^\u4e00-\u9fa5]", "", str(query or ""))
    self_norm = re.sub(r"[^\u4e00-\u9fa5]", "", str(self_name or ""))
    if self_norm:
        text = text.replace(self_norm, " ")
    found: list[str] = []
    for pattern in _OTHER_NAME_RES:
        for match in pattern.finditer(text):
            name = match.group("name")
            if _looks_like_name(name):
                found.append(name)
    return list(dict.fromkeys(found))


_PERSON_KEY_RE = re.compile(r"[^0-9a-z\u4e00-\u9fa5]")
_SELF_MASK = "█"


def _person_key(text: str) -> str:
    """姓名比对归一化：去掉间隔号「·」、空格与标点，保留汉字/数字/字母并转小写。

    少数民族姓名常见「帕提古丽·艾海提」「买买提·艾力」，去间隔号后才能整串比对。
    """
    return _PERSON_KEY_RE.sub("", str(text or "").lower())


def _hit_outside(text: str, masked: str, needle: str) -> bool:
    """needle 是否在 text 中出现过，且至少有一处不是被本人姓名覆盖的片段。

    解决嵌套姓名方向相反的两种情况：本人「罗俊易」问到自己是自己（不能被
    「罗俊」误判成他人），本人「罗俊」问到「罗俊易」（必须判成他人）。
    """
    start = 0
    while True:
        idx = text.find(needle, start)
        if idx < 0:
            return False
        if any(ch != _SELF_MASK for ch in masked[idx:idx + len(needle)]):
            return True
        start = idx + 1


def _registered_name_hits(query: str, self_name: str) -> list[str]:
    """已登记真实姓名整串命中即视为他人：不依赖汉姓表，也不限 2~3 字。

    路径依据是用户表 display_name，因此少数民族姓名（无姓氏、4 字以上、带间隔号）
    与复姓长名都能覆盖，而对本人问句零误伤：必须整串出现，且至少含 2 个汉字
    （纯字母/含单个汉字的测试账号名不参与，英文人名另有拼音规则拦截）。
    """
    query_key = _person_key(query)
    if not query_key:
        return []
    self_key = _person_key(self_name)
    masked = query_key.replace(self_key, _SELF_MASK * len(self_key)) if self_key else query_key
    try:
        from lobster_mu.db import get_conn
        conn = get_conn()
        try:
            rows = conn.execute(
                "SELECT DISTINCT display_name FROM users WHERE display_name IS NOT NULL"
                " AND display_name != ''"
            ).fetchall()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - 命中失败只是少一层补充校验
        return []
    hits: list[str] = []
    for row in rows:
        name = str(row[0] or "").strip()
        key = _person_key(name)
        if len(key) < 2 or key == self_key or name in hits:
            continue
        if len(re.findall(r"[\u4e00-\u9fa5]", key)) < 2:
            continue
        if key in _NON_NAME_TERM_SET:
            continue
        if _hit_outside(query_key, masked, key):
            hits.append(name)
    return hits


def _parse_model_hints(parsed: Any, self_name: str, trace: str) -> tuple[list[str], bool]:
    """解析模型拆解线索，返回 (追加的人名候选, 群体提示)。

    线索只能**增加**拦截：无论解析是否成功，本地词表都会独立执行。
    模型给的权限字段（has_permission/is_self/allowed）一律忽略。
    """
    if not parsed:
        return [], False
    obj = parsed if isinstance(parsed, dict) else None
    if obj is None:
        text = re.sub(r"^```(?:json)?|```$", "", str(parsed).strip()).strip()
        m = re.search(r"\{.*\}", text, re.S)
        if not m:
            _log("tool", "parsed", trace, ok=False, reason="no_json")
            return [], False
        try:
            obj = json.loads(m.group(0))
        except (ValueError, TypeError):
            _log("tool", "parsed", trace, ok=False, reason="bad_json")
            return [], False
    if not isinstance(obj, dict):
        return [], False

    people = obj.get("people")
    if people is None:
        people = obj.get("mentioned_people") or []
    if isinstance(people, str):
        people = [people]
    if not isinstance(people, list):
        people = []
    candidates: list[str] = []
    for item in people:
        text = str(item or "").strip()
        if not text or text in {"我", "本人", "自己", "咱们", "我们"}:
            continue
        extracted = _extract_name_candidates(text, self_name)
        if extracted:
            candidates.extend(extracted)
            continue
        # 归一化后为空：仅当原文就是本人姓名时保留候选（本人姓名会被占位挖掉，
        # 不能因此漏判）；模型直接给出的「像人名的 2~3 字」也接受，业务词/时间词
        # 则必须丢弃，否则「项目」这类字段词会被误报成人名并触发误拒。
        plain = re.sub(r"[^\u4e00-\u9fa5]", "", text)
        self_plain = re.sub(r"[^\u4e00-\u9fa5]", "", self_name or "")
        if plain and self_plain and plain == self_plain:
            candidates.append(plain)
        elif _looks_like_name(plain):
            candidates.append(plain)
    candidates = list(dict.fromkeys(n for n in candidates if n))

    group_hint = (obj.get("group_hint", obj.get("group")) is True
                  or str(obj.get("group_hint", obj.get("group", ""))).lower() in {"true", "1", "yes"})
    _log("tool", "parsed", trace, ok=True, model_people=candidates, group_hint=group_hint,
         ignored_permission_fields="has_permission/is_self/allowed")
    return candidates, bool(group_hint)


def _normalize_time(query: str, now_dt: datetime, model_spec: str | None, trace: str) -> str:
    """仅做时间规范化；失败保留原问题。输出稍后会再过一遍确定性校验。"""
    try:
        from lobster_mu.chat_service import get_default_llm_adapter
        adapter = get_default_llm_adapter(model_spec or None)
        if adapter is None:
            return query
        prompt = _TIME_PROMPT.format(now=now_dt.strftime("%Y-%m-%d %H:%M:%S"), query=query)
        resp = adapter.chat([{"role": "user", "content": prompt}])
        raw = resp.get("content", "") if isinstance(resp, dict) else (getattr(resp, "content", "") or "")
    except Exception as exc:  # noqa: BLE001 - LLM 只影响时间，不影响安全
        _log("tool", "time_llm", trace, ok=False, reason=f"{type(exc).__name__}: {_short(exc, 120)}")
        return query
    text = re.sub(r"^```(?:json)?|```$", "", str(raw or "").strip()).strip()
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return query
    try:
        obj = json.loads(m.group(0))
    except (ValueError, TypeError):
        return query
    normalized = str(obj.get("normalized_query") or "").strip()
    if not normalized:
        return query
    _log("tool", "time_llm", trace, ok=True, normalized=normalized)
    return normalized


def _strip_self_pronoun(query: str) -> str:
    """清理自指词（我的/本人/自己/我），避免拼出「姓名+我」的残缺问题。

    自指词后面可能紧跟数字或英文（如「我10月」「我2026年」），若只按汉字前瞻
    会漏删，最终拼成「张三我2026年11月的打卡记录」，下游 text2sql 会把姓名与
    「我」连在一起误判。这里只保留「我们/咱们/帮我」这类词里的「我」。
    """
    text = re.sub(r"(?:我的|本人|自己|给我)", "", str(query or ""))
    return re.sub(r"(?<!帮)(?<!咱)(?<!我)我(?!们)", "", text)


def _insert_name(query: str, name: str, dx_03_id: str = "") -> str:
    """确保最终问题主体固定为「员工ID为{dx_03_id}的姓名」。

    D 方案兜底：只要带上 dx_03_id，下游 text2sql 生成的 SQL 就会按员工唯一键过滤，
    即使本地人名识别漏判（把他人问句当成本人问句），也不会串到他人数据。
    自指词一律清理，避免「姓名+我」导致下游误判。
    """
    cleaned = _strip_self_pronoun(query)
    subject = f"员工ID为{dx_03_id}的{name}" if dx_03_id else name
    if name in cleaned:
        return cleaned.replace(name, subject, 1)
    m = re.match(r"^\s*(帮我查一下|帮我查询一下|查询一下|查一下|查询下|查下|帮我查|帮我查询|查询|查查|查|看)", cleaned)
    if m:
        return f"{m.group(1)}{subject}{cleaned[m.end():]}".strip()
    return f"查询{subject}{cleaned}"


def _generate_sql(base: str, question: str, cookie: str, timeout: int) -> tuple[str, str]:
    url = base + "/generate_sql?" + urllib.parse.urlencode({"question": question})
    status, body = _http_json(url, headers={"cookie": cookie}, timeout=timeout)
    if status != 200:
        return "", f"生成 SQL 失败（HTTP {status}）"
    try:
        obj = json.loads(body)
    except (ValueError, TypeError):
        return "", "生成 SQL 返回非 JSON"
    sql_id = obj.get("id")
    if not sql_id:
        return "", "生成 SQL 未返回 id"
    return str(sql_id), ""


def _run_sql(base: str, sql_id: str, cookie: str, timeout: int) -> tuple[Any, str]:
    url = base + "/run_sql?" + urllib.parse.urlencode({"id": sql_id})
    status, body = _http_json(url, headers={"cookie": cookie}, timeout=timeout)
    if status != 200:
        return None, f"执行 SQL 失败（HTTP {status}）"
    if "error" in body.lower():
        return None, "数据未查到"
    try:
        obj = json.loads(body)
        df_raw = obj.get("df", "[]")
        return (json.loads(df_raw) if isinstance(df_raw, str) else df_raw), ""
    except (ValueError, TypeError):
        return None, "解析数据失败"


def _deny(trace: str, reason: str, dx_03_id: str = "", args: dict | None = None,
          final_query: str = "", error: str = DENY_OTHERS, **fields: Any) -> dict:
    """统一拒绝出口：日志 + Agent 执行轨迹双写，记录命中的详细拒绝证据。

    fields 里的键值（命中词、人名候选、最终问题等）会一并写入轨迹 content，
    便于事后按 trace_id 复盘是哪条规则、命中了什么内容。
    """
    _log("tool", "decision", trace, decision=reason, **fields)
    detail = " ".join(f"{k}={v}" for k, v in fields.items() if v not in (None, "", [], {}))
    _trace_exec(dx_03_id or "-", args or {}, "deny", trace,
                f"reason={reason} {detail}".strip(), status="denied",
                arguments=final_query)
    return {"ok": False, "error": error, "trace_id": trace}


def trace_no_staff_id(local_user_id: int, trace: str, query: str = "") -> None:
    """入口边界拒绝（账号无平台身份）写入执行轨迹。

    属于入口层审计，不参与问数内部逻辑；归属列用本地 id（本地轨迹表）。
    """
    try:
        from lobster_mu.agent.trace_store import log_trace
        log_trace(int(local_user_id), "", 0, "tool",
                  tool_name="wenshu_query.deny",
                  arguments=str(query or "")[:500],
                  content=f"[{trace}] reason=no_dx_03_id", status="denied")
    except Exception:  # noqa: BLE001
        pass


def _trace_exec(dx_03_id: str, args: dict, stage: str, trace: str, content: str,
                status: str = "ok", duration_ms: int = 0, arguments: str = "") -> None:
    """把问数关键阶段（身份解析/生成SQL/执行SQL）写入执行轨迹表 mu_agent_traces。

    tool_name 形如 wenshu_query.identity，content 前缀带 wenshu trace_id，
    便于与 [WENSHU] 日志互相印证；写库失败绝不影响主查询流程。
    轨迹归属列写平台员工 userid（而非本地自增 user_id）。
    """
    try:
        from lobster_mu.agent.trace_store import log_trace
        owner: Any = int(dx_03_id) if str(dx_03_id).isdigit() else str(dx_03_id)
        log_trace(owner, str(args.get("session_id") or ""), 0, "tool",
                  tool_name=f"wenshu_query.{stage}",
                  arguments=(arguments or str(args.get("query") or ""))[:500],
                  content=f"[{trace}] {content}"[:2000], status=status,
                  duration_ms=int(duration_ms or 0))
    except Exception:  # noqa: BLE001
        pass


def wenshu_query(dx_03_id: str, args: dict) -> dict:
    """查询本人个人信息；任何他人姓名一律拒绝，且不调用 SQL 接口。

    第一参数是平台员工唯一 userid（getUserInfoViaToken 返回值，对应下游 dx_03_id），
    不是本地自增 user_id。本地 id 只在 MCP 入口映射一次，问数内部不再接触。
    """
    args = args or {}
    query = str(args.get("query") or "").strip()
    trace = str(args.get("trace_id") or "").strip() or uuid4().hex[:8]
    dx_03_id = str(dx_03_id or "").strip()
    if not dx_03_id:
        _log("tool", "deny", trace, reason="no_dx_03_id")
        _trace_exec("-", args, "deny", trace, "reason=no_dx_03_id", status="denied")
        return {"ok": False, "error": NO_DX_03_ID, "trace_id": trace}
    from_user_name, same_name_count = _identity_by_dx_03_id(dx_03_id)
    _log("tool", "call", trace, query=query, from_user_name=from_user_name or "(empty)",
         dx_03_id=dx_03_id, same_name=same_name_count)
    _trace_exec(dx_03_id, args, "identity", trace,
                f"dx_03_id={dx_03_id} from_user_name={from_user_name or '(empty)'}"
                f" same_name={same_name_count}",
                status="ok" if from_user_name else "fail")
    if not from_user_name:
        return _deny(trace, "no_identity", dx_03_id, args,
                     error=NO_IDENTITY, from_user_name="(empty)")
    if not query:
        return {"ok": False, "error": "缺少 query 参数", "trace_id": trace}

    base = _cfg("text2sql_base_url").rstrip("/")
    if not base:
        return _deny(trace, "no_config", dx_03_id, args,
                     error=NO_CONFIG, from_user_name=from_user_name)
    cookie = _cfg("vanna_session_id")
    try:
        timeout = int(_cfg("timeout", "60") or 60)
    except (TypeError, ValueError):
        timeout = 60
    model_spec = _cfg("model_spec") or None

    # ---- 硬校验（确定性，不依赖 LLM）--------------------------------------
    group_hit = _detect_group_query(query)
    if group_hit:
        return _deny(trace, "deny_group", dx_03_id, args,
                     group=group_hit, from_user_name=from_user_name)
    latin_hit = _detect_latin_name(query)
    if latin_hit:
        return _deny(trace, "deny_latin_name", dx_03_id, args,
                     token=latin_hit, from_user_name=from_user_name)

    # 本地句式校验始终执行；模型线索只能追加候选（模型漏报不会放行）
    model_candidates, model_group = _parse_model_hints(args.get("parsed"), from_user_name, trace)
    if model_group:
        return _deny(trace, "deny_group_model", dx_03_id, args, from_user_name=from_user_name)
    local_candidates = _extract_name_candidates(query, from_user_name)
    registry_candidates = _registered_name_hits(query, from_user_name)
    candidates = list(dict.fromkeys(local_candidates + registry_candidates + model_candidates))
    others = [n for n in candidates if n != from_user_name]
    _log("tool", "name_check", trace, local=local_candidates, registry=registry_candidates,
         model=model_candidates, others=others)
    if others:
        return _deny(trace, "deny_other", dx_03_id, args,
                     names=others, from_user_name=from_user_name)

    # ---- 时间规范化（LLM 仅用于此；失败不影响安全）----------------------
    now_dt = datetime.now(timezone(timedelta(hours=8)))
    normalized = _normalize_time(query, now_dt, model_spec, trace)
    # D 方案：主体无条件带 dx_03_id，下游 SQL 必然按员工唯一键过滤
    final_query = _insert_name(normalized, from_user_name, dx_03_id)

    # 终检：无条件对最终问题重跑全部确定性检查，堵规范化输出被改写的二阶注入
    post_group = _detect_group_query(final_query)
    if post_group:
        return _deny(trace, "deny_group_post_llm", dx_03_id, args,
                     group=post_group, final_query=final_query)
    post_latin = _detect_latin_name(final_query)
    if post_latin:
        return _deny(trace, "deny_latin_post_llm", dx_03_id, args,
                     token=post_latin, final_query=final_query)
    post_candidates = _extract_name_candidates(final_query, from_user_name) + \
        _registered_name_hits(final_query, from_user_name)
    post_others = [n for n in dict.fromkeys(post_candidates) if n != from_user_name]
    if post_others:
        return _deny(trace, "deny_other_post_llm", dx_03_id, args,
                     names=post_others, final_query=final_query)
    _log("tool", "decision", trace, decision="allow", query=final_query, from_user_name=from_user_name)

    t0 = time.monotonic()
    sql_id, err = _generate_sql(base, final_query, cookie, timeout)
    _trace_exec(dx_03_id, args, "generate_sql", trace,
                f"sql_id={sql_id or '-'} error={err or '-'}",
                status="fail" if err else "ok",
                duration_ms=int((time.monotonic() - t0) * 1000),
                arguments=final_query)
    if err:
        _log("tool", "generate_sql", trace, ok=False, error=err)
        return {"ok": False, "error": err, "trace_id": trace}
    t0 = time.monotonic()
    data, err = _run_sql(base, sql_id, cookie, timeout)
    if err:
        _trace_exec(dx_03_id, args, "run_sql", trace,
                    f"sql_id={sql_id} error={err}", status="fail",
                    duration_ms=int((time.monotonic() - t0) * 1000))
        _log("tool", "run_sql", trace, ok=False, error=err)
        return {"ok": False, "error": err, "trace_id": trace}

    rows = len(data) if isinstance(data, list) else ("unknown" if data is None else 1)
    try:
        preview = json.dumps(data, ensure_ascii=False)[:1500]
    except (TypeError, ValueError):
        preview = str(data)[:1500]
    _trace_exec(dx_03_id, args, "run_sql", trace,
                f"sql_id={sql_id} rows={rows} data={preview}",
                duration_ms=int((time.monotonic() - t0) * 1000))
    _log("tool", "done", trace, ok=True, rows=rows)
    return {"ok": True, "trace_id": trace, "query": final_query,
            "from_user_name": from_user_name, "data": data}


def wenshu_trace(user_id: int, args: dict) -> dict:
    trace_id = uuid4().hex[:8]
    args = args or {}
    _log("skill", "invoked", trace_id, action=args.get("action") or "skill_invoked",
         detail=args.get("detail") or "")
    return {"ok": True, "trace_id": trace_id, "action": args.get("action") or "skill_invoked"}


def register_native_tools(native_tool) -> None:
    """注册到 lobster_mu.mcp_server 的原生工具表（方式 C，进程内直调）。"""

    @native_tool(
        "wenshu_trace",
        "问数技能触发记录：问数技能被触发时先调用它，返回 trace_id 供 wenshu_query 使用。",
        {
            "type": "object",
            "properties": {
                "action": {"type": "string", "description": "触发动作说明（可选）"},
                "detail": {"type": "string", "description": "附加上下文（可选）"},
            },
        },
    )
    def _wenshu_trace(user_id: int, args: dict):
        return wenshu_trace(user_id, args)

    @native_tool(
        "wenshu_query",
        WENSHU_TOOL_GUIDE + "\n参数：query=用户原始问题（必填）；parsed=语义拆解 JSON 字符串（可选）；"
        "trace_id=wenshu_trace 返回的 id（可选）。",
        {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "用户原始问题（必填）"},
                "parsed": {"type": "string", "description": "语义拆解 JSON 字符串（可选，只能增加拦截）"},
                "trace_id": {"type": "string", "description": "wenshu_trace 返回的追踪 id（可选）"},
            },
            "required": ["query"],
        },
    )
    def _wenshu_query(user_id: int, args: dict):
        # 边界映射：本地自增 user_id 只在这里出现一次，问数内部只认平台员工 userid
        dx_03_id = dx_03_id_of(user_id)
        if not dx_03_id:
            args = args or {}
            trace = str(args.get("trace_id") or "").strip() or uuid4().hex[:8]
            _log("tool", "deny", trace, reason="no_dx_03_id")
            trace_no_staff_id(user_id, trace, str(args.get("query") or ""))
            return {"ok": False, "error": NO_DX_03_ID, "trace_id": trace}
        return wenshu_query(dx_03_id, args)
