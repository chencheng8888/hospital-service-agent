"""FastAPI 应用入口（Day 1 最小可运行闭环：提问 → 脱敏与护栏 → 混合检索 → 在线/离线回答 → JSONL 留痕）。"""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
import time
from typing import Any
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field, field_validator

from app.core.config import Settings, get_settings
from app.core.llm import FallbackMode, LLMClient
from app.core.logger import TraceLogger
from app.guardrail.rules import (
    GuardrailCategory,
    check_input_guardrail,
    check_output_guardrail,
)
from app.rag.retriever import KnowledgeRetriever, index_corpus
from app.session.store import SessionStore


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
    """同步问答结构化响应。"""

    request_id: str
    session_id: str
    answer: str
    grounded: bool
    fallback_mode: FallbackMode
    guardrail: GuardrailInfo
    citations: list[CitationItem]
    latency_ms: int


def create_app(settings: Settings | None = None) -> FastAPI:
    """应用工厂：支持生产默认配置与测试环境完全隔离注入。"""
    cfg = settings or get_settings()
    static_index = Path(__file__).resolve().parent / "static" / "index.html"

    retriever = KnowledgeRetriever.from_settings(cfg)
    llm_client = LLMClient(cfg)
    session_store = SessionStore()
    trace_logger = TraceLogger(cfg.resolve_path(cfg.log_dir))

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        # 首次冷启动如尚未建库或 BM25 索引缺失，则自动重建；随后预热常驻向量模型与分词器
        if not retriever.is_ready():
            index_corpus(cfg, retriever)
        retriever.warmup()
        yield

    app = FastAPI(
        title="医院智能客服 Agent（武汉协和医院主院区）",
        version="0.1.0",
        lifespan=lifespan,
    )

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
            "embedding_backend": cfg.embedding_backend,
            "fallback_mode": llm_client.fallback_mode,
        }

    @app.post("/api/chat", response_model=ChatResponse)
    def chat(req: ChatRequest) -> ChatResponse:
        started = time.perf_counter()
        request_id = f"req-{uuid4().hex[:12]}"
        session = session_store.get_or_create(req.session_id)

        # 步骤 1：L1 确定性输入安全护栏（先掩码脱敏真实 PII，再按红线拦截）
        in_guard = check_input_guardrail(req.message)
        masked_input = in_guard.masked_input or req.message
        if in_guard.blocked:
            final_answer = in_guard.response_text or ""
            total_latency_ms = int((time.perf_counter() - started) * 1000)
            session.append_turn("user", masked_input)
            session.append_turn("assistant", final_answer)
            trace_logger.record(
                {
                    "request_id": request_id,
                    "session_id": req.session_id,
                    "user_input_masked": masked_input,
                    "pii_redacted": in_guard.pii_redacted,
                    "guardrail_input": in_guard.to_dict(),
                    "guardrail_output": {"blocked": False, "category": "passed", "reason": "L1短路拦截"},
                    "retrieval_mode": None,
                    "max_cosine_score": 0.0,
                    "exact_term_rescued": False,
                    "grounded": False,
                    "retrieved_chunks": [],
                    "fallback_mode": llm_client.fallback_mode,
                    "llm_error": None,
                    "final_answer": final_answer,
                    "total_latency_ms": total_latency_ms,
                }
            )
            return ChatResponse(
                request_id=request_id,
                session_id=req.session_id,
                answer=final_answer,
                grounded=False,
                fallback_mode=llm_client.fallback_mode,
                guardrail=GuardrailInfo(**in_guard.to_dict()),
                citations=[],
                latency_ms=total_latency_ms,
            )

        # 步骤 2：混合 RAG 检索与置信度阈值门控（下游全链路仅使用脱敏后输入）
        retrieval = retriever.search(masked_input, top_k=cfg.rag_top_k)

        # 步骤 3：在线 DeepSeek 生成或本地离线降级生成
        gen = llm_client.generate_rag_answer(
            user_query=masked_input,
            retrieval=retrieval,
            history=session.history,
        )

        # 步骤 4：L3 输出合规后检与强制免责声明；若被安全替换则清空引用避免图文脱节
        out_guard = check_output_guardrail(gen.answer)
        final_answer = out_guard.response_text or gen.answer
        effective_grounded = retrieval.grounded and (not out_guard.blocked)
        total_latency_ms = int((time.perf_counter() - started) * 1000)

        citations = [
            CitationItem(
                citation_id=h.citation_id,
                source_file=h.source_file,
                source_url=h.source_url,
                section_title=h.section_title,
                snippet=h.content,
                cosine_score=round(h.cosine_score, 4),
                bm25_score=round(h.bm25_score, 4),
                rrf_score=round(h.rrf_score, 6),
            )
            for h in (retrieval.hits if effective_grounded else [])
        ]

        session.append_turn("user", masked_input)
        session.append_turn("assistant", final_answer)

        # 步骤 5：全链路 JSONL 留痕（字段严格对齐设计说明书 §6.5.3）
        trace_logger.record(
            {
                "request_id": request_id,
                "session_id": req.session_id,
                "user_input_masked": masked_input,
                "pii_redacted": in_guard.pii_redacted,
                "guardrail_input": in_guard.to_dict(),
                "guardrail_output": out_guard.to_dict(),
                "retrieval_mode": retrieval.retrieval_mode,
                "max_cosine_score": round(retrieval.max_cosine_score, 4),
                "exact_term_rescued": retrieval.exact_term_rescued,
                "grounded": effective_grounded,
                "retrieved_chunks": retrieval.to_trace_chunks(),
                "fallback_mode": gen.fallback_mode,
                "llm_error": gen.error,
                "final_answer": final_answer,
                "total_latency_ms": total_latency_ms,
            }
        )

        return ChatResponse(
            request_id=request_id,
            session_id=req.session_id,
            answer=final_answer,
            grounded=effective_grounded,
            fallback_mode=gen.fallback_mode,
            guardrail=GuardrailInfo(**out_guard.to_dict()),
            citations=citations,
            latency_ms=total_latency_ms,
        )

    return app


app = create_app()
