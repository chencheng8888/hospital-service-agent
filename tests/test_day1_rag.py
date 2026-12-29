"""Day 1 RAG 公开接缝测试：多格式加载、双策略切分去重、混合检索、专词保护与同域超纲拒答。"""

from pathlib import Path

from app.rag.chunker import chunk_documents
from app.rag.loader import RawDocument, load_documents
from app.rag.retriever import KnowledgeRetriever


PROJECT_ROOT = Path(__file__).resolve().parents[1]
RAW_DATA_DIR = PROJECT_ROOT / "data" / "raw"


def test_load_documents_reads_initial_whuh_corpus() -> None:
    """应正确加载 data/raw 下现有的 3 份武汉协和主院区公开文档。"""
    docs = load_documents(RAW_DATA_DIR)
    filenames = sorted(doc.source_file for doc in docs)
    assert filenames == [
        "01_whuh_overview_and_guide.md",
        "02_whuh_building_and_departments.md",
        "03_whuh_registration_and_faq.txt",
    ]
    assert all(len(doc.content) > 100 for doc in docs)


def test_chunk_documents_splits_faq_atomically_and_deduplicates() -> None:
    """FAQ .txt 应按单条 Q/A 原子切分，且重复内容必须经 SHA-256 去重。"""
    faq_text = (
        "武汉协和医院 FAQ\n\n"
        "Q1：可以提前几天预约挂号？\n"
        "A1：线上号源支持提前 14 天实名预约。\n\n"
        "Q2：西药房在几楼？\n"
        "A2：综合西药房主要分布在门诊一楼和门诊七楼。\n"
    )
    doc_a = RawDocument(source_file="faq.txt", file_format="txt", content=faq_text)
    doc_dup = RawDocument(source_file="faq_copy.txt", file_format="txt", content=faq_text)

    chunks, skipped = chunk_documents([doc_a, doc_dup], chunk_size=400, chunk_overlap=60)

    assert len(chunks) == 2
    assert skipped == 2
    assert "提前 14 天" in chunks[0].content
    assert "门诊一楼和门诊七楼" in chunks[1].content
    assert all(chunk.content_hash for chunk in chunks)


def test_chunk_documents_enforces_chunk_size_and_skips_empty_title_shell() -> None:
    """长文档切分绝不能超过 chunk_size=400，且顶部纯标题+来源元数据不应独立成空壳切片。"""
    long_sentences = "".join(
        f"第{i}条：武汉协和医院主院区门诊提供规范化导诊、自助缴费与医保结算指引服务。"
        for i in range(1, 26)
    )
    md_doc = RawDocument(
        source_file="long_guide.md",
        file_format="md",
        content=(
            "# 武汉协和医院（主院区）长篇就医指南\n\n"
            "> 来源：https://www.whuh.com 公开指南整理。\n\n"
            "## 一、详细门诊服务说明\n\n"
            f"{long_sentences}\n"
        ),
    )
    chunks, _ = chunk_documents([md_doc], chunk_size=400, chunk_overlap=60)

    assert len(chunks) >= 2
    assert all(len(c.content) <= 400 for c in chunks)
    # 顶部“# 标题 + > 来源”不应单独占一个无正文空壳切片
    assert not any(c.content.strip().endswith("公开指南整理。") and "详细门诊服务说明" not in c.content for c in chunks)


def test_retriever_hits_facts_rescues_exact_term_and_refuses_in_domain_oob(tmp_path: Path) -> None:
    """混合检索应命中公开事实与短专词（如 M层），同时拒答同域超纲提问（如食堂菜单/奶茶）。"""
    docs = load_documents(RAW_DATA_DIR)
    chunks, _ = chunk_documents(docs, chunk_size=400, chunk_overlap=60)

    retriever = KnowledgeRetriever(
        persist_dir=tmp_path / "chroma_db",
        embedding_backend="fastembed",
        similarity_threshold=0.65,
        enable_hybrid=True,
    )
    indexed = retriever.rebuild(chunks)
    assert indexed == len(chunks)

    # 1. 公开事实命中
    hit_res = retriever.search("武汉协和医院西药房和中药房分别在门诊几楼", top_k=4)
    assert hit_res.grounded is True
    assert any("门诊一楼" in h.content or "门诊五楼" in h.content for h in hit_res.hits)

    # 2. 短院区专词（M层、骨科医院）在混合检索下均可稳定命中（含专词保护救回）
    m_floor = retriever.search("输血科M层在哪栋楼？", top_k=4)
    assert m_floor.grounded is True
    assert any("外科楼 M 层" in h.content for h in m_floor.hits)

    ortho = retriever.search("骨科医院在哪个地址？", top_k=4)
    assert ortho.grounded is True
    assert ortho.exact_term_rescued is True
    assert any("马场路 109 号" in h.content for h in ortho.hits)

    # 3. 支持显式切换 vector 模式与 category 过滤
    vec_res = retriever.search("提前几天预约挂号", category="faq", top_k=2, mode="vector")
    assert vec_res.retrieval_mode == "vector"
    assert all(h.category == "faq" for h in vec_res.hits)

    # 4. 同域超纲提问绝不能被“武汉/协和/医院”高频词误救回
    canteen = retriever.search("武汉协和医院食堂今天有什么菜？", top_k=4)
    assert canteen.grounded is False

    milk_tea = retriever.search("武汉协和医院门诊一楼卖奶茶吗？", top_k=4)
    assert milk_tea.grounded is False
