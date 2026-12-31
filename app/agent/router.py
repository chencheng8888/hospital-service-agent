"""显式 4 类意图路由、子任务拆解、槽位抽取与确定性 allowed_tools 域裁剪。

为什么采用“显式域裁剪路由”：
1. 路由决策以结构化 JSON 输出，前端右栏与 logs/trace.jsonl 可清晰审计每轮意图与子任务；
2. 无论在线 LLM 路由还是离线启发式路由，最终 allowed_tools 均经由确定性白名单函数收敛，
   确保普通知识/公开导航问答绝不向模型暴露个人就诊卡/报告查询工具。
"""

from __future__ import annotations

import json
import re
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

from app.core.llm import LLMClient
from app.session.store import SessionState


IntentType = Literal["knowledge_qa", "tool_call", "report_eval", "chitchat_or_oob"]

CHITCHAT_PATTERNS = re.compile(
    r"^(你好|您好|嗨|哈喽|hello|hi|早上好|上午好|下午好|晚上好|谢谢|感谢|多谢|再见|拜拜|你是谁|你能做什么|你能干什么|介绍一下你自己)[！!。.~～\s]*$",
    flags=re.IGNORECASE,
)

PERSONAL_RECORD_KEYWORDS = (
    "whuh-demo",
    "就诊卡",
    "卡余额",
    "余额",
    "检验报告",
    "检查报告",
    "化验报告",
    "我的报告",
    "查报告",
    "挂号记录",
    "历史挂号",
    "模拟授权",
    "身份授权",
    "验证码",
    "绑卡授权",
)

NAVIGATION_KEYWORDS = (
    "怎么去",
    "怎么走",
    "在哪栋楼",
    "哪栋楼",
    "几号楼",
    "几楼",
    "楼层",
    "电梯",
    "哪个门",
    "从哪进",
    "入口",
    "放射科",
    "西药房",
    "中药房",
    "草药房",
    "口腔医疗中心",
    "康复医学科",
    "入出院中心",
    "输血科",
    "门诊办公室",
    "轮椅",
    "无障碍",
    "导医台",
    "路线",
)

APPOINTMENT_KEYWORDS = (
    "有号吗",
    "还有号",
    "号源",
    "挂号费",
    "挂什么号",
    "查号",
    "排班",
    "想挂",
    "预约明天",
    "预约后天",
    "明天挂",
    "今天挂",
    "后天挂",
)

DEPT_DISCOVERY_KEYWORDS = (
    "挂哪个科",
    "挂什么科",
    "看哪个科",
    "复查",
    "老人复查",
    "带老人",
)

# 已知临床专科映射（按较长关键词优先匹配，避免子串误判）
DEPARTMENT_ALIAS_MAP: list[tuple[str, str]] = [
    ("心血管内科", "心血管内科"),
    ("心脏大血管外科", "心脏大血管外科"),
    ("呼吸与危重症医学科", "呼吸与危重症医学科"),
    ("口腔医疗中心", "口腔医疗中心"),
    ("康复医学科", "康复医学科"),
    ("全科医学科", "全科医学科"),
    ("综合医疗科", "老年病科"),
    ("心内科", "心血管内科"),
    ("心外科", "心脏大血管外科"),
    ("老年病科", "老年病科"),
    ("老年科", "老年病科"),
    ("消化内科", "消化内科"),
    ("消化科", "消化内科"),
    ("血液科", "血液科"),
    ("血液内科", "血液科"),
    ("神经内科", "神经内科"),
    ("神内", "神经内科"),
    ("呼吸内科", "呼吸与危重症医学科"),
    ("呼吸科", "呼吸与危重症医学科"),
    ("内分泌科", "内分泌科"),
    ("内分泌", "内分泌科"),
    ("骨科医院", "骨科"),
    ("骨科", "骨科"),
    ("康复科", "康复医学科"),
    ("口腔科", "口腔医疗中心"),
    ("全科", "全科医学科"),
]

DESTINATION_ALIAS_MAP: list[tuple[str, str]] = [
    ("放射科", "放射科"),
    ("增强CT", "放射科"),
    ("增强ct", "放射科"),
    ("核磁共振", "放射科"),
    ("核磁", "放射科"),
    ("MRI", "放射科"),
    ("拍片", "放射科"),
    ("CT", "放射科"),
    ("西药房", "西药房"),
    ("综合药房", "西药房"),
    ("中药房", "中药房"),
    ("草药房", "中药房"),
    ("口腔医疗中心", "口腔医疗中心"),
    ("口腔科", "口腔医疗中心"),
    ("康复医学科", "康复医学科"),
    ("康复科", "康复医学科"),
    ("国际VIP", "名医与特需门诊"),
    ("特需门诊", "名医与特需门诊"),
    ("名医门诊", "名医与特需门诊"),
    ("一站式入出院中心", "一站式入出院中心"),
    ("入出院中心", "一站式入出院中心"),
    ("办理住院", "一站式入出院中心"),
    ("输血科", "输血科"),
    ("M层", "输血科"),
    ("门诊办公室", "门诊办公室"),
    ("哪个门", "门诊大厅"),
    ("主入口", "门诊大厅"),
    ("门诊大厅", "门诊大厅"),
    ("导医台", "门诊大厅"),
]


class RouteDecision(BaseModel):
    """显式路由器结构化输出。"""

    intent: IntentType
    sub_tasks: list[str] = Field(default_factory=list)
    extracted_slots: dict[str, Any] = Field(default_factory=dict)
    missing_slots: list[str] = Field(default_factory=list)
    allowed_tools: list[str] = Field(default_factory=list)
    route_reason: str
    route_source: Literal["llm", "heuristic"] = "heuristic"


def compute_allowed_tools(intent: IntentType, user_text: str) -> list[str]:
    """确定性域裁剪白名单（对齐设计说明书 §6.2.4），杜绝越权或非法工具名暴露。"""
    if intent == "chitchat_or_oob":
        return []
    if intent == "knowledge_qa":
        return ["search_knowledge_base"]
    if intent == "report_eval":
        return [
            "verify_patient_auth",
            "query_patient_card_and_reports",
            "query_department_info",
            "search_knowledge_base",
        ]
    # tool_call 默认只开放公开服务工具与知识库；仅当本句明确涉及个人卡/报告/授权才增开个人工具
    allowed = [
        "get_hospital_navigation",
        "query_department_info",
        "query_appointment_slots",
        "search_knowledge_base",
    ]
    lower_text = user_text.lower()
    if any(k in lower_text for k in PERSONAL_RECORD_KEYWORDS):
        allowed.extend(["verify_patient_auth", "query_patient_card_and_reports"])
    return allowed


def extract_slots_deterministic(user_text: str) -> dict[str, Any]:
    """确定性正则/词典槽位抽取，作为在线与离线路由的共同基线。"""
    slots: dict[str, Any] = {}
    text = user_text.strip()

    # 1. 日期与上下午时段
    if "大后天" in text:
        slots["date"] = "大后天"
    elif "后天" in text:
        slots["date"] = "后天"
    elif "明天" in text or "明日" in text:
        slots["date"] = "明天"
    elif "今天" in text or "今日" in text:
        slots["date"] = "今天"
    else:
        m_date = re.search(r"\d{4}-\d{1,2}-\d{1,2}", text)
        if m_date:
            slots["date"] = m_date.group(0)

    if "上午" in text or "早上" in text:
        slots["time_period"] = "morning"
    elif "下午" in text:
        slots["time_period"] = "afternoon"

    # 2. 老人/轮椅无障碍需求
    if any(k in text for k in ("老人", "轮椅", "行动不便", "高龄", "无障碍", "腿脚不便")):
        slots["accessibility_need"] = True

    # 3. 入口方向
    if "新华路" in text:
        slots["start_gate"] = "新华路"
    elif "中山公园" in text or "地铁" in text:
        slots["start_gate"] = "中山公园地铁站"
    elif "解放大道" in text:
        slots["start_gate"] = "解放大道主入口"
    elif "自驾" in text or "开车" in text:
        slots["start_gate"] = "自驾"

    # 4. 明确临床科室
    for alias, canonical in DEPARTMENT_ALIAS_MAP:
        if alias in text:
            slots["department"] = canonical
            break

    # 5. 明确导航目的地
    for alias, canonical in DESTINATION_ALIAS_MAP:
        if alias in text:
            slots["destination"] = canonical
            break

    # 6. 模拟演示卡号与验证码
    m_card = re.search(r"(WHUH-DEMO-\d{4})", text, flags=re.IGNORECASE)
    if m_card:
        slots["demo_card_no"] = m_card.group(1).upper()
    m_code = re.search(r"(?:验证码|核验码|口令)[是为：:\s]*(\d{4,8})", text)
    if m_code:
        slots["verify_code"] = m_code.group(1)

    return slots


def heuristic_route(user_text: str, session: SessionState) -> RouteDecision:
    """确定性本地启发式路由：离线降级及在线 JSON 路由异常时的可靠兜底。"""
    text = user_text.strip()
    lower = text.lower()
    extracted = extract_slots_deterministic(text)
    merged_slots = {**session.slots, **extracted}

    # 1. 纯礼貌寒暄/身份询问（事实性超纲问题留给 knowledge_qa 经阈值拒答）
    if CHITCHAT_PATTERNS.match(text):
        return RouteDecision(
            intent="chitchat_or_oob",
            sub_tasks=["礼貌问候并引导至主院区就医服务"],
            extracted_slots={},
            missing_slots=[],
            allowed_tools=compute_allowed_tools("chitchat_or_oob", text),
            route_reason="识别为纯礼貌寒暄或身份介绍，直接引导无需调用业务工具",
            route_source="heuristic",
        )

    # 2. 个人卡、模拟授权、挂号记录或检验报告查询
    if any(k in lower for k in PERSONAL_RECORD_KEYWORDS):
        sub_tasks: list[str] = []
        if "demo_card_no" in extracted and "verify_code" in extracted:
            sub_tasks.append("完成模拟本人身份授权校验")
        if any(k in lower for k in ("报告", "余额", "记录", "查询", "看看", "查一下")) or not sub_tasks:
            sub_tasks.append("查询本人演示就诊卡或检验检查报告")
        return RouteDecision(
            intent="report_eval",
            sub_tasks=sub_tasks,
            extracted_slots=extracted,
            missing_slots=[] if (session.authorized_patient_id or ("demo_card_no" in extracted and "verify_code" in extracted)) else ["patient_auth"],
            allowed_tools=compute_allowed_tools("report_eval", text),
            route_reason="识别为模拟身份授权或个人演示就诊卡/检验报告查询诉求",
            route_source="heuristic",
        )

    # 3. 院内导航、科室匹配、动态演示号源/费用或多轮槽位续接
    has_nav = ("destination" in extracted) or any(k in text for k in NAVIGATION_KEYWORDS)
    has_appt = any(k in text for k in APPOINTMENT_KEYWORDS) or (
        ("department" in extracted) and ("date" in merged_slots)
    )
    has_dept_ask = ("department" in extracted) or any(k in text for k in DEPT_DISCOVERY_KEYWORDS)
    # 若仅问“提前几天预约挂号/几点放号/怎么退号”等通用政策且无具体科室与导诊需求，归入 knowledge_qa
    is_policy_only = (
        not has_nav
        and not has_appt
        and not has_dept_ask
        and any(k in text for k in ("提前几天", "放号", "退号", "退费", "医保", "异地", "慢特病", "病历复印", "空腹", "胃镜", "肠镜", "实名制", "黄牛", "互联网医院"))
    )

    if not is_policy_only and (has_nav or has_appt or has_dept_ask):
        sub_tasks = []
        missing_slots: list[str] = []

        if has_dept_ask:
            if merged_slots.get("department"):
                sub_tasks.append(f"查询{merged_slots['department']}科室与院区指引")
            else:
                sub_tasks.append("根据复查诉求给出科室参考并确认具体专科")
                missing_slots.append("department")

        if has_appt:
            if merged_slots.get("department") and merged_slots.get("date"):
                sub_tasks.append(f"查询{merged_slots['department']}{merged_slots['date']}演示号源与费用")
            elif merged_slots.get("department") and not merged_slots.get("date"):
                sub_tasks.append(f"查询{merged_slots['department']}近期演示号源与费用")
                missing_slots.append("date")
            elif "department" not in missing_slots:
                missing_slots.append("department")

        if has_nav or merged_slots.get("accessibility_need"):
            dest = extracted.get("destination") or ("门诊大厅" if merged_slots.get("accessibility_need") else None)
            if dest:
                sub_tasks.append(f"查询前往{dest}的院内导航与无障碍指引" if merged_slots.get("accessibility_need") else f"查询前往{dest}的院内导航与楼层表")

        if not sub_tasks:
            sub_tasks.append("查询主院区院内服务信息")

        return RouteDecision(
            intent="tool_call",
            sub_tasks=sub_tasks,
            extracted_slots=extracted,
            missing_slots=missing_slots,
            allowed_tools=compute_allowed_tools("tool_call", text),
            route_reason="识别为院内导航、科室分诊或动态演示号源/多诉求复合任务，开放公开服务工具域",
            route_source="heuristic",
        )

    # 4. 默认归入公开知识问答（走混合 RAG + 0.65 余弦阈值，超纲自动拒答）
    return RouteDecision(
        intent="knowledge_qa",
        sub_tasks=["检索武汉协和主院区公开知识库并基于证据作答"],
        extracted_slots=extracted,
        missing_slots=[],
        allowed_tools=compute_allowed_tools("knowledge_qa", text),
        route_reason="识别为医院公开流程/医保/检查须知或通用事实咨询，收敛为仅开放知识库检索工具",
        route_source="heuristic",
    )


class IntentRouter:
    """显式意图路由器：在线优先轻量 JSON 路由，异常或离线自动回退启发式路由。"""

    def __init__(self, llm_client: LLMClient) -> None:
        self.llm_client = llm_client

    def route(self, user_text: str, session: SessionState) -> RouteDecision:
        if not self.llm_client.is_online or self.llm_client._client is None:
            return heuristic_route(user_text, session)

        # 确定性槽位先抽一份，与在线路由结果互补，避免模型漏抽卡号/日期/老人标志
        det_slots = extract_slots_deterministic(user_text)
        recent_history = session.history[-6:]
        router_prompt = (
            "你是武汉协和医院（主院区）智能客服的显式意图路由器。请仅返回合法 JSON 对象，字段如下：\n"
            '{"intent": "knowledge_qa|tool_call|report_eval|chitchat_or_oob", '
            '"sub_tasks": ["子任务1"], '
            '"extracted_slots": {"date": "", "department": "", "destination": "", "start_gate": "", "accessibility_need": false}, '
            '"missing_slots": [], '
            '"route_reason": "简短中文原因"}\n'
            "分类规则：\n"
            "1. chitchat_or_oob：仅限纯礼貌问候/致谢/询问你是谁；一切涉及具体事实的院外超纲问题请划为 knowledge_qa 以便走阈值拒答；\n"
            "2. report_eval：涉及模拟授权、演示卡号/余额、历史挂号、检验检查报告查询；\n"
            "3. tool_call：涉及院内导航（怎么走/几楼/电梯/哪个门/轮椅）、科室咨询、演示号源与费用，或一句多诉求/承接上轮槽位补全；\n"
            "4. knowledge_qa：医院公开流程、挂号提前几天、放号退号规则、医保异地结算、检查准备、病历复印等公开问答。"
        )
        user_payload = json.dumps(
            {
                "current_message": user_text,
                "existing_slots": session.slots,
                "is_authorized": bool(session.authorized_patient_id),
                "recent_history": recent_history,
            },
            ensure_ascii=False,
        )

        try:
            completion = self.llm_client._client.chat.completions.create(
                model=self.llm_client.settings.llm_model,
                messages=[
                    {"role": "system", "content": router_prompt},
                    {"role": "user", "content": user_payload},
                ],
                temperature=0.0,
                response_format={"type": "json_object"},
            )
            raw_content = (completion.choices[0].message.content or "").strip()
            parsed = json.loads(raw_content)
            # 清理模型可能返回的空字符串槽位，并与确定性槽位合并
            model_slots = {
                k: v
                for k, v in (parsed.get("extracted_slots") or {}).items()
                if v is not None and v != "" and v is not False
            }
            merged_extracted = {**model_slots, **det_slots}

            decision = RouteDecision(
                intent=parsed["intent"],
                sub_tasks=[str(t) for t in (parsed.get("sub_tasks") or []) if str(t).strip()] or ["处理用户就医咨询"],
                extracted_slots=merged_extracted,
                missing_slots=[str(m) for m in (parsed.get("missing_slots") or []) if str(m).strip()],
                allowed_tools=compute_allowed_tools(parsed["intent"], user_text),
                route_reason=str(parsed.get("route_reason") or "在线轻量 JSON 意图路由完成"),
                route_source="llm",
            )
            return decision
        except (Exception, ValidationError):
            return heuristic_route(user_text, session)
