"""FastAPI 应用入口（Day 3：接入 SQLite 动态演示库、6 工具、显式意图路由与原生 ToolLoop 编排器）。"""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field, field_validator

from app.agent.orchestrator import AgentOrchestrator
from app.agent.router import IntentRouter
from app.core.config import Settings, get_settings
from app.core.llm import FallbackMode, LLMClient
from app.core.logger import TraceLogger
from app.db.demo_db import DemoDatabase
from app.guardrail.rules import GuardrailCategory
from app.rag.retriever import KnowledgeRetriever, index_corpus
from app.session.store import SessionStore
from app.tools.registry import ToolRegistry


class ChatRequest(BaseModel):
    """同步问答请求入参（拦截空串、纯空白及超 1000 字输入）。"""

    session_id: str = Field(default="default-session", min_length=1, max_length=64)
    message: str = Field(..., min_length=1, max_length=1000)

    @field_validator("session_id", "message")
    @classmethod
    def must_not_be_blank(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("输入内容不能为空或仅包含空白字符")
        return cleaned


class GuardrailInfo(BaseModel):
    """对外返回的结构化护栏状态。"""

    blocked: bool
    category: GuardrailCategory
    reason: str


class CitationItem(BaseModel):
    """回答附带的原文引用溯源条目。"""

    citation_id: int
    source_file: str
    source_url: str
    section_title: str
    snippet: str
    cosine_score: float
    bm25_score: float
    rrf_score: float


class ChatResponse(BaseModel):
    """同步问答结构化响应（兼容 Day 1 字段并扩展 Day 3 路由、槽位与工具轨迹）。"""

    request_id: str
    session_id: str
    answer: str
    grounded: bool
    fallback_mode: FallbackMode
    guardrail: GuardrailInfo
    router: dict[str, Any] | None = None
    slots: dict[str, Any] = Field(default_factory=dict)
    tool_calls: list[dict[str, Any]] = Field(default_factory=list)
    citations: list[CitationItem]
    latency_ms: int


def create_app(settings: Settings | None = None) -> FastAPI:
    """应用工厂：支持生产默认配置与测试环境完全隔离注入。"""
    cfg = settings or get_settings()
    static_index = Path(__file__).resolve().parent / "static" / "index.html"

    demo_db = DemoDatabase(cfg.resolve_path(cfg.sqlite_db_path))
    retriever = KnowledgeRetriever.from_settings(cfg)
    llm_client = LLMClient(cfg)
    session_store = SessionStore(db=demo_db)
    trace_logger = TraceLogger(cfg.resolve_path(cfg.log_dir))
    registry = ToolRegistry(retriever=retriever, db=demo_db, session_store=session_store)
    intent_router = IntentRouter(llm_client=llm_client)
    orchestrator = AgentOrchestrator(
        llm_client=llm_client,
        router=intent_router,
        registry=registry,
        session_store=session_store,
        max_steps=5,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        # 启动时幂等初始化 SQLite 7 表并滚动刷新 T+0..T+6 演示号源；若知识库未就绪则自动构建并预热模型
        demo_db.init_db()
        if not retriever.is_ready():
            index_corpus(cfg, retriever)
        retriever.warmup()
        yield

    app = FastAPI(
        title="医院智能客服 Agent（武汉协和医院主院区）",
        version="0.3.0",
        lifespan=lifespan,
    )
    app.state.demo_db = demo_db
    app.state.session_store = session_store
    app.state.registry = registry
    app.state.orchestrator = orchestrator

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
        first_msg = exc.errors()[0].get("msg", "请求参数校验失败") if exc.errors() else "请求参数校验失败"
        return JSONResponse(
            status_code=422,
            content={
                "error_code": "INVALID_INPUT",
                "message": f"请求参数不合法：{first_msg}（问题不能为空且不超过 1000 字）",
            },
        )

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(_: Request, exc: Exception) -> JSONResponse:
        err_req_id = f"err-{uuid4().hex[:10]}"
        trace_logger.record(
            {
                "request_id": err_req_id,
                "session_id": "system",
                "error": f"{type(exc).__name__}: {exc}",
            }
        )
        return JSONResponse(
            status_code=500,
            content={
                "error_code": "INTERNAL_ERROR",
                "request_id": err_req_id,
                "message": "系统繁忙，请稍后重试，或致电武汉协和医院主院区总机 027-85726114。",
            },
        )

    @app.get("/", include_in_schema=False)
    def serve_index() -> FileResponse:
        return FileResponse(static_index)

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "kb_chunks": retriever.count(),
            "db_ready": demo_db.is_ready(),
            "llm_configured": cfg.has_valid_llm_key,
            "embedding_backend": cfg.embedding_backend,
            "fallback_mode": llm_client.fallback_mode,
        }

    @app.post("/api/chat", response_model=ChatResponse)
    def chat(req: ChatRequest) -> ChatResponse:
        request_id = f"req-{uuid4().hex[:12]}"
        result = orchestrator.run(user_text=req.message, session_id=req.session_id)

        router_dict = result.router.model_dump() if result.router is not None else None
        tool_call_dicts = [rec.to_trace_dict() for rec in result.tool_calls]
        active_guardrail = result.guardrail_input if result.guardrail_input.blocked else result.guardrail_output

        # 全链路 JSONL 留痕（完整覆盖设计说明书 §6.5.3 字段契约）
        trace_logger.record(
            {
                "request_id": request_id,
                "session_id": req.session_id,
                "user_input_masked": result.masked_input,
                "pii_redacted": result.pii_redacted,
                "guardrail_input": result.guardrail_input.to_dict(),
                "router": router_dict,
                "slots": result.slots,
                "tool_calls": tool_call_dicts,
                "guardrail_output": result.guardrail_output.to_dict(),
                "retrieval_mode": result.retrieval_mode,
                "max_cosine_score": round(result.max_cosine_score, 4),
                "exact_term_rescued": result.exact_term_rescued,
                "grounded": result.grounded,
                "retrieved_chunks": result.retrieved_chunks,
                "fallback_mode": result.fallback_mode,
                "llm_error": result.llm_error,
                "final_answer": result.answer,
                "total_latency_ms": result.total_latency_ms,
            }
        )

        return ChatResponse(
            request_id=request_id,
            session_id=req.session_id,
            answer=result.answer,
            grounded=result.grounded,
            fallback_mode=result.fallback_mode,
            guardrail=GuardrailInfo(**active_guardrail.to_dict()),
            router=router_dict,
            slots=result.slots,
            tool_calls=tool_call_dicts,
            citations=[CitationItem(**c) for c in result.citations],
            latency_ms=result.total_latency_ms,
        )

    return app


app = create_app()
