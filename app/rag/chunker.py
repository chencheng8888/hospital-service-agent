"""双策略文本切分与 SHA-256 去重模块。

策略说明：
1. FAQ 型 .txt 文档按单条 Q/A 问答对原子切分，防止问题与答案被拦腰截断；
2. 长篇文档（.md/.docx/.pdf 及非 FAQ .txt）先按标题层级拆段，剔除顶部纯标题/来源空壳段，
   再在严格不超过 chunk_size 的预算内带 overlap 递归切分；
3. 入库前对规范化文本计算 SHA-256 哈希，自动跳过重复切片，保证重复建库幂等且不污染排序。
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from pathlib import Path
import re

from app.rag.loader import RawDocument


FAQ_PAIR_PATTERN = re.compile(
    r"(Q\d+[：:].+?)(?=\n\s*Q\d+[：:]|\Z)",
    flags=re.DOTALL,
)
HEADING_LINE_PATTERN = re.compile(r"^(#{1,4})\s+(.+)$")


@dataclass
class TextChunk:
    """可入向量库与 BM25 索引的标准化文本切片。"""

    chunk_id: str
    doc_id: str
    source_file: str
    file_format: str
    source_url: str
    category: str
    section_title: str
    chunk_index: int
    content: str
    content_hash: str


def _compute_hash(text: str) -> str:
    normalized = re.sub(r"\s+", " ", text).strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _split_atomic_units(text: str, max_unit_size: int) -> list[str]:
    """优先按段落与中文句末标点将文本拆为不超过 max_unit_size 的语义单元。"""
    text = text.strip()
    if not text:
        return []
    if len(text) <= max_unit_size:
        return [text]

    separators = ["\n\n", "\n", "。", "！", "？", "；", " "]
    units: list[str] = [text]
    for sep in separators:
        next_units: list[str] = []
        for unit in units:
            if len(unit) <= max_unit_size:
                next_units.append(unit)
                continue
            parts = unit.split(sep)
            for idx, part in enumerate(parts):
                piece = f"{part}{sep}" if idx < len(parts) - 1 else part
                if piece.strip():
                    next_units.append(piece.strip())
        units = next_units
        if all(len(u) <= max_unit_size for u in units):
            break

    # 极端无标点超长段才退化为硬滑窗兜底
    bounded: list[str] = []
    for unit in units:
        if len(unit) <= max_unit_size:
            bounded.append(unit)
        else:
            for start in range(0, len(unit), max_unit_size):
                sub = unit[start : start + max_unit_size].strip()
                if sub:
                    bounded.append(sub)
    return bounded


def _recursive_split(text: str, chunk_size: int, chunk_overlap: int) -> list[str]:
    """按语义单元贪心拼块并回填句级重叠，严格保证每块长度 <= chunk_size。"""
    text = text.strip()
    if not text:
        return []
    if len(text) <= chunk_size:
        return [text]

    safe_overlap = max(0, min(chunk_overlap, chunk_size // 3))
    units = _split_atomic_units(text, max_unit_size=chunk_size)

    chunks: list[str] = []
    current_units: list[str] = []
    current_len = 0

    for unit in units:
        sep_len = 1 if current_units else 0
        if current_len + sep_len + len(unit) <= chunk_size:
            current_units.append(unit)
            current_len += sep_len + len(unit)
            continue

        if current_units:
            chunks.append("\n".join(current_units).strip())

        # 从上一块末尾向前尽量按完整语义单元回填重叠，严控新块总长 <= chunk_size
        overlap_units: list[str] = []
        overlap_len = 0
        if safe_overlap > 0 and current_units:
            max_prefix_budget = min(safe_overlap, max(0, chunk_size - len(unit) - 1))
            for prev_unit in reversed(current_units):
                add_len = len(prev_unit) + (1 if overlap_units else 0)
                if overlap_len + add_len <= max_prefix_budget:
                    overlap_units.insert(0, prev_unit)
                    overlap_len += add_len
                else:
                    break

        current_units = [*overlap_units, unit]
        current_len = sum(len(u) for u in current_units) + max(0, len(current_units) - 1)

    if current_units:
        chunks.append("\n".join(current_units).strip())

    return [c for c in chunks if c]


def _is_metadata_only_section(lines: list[str]) -> bool:
    """判断段落是否仅包含顶层标题和来源元数据说明（兼容 Markdown `>` 与 docx/pdf `来源：`），避免空壳噪点切片。"""
    non_empty = [raw_line.strip() for raw_line in lines if raw_line.strip()]
    if not non_empty:
        return True
    if all(HEADING_LINE_PATTERN.match(s) or s.startswith(">") for s in non_empty):
        return True
    # docx/pdf 顶部单 `#` 标题 + `来源：` 元数据说明（容忍 PDF 标题自动折行）
    if re.match(r"^#\s+", non_empty[0]):
        tail_lines = non_empty[1:]
        body = "".join(tail_lines)
        source_idx = body.find("来源：")
        if source_idx == -1:
            source_idx = body.find("来源:")
        has_list_item = any(re.match(r"^(?:[-*]|\d+[.、])", line) for line in tail_lines)
        if 0 <= source_idx <= 40 and not has_list_item:
            return True
    return False


def _split_by_headings(content: str, fallback_title: str) -> list[tuple[str, str]]:
    """按 Markdown 标题拆段，跳过文档顶部纯标题+来源元数据的空壳段落。"""
    raw_sections: list[tuple[str, list[str]]] = []
    current_title = fallback_title
    current_lines: list[str] = []

    for line in content.splitlines():
        m = HEADING_LINE_PATTERN.match(line.strip())
        if m:
            if current_lines:
                raw_sections.append((current_title, current_lines))
                current_lines = []
            current_title = m.group(2).strip()
            current_lines.append(line.strip())
        else:
            current_lines.append(line)

    if current_lines:
        raw_sections.append((current_title, current_lines))

    # 仅在文档存在实质业务章节时，剔除顶部纯标题/来源空壳段
    substantive = [
        (title, "\n".join(lines).strip())
        for title, lines in raw_sections
        if not _is_metadata_only_section(lines) and "\n".join(lines).strip()
    ]
    if substantive:
        return substantive

    return [
        (title, "\n".join(lines).strip())
        for title, lines in raw_sections
        if "\n".join(lines).strip()
    ]


def chunk_documents(
    docs: list[RawDocument],
    chunk_size: int = 400,
    chunk_overlap: int = 60,
) -> tuple[list[TextChunk], int]:
    """执行双策略切分与全局 SHA-256 去重，返回 (有效切片列表, 去重跳过数)。"""
    chunks: list[TextChunk] = []
    seen_hashes: set[str] = set()
    skipped_duplicates = 0

    for doc in docs:
        doc_id = Path(doc.source_file).stem
        candidates: list[tuple[str, str]] = []

        # 策略 1：FAQ 问答文本按单条 Q/A 原子切分
        faq_matches = [m.group(1).strip() for m in FAQ_PAIR_PATTERN.finditer(doc.content)]
        if doc.file_format == "txt" and faq_matches:
            for qa in faq_matches:
                first_line = qa.splitlines()[0].strip()
                candidates.append((first_line, qa))
        else:
            # 策略 2：长文档按标题层级拆段 + 递归字符切分
            sections = _split_by_headings(doc.content, fallback_title=doc_id)
            for section_title, body in sections:
                for sub in _recursive_split(body, chunk_size=chunk_size, chunk_overlap=chunk_overlap):
                    candidates.append((section_title, sub))

        chunk_idx = 0
        for section_title, text in candidates:
            content_hash = _compute_hash(text)
            if content_hash in seen_hashes:
                skipped_duplicates += 1
                continue
            seen_hashes.add(content_hash)

            chunk_id = f"{doc_id}__c{chunk_idx:03d}_{content_hash[:8]}"
            chunks.append(
                TextChunk(
                    chunk_id=chunk_id,
                    doc_id=doc_id,
                    source_file=doc.source_file,
                    file_format=doc.file_format,
                    source_url=doc.source_url,
                    category=doc.category,
                    section_title=section_title,
                    chunk_index=chunk_idx,
                    content=text,
                    content_hash=content_hash,
                )
            )
            chunk_idx += 1

    return chunks, skipped_duplicates
