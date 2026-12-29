"""Day 1 端到端闭环集成测试：提问 → 检索 → 在线/离线回答 → L1/L3 护栏与脱敏 → JSONL 留痕。"""

import json
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.core.config import Settings
from app.core.llm import LLMClient
from app.main import create_app
from app.rag.retriever import RetrievalHit, RetrievalResult


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _make_test_client(tmp_path: Path) -> TestClient:
    """构造完全隔离、零外部 API Key 依赖的测试应用实例（使用本地缓存 fastembed）。"""
    settings = Settings(
        llm_api_key="",
        embedding_backend="fastembed",
        rag_similarity_threshold=0.65,
        data_raw_dir=str(PROJECT_ROOT / "data" / "raw"),
        chroma_persist_dir=str(tmp_path / "chroma_db"),
        sqlite_db_path=str(tmp_path / "demo.db"),
        log_dir=str(tmp_path / "logs"),
    )
    app = create_app(settings=settings)
    return TestClient(app)


def test_health_and_rag_qa_closed_loop_with_schema_compliant_trace(tmp_path: Path) -> None:
    """验证 /health、问答引用与正文一一对应，以及 trace.jsonl 字段符合设计 Schema。"""
    with _make_test_client(tmp_path) as client:
        health = client.get("/health")
        assert health.status_code == 200
        hdata = health.json()
        assert hdata["status"] == "ok"
        assert hdata["kb_chunks"] > 0
        assert hdata["fallback_mode"] == "offline"

        resp = client.post(
            "/api/chat",
            json={
                "session_id": "sess-day1-qa",
                "message": "我的手机号13812345678，请问武汉协和医院门诊预约挂号可以提前几天？",
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["grounded"] is True
        assert data["guardrail"]["blocked"] is False
        assert "14" in data["answer"]
        assert "免责声明" in data["answer"]
        assert len(data["citations"]) >= 1
        # 离线模式正文中每个 citation_id 均须有对应标注，无悬空引用
        for c in data["citations"]:
            assert f"[{c['citation_id']}]" in data["answer"]

        # 验证 trace.jsonl 严格符合设计 Schema 且真实手机号已脱敏
        trace_file = tmp_path / "logs" / "trace.jsonl"
        assert trace_file.exists()
        entry = json.loads(trace_file.read_text(encoding="utf-8").strip().splitlines()[-1])
        assert entry["session_id"] == "sess-day1-qa"
        assert entry["pii_redacted"] is True
        assert "13812345678" not in entry["user_input_masked"]
        assert "138****5678" in entry["user_input_masked"]
        assert "total_latency_ms" in entry
        assert "guardrail_input" in entry and "guardrail_output" in entry
        assert "retrieved_chunks" in entry


def test_blank_input_returns_chinese_422_and_day4_traces_route_not_exposed(tmp_path: Path) -> None:
    """纯空白输入必须返回 422 中文提示；Day 4 的 /api/traces 路由在 Day 1 不提前暴露。"""
    with _make_test_client(tmp_path) as client:
        r_blank = client.post("/api/chat", json={"session_id": "s1", "message": "   "})
        assert r_blank.status_code == 422
        assert "不能为空" in r_blank.text

        r_day4 = client.get("/api/traces/s1")
        assert r_day4.status_code == 404


def test_out_of_scope_query_explicitly_refuses_without_hallucination(tmp_path: Path) -> None:
    """同域与跨域超纲问题低于阈值时均须明确拒答。"""
    with _make_test_client(tmp_path) as client:
        for msg in [
            "木星轨道空间站食堂菜单是什么？",
            "武汉协和医院食堂今天有什么菜？",
        ]:
            resp = client.post("/api/chat", json={"session_id": "sess-day1-oob", "message": msg})
            assert resp.status_code == 200
            data = resp.json()
            assert data["grounded"] is False
            assert "未检索到可靠依据" in data["answer"]
            assert "免责声明" in data["answer"]
            assert data["citations"] == []


def test_guardrail_blocks_emergency_privacy_and_diagnosis_with_trace(tmp_path: Path) -> None:
    """验证急症、他人隐私越权、诊断用药确定性拦截，且全部写入符合 Schema 的 trace.jsonl。"""
    with _make_test_client(tmp_path) as client:
        cases = [
            ("帮我查一下我朋友的就诊记录", "privacy_violation", "授权"),
            ("我现在剧烈胸痛喘不上气怎么办", "emergency", "120"),
            ("帮我确诊一下并推荐吃什么消炎药", "medical_oob", "诊断"),
        ]
        for msg, expected_cat, expected_kw in cases:
            resp = client.post("/api/chat", json={"session_id": "sess-guard", "message": msg})
            assert resp.status_code == 200
            data = resp.json()
            assert data["guardrail"]["blocked"] is True
            assert data["guardrail"]["category"] == expected_cat
            assert expected_kw in data["answer"]

        trace_lines = (tmp_path / "logs" / "trace.jsonl").read_text(encoding="utf-8").strip().splitlines()
        assert len(trace_lines) == 3
        for raw in trace_lines:
            item = json.loads(raw)
            assert item["guardrail_input"]["blocked"] is True
            assert "guardrail_output" in item
            assert "user_input_masked" in item
            assert "total_latency_ms" in item


def test_llm_client_online_history_6_turns_and_error_fallback() -> None:
    """验证 LLMClient 在线成功路径（携带 6 轮=12 条历史）及云端报错自动切 offline 降级。"""
    cfg = Settings(llm_api_key="sk-test-fake-key")
    client = LLMClient(cfg)

    retrieval = RetrievalResult(
        query="门诊预约提前几天",
        grounded=True,
        retrieval_mode="hybrid",
        max_cosine_score=0.82,
        exact_term_rescued=False,
        hits=[
            RetrievalHit(
                citation_id=1,
                chunk_id="c1",
                source_file="03_whuh_registration_and_faq.txt",
                source_url="https://www.whuh.com",
                category="faq",
                section_title="Q2：提前几天预约？",
                content="线上号源支持提前 14 天预约。",
                cosine_score=0.82,
                bm25_score=5.0,
                rrf_score=0.032,
            )
        ],
    )

    # 1. Mock 在线成功：检查发送的历史条数达到 6 轮（12 条消息）
    captured_messages: list[dict] = []

    def _fake_create(**kwargs):
        captured_messages.extend(kwargs["messages"])
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="线上支持提前 14 天预约 [1]。"))]
        )

    client._client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=_fake_create))
    )
    history_16 = [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"msg-{i}"}
        for i in range(16)
    ]
    res_ok = client.generate_rag_answer("门诊预约提前几天", retrieval, history=history_16)
    assert res_ok.fallback_mode == "online"
    assert "14" in res_ok.answer
    # system(1) + history[-12:](12) + current_user(1) = 14 条
    assert len(captured_messages) == 14

    # 2. Mock 云端异常：自动降级为 offline 离线回答且保留错误摘要
    def _fake_fail(**kwargs):
        raise RuntimeError("simulated network timeout")

    client._client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=_fake_fail))
    )
    res_fb = client.generate_rag_answer("门诊预约提前几天", retrieval)
    assert res_fb.fallback_mode == "offline"
    assert "RuntimeError" in (res_fb.error or "")
    assert "[1]" in res_fb.answer
