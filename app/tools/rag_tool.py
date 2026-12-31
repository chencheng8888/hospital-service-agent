"""工具 1：武汉协和医院（主院区）混合 RAG 公开知识库检索工具。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from app.rag.retriever import KnowledgeRetriever


class SearchKnowledgeBaseArgs(BaseModel):
    """search_knowledge_base 入参契约。"""

    query: str = Field(..., min_length=1, max_length=300, description="用于检索武汉协和主院区公开资料的查询语句")
    category: Literal["overview", "navigation", "department", "registration", "insurance", "faq"] | None = Field(
        default=None,
        description="可选主题分类过滤：overview/navigation/department/registration/insurance/faq",
    )
    top_k: int = Field(default=4, ge=1, le=8, description="返回最相关的 Top-K 切片数，默认 4")


def run_search_knowledge_base(
    retriever: KnowledgeRetriever,
    args: SearchKnowledgeBaseArgs,
) -> dict[str, Any]:
    """执行混合 RAG 检索并返回带多路分数与置信度门控状态的结构化结果。"""
    res = retriever.search(query=args.query, category=args.category, top_k=args.top_k)
    hits_payload = [
        {
            "citation_id": h.citation_id,
            "chunk_id": h.chunk_id,
            "source_file": h.source_file,
            "source_url": h.source_url,
            "category": h.category,
            "section_title": h.section_title,
            "content": h.content,
            "cosine_score": round(h.cosine_score, 4),
            "bm25_score": round(h.bm25_score, 4),
            "rrf_score": round(h.rrf_score, 6),
        }
        for h in res.hits
    ]
    return {
        "ok": True,
        "query": res.query,
        "grounded": res.grounded,
        "max_cosine_score": round(res.max_cosine_score, 4),
        "exact_term_rescued": res.exact_term_rescued,
        "retrieval_mode": res.retrieval_mode,
        "hits": hits_payload,
        "refusal_hint": (
            ""
            if res.grounded
            else "未检索到可靠依据，建议致电武汉协和医院主院区总机 027-85726114 或前往门诊一楼导医咨询台核实。"
        ),
    }
