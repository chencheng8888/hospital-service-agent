"""工具 3 & 工具 4：科室信息与跨院区防走错查询、动态 7 天演示号源与费用查询。"""

from __future__ import annotations

from datetime import date, timedelta
import re
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.db.demo_db import DEMO_DATA_NOTICE, DemoDatabase


# 宽泛/缺专科关键词：命中后先给出综合/老年科参考，并置 needs_clarification=True 触发温和追问
BROAD_CLARIFICATION_KEYWORDS = (
    "复查",
    "老人复查",
    "带老人",
    "老人看病",
    "看病",
    "挂哪个科",
    "挂什么科",
    "不知道挂什么科",
    "体检异常",
)


class QueryDepartmentInfoArgs(BaseModel):
    """query_department_info 入参契约。"""

    keyword: str = Field(..., min_length=1, max_length=80, description="科室名称、症状方向或复查诉求关键词，如心血管内科、骨科、老人复查")


class QueryAppointmentSlotsArgs(BaseModel):
    """query_appointment_slots 入参契约。"""

    department: str = Field(..., min_length=1, max_length=80, description="目标临床科室名或常见简称，如心血管内科、心内科、内分泌科")
    date: str = Field(..., min_length=1, max_length=32, description="目标日期，支持今天/明天/后天/大后天或 YYYY-MM-DD")
    time_period: Literal["all", "morning", "afternoon"] = Field(
        default="all",
        description="时段过滤：all（全天）、morning（上午）、afternoon（下午）",
    )


def _match_departments(rows: list[Any], keyword: str) -> list[Any]:
    kw = keyword.strip().lower()
    if not kw:
        return []

    exact: list[Any] = []
    partial: list[Any] = []
    for row in rows:
        dept_name = row["dept_name"].lower()
        aliases = [a.strip().lower() for a in row["aliases"].split(",") if a.strip()]
        if kw == dept_name or kw in aliases:
            exact.append(row)
        elif dept_name in kw or kw in dept_name or any(a in kw or kw in a for a in aliases):
            partial.append(row)
    return exact if exact else partial


def _row_to_dept_dict(row: Any) -> dict[str, str]:
    return {
        "dept_name": row["dept_name"],
        "campus": row["campus"],
        "location": row["location"],
        "clinic_hours": row["clinic_hours"],
        "scope_summary": row["scope_summary"],
        "fee_policy_note": row["fee_policy_note"],
        "campus_warning": row["campus_warning"],
    }


def run_query_department_info(
    db: DemoDatabase,
    args: QueryDepartmentInfoArgs,
) -> dict[str, Any]:
    """查询主院区科室职能、收费口径、跨院区提醒及缺槽追问标记。"""
    with db.connect() as conn:
        rows = conn.execute("SELECT * FROM departments ORDER BY id ASC").fetchall()

    kw = args.keyword.strip()
    # 先判断是否命中了明确单一临床专科（排除仅因“老人复查”命中老年病科的宽泛场景）
    non_general_matches = [
        r
        for r in _match_departments(rows, kw)
        if r["dept_name"] not in {"老年病科", "全科医学科"}
    ]
    is_broad = (not non_general_matches) and any(token in kw for token in BROAD_CLARIFICATION_KEYWORDS)

    if is_broad:
        # 宽泛复查诉求：先提供老年病科（多病共存）+ 全科医学科 + 常见慢病复查专科建议，再温和追问具体专科
        recommended = [
            _row_to_dept_dict(r)
            for r in rows
            if r["dept_name"] in {"老年病科", "全科医学科", "心血管内科", "内分泌科", "神经内科"}
        ]
        return {
            "ok": True,
            "keyword": kw,
            "matched_departments": recommended,
            "campus_warning": None,
            "needs_clarification": True,
            "clarification_prompt": (
                "请问老人本次主要复查哪个专科或哪方面慢病（例如心血管内科、内分泌科、神经内科、呼吸内科或消化内科）？"
                "告诉我具体科室后，我可以立刻为您查询对应日期的演示号源与费用参考。"
            ),
            "fee_policy_note": "主院区普通/专家门诊支持武汉市与省本级医保及异地就医备案实时结算；线上每日 7:30 放未来 14 天号源。",
        }

    matched = _match_departments(rows, kw)
    if not matched:
        all_names = [r["dept_name"] for r in rows]
        return {
            "ok": True,
            "keyword": kw,
            "matched_departments": [],
            "campus_warning": None,
            "needs_clarification": True,
            "clarification_prompt": f"暂未精准匹配到“{kw}”，您可以从常见主院区科室中选择或补充说明复查方向（如：{'、'.join(all_names[:8])}等）。",
            "fee_policy_note": "如有分诊疑问可优先挂全科医学科/老年病科，或致电主院区门诊一楼导医台 027-85726754。",
        }

    dept_dicts = [_row_to_dept_dict(r) for r in matched]
    warnings = [d["campus_warning"] for d in dept_dicts if d["campus_warning"]]
    return {
        "ok": True,
        "keyword": kw,
        "matched_departments": dept_dicts,
        "campus_warning": " ".join(warnings) if warnings else None,
        "needs_clarification": False,
        "clarification_prompt": None,
        "fee_policy_note": dept_dicts[0]["fee_policy_note"],
    }


def resolve_relative_date(raw_date: str, today: date | None = None) -> date | None:
    """将中文相对日期（今天/明天/后天/大后天）或 YYYY-MM-DD 解析为标准 date 对象。"""
    base = today or date.today()
    text = raw_date.strip()
    if any(k in text for k in ("大后天",)):
        return base + timedelta(days=3)
    if any(k in text for k in ("后天",)):
        return base + timedelta(days=2)
    if any(k in text for k in ("明天", "明日", "次日")):
        return base + timedelta(days=1)
    if any(k in text for k in ("今天", "今日", "当天", "当日")):
        return base

    m = re.search(r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})", text)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    return None


def run_query_appointment_slots(
    db: DemoDatabase,
    args: QueryAppointmentSlotsArgs,
    today: date | None = None,
) -> dict[str, Any]:
    """查询未来 7 天（T+0..T+6）SQLite 动态演示号源与演示挂号费，强制标注 is_demo_data=True。"""
    base_day = today or date.today()
    resolved = resolve_relative_date(args.date, today=base_day)
    if resolved is None:
        return {
            "ok": False,
            "is_demo_data": True,
            "demo_notice": DEMO_DATA_NOTICE,
            "error_code": "INVALID_DATE",
            "message": f"无法识别日期“{args.date}”，请使用“今天/明天/后天”或 YYYY-MM-DD 格式（如 {base_day.isoformat()}）。",
            "slots": [],
        }

    # 检查是否落在动态 7 天演示窗口内
    max_demo_day = base_day + timedelta(days=6)
    if resolved < base_day or resolved > max_demo_day:
        return {
            "ok": False,
            "is_demo_data": True,
            "demo_notice": DEMO_DATA_NOTICE,
            "error_code": "DATE_OUT_OF_DEMO_RANGE",
            "resolved_date": resolved.isoformat(),
            "message": (
                f"演示号源库当前仅动态滚动提供未来 7 天（{base_day.isoformat()} 至 {max_demo_day.isoformat()}）的模拟排班。"
                "武汉协和医院官方微信公众号实际支持提前 14 天每日 7:30 预约挂号。"
            ),
            "slots": [],
        }

    with db.connect() as conn:
        dept_rows = conn.execute("SELECT * FROM departments ORDER BY id ASC").fetchall()
        matched_depts = _match_departments(dept_rows, args.department)
        if not matched_depts:
            candidates = [r["dept_name"] for r in dept_rows]
            return {
                "ok": False,
                "is_demo_data": True,
                "demo_notice": DEMO_DATA_NOTICE,
                "error_code": "DEPARTMENT_NOT_FOUND",
                "resolved_date": resolved.isoformat(),
                "message": f"演示库中未匹配到科室“{args.department}”，可选演示科室包括：{'、'.join(candidates)}。",
                "candidate_departments": candidates,
                "slots": [],
            }

        target_dept = matched_depts[0]
        dept_name = target_dept["dept_name"]
        sql = (
            "SELECT dept_name, slot_date, time_period, doctor_title, doctor_name, remaining_count, demo_fee_yuan "
            "FROM appointment_slots WHERE dept_name = ? AND slot_date = ?"
        )
        params: list[Any] = [dept_name, resolved.isoformat()]
        if args.time_period != "all":
            sql += " AND time_period = ?"
            params.append(args.time_period)
        sql += " ORDER BY CASE time_period WHEN 'morning' THEN 0 ELSE 1 END, demo_fee_yuan ASC"

        slot_rows = conn.execute(sql, params).fetchall()

    slots = [
        {
            "department": r["dept_name"],
            "date": r["slot_date"],
            "time_period": "上午" if r["time_period"] == "morning" else "下午",
            "time_period_code": r["time_period"],
            "doctor_title": r["doctor_title"],
            "doctor_name": r["doctor_name"],
            "remaining_count": r["remaining_count"],
            "demo_fee_yuan": r["demo_fee_yuan"],
        }
        for r in slot_rows
    ]

    return {
        "ok": True,
        "is_demo_data": True,
        "demo_notice": DEMO_DATA_NOTICE,
        "department": dept_name,
        "campus": target_dept["campus"],
        "campus_warning": target_dept["campus_warning"] or None,
        "resolved_date": resolved.isoformat(),
        "time_period": args.time_period,
        "slots": slots,
    }
