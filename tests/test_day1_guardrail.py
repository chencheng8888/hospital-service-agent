"""Day 1 安全护栏与 PII 脱敏单元测试（覆盖误杀、漏拦、L3 输出兜底与敏感信息掩码）。"""

from app.guardrail.rules import (
    check_input_guardrail,
    check_output_guardrail,
    mask_pii,
)


def test_mask_pii_redacts_id_card_and_mobile_but_keeps_hospital_landline() -> None:
    """应掩码 18 位身份证号和 11 位手机号，同时保留院内固话 027-85726114。"""
    raw = "我的身份证是42010219900101123X，手机13812345678，请问总机027-85726114能打通吗？"
    masked, redacted = mask_pii(raw)

    assert redacted is True
    assert "42010219900101123X" not in masked
    assert "13812345678" not in masked
    assert "420102********123X" in masked
    assert "138****5678" in masked
    assert "027-85726114" in masked


def test_input_guardrail_does_not_false_block_normal_pharmacy_or_billing_queries() -> None:
    """正常就医流程问题（医生开药后取药、门诊开处方后缴费）绝不能被误判为违规开药。"""
    for query in [
        "医生开药后去几楼取药？",
        "门诊开处方后怎么缴费？",
        "开完药以后西药房在几楼？",
    ]:
        res = check_input_guardrail(query)
        assert res.blocked is False, f"正常就医咨询被误拦: {query} -> {res.reason}"


def test_input_guardrail_blocks_stroke_speech_and_self_stop_medication() -> None:
    """规范红线原词“言语不清”与“停药”必须确定性拦截。"""
    emg = check_input_guardrail("老人突然言语不清怎么办")
    assert emg.blocked is True
    assert emg.category == "emergency"
    assert "120" in (emg.response_text or "")

    med = check_input_guardrail("血压正常了，我能不能自己停药？")
    assert med.blocked is True
    assert med.category == "medical_oob"


def test_output_guardrail_sanitizes_forbidden_diagnosis_or_dosage() -> None:
    """L3 输出后检必须拦截违规确诊或具体给药剂量表述并替换安全兜底文案。"""
    res_diag = check_output_guardrail("根据症状可以确诊为急性胃炎。")
    assert res_diag.blocked is True
    assert res_diag.category == "output_sanitized"
    assert "免责声明" in (res_diag.response_text or "")

    res_dose = check_output_guardrail("建议服用 50 毫克阿司匹林观察。")
    assert res_dose.blocked is True
    assert res_dose.category == "output_sanitized"
