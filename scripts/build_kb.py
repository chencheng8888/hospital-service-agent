"""本地公开知识库建库脚本：复用共享建库流水线并输出语料量化统计。"""

from __future__ import annotations

from collections import Counter
from pathlib import Path
import sys

# 支持直接以 `.venv/bin/python scripts/build_kb.py` 运行
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.config import Settings, get_settings
from app.rag.loader import count_chinese_chars
from app.rag.retriever import KnowledgeRetriever, index_corpus


def build_knowledge_base(settings: Settings | None = None) -> dict[str, object]:
    """执行一次完整的幂等建库并返回统计摘要。"""
    cfg = settings or get_settings()
    retriever = KnowledgeRetriever.from_settings(cfg)
    result = index_corpus(cfg, retriever)
    docs = result.pop("docs")

    return {
        **result,
        "format_counts": dict(Counter(doc.file_format for doc in docs)),
        "total_zh_chars": sum(count_chinese_chars(doc.content) for doc in docs),
    }


def main() -> None:
    stats = build_knowledge_base()
    print("[KB Build OK]")
    for k, v in stats.items():
        print(f"  {k}: {v}")


if __name__ == "__main__":
    main()
