"""工具 2：武汉协和医院（主院区）院内导航与楼宇楼层指引工具。"""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, Field

from app.db.demo_db import WHUH_PUBLIC_MAP_URL, DemoDatabase


class HospitalNavigationArgs(BaseModel):
    """get_hospital_navigation 入参契约。"""

    destination: str = Field(..., min_length=1, max_length=80, description="院内目的地，如放射科、门诊大厅、西药房、中药房、康复医学科、口腔医疗中心等")
    start_gate: str | None = Field(
        default=None,
        max_length=80,
        description="可选出发入口或交通点，如解放大道主入口、新华路侧门、中山公园地铁站",
    )
    accessibility_need: bool = Field(
        default=False,
        description="是否需要老人/轮椅/行动不便无障碍通行与借用轮椅指引",
    )


def _match_route(rows: list[Any], destination: str) -> Any | None:
    """按标准名精确匹配 -> 别名精确匹配 -> 双向子串匹配，避免胡乱猜中无关楼宇。"""
    target = destination.strip().lower()
    if not target:
        return None

    for row in rows:
        if row["destination"].lower() == target:
            return row

    best_row = None
    best_score = 0
    for row in rows:
        aliases = [a.strip().lower() for a in row["aliases"].split(",") if a.strip()]
        candidates = [row["destination"].lower(), *aliases]
        for cand in candidates:
            if cand == target:
                return row
            if cand in target or target in cand:
                score = len(cand)
                if score > best_score:
                    best_score = score
                    best_row = row
    return best_row


def run_get_hospital_navigation(
    db: DemoDatabase,
    args: HospitalNavigationArgs,
) -> dict[str, Any]:
    """查询主院区公开楼层对照表与分步文字路线（按无障碍开关与入口方向自适应）。"""
    with db.connect() as conn:
        route_rows = conn.execute("SELECT * FROM navigation_routes").fetchall()
        floor_rows = conn.execute(
            "SELECT building_name, floor_label, areas, elevator_notes FROM floor_directory ORDER BY id ASC"
        ).fetchall()

    floor_directory = [
        {
            "building": r["building_name"],
            "floor": r["floor_label"],
            "areas": r["areas"],
            "elevator_notes": r["elevator_notes"],
        }
        for r in floor_rows
    ]

    matched = _match_route(route_rows, args.destination)
    if matched is None:
        return {
            "ok": True,
            "matched": False,
            "destination": args.destination,
            "message": (
                f"公开导医表中暂未收录“{args.destination}”的精确独立诊室编号。"
                "为避免走错，请先从解放大道正门进入主院区门诊大楼一楼大厅，查看电子导诊屏、"
                "核对检查单/挂号单右上方地址，或咨询门诊一楼导医台（027-85726754）。"
            ),
            "floor_directory_table": floor_directory,
            "public_map_reference": {
                "source": "华中科技大学同济医学院附属协和医院官方网站公开导医指南",
                "url": WHUH_PUBLIC_MAP_URL,
                "note": "本系统仅提供主院区公开楼层对照表与官网参考入口，不编造未公开室内诊室号。",
            },
        }

    steps_col = "accessible_steps_json" if args.accessibility_need else "standard_steps_json"
    steps: list[str] = json.loads(matched[steps_col])

    # 按用户指定的入口或出行方式补充针对性入园衔接指引
    gate_text = (args.start_gate or "").strip()
    if gate_text:
        if "新华路" in gate_text:
            steps.insert(
                0,
                "入园入口衔接（新华路方向）：可由【新华路侧门】分流避开解放大道早高峰拥堵；"
                "若陪同行动不便老人看门诊，也可先至解放大道正门合规临时落客区让老人少走步行路程，再由司机泊车。",
            )
        elif "中山公园" in gate_text or "地铁" in gate_text:
            steps.insert(
                0,
                "入园入口衔接（地铁中山公园站）：从地铁 2 号线或 6 号线中山公园站出站后，沿解放大道步行数分钟即可直达【解放大道正门（主入口）】。",
            )
        elif "自驾" in gate_text or "开车" in gate_text:
            steps.insert(
                0,
                "入园入口衔接（自驾来院）：主院区早高峰车位紧张，建议先在门诊入口附近合规临时落客点送患者进入门诊大厅，再由驾驶员前往周边公共停车场停放。",
            )

    return {
        "ok": True,
        "matched": True,
        "destination": matched["destination"],
        "requested_destination": args.destination,
        "start_gate": gate_text or "解放大道正门（主入口，默认推荐）",
        "accessibility_need": args.accessibility_need,
        "building": matched["building_name"],
        "floor": matched["floor_label"],
        "elevator_info": matched["elevator_info"],
        "step_by_step_route": steps,
        "floor_directory_table": floor_directory,
        "accessibility_tips": matched["accessibility_tips"],
        "special_notice": matched["special_notice"],
        "public_map_reference": {
            "source": "华中科技大学同济医学院附属协和医院官方网站公开导医与楼宇指引",
            "url": matched["public_map_url"],
            "note": "当日具体诊室及窗口请以主院区门诊大厅电子导诊屏、现场标识及检查单右上方地址为准。",
        },
    }
