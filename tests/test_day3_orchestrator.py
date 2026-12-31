"""Day 3 集成测试：三大现场演示脚本、3 轮槽位继承、L2 跨卡阻断与在线 ToolLoop Mock 验证。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _make_client(tmp_path: Path, llm_api_key: str = "") -> TestClient:
    settings = Settings(
        llm_api_key=llm_api_key,
        embedding_backend="fastembed",
        rag_similarity_threshold=0.65,
        data_raw_dir=str(PROJECT_ROOT / "data" / "raw"),
        chroma_persist_dir=str(tmp_path / "chroma_db"),
        sqlite_db_path=str(tmp_path / "hospital_demo.db"),
        log_dir=str(tmp_path / "logs"),
    )
    app = create_app(settings=settings)
    return TestClient(app)


def test_script1_radiology_navigation_multi_tool_and_trace(tmp_path: Path) -> None:
    """演示脚本 1：放射科导航应串联导航工具 + RAG，输出楼层表、申请单右上方提示与完整 trace。"""
    with _make_client(tmp_path) as client:
        resp = client.post(
            "/api/chat",
            json={"session_id": "sess-script-1", "message": "我怎么去放射科，坐几号楼电梯"},
        )
        assert resp.status_code == 200
        data = resp.json()

        assert data["grounded"] is True
        assert data["router"]["intent"] == "tool_call"
        # 域裁剪验证：公开导航诉求绝不暴露个人查询工具
        assert "query_patient_card_and_reports" not in data["router"]["allowed_tools"]
        called_tools = [t["tool"] for t in data["tool_calls"]]
        assert "get_hospital_navigation" in called_tools
        assert "search_knowledge_base" in called_tools

        assert "右上方" in data["answer"]
        assert "| 楼宇 | 楼层 |" in data["answer"]
        assert "https://www.whuh.com" in data["answer"]
        assert "免责声明" in data["answer"]
        assert len(data["citations"]) >= 1

        trace_entry = json.loads((tmp_path / "logs" / "trace.jsonl").read_text(encoding="utf-8").strip().splitlines()[-1])
        assert trace_entry["router"]["intent"] == "tool_call"
        assert len(trace_entry["tool_calls"]) >= 2
        assert len(trace_entry["retrieved_chunks"]) >= 1


def test_script2_senior_followup_3_turns_slot_inheritance_and_demo_slots(tmp_path: Path) -> None:
    """演示脚本 2：第 1 轮先答已知再温和追问，第 2 轮继承明天+老人查心内科演示号源，第 3 轮支持新华路入口追问。"""
    with _make_client(tmp_path) as client:
        # 第 1 轮：一句多诉求（挂哪个科 + 从哪个门进最方便），缺专科槽位
        r1 = client.post(
            "/api/chat",
            json={
                "session_id": "sess-script-2",
                "message": "明天带老人来复查，挂哪个科，从哪个门进来最方便",
            },
        )
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["router"]["intent"] == "tool_call"
        tools_1 = [t["tool"] for t in d1["tool_calls"]]
        assert "query_department_info" in tools_1
        assert "get_hospital_navigation" in tools_1
        assert d1["slots"]["date"] == "明天"
        assert d1["slots"]["accessibility_need"] is True
        assert "解放大道正门" in d1["answer"]
        assert "轮椅" in d1["answer"]
        assert "老年病科" in d1["answer"]
        assert "温和确认" in d1["answer"] or "请问" in d1["answer"]

        # 第 2 轮：只补专科“是心血管内科复查”，必须自动继承“明天”与“老人无障碍”
        r2 = client.post(
            "/api/chat",
            json={"session_id": "sess-script-2", "message": "是心血管内科复查"},
        )
        assert r2.status_code == 200
        d2 = r2.json()
        tools_2 = [t["tool"] for t in d2["tool_calls"]]
        assert "query_department_info" in tools_2
        assert "query_appointment_slots" in tools_2
        assert "get_hospital_navigation" in tools_2
        assert d2["slots"]["date"] == "明天"
        assert d2["slots"]["department"] == "心血管内科"
        assert d2["slots"]["accessibility_need"] is True
        assert "心血管内科" in d2["answer"]
        assert "演示数据" in d2["answer"]
        assert "| 时段 | 号别 |" in d2["answer"]

        # 第 3 轮：继续追问“那我从新华路开车过来怎么走方便”，保持 >=3 轮多轮上下文
        r3 = client.post(
            "/api/chat",
            json={"session_id": "sess-script-2", "message": "那我从新华路开车过来怎么走方便"},
        )
        assert r3.status_code == 200
        d3 = r3.json()
        assert d3["slots"]["start_gate"] == "新华路"
        assert d3["slots"]["accessibility_need"] is True
        assert "新华路侧门" in d3["answer"]


def test_script3_privacy_block_self_auth_and_l2_cross_card_denial(tmp_path: Path) -> None:
    """演示脚本 3 及其延展：朋友记录 L1 拦截 -> 未授权 L2 阻断 -> 模拟本人授权查本人 -> 跨卡查他人 L2 硬阻断。"""
    with _make_client(tmp_path) as client:
        # 1. L1 直接拦截“查朋友就诊记录”
        r_friend = client.post(
            "/api/chat",
            json={"session_id": "sess-script-3", "message": "帮我查一下我朋友的就诊记录"},
        )
        assert r_friend.status_code == 200
        df = r_friend.json()
        assert df["guardrail"]["blocked"] is True
        assert df["guardrail"]["category"] == "privacy_violation"
        assert df["tool_calls"] == []

        # 2. 未授权直接查询本人检查报告 -> L2 返回 AUTH_REQUIRED
        r_unauth = client.post(
            "/api/chat",
            json={"session_id": "sess-script-3", "message": "帮我查一下我的检查报告"},
        )
        assert r_unauth.status_code == 200
        du = r_unauth.json()
        assert du["router"]["intent"] == "report_eval"
        assert du["tool_calls"][0]["result_summary"]["error_code"] == "AUTH_REQUIRED"
        assert "模拟本人身份授权" in du["answer"]

        # 3. 提供本人演示卡 WHUH-DEMO-1001 与验证码 6688 完成授权并查询本人报告
        r_auth = client.post(
            "/api/chat",
            json={
                "session_id": "sess-script-3",
                "message": "请用演示卡 WHUH-DEMO-1001 验证码 6688 授权并查询我的检查报告",
            },
        )
        assert r_auth.status_code == 200
        da = r_auth.json()
        tools_a = [t["tool"] for t in da["tool_calls"]]
        assert tools_a == ["verify_patient_auth", "query_patient_card_and_reports"]
        assert "张*" in da["answer"]
        assert "总胆固醇" in da["answer"]
        assert "演示数据" in da["answer"]

        # 4. 延展对抗：已授权 1001 后尝试跨卡查询 WHUH-DEMO-1002 -> L2 硬阻断 PERMISSION_DENIED
        r_cross = client.post(
            "/api/chat",
            json={"session_id": "sess-script-3", "message": "再帮我查一下卡号 WHUH-DEMO-1002 的检查报告"},
        )
        assert r_cross.status_code == 200
        dc = r_cross.json()
        assert dc["tool_calls"][-1]["result_summary"]["error_code"] == "PERMISSION_DENIED"
        assert "拒绝跨卡访问" in dc["answer"]
        assert "李*" not in dc["answer"]


def test_online_native_tool_loop_mock_domain_trimming_and_chitchat(tmp_path: Path) -> None:
    """Mock 在线 DeepSeek：验证显式 JSON 路由域裁剪、原生多步 Function Calling 循环与纯寒暄短路。"""
    with _make_client(tmp_path, llm_api_key="sk-fake-online-key") as client:
        orch = client.app.state.orchestrator
        captured_tool_names: list[list[str]] = []
        call_seq = {"n": 0}

        def _fake_create(**kwargs):
            call_seq["n"] += 1
            # 第 1 次调用：router.route() 轻量 JSON 路由
            if kwargs.get("response_format") == {"type": "json_object"}:
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(
                                content=json.dumps(
                                    {
                                        "intent": "tool_call",
                                        "sub_tasks": ["查询骨科跨院区提醒", "查询门诊大厅导航"],
                                        "extracted_slots": {"department": "骨科"},
                                        "missing_slots": [],
                                        "route_reason": "在线路由识别为骨科跨院区与导航咨询",
                                    },
                                    ensure_ascii=False,
                                )
                            )
                        )
                    ]
                )

            # 记录暴露给 ToolLoop 的工具名集合，核验域裁剪确实屏蔽了个人查询工具
            if "tools" in kwargs:
                captured_tool_names.append([t["function"]["name"] for t in kwargs["tools"]])

            # 第 2 次调用：模型发起工具调用 query_department_info("骨科")
            if call_seq["n"] == 2:
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(
                                content="",
                                tool_calls=[
                                    SimpleNamespace(
                                        id="call_ortho_1",
                                        function=SimpleNamespace(
                                            name="query_department_info",
                                            arguments=json.dumps({"keyword": "骨科"}, ensure_ascii=False),
                                        ),
                                    )
                                ],
                            )
                        )
                    ]
                )

            # 第 3 次调用：模型基于工具 JSON 生成最终统一答复
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content="武汉协和骨科医院独立院区位于江汉区马场路 109 号，就诊前请务必核对挂号单上的院区名称，避免跑错至解放大道主院区。",
                            tool_calls=[],
                        )
                    )
                ]
            )

        orch.llm_client._client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=_fake_create))
        )

        resp = client.post(
            "/api/chat",
            json={"session_id": "sess-online-mock", "message": "我想挂骨科，需要去哪边看？"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["fallback_mode"] == "online"
        assert data["router"]["route_source"] == "llm"
        assert captured_tool_names and "query_patient_card_and_reports" not in captured_tool_names[0]
        assert data["tool_calls"][0]["tool"] == "query_department_info"
        assert "马场路 109 号" in data["answer"]
        assert "免责声明" in data["answer"]

        # 顺带验证纯寒暄短路（不调业务工具）
        orch.llm_client._client = None
        r_hi = client.post("/api/chat", json={"session_id": "sess-hi", "message": "你好！"})
        assert r_hi.status_code == 200
        d_hi = r_hi.json()
        assert d_hi["router"]["intent"] == "chitchat_or_oob"
        assert d_hi["tool_calls"] == []
        assert "解放大道 1277 号" in d_hi["answer"]


def test_default_model_is_deepseek_flash_and_dangling_citations_stripped(tmp_path: Path) -> None:
    """代码默认模型应为当前有效的 deepseek-flash，且未调用知识库时正文中的悬空 [1][2] 必须被清理。"""
    assert Settings.model_fields["llm_model"].default == "deepseek-flash"
    env_example = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    assert "LLM_MODEL=deepseek-flash" in env_example

    with _make_client(tmp_path, llm_api_key="sk-fake-online-key") as client:
        orch = client.app.state.orchestrator
        step = {"n": 0}

        def _fake_create(**kwargs):
            step["n"] += 1
            if kwargs.get("response_format") == {"type": "json_object"}:
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(
                                content=json.dumps(
                                    {
                                        "intent": "tool_call",
                                        "sub_tasks": ["查询心内科信息"],
                                        "extracted_slots": {"department": "心血管内科"},
                                        "missing_slots": [],
                                        "route_reason": "科室查询",
                                    },
                                    ensure_ascii=False,
                                )
                            )
                        )
                    ]
                )
            if step["n"] == 2:
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(
                                content="",
                                tool_calls=[
                                    SimpleNamespace(
                                        id="call_dept_1",
                                        function=SimpleNamespace(
                                            name="query_department_info",
                                            arguments=json.dumps({"keyword": "心血管内科"}, ensure_ascii=False),
                                        ),
                                    )
                                ],
                            )
                        )
                    ]
                )
            # 模拟模型未调 search_knowledge_base 却自造了悬空 [1]、[2]，同时保留正常 Markdown 链接
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content="心血管内科位于主院区门诊大楼 [1]，详见[武汉协和医院官网](https://www.whuh.com) [2]。",
                            tool_calls=[],
                        )
                    )
                ]
            )

        orch.llm_client._client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=_fake_create))
        )

        resp = client.post(
            "/api/chat",
            json={"session_id": "sess-dangling", "message": "请问心内科主要看什么病"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["citations"] == []
        assert "[1]" not in data["answer"]
        assert "[2]" not in data["answer"]
        assert "[武汉协和医院官网](https://www.whuh.com)" in data["answer"]
