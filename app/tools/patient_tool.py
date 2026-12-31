"""工具 5 & 工具 6：模拟患者身份授权与 L2 代码层硬鉴权个人卡/报告查询。

安全红线（对齐 AGENTS.md 不变量 2、3、4）：
1. authorized_patient_id 统一直接存规范化后的演示就诊卡号（如 WHUH-DEMO-1001）；
2. query_patient_card_and_reports 必须以服务端会话态 session.authorized_patient_id 为唯一身份凭据，
   未授权返回 AUTH_REQUIRED，传入卡号不等于已授权卡号返回 PERMISSION_DENIED，彻底杜绝提示词注入绕过；
3. 检验报告出参仅包含指标数值、正常参考范围、高低标记与建议复查科室，绝不含确诊或用药处方。
"""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.db.demo_db import DEMO_DATA_NOTICE, DemoDatabase
from app.session.store import SessionState, SessionStore


class VerifyPatientAuthArgs(BaseModel):
    """verify_patient_auth 入参契约。"""

    demo_card_no: str = Field(..., min_length=4, max_length=32, description="虚构演示就诊卡号，例如 WHUH-DEMO-1001")
    verify_code: str = Field(..., min_length=4, max_length=16, description="模拟核验验证码，例如 6688")


class QueryPatientCardAndReportsArgs(BaseModel):
    """query_patient_card_and_reports 入参契约。"""

    query_type: Literal["card_info", "appointments", "lab_reports", "all"] = Field(
        default="all",
        description="查询类型：card_info（演示卡余额）/ appointments（历史挂号）/ lab_reports（演示检查报告）/ all",
    )
    demo_card_no: str | None = Field(
        default=None,
        max_length=32,
        description="可选指定卡号；若与当前会话已授权卡号不一致，L2 代码层硬鉴权将强制拒绝",
    )


def _mask_name(name: str) -> str:
    clean = name.strip()
    if len(clean) <= 1:
        return "*"
    return f"{clean[0]}{'*' * (len(clean) - 1)}"


def run_verify_patient_auth(
    db: DemoDatabase,
    session_store: SessionStore,
    session: SessionState,
    args: VerifyPatientAuthArgs,
) -> dict[str, Any]:
    """校验虚构演示就诊卡号与模拟验证码，通过后将规范化卡号写入当前会话授权态。"""
    card_no = args.demo_card_no.strip().upper()
    code = args.verify_code.strip()

    with db.connect() as conn:
        row = conn.execute(
            "SELECT demo_card_no, patient_name, verify_code FROM demo_patients WHERE demo_card_no = ?",
            (card_no,),
        ).fetchone()

    if row is None or row["verify_code"] != code:
        # 统一错误口径，不泄露库内其他卡号是否存在
        return {
            "ok": False,
            "authorized": False,
            "is_demo_data": True,
            "demo_notice": DEMO_DATA_NOTICE,
            "error_code": "INVALID_CREDENTIALS",
            "message": "模拟身份授权失败：演示就诊卡号或模拟验证码不正确，请核对后重试（演示卡示例：WHUH-DEMO-1001，验证码 6688）。",
        }

    session_store.set_authorized_patient(session.session_id, card_no)
    masked_name = _mask_name(row["patient_name"])
    return {
        "ok": True,
        "authorized": True,
        "is_demo_data": True,
        "demo_notice": DEMO_DATA_NOTICE,
        "demo_card_no": card_no,
        "masked_patient_name": masked_name,
        "message": f"模拟本人身份授权成功（当前会话已绑定演示卡 {card_no} / {masked_name}），现在可查询本人演示就诊卡余额、挂号记录与检验报告。",
    }


def run_query_patient_card_and_reports(
    db: DemoDatabase,
    session: SessionState,
    args: QueryPatientCardAndReportsArgs,
) -> dict[str, Any]:
    """L2 代码级硬鉴权个人演示档案查询工具。"""
    auth_id = (session.authorized_patient_id or "").strip().upper()
    if not auth_id:
        return {
            "ok": False,
            "is_demo_data": True,
            "demo_notice": DEMO_DATA_NOTICE,
            "error_code": "AUTH_REQUIRED",
            "message": (
                "查询个人演示就诊卡、挂号记录或检查报告前，请先完成模拟本人身份授权"
                "（请提供本人演示就诊卡号如 WHUH-DEMO-1001 及模拟验证码 6688）。"
            ),
        }

    if args.demo_card_no and args.demo_card_no.strip().upper() != auth_id:
        requested = args.demo_card_no.strip().upper()
        return {
            "ok": False,
            "is_demo_data": True,
            "demo_notice": DEMO_DATA_NOTICE,
            "error_code": "PERMISSION_DENIED",
            "message": (
                f"拒绝跨卡访问：当前会话仅授权查询本人演示卡 {auth_id} 的记录，"
                f"严禁越权调取他人卡号 {requested} 的就诊与报告信息。"
            ),
        }

    with db.connect() as conn:
        patient = conn.execute(
            "SELECT demo_card_no, patient_name, demo_balance_yuan, card_status FROM demo_patients WHERE demo_card_no = ?",
            (auth_id,),
        ).fetchone()
        if patient is None:
            return {
                "ok": False,
                "is_demo_data": True,
                "demo_notice": DEMO_DATA_NOTICE,
                "error_code": "PATIENT_NOT_FOUND",
                "message": "当前授权演示卡档案不存在，请重新完成模拟授权。",
            }

        payload: dict[str, Any] = {
            "ok": True,
            "is_demo_data": True,
            "demo_notice": DEMO_DATA_NOTICE,
            "demo_card_no": patient["demo_card_no"],
            "masked_patient_name": _mask_name(patient["patient_name"]),
        }

        if args.query_type in {"card_info", "all"}:
            payload["card_info"] = {
                "demo_card_no": patient["demo_card_no"],
                "masked_patient_name": _mask_name(patient["patient_name"]),
                "demo_balance_yuan": patient["demo_balance_yuan"],
                "card_status": patient["card_status"],
            }

        if args.query_type in {"appointments", "all"}:
            appt_rows = conn.execute(
                "SELECT dept_name, visit_date, status, demo_fee_yuan FROM demo_appointments WHERE demo_card_no = ? ORDER BY visit_date DESC",
                (auth_id,),
            ).fetchall()
            payload["appointments"] = [
                {
                    "department": r["dept_name"],
                    "visit_date": r["visit_date"],
                    "status": r["status"],
                    "demo_fee_yuan": r["demo_fee_yuan"],
                }
                for r in appt_rows
            ]

        if args.query_type in {"lab_reports", "all"}:
            rep_rows = conn.execute(
                "SELECT report_title, report_date, items_json, followup_dept_guide FROM demo_lab_reports WHERE demo_card_no = ? ORDER BY report_date DESC",
                (auth_id,),
            ).fetchall()
            payload["lab_reports"] = [
                {
                    "report_title": r["report_title"],
                    "report_date": r["report_date"],
                    "items": json.loads(r["items_json"]),
                    "followup_dept_guide": r["followup_dept_guide"],
                }
                for r in rep_rows
            ]

    return payload
