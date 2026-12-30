"""多格式公开语料加载与清洗模块（支持 .md / .txt / .docx / .pdf）。"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path
import re

from docx import Document as DocxDocument
from docx.oxml.table import CT_Tbl
from docx.oxml.text.paragraph import CT_P
from docx.table import Table
from docx.text.paragraph import Paragraph
from pypdf import PdfReader


SUPPORTED_EXTENSIONS = {".md", ".txt", ".docx", ".pdf"}
DEFAULT_SOURCE_URL = "https://www.whuh.com"


@dataclass
class RawDocument:
    """清洗后的单篇公开原始文档。"""

    source_file: str
    file_format: str
    content: str
    category: str = "general"
    source_url: str = DEFAULT_SOURCE_URL


def clean_text(raw: str) -> str:
    """统一换行与空白、剔除控制字符，避免解析噪点影响切分和哈希去重。"""
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\u200b-\u200d\ufeff]", "", text)
    lines = [line.rstrip() for line in text.split("\n")]
    normalized = "\n".join(lines)
    normalized = re.sub(r"\n{3,}", "\n\n", normalized)
    return normalized.strip()


def _infer_category(filename: str) -> str:
    """按文件名归类至设计规范定义的 6 类主题（overview/navigation/department/registration/insurance/faq）。"""
    lower = filename.lower()
    if "faq" in lower:
        return "faq"
    if "building" in lower or "nav" in lower or "floor" in lower:
        return "navigation"
    if "dept" in lower or "department" in lower:
        return "department"
    if "insurance" in lower or "fee" in lower or "medicare" in lower:
        return "insurance"
    if "reg" in lower or "registration" in lower:
        return "registration"
    if "guide" in lower or "overview" in lower:
        return "overview"
    return "general"


def _load_manifest_map(manifest_path: Path) -> dict[str, tuple[str, str]]:
    """如存在数据来源清单 CSV，则按文件名绑定官方来源 URL 与主题分类。"""
    if not manifest_path.exists():
        return {}
    mapping: dict[str, tuple[str, str]] = {}
    with manifest_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            fname = (row.get("source_file") or row.get("filename") or "").strip()
            if not fname:
                continue
            category = (row.get("category") or "").strip() or _infer_category(fname)
            url = (row.get("source_url") or "").strip() or DEFAULT_SOURCE_URL
            mapping[fname] = (category, url)
    return mapping


def _extract_docx(path: Path) -> str:
    """按文档原始顺序提取 Word 段落与表格，保留 Heading 1-4 层级避免表格错归到最后一节。"""
    doc = DocxDocument(str(path))
    parts: list[str] = []
    for child in doc.element.body.iterchildren():
        if isinstance(child, CT_P):
            para = Paragraph(child, doc)
            text = para.text.strip()
            if not text:
                continue
            style_name = (para.style.name if para.style else "") or ""
            m = re.match(r"Heading\s+([1-4])", style_name, flags=re.IGNORECASE)
            if m:
                parts.append(f"{'#' * int(m.group(1))} {text}")
            else:
                parts.append(text)
        elif isinstance(child, CT_Tbl):
            table = Table(child, doc)
            for row in table.rows:
                cells = [cell.text.strip() for cell in row.cells if cell.text.strip()]
                if cells:
                    parts.append(" | ".join(cells))
    return "\n".join(parts)


def _extract_pdf(path: Path) -> str:
    reader = PdfReader(str(path))
    pages = [(page.extract_text() or "").strip() for page in reader.pages]
    return "\n\n".join(p for p in pages if p)


def load_documents(raw_dir: Path, manifest_path: Path | None = None) -> list[RawDocument]:
    """扫描目录并加载全部受支持格式的武汉协和主院区公开文档。"""
    if not raw_dir.exists():
        return []

    manifest = _load_manifest_map(manifest_path or (raw_dir.parent / "source_manifest.csv"))
    documents: list[RawDocument] = []

    for file_path in sorted(raw_dir.rglob("*")):
        if not file_path.is_file():
            continue
        ext = file_path.suffix.lower()
        if ext not in SUPPORTED_EXTENSIONS:
            continue

        if ext in {".md", ".txt"}:
            raw_text = file_path.read_text(encoding="utf-8")
        elif ext == ".docx":
            raw_text = _extract_docx(file_path)
        elif ext == ".pdf":
            raw_text = _extract_pdf(file_path)
        else:
            continue

        cleaned = clean_text(raw_text)
        if not cleaned:
            continue

        rel_name = file_path.relative_to(raw_dir).as_posix()
        category, source_url = manifest.get(rel_name, (_infer_category(file_path.name), DEFAULT_SOURCE_URL))
        documents.append(
            RawDocument(
                source_file=rel_name,
                file_format=ext.lstrip("."),
                content=cleaned,
                category=category,
                source_url=source_url,
            )
        )

    return documents


def count_chinese_chars(text: str) -> int:
    """统计有效中文字符数，用于核对课程 >=10,000 字语料硬指标。"""
    return len(re.findall(r"[\u4e00-\u9fff]", text))
