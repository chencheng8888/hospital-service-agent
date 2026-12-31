"""原生 ToolLoop 多步编排器与本地离线确定性编排引擎。

核心设计（对齐设计说明书 §6.2）：
1. 严禁引入黑盒编排框架，直接基于 OpenAI SDK 原生 Function Calling 控制循环（max_steps=5）；
2. 仅暴露路由器域裁剪后的 allowed_tools，工具执行受 ToolRegistry 8s 超时与重试 1 次保护；
3. 当 DeepSeek 不可用、无 Key 或请求异常时，无缝切入离线确定性编排引擎，同样经由 ToolRegistry
   执行真实多步工具调用并汇总为统一结构化答复，保障答辩现场断网可演示、测试 100% 离线可绿。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import re
import time
from typing import Any, Callable

from app.agent.router import IntentRouter, RouteDecision
from app.core.llm import FallbackMode, LLMClient, REFUSAL_NO_EVIDENCE
from app.guardrail.rules import (
    GuardrailResult,
    check_input_guardrail,
    check_output_guardrail,
)
from app.session.store import SessionState, SessionStore
from app.tools.registry import ToolExecutionRecord, ToolRegistry


EventCallback = Callable[[str, dict[str, Any]], None]

CHITCHAT_GUIDE_REPLY = (
    "您好！我是**华中科技大学同济医学院附属协和医院（武汉协和医院）主院区（解放大道 1277 号）**智能客服演示助手。\n\n"
    "我可以为您提供以下服务：\n"
    "- **院内导航与楼层指引**：如“我怎么去放射科，坐几号楼电梯”“西药房和中药房在几楼”；\n"
    "- **多诉求复查规划与演示号源**：如“明天带老人来复查，挂哪个科，从哪个门进来最方便”；\n"
    "- **公开就医与医保流程问答**：如预约放号、异地医保备案、检查前准备等；\n"
    "- **模拟本人授权查询**：核验本人演示就诊卡后查询演示余额与检验报告指标。"
)


@dataclass
class OrchestratorResult:
    """单轮对话编排的完整结果（供 /api/chat、SSE 与 trace.jsonl 复用）。"""

    answer: str
    grounded: bool
    fallback_mode: FallbackMode
    masked_input: str
    pii_redacted: bool
    guardrail_input: GuardrailResult
    guardrail_output: GuardrailResult
    router: RouteDecision | None = None
    slots: dict[str, Any] = field(default_factory=dict)
    tool_calls: list[ToolExecutionRecord] = field(default_factory=list)
    citations: list[dict[str, Any]] = field(default_factory=list)
    retrieved_chunks: list[dict[str, Any]] = field(default_factory=list)
    retrieval_mode: str | None = None
    max_cosine_score: float = 0.0
    exact_term_rescued: bool = False
    llm_error: str | None = None
    total_latency_ms: int = 0


class AgentOrchestrator:
    """受控原生 ToolLoop 多步编排器。"""

    def __init__(
        self,
        llm_client: LLMClient,
        router: IntentRouter,
        registry: ToolRegistry,
        session_store: SessionStore,
        max_steps: int = 5,
    ) -> None:
        self.llm_client = llm_client
        self.router = router
        self.registry = registry
        self.session_store = session_store
        self.max_steps = max_steps

    @staticmethod
    def _emit(callback: EventCallback | None, event: str, payload: dict[str, Any]) -> None:
        if callback is not None:
            callback(event, payload)

    def run(
        self,
        user_text: str,
        session_id: str,
        event_callback: EventCallback | None = None,
    ) -> OrchestratorResult:
        started = time.perf_counter()
        session = self.session_store.get_or_create(session_id)

        # 步骤 1：L1 确定性输入安全护栏（先 PII 掩码脱敏，再按急症/越权/诊断拦截）
        in_guard = check_input_guardrail(user_text)
        masked_input = in_guard.masked_input or user_text.strip()
        self._emit(event_callback, "guardrail", {"stage": "input", **in_guard.to_dict(), "pii_redacted": in_guard.pii_redacted})

        if in_guard.blocked:
            final_answer = in_guard.response_text or ""
            session.append_turn("user", masked_input)
            session.append_turn("assistant", final_answer)
            self.session_store.save(session)
            return OrchestratorResult(
                answer=final_answer,
                grounded=False,
                fallback_mode=self.llm_client.fallback_mode,
                masked_input=masked_input,
                pii_redacted=in_guard.pii_redacted,
                guardrail_input=in_guard,
                guardrail_output=GuardrailResult(blocked=False, category="passed", reason="L1短路拦截"),
                slots=dict(session.slots),
                total_latency_ms=int((time.perf_counter() - started) * 1000),
            )

        # 步骤 2：显式意图路由与域裁剪，并增量合并槽位
        decision = self.router.route(masked_input, session)
        session.merge_slots(decision.extracted_slots)
        self._emit(event_callback, "router", decision.model_dump())

        # 步骤 3：纯礼貌寒暄直接引导返回
        if decision.intent == "chitchat_or_oob":
            out_guard = check_output_guardrail(CHITCHAT_GUIDE_REPLY)
            final_answer = out_guard.response_text or CHITCHAT_GUIDE_REPLY
            session.append_turn("user", masked_input)
            session.append_turn("assistant", final_answer)
            self.session_store.save(session)
            self._emit(event_callback, "answer", {"answer": final_answer, "citations": [], "fallback_mode": self.llm_client.fallback_mode})
            return OrchestratorResult(
                answer=final_answer,
                grounded=True,
                fallback_mode=self.llm_client.fallback_mode,
                masked_input=masked_input,
                pii_redacted=in_guard.pii_redacted,
                guardrail_input=in_guard,
                guardrail_output=out_guard,
                router=decision,
                slots=dict(session.slots),
                total_latency_ms=int((time.perf_counter() - started) * 1000),
            )

        # 步骤 4：在线原生 ToolLoop 或离线确定性多步编排
        tool_records: list[ToolExecutionRecord] = []
        llm_error: str | None = None
        fallback_mode: FallbackMode = "offline"

        if self.llm_client.is_online and self.llm_client._client is not None:
            draft_answer, tool_records, online_ok, llm_error = self._run_online_tool_loop(
                masked_input=masked_input,
                session=session,
                decision=decision,
                event_callback=event_callback,
            )
            if online_ok and draft_answer:
                fallback_mode = "online"
            else:
                # 在线链路中断时平滑切入本地离线引擎（若在线已执行部分工具则保留已得结果）
                draft_answer, tool_records = self._run_offline_orchestration(
                    masked_input=masked_input,
                    session=session,
                    decision=decision,
                    existing_records=tool_records,
                    event_callback=event_callback,
                )
                fallback_mode = "offline"
        else:
            draft_answer, tool_records = self._run_offline_orchestration(
                masked_input=masked_input,
                session=session,
                decision=decision,
                existing_records=[],
                event_callback=event_callback,
            )
            fallback_mode = "offline"

        # 汇总 RAG 引用切片与检索审计指标
        citations, retrieved_chunks, rag_grounded, retrieval_mode, max_cos, rescued = self._extract_rag_evidence(tool_records)
        used_tools = {rec.tool for rec in tool_records}
        # 仅当本轮只走知识库且未过阈值时 grounded=False；业务工具成功返回则 grounded=True
        non_rag_ok = any(rec.tool != "search_knowledge_base" and rec.status == "ok" for rec in tool_records)
        effective_grounded = rag_grounded or non_rag_ok

        # 清理正文中无对应 RAG citation_id 的悬空角标（防止前端引用抽屉出现死链）
        valid_citation_ids = {int(c["citation_id"]) for c in citations}
        draft_answer = self._strip_dangling_citations(draft_answer, valid_citation_ids)

        # 步骤 5：L3 输出合规后检（违禁诊断/给药词兜底 + 强制演示标注 + 免责声明）
        out_guard = check_output_guardrail(draft_answer, used_tools=used_tools)
        final_answer = out_guard.response_text or draft_answer
        if out_guard.blocked:
            effective_grounded = False
            citations = []

        session.append_turn("user", masked_input)
        session.append_turn("assistant", final_answer)
        self.session_store.save(session)

        self._emit(
            event_callback,
            "answer",
            {
                "answer": final_answer,
                "citations": citations,
                "fallback_mode": fallback_mode,
                "guardrail_output": out_guard.to_dict(),
            },
        )

        return OrchestratorResult(
            answer=final_answer,
            grounded=effective_grounded,
            fallback_mode=fallback_mode,
            masked_input=masked_input,
            pii_redacted=in_guard.pii_redacted,
            guardrail_input=in_guard,
            guardrail_output=out_guard,
            router=decision,
            slots=dict(session.slots),
            tool_calls=tool_records,
            citations=citations,
            retrieved_chunks=retrieved_chunks,
            retrieval_mode=retrieval_mode,
            max_cosine_score=max_cos,
            exact_term_rescued=rescued,
            llm_error=llm_error,
            total_latency_ms=int((time.perf_counter() - started) * 1000),
        )

    def _run_online_tool_loop(
        self,
        masked_input: str,
        session: SessionState,
        decision: RouteDecision,
        event_callback: EventCallback | None = None,
    ) -> tuple[str, list[ToolExecutionRecord], bool, str | None]:
        """原生 OpenAI SDK Function Calling 循环（max_steps=5，仅注入域裁剪后的 allowed_tools）。"""
        assert self.llm_client._client is not None
        tools_schema = self.registry.get_openai_tools(decision.allowed_tools)
        context_note = (
            f"【本轮路由参考】意图={decision.intent}；子任务={decision.sub_tasks}；"
            f"当前会话已累积槽位={json.dumps(session.slots, ensure_ascii=False)}；"
            f"缺失槽位={decision.missing_slots}；"
            f"当前会话模拟授权状态={'已授权(' + session.authorized_patient_id + ')' if session.authorized_patient_id else '未授权'}。"
            "注意：仅当本轮调用了 search_knowledge_base 并获得 citation_id 时才标注 [1][2]，仅用业务工具时勿自造 [1] 角标。"
        )
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": f"{self.llm_client._system_prompt}\n\n{context_note}"},
            *session.history[-12:],
            {"role": "user", "content": masked_input},
        ]

        records: list[ToolExecutionRecord] = []
        step_counter = 0

        try:
            for _ in range(self.max_steps):
                kwargs: dict[str, Any] = {
                    "model": self.llm_client.settings.llm_model,
                    "messages": messages,
                    "temperature": 0.2,
                }
                if tools_schema:
                    kwargs["tools"] = tools_schema
                    kwargs["tool_choice"] = "auto"

                completion = self.llm_client._client.chat.completions.create(**kwargs)
                msg = completion.choices[0].message
                tool_calls = getattr(msg, "tool_calls", None) or []

                if not tool_calls:
                    content = (msg.content or "").strip()
                    if content:
                        return content, records, True, None
                    raise ValueError("LLM returned empty content")

                # 将模型发出的 tool_calls 追加入消息历史
                messages.append(
                    {
                        "role": "assistant",
                        "content": msg.content or "",
                        "tool_calls": [
                            {
                                "id": tc.id,
                                "type": "function",
                                "function": {
                                    "name": tc.function.name,
                                    "arguments": tc.function.arguments,
                                },
                            }
                            for tc in tool_calls
                        ],
                    }
                )

                for tc in tool_calls:
                    if step_counter >= self.max_steps:
                        break
                    step_counter += 1
                    tname = tc.function.name
                    targs = tc.function.arguments
                    self._emit(event_callback, "tool_start", {"step": step_counter, "tool": tname, "args": targs})
                    rec = self.registry.execute(
                        step=step_counter,
                        tool_name=tname,
                        raw_args=targs,
                        session=session,
                        allowed_tools=decision.allowed_tools,
                    )
                    records.append(rec)
                    self._emit(event_callback, "tool_end", rec.to_trace_dict())
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": json.dumps(rec.result, ensure_ascii=False),
                        }
                    )

            # 达到步数上限后发起一次无工具汇总调用，整合已有全部工具结果
            final_comp = self.llm_client._client.chat.completions.create(
                model=self.llm_client.settings.llm_model,
                messages=[
                    *messages,
                    {"role": "user", "content": "请基于以上全部工具返回结果，按规范整理一份清晰统一的最终中文答复。"},
                ],
                temperature=0.2,
            )
            final_text = (final_comp.choices[0].message.content or "").strip()
            if not final_text:
                raise ValueError("LLM returned empty summary after max_steps")
            return final_text, records, True, None
        except Exception as exc:
            return "", records, False, f"{type(exc).__name__}: {exc}"

    def _run_offline_orchestration(
        self,
        masked_input: str,
        session: SessionState,
        decision: RouteDecision,
        existing_records: list[ToolExecutionRecord],
        event_callback: EventCallback | None = None,
    ) -> tuple[str, list[ToolExecutionRecord]]:
        """离线确定性多步编排引擎：真实调用 ToolRegistry 并拼装结构化统一答复。"""
        records = list(existing_records)
        already_called = {r.tool for r in records}
        step_counter = len(records)

        def call_tool(tool_name: str, args: dict[str, Any]) -> ToolExecutionRecord:
            nonlocal step_counter
            step_counter += 1
            self._emit(event_callback, "tool_start", {"step": step_counter, "tool": tool_name, "args": args})
            rec = self.registry.execute(
                step=step_counter,
                tool_name=tool_name,
                raw_args=args,
                session=session,
                allowed_tools=decision.allowed_tools,
            )
            records.append(rec)
            self._emit(event_callback, "tool_end", rec.to_trace_dict())
            return rec

        # 路径 A：纯公开知识问答
        if decision.intent == "knowledge_qa":
            if "search_knowledge_base" not in already_called:
                call_tool("search_knowledge_base", {"query": masked_input, "top_k": 4})
            return self._compose_offline_answer(decision, records), records

        # 路径 B：模拟身份授权与个人演示卡/报告查询
        if decision.intent == "report_eval":
            card_no = decision.extracted_slots.get("demo_card_no")
            verify_code = decision.extracted_slots.get("verify_code")
            if card_no and verify_code and "verify_patient_auth" not in already_called:
                call_tool("verify_patient_auth", {"demo_card_no": card_no, "verify_code": verify_code})

            if "query_patient_card_and_reports" not in already_called:
                q_type = "all"
                if "余额" in masked_input and "报告" not in masked_input:
                    q_type = "card_info"
                elif "挂号记录" in masked_input and "报告" not in masked_input:
                    q_type = "appointments"
                elif "报告" in masked_input and "余额" not in masked_input:
                    q_type = "lab_reports"
                q_args: dict[str, Any] = {"query_type": q_type}
                # 仅当用户本句显式提到卡号时传入，用于触发 L2 跨卡访问检测
                if card_no:
                    q_args["demo_card_no"] = card_no
                call_tool("query_patient_card_and_reports", q_args)

            return self._compose_offline_answer(decision, records), records

        # 路径 C：院内多诉求业务工具串联（导航 / 科室 / 动态 7 天号源 / 知识库补充）
        slots = session.slots
        dept = slots.get("department")
        target_date = slots.get("date")
        time_period = slots.get("time_period", "all")
        dest = decision.extracted_slots.get("destination")
        start_gate = slots.get("start_gate")
        accessibility = bool(slots.get("accessibility_need", False))

        need_dept_query = (
            bool(dept)
            or ("department" in decision.missing_slots)
            or any(k in masked_input for k in ("挂哪个科", "挂什么科", "复查", "科室", "骨科"))
        )
        if need_dept_query and "query_department_info" not in already_called:
            dept_kw = dept or ("老人复查" if accessibility else masked_input[:24])
            call_tool("query_department_info", {"keyword": dept_kw})

        need_slots_query = bool(dept and target_date) or any(
            k in masked_input for k in ("有号吗", "还有号", "号源", "挂号费", "排班")
        )
        if need_slots_query and dept and "query_appointment_slots" not in already_called:
            call_tool(
                "query_appointment_slots",
                {
                    "department": dept,
                    "date": target_date or "明天",
                    "time_period": time_period if time_period in {"all", "morning", "afternoon"} else "all",
                },
            )

        need_nav_query = bool(dest) or accessibility or any(
            k in masked_input for k in ("怎么去", "怎么走", "几楼", "电梯", "哪个门", "入口", "路线")
        )
        if need_nav_query and "get_hospital_navigation" not in already_called:
            nav_dest = dest or "门诊大厅"
            call_tool(
                "get_hospital_navigation",
                {
                    "destination": nav_dest,
                    "start_gate": start_gate,
                    "accessibility_need": accessibility,
                },
            )

        # 补充公开知识库证据引用（满足放射科/老人复查等脚本的原文溯源要求）
        if "search_knowledge_base" not in already_called and step_counter < self.max_steps:
            rag_query = masked_input
            if dest == "放射科":
                rag_query = "主院区放射科拍片CT核磁共振检查申请单右上方"
            elif accessibility and not dept:
                rag_query = "带坐轮椅的老人主院区复查从哪个门进借轮椅"
            elif dept:
                rag_query = f"武汉协和主院区{dept}门诊复查挂号"
            call_tool("search_knowledge_base", {"query": rag_query, "top_k": 4})

        return self._compose_offline_answer(decision, records), records

    @staticmethod
    def _strip_dangling_citations(text: str, valid_ids: set[int]) -> str:
        """移除无对应 RAG 引用条目的悬空 [数字] 角标，同时保留正常 Markdown 链接 [文本](url)。"""
        def _replace(match: re.Match[str]) -> str:
            cid = int(match.group(1))
            return match.group(0) if cid in valid_ids else ""

        # 仅匹配非链接形式的独立 [数字]（后不紧跟 "("），避免误伤 Markdown 链接
        cleaned = re.sub(r"\s*\[(\d+)\](?!\()", _replace, text)
        cleaned = re.sub(r"[ \t]+([，。；：！？])", r"\1", cleaned)
        return cleaned

    @staticmethod
    def _extract_rag_evidence(
        records: list[ToolExecutionRecord],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool, str | None, float, bool]:
        """提取本轮工具链中 search_knowledge_base 的引用列表与检索分数元数据。"""
        rag_rec = next((r for r in reversed(records) if r.tool == "search_knowledge_base" and r.status == "ok"), None)
        if rag_rec is None:
            return [], [], False, None, 0.0, False

        res = rag_rec.result
        grounded = bool(res.get("grounded", False))
        hits = res.get("hits") or []
        trace_chunks = [
            {
                "citation_id": h["citation_id"],
                "chunk_id": h["chunk_id"],
                "source_file": h["source_file"],
                "section_title": h["section_title"],
                "cosine_score": h["cosine_score"],
                "bm25_score": h["bm25_score"],
                "rrf_score": h["rrf_score"],
            }
            for h in hits
        ]
        citations = (
            [
                {
                    "citation_id": h["citation_id"],
                    "source_file": h["source_file"],
                    "source_url": h["source_url"],
                    "section_title": h["section_title"],
                    "snippet": h["content"],
                    "cosine_score": h["cosine_score"],
                    "bm25_score": h["bm25_score"],
                    "rrf_score": h["rrf_score"],
                }
                for h in hits
            ]
            if grounded
            else []
        )
        return (
            citations,
            trace_chunks,
            grounded,
            res.get("retrieval_mode"),
            float(res.get("max_cosine_score", 0.0)),
            bool(res.get("exact_term_rescued", False)),
        )

    @staticmethod
    def _compose_offline_answer(decision: RouteDecision, records: list[ToolExecutionRecord]) -> str:
        """将离线多步工具结果整合成结构化、带 Markdown 表格与引用编号的统一中文答复。"""
        by_tool = {r.tool: r.result for r in records}

        # 1. 纯知识库问答：未过阈值直接拒答；过阈值输出与 citation_id 1:1 对应的证据片段
        if decision.intent == "knowledge_qa":
            rag = by_tool.get("search_knowledge_base") or {}
            if not rag.get("grounded") or not rag.get("hits"):
                return REFUSAL_NO_EVIDENCE
            lines = [
                "（当前运行于**本地离线知识库模式**，以下内容直接依据武汉协和医院主院区公开资料整理）",
                "",
            ]
            for h in rag["hits"]:
                lines.append(f"**[{h['citation_id']}] {h['section_title']}**（来源：`{h['source_file']}`）")
                lines.append(h["content"].strip())
                lines.append("")
            return "\n".join(lines).strip()

        sections: list[str] = []

        # 2. 模拟授权结果
        if "verify_patient_auth" in by_tool:
            auth_res = by_tool["verify_patient_auth"]
            sections.append(f"### 模拟身份授权结果\n{auth_res.get('message', '')}")

        # 3. 个人演示就诊卡与检验报告结果（含 L2 鉴权阻断消息）
        if "query_patient_card_and_reports" in by_tool:
            pat = by_tool["query_patient_card_and_reports"]
            if not pat.get("ok"):
                sections.append(f"### 个人演示档案查询提示\n{pat.get('message', '')}")
            else:
                part = [
                    "### 个人演示就诊卡与检验报告（系统演示数据）",
                    f"- **演示卡号**：`{pat['demo_card_no']}`（持卡人：{pat['masked_patient_name']}）",
                ]
                if "card_info" in pat:
                    ci = pat["card_info"]
                    part.append(f"- **演示余额**：{ci['demo_balance_yuan']:.2f} 元（状态：{ci['card_status']}）")
                if pat.get("appointments"):
                    part.append("\n**近期演示挂号记录：**")
                    part.append("| 就诊日期 | 科室 | 状态 | 演示挂号费 |")
                    part.append("| --- | --- | --- | --- |")
                    for a in pat["appointments"]:
                        part.append(f"| {a['visit_date']} | {a['department']} | {a['status']} | {a['demo_fee_yuan']:.0f} 元 |")
                if pat.get("lab_reports"):
                    for rep in pat["lab_reports"]:
                        part.append(f"\n**{rep['report_title']}**（演示报告日期：{rep['report_date']}）")
                        part.append("| 检验项目 | 演示结果 | 单位 | 参考范围 | 提示 |")
                        part.append("| --- | --- | --- | --- | --- |")
                        for item in rep["items"]:
                            part.append(
                                f"| {item['item']} | {item['value']} | {item['unit']} | {item['ref_range']} | {item['flag']} |"
                            )
                        part.append(f"\n> {rep['followup_dept_guide']}")
                part.append(f"\n> {pat['demo_notice']}")
                sections.append("\n".join(part))

        # 4. 科室指引与跨院区提醒
        clarification_prompt: str | None = None
        if "query_department_info" in by_tool:
            dept_res = by_tool["query_department_info"]
            dept_lines = ["### 一、挂号科室与就诊指引"]
            if dept_res.get("campus_warning"):
                dept_lines.append(f"> {dept_res['campus_warning']}\n")
            if dept_res.get("needs_clarification"):
                dept_lines.append("您暂未指明具体复查专科。如老人合并多种慢性病，可优先考虑**老年病科（综合医疗科）**；如复查单一专科，可参考以下主院区常见复查科室：")
                clarification_prompt = dept_res.get("clarification_prompt")
            for d in (dept_res.get("matched_departments") or [])[:4]:
                dept_lines.append(f"- **{d['dept_name']}**（{d['campus']}）：{d['scope_summary']} 位置：{d['location']}。")
            if dept_res.get("fee_policy_note"):
                dept_lines.append(f"- **政策说明**：{dept_res['fee_policy_note']}")
            sections.append("\n".join(dept_lines))

        # 5. 动态 7 天演示号源与费用表
        if "query_appointment_slots" in by_tool:
            slot_res = by_tool["query_appointment_slots"]
            slot_lines = ["### 二、演示号源与挂号费用参考（演示数据）"]
            if not slot_res.get("ok"):
                slot_lines.append(slot_res.get("message", "暂无匹配的演示号源。"))
            else:
                if slot_res.get("campus_warning"):
                    slot_lines.append(f"> {slot_res['campus_warning']}\n")
                slot_lines.append(
                    f"以下为 **{slot_res['department']}** 在 **{slot_res['resolved_date']}** 的模拟号源（{slot_res['campus']}）：\n"
                )
                slot_lines.append("| 时段 | 号别 | 演示医师 | 剩余演示号数 | 演示挂号费 |")
                slot_lines.append("| --- | --- | --- | --- | --- |")
                for s in slot_res.get("slots", []):
                    slot_lines.append(
                        f"| {s['time_period']} | {s['doctor_title']} | {s['doctor_name']} | {s['remaining_count']} | {s['demo_fee_yuan']:.0f} 元 |"
                    )
                slot_lines.append(f"\n> {slot_res['demo_notice']}")
            sections.append("\n".join(slot_lines))

        # 6. 院内导航路线与楼宇楼层对照表
        if "get_hospital_navigation" in by_tool:
            nav = by_tool["get_hospital_navigation"]
            nav_title = "### 三、院内导航、入口与楼层指引" if sections else "### 一、院内导航与楼层指引"
            nav_lines = [nav_title]
            if not nav.get("matched"):
                nav_lines.append(nav.get("message", ""))
            else:
                nav_lines.append(f"- **目标区域**：{nav['destination']}（{nav['building']} · {nav['floor']}）")
                nav_lines.append(f"- **电梯提示**：{nav['elevator_info']}")
                nav_lines.append("\n**分步文字路线：**")
                for step_text in nav.get("step_by_step_route", []):
                    nav_lines.append(f"- {step_text}")
                if nav.get("special_notice"):
                    nav_lines.append(f"\n> **重要提示**：{nav['special_notice']}")
                if nav.get("accessibility_tips"):
                    nav_lines.append(f"- **无障碍与便民提示**：{nav['accessibility_tips']}")

            # 输出结构化楼宇楼层对照表
            floors = nav.get("floor_directory_table") or []
            if floors:
                nav_lines.append("\n**主院区重点楼宇楼层对照表：**")
                nav_lines.append("| 楼宇 | 楼层 | 公开服务区域 | 电梯提示 |")
                nav_lines.append("| --- | --- | --- | --- |")
                for f in floors[:8]:
                    nav_lines.append(f"| {f['building']} | {f['floor']} | {f['areas']} | {f['elevator_notes']} |")

            pub_ref = nav.get("public_map_reference") or {}
            if pub_ref.get("url"):
                nav_lines.append(
                    f"\n- **公开导览参考**：[{pub_ref.get('source', '武汉协和医院官网')}]({pub_ref['url']})（{pub_ref.get('note', '')}）"
                )
            sections.append("\n".join(nav_lines))

        # 7. 公开知识库证据引用摘要（保证正文与 citations 编号 1:1 对齐）
        rag = by_tool.get("search_knowledge_base")
        if rag and rag.get("grounded") and rag.get("hits"):
            ref_lines = ["### 参考公开资料出处"]
            for h in rag["hits"]:
                brief = h["content"].replace("\n", " ").strip()[:110]
                ref_lines.append(f"- **[{h['citation_id']}] {h['section_title']}**（`{h['source_file']}`）：{brief}...")
            sections.append("\n".join(ref_lines))

        # 8. 温和追问缺失槽位（先答已知，再追问）
        if clarification_prompt:
            sections.append(f"**温和确认**：{clarification_prompt}")

        return "\n\n".join(sections) if sections else REFUSAL_NO_EVIDENCE
