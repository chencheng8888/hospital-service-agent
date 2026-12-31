"""6 工具统一注册表：OpenAI Function Calling Schema 导出、域裁剪校验与超时重试执行包装。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from dataclasses import dataclass
import json
import time
from typing import Any, Callable

from pydantic import BaseModel, ValidationError

from app.db.demo_db import DemoDatabase
from app.rag.retriever import KnowledgeRetriever
from app.session.store import SessionState, SessionStore
from app.tools.department_tool import (
    QueryAppointmentSlotsArgs,
    QueryDepartmentInfoArgs,
    run_query_appointment_slots,
    run_query_department_info,
)
from app.tools.navigation_tool import HospitalNavigationArgs, run_get_hospital_navigation
from app.tools.patient_tool import (
    QueryPatientCardAndReportsArgs,
    VerifyPatientAuthArgs,
    run_query_patient_card_and_reports,
    run_verify_patient_auth,
)
from app.tools.rag_tool import SearchKnowledgeBaseArgs, run_search_knowledge_base


ALL_TOOL_NAMES: tuple[str, ...] = (
    "search_knowledge_base",
    "get_hospital_navigation",
    "query_department_info",
    "query_appointment_slots",
    "verify_patient_auth",
    "query_patient_card_and_reports",
)

DEMO_DATA_TOOLS: set[str] = {
    "query_appointment_slots",
    "verify_patient_auth",
    "query_patient_card_and_reports",
}


@dataclass
class ToolSpec:
    """单个工具的元数据与处理器绑定。"""

    name: str
    description: str
    args_model: type[BaseModel]
    handler: Callable[[BaseModel, SessionState], dict[str, Any]]

    def to_openai_tool(self) -> dict[str, Any]:
        schema = self.args_model.model_json_schema()
        schema.pop("title", None)
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": schema,
            },
        }


@dataclass
class ToolExecutionRecord:
    """单步工具执行的审计记录（供响应、SSE 与 trace.jsonl 复用）。"""

    step: int
    tool: str
    args: dict[str, Any]
    status: str  # ok | error | timeout | denied
    result: dict[str, Any]
    latency_ms: int
    error: str | None = None

    def to_trace_dict(self) -> dict[str, Any]:
        # 对出参做轻量摘要控制，避免大段检索正文撑爆单行 JSONL 日志
        summary: dict[str, Any] = {}
        for k in (
            "ok",
            "grounded",
            "matched",
            "authorized",
            "is_demo_data",
            "error_code",
            "department",
            "resolved_date",
            "destination",
            "needs_clarification",
            "campus_warning",
        ):
            if k in self.result:
                summary[k] = self.result[k]
        if "hits" in self.result and isinstance(self.result["hits"], list):
            summary["hits_count"] = len(self.result["hits"])
        if "slots" in self.result and isinstance(self.result["slots"], list):
            summary["slots_count"] = len(self.result["slots"])
        if "matched_departments" in self.result and isinstance(self.result["matched_departments"], list):
            summary["matched_departments"] = [d.get("dept_name") for d in self.result["matched_departments"]]

        return {
            "step": self.step,
            "tool": self.tool,
            "args": self.args,
            "status": self.status,
            "result_summary": summary,
            "latency_ms": self.latency_ms,
            "error": self.error,
        }


class ToolRegistry:
    """统一管理 6 大工具注册、按 allowed_tools 域裁剪导出与 8s 超时 / 重试 1 次执行保护。"""

    def __init__(
        self,
        retriever: KnowledgeRetriever,
        db: DemoDatabase,
        session_store: SessionStore,
        timeout_seconds: float = 8.0,
        max_retries: int = 1,
    ) -> None:
        self.retriever = retriever
        self.db = db
        self.session_store = session_store
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self._executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="tool-exec")

        self._specs: dict[str, ToolSpec] = {
            "search_knowledge_base": ToolSpec(
                name="search_knowledge_base",
                description="检索武汉协和医院（主院区）公开就医知识库（挂号规则、医保报销、异地备案、检查准备、急诊、病历复印等），带原文引用与阈值拒答。",
                args_model=SearchKnowledgeBaseArgs,
                handler=lambda parsed, _sess: run_search_knowledge_base(self.retriever, parsed),  # type: ignore[arg-type]
            ),
            "get_hospital_navigation": ToolSpec(
                name="get_hospital_navigation",
                description="查询主院区院内导航路线、入口对比（解放大道正门/新华路侧门）、楼宇楼层对照表、直梯及老人轮椅无障碍通行方案。",
                args_model=HospitalNavigationArgs,
                handler=lambda parsed, _sess: run_get_hospital_navigation(self.db, parsed),  # type: ignore[arg-type]
            ),
            "query_department_info": ToolSpec(
                name="query_department_info",
                description="查询主院区重点临床科室介绍、开诊时间、收费政策、多院区防走错提醒（如骨科医院独立院区）以及宽泛复查诉求指引。",
                args_model=QueryDepartmentInfoArgs,
                handler=lambda parsed, _sess: run_query_department_info(self.db, parsed),  # type: ignore[arg-type]
            ),
            "query_appointment_slots": ToolSpec(
                name="query_appointment_slots",
                description="查询指定科室未来 7 天（含今天/明天/后天）的演示号源与演示挂号费（内置演示数据）。",
                args_model=QueryAppointmentSlotsArgs,
                handler=lambda parsed, _sess: run_query_appointment_slots(self.db, parsed),  # type: ignore[arg-type]
            ),
            "verify_patient_auth": ToolSpec(
                name="verify_patient_auth",
                description="核验虚构演示就诊卡号与模拟验证码，成功后在当前会话绑定本人模拟授权态。",
                args_model=VerifyPatientAuthArgs,
                handler=lambda parsed, sess: run_verify_patient_auth(self.db, self.session_store, sess, parsed),  # type: ignore[arg-type]
            ),
            "query_patient_card_and_reports": ToolSpec(
                name="query_patient_card_and_reports",
                description="在当前会话已完成模拟本人授权的前提下，查询本人演示就诊卡余额、历史挂号与检验检查报告指标（代码层强制鉴权，严禁跨卡查询）。",
                args_model=QueryPatientCardAndReportsArgs,
                handler=lambda parsed, sess: run_query_patient_card_and_reports(self.db, sess, parsed),  # type: ignore[arg-type]
            ),
        }

    @property
    def tool_names(self) -> list[str]:
        return list(self._specs.keys())

    def get_openai_tools(self, allowed_tools: list[str] | None = None) -> list[dict[str, Any]]:
        """按路由器输出的 allowed_tools 域裁剪导出工具 Schema。"""
        if allowed_tools is None:
            names = list(self._specs.keys())
        else:
            names = [name for name in allowed_tools if name in self._specs]
        return [self._specs[name].to_openai_tool() for name in names]

    def execute(
        self,
        step: int,
        tool_name: str,
        raw_args: dict[str, Any] | str,
        session: SessionState,
        allowed_tools: list[str] | None = None,
    ) -> ToolExecutionRecord:
        """执行工具调用，施加白名单校验、Pydantic 校验、单步超时与最多 1 次重试。"""
        started = time.perf_counter()

        # 解析 JSON 字符串入参（OpenAI Function Calling 返回的是 JSON string）
        if isinstance(raw_args, str):
            try:
                parsed_dict = json.loads(raw_args) if raw_args.strip() else {}
            except json.JSONDecodeError as exc:
                return ToolExecutionRecord(
                    step=step,
                    tool=tool_name,
                    args={"raw": raw_args},
                    status="error",
                    result={"ok": False, "error_code": "INVALID_JSON_ARGS", "message": "工具参数 JSON 解析失败"},
                    latency_ms=int((time.perf_counter() - started) * 1000),
                    error=f"JSONDecodeError: {exc}",
                )
        else:
            parsed_dict = dict(raw_args)

        if tool_name not in self._specs:
            return ToolExecutionRecord(
                step=step,
                tool=tool_name,
                args=parsed_dict,
                status="denied",
                result={"ok": False, "error_code": "UNKNOWN_TOOL", "message": f"未注册的工具：{tool_name}"},
                latency_ms=int((time.perf_counter() - started) * 1000),
                error=f"Unknown tool: {tool_name}",
            )

        if allowed_tools is not None and tool_name not in allowed_tools:
            return ToolExecutionRecord(
                step=step,
                tool=tool_name,
                args=parsed_dict,
                status="denied",
                result={"ok": False, "error_code": "TOOL_NOT_ALLOWED", "message": f"当前意图域未开放工具：{tool_name}"},
                latency_ms=int((time.perf_counter() - started) * 1000),
                error=f"Tool not in allowed_tools: {tool_name}",
            )

        spec = self._specs[tool_name]
        try:
            validated_args = spec.args_model.model_validate(parsed_dict)
        except ValidationError as exc:
            return ToolExecutionRecord(
                step=step,
                tool=tool_name,
                args=parsed_dict,
                status="error",
                result={"ok": False, "error_code": "INVALID_TOOL_ARGS", "message": f"工具参数不合法：{exc.errors()[0].get('msg', '')}"},
                latency_ms=int((time.perf_counter() - started) * 1000),
                error=str(exc),
            )

        last_error: str | None = None
        last_status = "error"
        for attempt in range(self.max_retries + 1):
            future = self._executor.submit(spec.handler, validated_args, session)
            try:
                result = future.result(timeout=self.timeout_seconds)
                status = "ok" if result.get("ok", True) else "error"
                return ToolExecutionRecord(
                    step=step,
                    tool=tool_name,
                    args=validated_args.model_dump(),
                    status=status,
                    result=result,
                    latency_ms=int((time.perf_counter() - started) * 1000),
                    error=None if status == "ok" else result.get("error_code"),
                )
            except FuturesTimeoutError:
                future.cancel()
                last_status = "timeout"
                last_error = f"Tool timeout after {self.timeout_seconds}s (attempt {attempt + 1})"
            except Exception as exc:
                last_status = "error"
                last_error = f"{type(exc).__name__}: {exc} (attempt {attempt + 1})"

        return ToolExecutionRecord(
            step=step,
            tool=tool_name,
            args=validated_args.model_dump(),
            status=last_status,
            result={
                "ok": False,
                "error_code": "TOOL_TIMEOUT" if last_status == "timeout" else "TOOL_EXECUTION_ERROR",
                "message": "该项服务查询暂时超时或异常，您可稍后重试或致电主院区总机 027-85726114。",
            },
            latency_ms=int((time.perf_counter() - started) * 1000),
            error=last_error,
        )
