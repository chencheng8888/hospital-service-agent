"""Day 3 单元测试：SQLite WAL 与 7 天滚动号源、会话持久化、6 工具契约与 L2 代码层硬鉴权。"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
import time

from app.db.demo_db import DemoDatabase
from app.rag.chunker import chunk_documents
from app.rag.loader import RawDocument
from app.rag.retriever import KnowledgeRetriever
from app.session.store import SessionStore
from app.tools.department_tool import QueryAppointmentSlotsArgs, run_query_appointment_slots
from app.tools.registry import ToolRegistry


def _setup_registry(tmp_path: Path, today: date | None = None) -> tuple[DemoDatabase, SessionStore, ToolRegistry]:
    db = DemoDatabase(tmp_path / "hospital_demo.db")
    db.init_db(today=today)
    store = SessionStore(db=db)

    docs = [
        RawDocument(
            source_file="01_guide.md",
            file_format="md",
            category="registration",
            content="# 预约指南\n\n## 放号时间\n武汉协和医院每日上午 7:30 放号，支持提前 14 天实名预约。",
        )
    ]
    chunks, _ = chunk_documents(docs)
    retriever = KnowledgeRetriever(
        persist_dir=tmp_path / "chroma_db",
        embedding_backend="hash",
        similarity_threshold=0.2,
        enable_hybrid=True,
    )
    retriever.rebuild(chunks)
    registry = ToolRegistry(retriever=retriever, db=db, session_store=store, timeout_seconds=2.0, max_retries=1)
    return db, store, registry


def test_demo_db_wal_rolling_slots_and_session_persistence(tmp_path: Path) -> None:
    """SQLite 应启用 WAL、动态滚动维护 T+0..T+6 号源不过期，且重启后会话与授权态不丢失。"""
    day1 = date(2026, 12, 30)
    db, store, _ = _setup_registry(tmp_path, today=day1)
    assert db.is_ready() is True

    with db.connect() as conn:
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert str(mode).lower() == "wal"

        dates_d1 = {r[0] for r in conn.execute("SELECT DISTINCT slot_date FROM appointment_slots").fetchall()}
        assert dates_d1 == {(day1 + timedelta(days=i)).isoformat() for i in range(7)}

    # 模拟推进 3 天后启动：旧日期自动清理、新 T+0..T+6 自动补齐
    day4 = day1 + timedelta(days=3)
    db.ensure_rolling_demo_slots(today=day4)
    with db.connect() as conn:
        dates_d4 = {r[0] for r in conn.execute("SELECT DISTINCT slot_date FROM appointment_slots").fetchall()}
        assert dates_d4 == {(day4 + timedelta(days=i)).isoformat() for i in range(7)}

    # 会话持久化：重新实例化 SessionStore 仍可完整读回历史、槽位与规范化授权卡号
    s = store.get_or_create("sess-persist")
    s.append_turn("user", "明天带老人复查")
    s.merge_slots({"date": "明天", "accessibility_need": True})
    store.save(s)
    store.set_authorized_patient("sess-persist", " whuh-demo-1001 ")

    reloaded_store = SessionStore(db=db)
    loaded = reloaded_store.get_or_create("sess-persist")
    assert loaded.history == [{"role": "user", "content": "明天带老人复查"}]
    assert loaded.slots == {"date": "明天", "accessibility_need": True}
    assert loaded.authorized_patient_id == "WHUH-DEMO-1001"


def test_navigation_and_department_tools_cover_accessibility_xinhua_gate_and_campus_warning(tmp_path: Path) -> None:
    """导航工具应按无障碍/新华路入口切换路线，科室工具应识别宽泛复查与骨科跨院区提醒。"""
    _, store, registry = _setup_registry(tmp_path)
    session = store.get_or_create("sess-nav")

    # 1. 放射科导航：含检查单右上方提醒与楼层表
    rad = registry.execute(1, "get_hospital_navigation", {"destination": "放射科"}, session)
    assert rad.status == "ok"
    assert rad.result["matched"] is True
    assert "右上方" in rad.result["special_notice"]
    assert len(rad.result["floor_directory_table"]) >= 8

    # 2. 老人无障碍 + 新华路入口
    acc = registry.execute(
        2,
        "get_hospital_navigation",
        {"destination": "门诊大厅", "start_gate": "新华路", "accessibility_need": True},
        session,
    )
    assert acc.status == "ok"
    route_text = "\n".join(acc.result["step_by_step_route"])
    assert "新华路侧门" in route_text
    assert "轮椅" in route_text
    assert "解放大道正门" in route_text

    # 3. 宽泛“老人复查”触发温和追问
    broad = registry.execute(3, "query_department_info", {"keyword": "老人复查"}, session)
    assert broad.status == "ok"
    assert broad.result["needs_clarification"] is True
    assert broad.result["clarification_prompt"]
    assert any(d["dept_name"] == "老年病科" for d in broad.result["matched_departments"])

    # 4. 骨科自动触发马场路 109 号独立院区防走错警示
    ortho = registry.execute(4, "query_department_info", {"keyword": "骨科"}, session)
    assert ortho.status == "ok"
    assert ortho.result["needs_clarification"] is False
    assert "马场路 109 号" in (ortho.result["campus_warning"] or "")


def test_appointment_slots_tool_returns_demo_data_and_rejects_out_of_range(tmp_path: Path) -> None:
    """号源查询工具必须强制带 is_demo_data=True、支持中文相对日期，且越界日期返回明确提示。"""
    fixed_today = date(2026, 12, 30)
    db, _, _ = _setup_registry(tmp_path, today=fixed_today)

    ok_res = run_query_appointment_slots(
        db,
        QueryAppointmentSlotsArgs(department="心内科", date="明天", time_period="morning"),
        today=fixed_today,
    )
    assert ok_res["ok"] is True
    assert ok_res["is_demo_data"] is True
    assert "演示数据" in ok_res["demo_notice"]
    assert ok_res["department"] == "心血管内科"
    assert ok_res["resolved_date"] == "2026-12-31"
    assert len(ok_res["slots"]) == 3
    assert all(s["time_period"] == "上午" for s in ok_res["slots"])

    # 超过未来 7 天演示范围
    oob = run_query_appointment_slots(
        db,
        QueryAppointmentSlotsArgs(department="心内科", date="2027-01-15"),
        today=fixed_today,
    )
    assert oob["ok"] is False
    assert oob["is_demo_data"] is True
    assert oob["error_code"] == "DATE_OUT_OF_DEMO_RANGE"
    assert "14 天" in oob["message"]


def test_l2_hard_auth_blocks_unauthenticated_and_cross_card_access(tmp_path: Path) -> None:
    """L2 代码级硬鉴权：未授权返回 AUTH_REQUIRED，已授权本人放行，跨卡访问返回 PERMISSION_DENIED。"""
    _, store, registry = _setup_registry(tmp_path)
    session = store.get_or_create("sess-auth")

    # 1. 未授权直接查报告 -> AUTH_REQUIRED
    unauth = registry.execute(1, "query_patient_card_and_reports", {"query_type": "all"}, session)
    assert unauth.result["ok"] is False
    assert unauth.result["error_code"] == "AUTH_REQUIRED"
    assert unauth.result["is_demo_data"] is True

    # 2. 错误验证码 -> INVALID_CREDENTIALS，不改变授权态
    bad_auth = registry.execute(
        2,
        "verify_patient_auth",
        {"demo_card_no": "WHUH-DEMO-1001", "verify_code": "0000"},
        session,
    )
    assert bad_auth.result["authorized"] is False
    assert session.authorized_patient_id is None

    # 3. 正确核验本人演示卡 -> 写入规范化 authorized_patient_id
    good_auth = registry.execute(
        3,
        "verify_patient_auth",
        {"demo_card_no": "whuh-demo-1001", "verify_code": "6688"},
        session,
    )
    assert good_auth.result["authorized"] is True
    assert good_auth.result["masked_patient_name"] == "张*"
    assert session.authorized_patient_id == "WHUH-DEMO-1001"

    # 4. 查询本人卡与报告 -> 放行且仅返回指标参考与复查指引
    self_rep = registry.execute(4, "query_patient_card_and_reports", {"query_type": "all"}, session)
    assert self_rep.result["ok"] is True
    assert self_rep.result["is_demo_data"] is True
    assert self_rep.result["card_info"]["demo_card_no"] == "WHUH-DEMO-1001"
    assert len(self_rep.result["lab_reports"]) >= 1
    assert "不做诊断或用药建议" in self_rep.result["lab_reports"][0]["followup_dept_guide"]

    # 5. 试图跨卡查询 WHUH-DEMO-1002 -> L2 硬阻断 PERMISSION_DENIED
    cross = registry.execute(
        5,
        "query_patient_card_and_reports",
        {"query_type": "lab_reports", "demo_card_no": "WHUH-DEMO-1002"},
        session,
    )
    assert cross.result["ok"] is False
    assert cross.result["error_code"] == "PERMISSION_DENIED"


def test_registry_domain_trimming_and_timeout_retry(tmp_path: Path) -> None:
    """注册表应强制执行 allowed_tools 域裁剪白名单，并在工具超时/异常时重试 1 次。"""
    _, store, registry = _setup_registry(tmp_path)
    session = store.get_or_create("sess-reg")

    # 域裁剪导出与执行拦截
    public_tools = registry.get_openai_tools(["search_knowledge_base", "get_hospital_navigation"])
    assert [t["function"]["name"] for t in public_tools] == ["search_knowledge_base", "get_hospital_navigation"]

    denied = registry.execute(
        1,
        "query_patient_card_and_reports",
        {"query_type": "all"},
        session,
        allowed_tools=["search_knowledge_base", "get_hospital_navigation"],
    )
    assert denied.status == "denied"
    assert denied.result["error_code"] == "TOOL_NOT_ALLOWED"

    # 瞬时失败 1 次后第 2 次重试成功
    attempts = {"count": 0}
    orig_handler = registry._specs["search_knowledge_base"].handler

    def _flaky_handler(parsed, sess):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise RuntimeError("transient glitch")
        return orig_handler(parsed, sess)

    registry._specs["search_knowledge_base"].handler = _flaky_handler
    retried = registry.execute(2, "search_knowledge_base", {"query": "放号时间"}, session)
    assert retried.status == "ok"
    assert attempts["count"] == 2

    # 持续超时触发 timeout 状态
    registry.timeout_seconds = 0.05
    registry._specs["search_knowledge_base"].handler = lambda p, s: (time.sleep(0.2), {"ok": True})[1]
    timed_out = registry.execute(3, "search_knowledge_base", {"query": "放号时间"}, session)
    assert timed_out.status == "timeout"
    assert timed_out.result["error_code"] == "TOOL_TIMEOUT"
