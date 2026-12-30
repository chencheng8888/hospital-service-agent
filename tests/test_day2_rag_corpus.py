"""Day 2 语料规模、四格式解析、来源清单双向绑定与去重切分回归测试。"""

from __future__ import annotations

from collections import Counter
import csv
from pathlib import Path

from docx import Document as DocxDocument
from pypdf import PdfReader, PdfWriter

from app.rag.chunker import chunk_documents
from app.rag.loader import RawDocument, count_chinese_chars, load_documents
from app.rag.retriever import KnowledgeRetriever


PROJECT_ROOT = Path(__file__).resolve().parents[1]
RAW_DATA_DIR = PROJECT_ROOT / "data" / "raw"
MANIFEST_PATH = PROJECT_ROOT / "data" / "source_manifest.csv"
VALID_CATEGORIES = {"overview", "navigation", "department", "registration", "insurance", "faq"}


def test_whuh_full_corpus_meets_scale_format_and_manifest_contract() -> None:
    """校验 Day 2 全量语料达标：32-35 篇、4 格式齐全、>=100 FAQ、>=10,000 中文字且与清单 100% 双向绑定。"""
    assert MANIFEST_PATH.exists(), "缺少 data/source_manifest.csv"

    docs = load_documents(RAW_DATA_DIR, manifest_path=MANIFEST_PATH)
    assert 32 <= len(docs) <= 35

    fmt_counts = Counter(doc.file_format for doc in docs)
    assert fmt_counts["md"] >= 18
    assert fmt_counts["docx"] >= 4
    assert fmt_counts["pdf"] >= 4
    assert fmt_counts["txt"] >= 4

    total_zh = sum(count_chinese_chars(doc.content) for doc in docs)
    assert total_zh >= 10_000

    with MANIFEST_PATH.open("r", encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))

    manifest_files = [row["source_file"].strip() for row in rows]
    loaded_files = [doc.source_file for doc in docs]
    # 双向一致校验：无漏登、无多余幽灵条目、无重复登记
    assert len(manifest_files) == len(set(manifest_files))
    assert sorted(manifest_files) == sorted(loaded_files)

    for row in rows:
        assert row["category"].strip() in VALID_CATEGORIES
        assert row["file_format"].strip() in {"md", "docx", "pdf", "txt"}
        assert "whuh.com" in row["source_url"].strip()
        assert row["collected_date"].strip()
        assert int(row["zh_char_count"]) > 100

    chunks, skipped = chunk_documents(docs, chunk_size=400, chunk_overlap=60)
    assert skipped == 0, "正式语料库内部不应出现完全重复的冗余切片"
    faq_chunks = [c for c in chunks if c.category == "faq"]
    assert 100 <= len(faq_chunks) <= 120
    # 非 FAQ 长文档切片严格遵守 400 字硬上限，且不含 docx/pdf 顶部“# 标题 + 来源：...”空壳切片
    non_faq_chunks = [c for c in chunks if c.category != "faq"]
    assert all(len(c.content) <= 400 for c in non_faq_chunks)
    assert not any(
        c.content.startswith("# ") and ("来源：" in c.content or "来源:" in c.content) and "## " not in c.content
        for c in non_faq_chunks
    ), "不应存在仅含顶部标题与来源说明的空壳切片"

    # 幂等去重校验：将同一份语料列表喂入两次，重复切片应被 100% 跳过
    doubled_chunks, doubled_skipped = chunk_documents(docs + docs, chunk_size=400, chunk_overlap=60)
    assert len(doubled_chunks) == len(chunks)
    assert doubled_skipped == len(chunks)


def test_extract_docx_preserves_heading_and_table_order(tmp_path: Path) -> None:
    """解析 .docx 时应保留 Heading 1-4 层级，且表格须按文档原顺序紧跟所属章节而非堆到文末。"""
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    docx_path = raw_dir / "sample_guide.docx"

    doc = DocxDocument()
    doc.add_heading("武汉协和主院区导诊示例", level=1)
    doc.add_heading("一、预约规则", level=2)
    doc.add_paragraph("每日 7:30 放号。")
    t1 = doc.add_table(rows=2, cols=2)
    t1.cell(0, 0).text = "项目"
    t1.cell(0, 1).text = "标准"
    t1.cell(1, 0).text = "放号时间"
    t1.cell(1, 1).text = "7:30"

    doc.add_heading("二、退号规则", level=2)
    doc.add_paragraph("就诊当日 6:00 前可在线取消。")
    t2 = doc.add_table(rows=2, cols=2)
    t2.cell(0, 0).text = "类型"
    t2.cell(0, 1).text = "时限"
    t2.cell(1, 0).text = "预约号"
    t2.cell(1, 1).text = "当日 6:00 前"
    doc.save(str(docx_path))

    loaded = load_documents(raw_dir)
    assert len(loaded) == 1
    content = loaded[0].content

    pos_h1 = content.index("## 一、预约规则")
    pos_t1 = content.index("放号时间 | 7:30")
    pos_h2 = content.index("## 二、退号规则")
    pos_t2 = content.index("预约号 | 当日 6:00 前")

    assert pos_h1 < pos_t1 < pos_h2 < pos_t2

    chunks, _ = chunk_documents(loaded, chunk_size=400, chunk_overlap=60)
    t1_chunk = next(c for c in chunks if "放号时间 | 7:30" in c.content)
    t2_chunk = next(c for c in chunks if "预约号 | 当日 6:00 前" in c.content)
    assert t1_chunk.section_title == "一、预约规则"
    assert t2_chunk.section_title == "二、退号规则"


def test_extract_pdf_reads_real_corpus_and_multipage_pdf(tmp_path: Path) -> None:
    """应无乱码提取全部真实 .pdf 语料，并能完整读取多页 PDF 的全部页面。"""
    pdf_files = sorted(RAW_DATA_DIR.glob("*.pdf"))
    assert len(pdf_files) >= 4

    docs = load_documents(RAW_DATA_DIR, manifest_path=MANIFEST_PATH)
    pdf_docs = {d.source_file: d for d in docs if d.file_format == "pdf"}
    assert len(pdf_docs) == len(pdf_files)
    for name, doc in pdf_docs.items():
        assert count_chinese_chars(doc.content) >= 300, f"{name} 提取有效中文字符不足"

    assert "空腹" in pdf_docs["26_whuh_exam_blood_and_ultrasound_prep.pdf"].content
    assert "胃镜" in pdf_docs["27_whuh_exam_endoscopy_prep_guide.pdf"].content
    assert "二甲双胍" in pdf_docs["28_whuh_exam_ct_mri_safety_guide.pdf"].content
    assert "解放大道" in pdf_docs["29_whuh_senior_and_first_visit_handbook.pdf"].content

    # 拼接两份真实 PDF 构造 2 页多页 PDF，验证跨页内容均被完整提取
    multipage_dir = tmp_path / "raw"
    multipage_dir.mkdir()
    writer = PdfWriter()
    for src in pdf_files[:2]:
        reader = PdfReader(str(src))
        for page in reader.pages:
            writer.add_page(page)
    multi_path = multipage_dir / "combined_2pages.pdf"
    with multi_path.open("wb") as f:
        writer.write(f)

    loaded_multi = load_documents(multipage_dir)
    assert len(loaded_multi) == 1
    assert "空腹抽血" in loaded_multi[0].content
    assert "结肠镜" in loaded_multi[0].content


def test_load_documents_binds_manifest_category_and_url(tmp_path: Path) -> None:
    """source_manifest.csv 中的 category 与 source_url 应覆盖默认文件名推断。"""
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    (raw_dir / "custom_notice.md").write_text("# 测试公告\n\n武汉协和主院区测试内容。", encoding="utf-8")

    manifest_path = tmp_path / "source_manifest.csv"
    manifest_path.write_text(
        "source_file,category,file_format,source_url,collected_date,zh_char_count\n"
        "custom_notice.md,insurance,md,https://www.whuh.com/ybfw,2026-12-30,18\n",
        encoding="utf-8-sig",
    )

    docs = load_documents(raw_dir, manifest_path=manifest_path)
    assert len(docs) == 1
    assert docs[0].category == "insurance"
    assert docs[0].source_url == "https://www.whuh.com/ybfw"


def test_exact_term_rescue_rescues_high_specificity_term_but_not_generic_oob(tmp_path: Path) -> None:
    """受控单测：余弦略低于阈值时，高辨识院区专词应触发 BM25 救回，而泛词同域超纲提问必须拒答。"""
    # 提供足够数量的背景切片，使 BM25Okapi 的逆文档频率（IDF）处于真实正值区间
    docs = [
        RawDocument(
            source_file="campus.md",
            file_format="md",
            category="overview",
            content="# 院区分布\n\n## 骨科医院\n武汉协和骨科医院（独立院区）位于湖北省武汉市江汉区马场路 109 号。",
        ),
        RawDocument(
            source_file="guide.md",
            file_format="md",
            category="overview",
            content="# 就医指南\n\n## 门诊时间\n武汉协和医院主院区位于解放大道 1277 号，门诊一楼设有导医台。",
        ),
        RawDocument(
            source_file="pharmacy.md",
            file_format="md",
            category="navigation",
            content="# 药房指引\n\n## 取药楼层\n综合西药房位于门诊一楼与七楼，中药房位于门诊五楼。",
        ),
        RawDocument(
            source_file="inpatient.md",
            file_format="md",
            category="overview",
            content="# 住院服务\n\n## 入出院中心\n主院区住院预约请前往外科一号楼一楼一站式入出院中心办理。",
        ),
        RawDocument(
            source_file="medicare.md",
            file_format="md",
            category="insurance",
            content="# 医保结算\n\n## 异地备案\n跨省异地就医患者可通过国家医保服务平台提前办理备案后直接联网结算。",
        ),
        RawDocument(
            source_file="exam.md",
            file_format="md",
            category="overview",
            content="# 检查准备\n\n## 空腹抽血\n空腹抽血前一日晚八点后禁食，保持空腹八至十二小时。",
        ),
    ]
    chunks, _ = chunk_documents(docs, chunk_size=400, chunk_overlap=60)

    fe_retriever = KnowledgeRetriever(
        persist_dir=tmp_path / "chroma_fe",
        embedding_backend="fastembed",
        similarity_threshold=0.65,
        enable_hybrid=True,
    )
    fe_retriever.rebuild(chunks)

    # 1. 同域超纲提问必须拒答，绝不触发专词救回
    oob = fe_retriever.search("武汉协和医院食堂今天有什么菜？", top_k=4)
    assert oob.grounded is False
    assert oob.exact_term_rescued is False

    # 2. 将阈值设为比“马场路骨科医院在哪”原始余弦分高 0.03（仍满足 cos >= threshold - 0.10），验证专词 BM25 救回
    probe = fe_retriever.search("马场路骨科医院在哪", top_k=4)
    fe_retriever.similarity_threshold = min(0.95, probe.max_cosine_score + 0.03)
    rescued = fe_retriever.search("马场路骨科医院在哪", top_k=4)
    assert rescued.grounded is True
    assert rescued.exact_term_rescued is True
    assert any("马场路 109 号" in h.content for h in rescued.hits)
