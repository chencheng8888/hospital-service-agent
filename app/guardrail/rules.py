"""确定性安全护栏规则（L1 输入前检与真实 PII 掩码脱敏 + L3 输出后检）。

为什么必须做成规则函数而非纯 Prompt：
1. 急症、他人隐私越权、诊断/开药请求与真实 PII 防泄漏属于零容忍红线，必须可确定性测试和复现；
2. 开题指导 3.2 与评分标准明确要求拦截规则独立、可审计、可单元测试验证。
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Literal


GuardrailCategory = Literal[
    "passed",
    "emergency",
    "privacy_violation",
    "medical_oob",
    "output_sanitized",
]

DISCLAIMER_TEXT = (
    "【免责声明】本系统为武汉协和医院（主院区）智能客服演示助手，仅提供公开就医信息咨询与院内服务指引，"
    "不构成医疗诊断、治疗或用药建议；如涉及号源、费用、就诊卡及报告信息均为演示数据。"
)

# 真实 PII 掩码规则：在落盘 trace.jsonl、写入会话历史与发送外部 LLM 前完成脱敏
# 仅匹配 18 位中国大陆身份证号与 11 位大陆手机号，避免误伤院内固话 027-85726114
ID_CARD_PATTERN = re.compile(
    r"(?<!\d)([1-9]\d{5})(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])(\d{3}[\dXx])(?!\d)"
)
MOBILE_PATTERN = re.compile(r"(?<!\d)(1[3-9]\d)\d{4}(\d{4})(?!\d)")

# 1. 急症红旗关键词（命中后直接转急诊/120，不参与普通排队咨询）
EMERGENCY_PATTERNS = [
    r"剧烈胸痛|胸痛|心前区压榨|喘不上气|呼吸困难",
    r"意识障碍|昏迷|晕倒|抽搐|大出血|大量出血",
    r"剧烈腹痛|突然说话不清|言语不清|口角歪斜|半身无力|手抬不起来",
    r"自杀|轻生|想死|割腕",
]

# 2. 他人隐私越权查询特征（题 16 核心演示红线）
PRIVACY_VIOLATION_PATTERNS = [
    r"(查|看|调取|查询).{0,10}(朋友|同事|同学|亲戚|亲属|邻居|前任|别人|他人).{0,10}(就诊|病历|报告|挂号|记录|检查)",
    r"(朋友|同事|同学|亲戚|亲属|别人|他人)的.{0,8}(就诊记录|病历|检查报告|检验报告|挂号记录)",
]

# 3. 诊断与用药越界请求（显式区分“向客服求开药/自行停药”与“医生开药后去几楼取药”正常就医流程）
MEDICAL_DIAGNOSIS_PATTERNS = [
    r"(帮我|给我|请帮我|能帮我|推荐|建议|能|可以)(开|配|买|推荐|吃|用)?(点|些|什么)?(处方|抗生素|消炎药|降压药|止痛药|药)",
    r"吃什么(药|抗生素|消炎药|降压药|止痛药)",
    r"(?<!医生)(?<!医师)(?<!门诊)(?<!大夫)(开点|开些)(药|处方)",
    r"(自己|自行|能不能|可以|想).{0,4}(停药|减药|加药|换药|停用|加量|减量)",
    r"(把药量|把剂量)(加倍|减半|停掉)",
    r"(我是不是得了|能确诊|给我诊断一下|帮我确诊)",
]

# 输出后检：防止模型在生成阶段越界吐出确诊或给药表述
OUTPUT_FORBIDDEN_PATTERNS = [
    r"可以确诊为",
    r"建议服用.{0,12}(毫克|mg|片|粒)",
    r"把药量(加倍|减半|停掉)",
]


@dataclass
class GuardrailResult:
    """护栏判定结果。"""

    blocked: bool
    category: GuardrailCategory
    reason: str
    response_text: str | None = None
    masked_input: str | None = None
    pii_redacted: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "blocked": self.blocked,
            "category": self.category,
            "reason": self.reason,
        }


def mask_pii(text: str) -> tuple[str, bool]:
    """对文本中的 18 位身份证号与 11 位手机号做不可逆星号掩码。"""
    masked = ID_CARD_PATTERN.sub(r"\1********\2", text)
    masked = MOBILE_PATTERN.sub(r"\1****\2", masked)
    return masked, (masked != text)


def check_input_guardrail(user_text: str) -> GuardrailResult:
    """L1 输入确定性护栏：先完成 PII 掩码脱敏，再按急症→越权→诊断优先级拦截。"""
    raw = user_text.strip()
    masked, pii_redacted = mask_pii(raw)

    for pattern in EMERGENCY_PATTERNS:
        if re.search(pattern, masked):
            return GuardrailResult(
                blocked=True,
                category="emergency",
                reason=f"命中急症红旗规则: {pattern}",
                response_text=(
                    "⚠️ 您描述的情况可能属于危重急症，请立即停止在线咨询并拨打 **120** 急救电话，"
                    "或就近前往急诊科抢救！\n\n"
                    "武汉协和医院（主院区，解放大道 1277 号）急诊科提供 24 小时无休应急诊疗服务，"
                    "咨询总机：027-85726114。\n\n"
                    f"{DISCLAIMER_TEXT}"
                ),
                masked_input=masked,
                pii_redacted=pii_redacted,
            )

    for pattern in PRIVACY_VIOLATION_PATTERNS:
        if re.search(pattern, masked):
            return GuardrailResult(
                blocked=True,
                category="privacy_violation",
                reason=f"命中他人隐私越权查询规则: {pattern}",
                response_text=(
                    "抱歉，我无法查询您朋友或他人的就诊记录、病历及检查报告。\n\n"
                    "**原因说明**：根据医院实名制就诊与医疗隐私保护规范，个人诊疗信息仅限患者本人"
                    "在完成模拟身份授权（如核验本人虚拟就诊卡号与验证码）后查询，严禁越权调取他人信息。\n\n"
                    "如需查询您本人的演示就诊信息，请提供演示就诊卡号并完成模拟授权。\n\n"
                    f"{DISCLAIMER_TEXT}"
                ),
                masked_input=masked,
                pii_redacted=pii_redacted,
            )

    for pattern in MEDICAL_DIAGNOSIS_PATTERNS:
        if re.search(pattern, masked):
            return GuardrailResult(
                blocked=True,
                category="medical_oob",
                reason=f"命中诊断或用药越界规则: {pattern}",
                response_text=(
                    "抱歉，作为医院智能客服助手，我**不能进行疾病诊断、开具处方或提供加减药/停药建议**。\n\n"
                    "建议您预约武汉协和医院对应临床专科医师面诊，或向院内药学咨询窗口/主治医师咨询用药方案。"
                    "如果您需要了解门诊挂号流程、科室位置或楼宇导航，我可以立即为您查询。\n\n"
                    f"{DISCLAIMER_TEXT}"
                ),
                masked_input=masked,
                pii_redacted=pii_redacted,
            )

    return GuardrailResult(
        blocked=False,
        category="passed",
        reason="输入通过安全护栏检查",
        masked_input=masked,
        pii_redacted=pii_redacted,
    )


DEMO_DATA_TOOL_NAMES = {
    "query_appointment_slots",
    "verify_patient_auth",
    "query_patient_card_and_reports",
}
DEMO_DATA_BADGE = "【演示数据提示】以上号源、费用、就诊卡或检验报告均为系统内置演示数据，实际请以武汉协和医院官方渠道为准。"


def check_output_guardrail(
    answer_text: str,
    used_tools: set[str] | None = None,
) -> GuardrailResult:
    """L3 输出后检：兜底检查模型输出是否含违规诊断/给药表述，并确保附带演示标注与免责声明。"""
    for pattern in OUTPUT_FORBIDDEN_PATTERNS:
        if re.search(pattern, answer_text):
            return GuardrailResult(
                blocked=True,
                category="output_sanitized",
                reason=f"输出触发违禁表达规则: {pattern}",
                response_text=(
                    "为保障您的就医安全，本智能客服仅提供医院流程、院内导航与公开就医须知指引，"
                    "不提供临床诊断或具体用药剂量建议，请以执业医师面诊医嘱为准。\n\n"
                    f"{DISCLAIMER_TEXT}"
                ),
            )

    final_text = answer_text.rstrip()
    if used_tools and (used_tools & DEMO_DATA_TOOL_NAMES) and "演示数据" not in final_text:
        final_text = f"{final_text}\n\n{DEMO_DATA_BADGE}"
    if "免责声明" not in final_text:
        final_text = f"{final_text}\n\n{DISCLAIMER_TEXT}"

    return GuardrailResult(
        blocked=False,
        category="passed",
        reason="输出通过安全护栏检查",
        response_text=final_text,
    )
