"""将《01-需求说明书.md》《02-设计说明书.md》《process/plan.md》导出为符合规范模板的 Word（.docx）文档。

核心特性：
1. 严格复刻模板封面元信息表、签字栏、修订记录页、自动目录页（含 Word 原生 TOC 域与静态预填目录）；
2. 首页隐藏页眉页脚，正文页统一带页眉（文档名 + 内部公开 + 底线）与页脚（日期 + 密级提示 + 动态“第 X 页，共 Y 页”）；
3. 自动将 Mermaid 区块替换为高清 2x PNG 架构图/流程图并配规范图注；
4. 自动将 LaTeX 公式转换为清晰 Unicode 数学公式框，去除本地 file:// 绝对路径，确保在任意电脑的 Word / WPS 打开零乱码、零断链。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re

from docx import Document
from docx.enum.table import WD_ALIGN_VERTICAL, WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import nsdecls, qn
from docx.shared import Cm, Pt, RGBColor


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DOCS_DIR = PROJECT_ROOT / "docs"
DIAGRAMS_DIR = DOCS_DIR / "diagrams"

# 统一字体与配色方案（对齐软通教育现代简洁中文规范）
FONT_BODY = "Microsoft YaHei"
FONT_CODE = "Consolas"

COLOR_PRIMARY = RGBColor(0x1B, 0x36, 0x5D)   # 深海军蓝（一级标题/封面强调）
COLOR_H2 = RGBColor(0x1E, 0x3A, 0x8A)        # 科技蓝（二级标题）
COLOR_TEXT = RGBColor(0x1F, 0x29, 0x37)      # 深灰正文（比纯黑更柔和易读）
COLOR_MUTED = RGBColor(0x64, 0x74, 0x8B)     # 页眉/页脚/图注辅助灰
COLOR_CODE = RGBColor(0x0F, 0x17, 0x2A)      # 代码深墨色
COLOR_INLINE_CODE = RGBColor(0x1D, 0x4E, 0xD8)

HEX_HEADER_BG = "E8EFF7"
HEX_BORDER = "CBD5E1"
HEX_CODE_BG = "F8FAFC"
HEX_NOTE_BG = "F0F7FF"
HEX_ACCENT = "2563EB"
HEX_RULE = "1B365D"


@dataclass(frozen=True)
class DocExportSpec:
    """单份文档的模板封面与图表映射配置。"""

    md_path: Path
    docx_path: Path
    doc_kind: str  # "requirements" | "design" | "plan"
    cover_title: str
    header_title: str
    product_name: str
    revision_headers: tuple[str, str, str, str]
    revision_row: tuple[str, str, str, str]
    diagram_png: Path | None = None
    diagram_caption: str = ""


def set_run_font(
    run,
    font_name: str = FONT_BODY,
    size_pt: float | None = None,
    bold: bool | None = None,
    italic: bool | None = None,
    color: RGBColor | None = None,
) -> None:
    """同时设置西文与东亚字体，避免 macOS Word / Windows Word / WPS 字体回退错乱。"""
    run.font.name = font_name
    rpr = run._element.get_or_add_rPr()
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        rfonts = OxmlElement("w:rFonts")
        rpr.insert(0, rfonts)
    rfonts.set(qn("w:ascii"), font_name)
    rfonts.set(qn("w:hAnsi"), font_name)
    rfonts.set(qn("w:eastAsia"), FONT_BODY)
    rfonts.set(qn("w:cs"), font_name)

    if size_pt is not None:
        run.font.size = Pt(size_pt)
    if bold is not None:
        run.bold = bold
    if italic is not None:
        run.italic = italic
    if color is not None:
        run.font.color.rgb = color


def set_paragraph_bottom_border(paragraph, color_hex: str = HEX_RULE, sz: str = "12") -> None:
    """给段落添加底部分割横线（还原模板一级标题下划线与页眉线）。"""
    ppr = paragraph._p.get_or_add_pPr()
    pbdr = parse_xml(
        f'<w:pBdr {nsdecls("w")}>'
        f'  <w:bottom w:val="single" w:sz="{sz}" w:space="4" w:color="{color_hex}"/>'
        f"</w:pBdr>"
    )
    ppr.append(pbdr)


def set_paragraph_top_border(paragraph, color_hex: str = "94A3B8", sz: str = "6") -> None:
    """给页脚段落添加顶部分割横线。"""
    ppr = paragraph._p.get_or_add_pPr()
    pbdr = parse_xml(
        f'<w:pBdr {nsdecls("w")}>'
        f'  <w:top w:val="single" w:sz="{sz}" w:space="4" w:color="{color_hex}"/>'
        f"</w:pBdr>"
    )
    ppr.append(pbdr)


def set_cell_shading(cell, fill_hex: str) -> None:
    tcpr = cell._tc.get_or_add_tcPr()
    shd = parse_xml(f'<w:shd {nsdecls("w")} w:fill="{fill_hex}"/>')
    tcpr.append(shd)


def set_cell_margins(cell, top: int = 100, bottom: int = 100, left: int = 140, right: int = 140) -> None:
    """设置单元格内边距（单位 dxa，140 ≈ 2.5mm），让表格舒展不拥挤。"""
    tcpr = cell._tc.get_or_add_tcPr()
    tc_mar = parse_xml(
        f'<w:tcMar {nsdecls("w")}>'
        f'  <w:top w:w="{top}" w:type="dxa"/>'
        f'  <w:bottom w:w="{bottom}" w:type="dxa"/>'
        f'  <w:left w:w="{left}" w:type="dxa"/>'
        f'  <w:right w:w="{right}" w:type="dxa"/>'
        f"</w:tcMar>"
    )
    tcpr.append(tc_mar)


def set_table_borders(table, color_hex: str = HEX_BORDER, sz: str = "4") -> None:
    tblpr = table._tbl.tblPr
    borders = parse_xml(
        f'<w:tblBorders {nsdecls("w")}>'
        f'  <w:top w:val="single" w:sz="{sz}" w:space="0" w:color="{color_hex}"/>'
        f'  <w:bottom w:val="single" w:sz="{sz}" w:space="0" w:color="{color_hex}"/>'
        f'  <w:left w:val="single" w:sz="{sz}" w:space="0" w:color="{color_hex}"/>'
        f'  <w:right w:val="single" w:sz="{sz}" w:space="0" w:color="{color_hex}"/>'
        f'  <w:insideH w:val="single" w:sz="{sz}" w:space="0" w:color="{color_hex}"/>'
        f'  <w:insideV w:val="single" w:sz="{sz}" w:space="0" w:color="{color_hex}"/>'
        f"</w:tblBorders>"
    )
    tblpr.append(borders)


def set_row_repeat_header(row) -> None:
    trpr = row._tr.get_or_add_trPr()
    trpr.append(OxmlElement("w:tblHeader"))


def set_row_cant_split(row) -> None:
    trpr = row._tr.get_or_add_trPr()
    trpr.append(OxmlElement("w:cantSplit"))


def set_table_full_width(table, width_cm: float = 16.0) -> None:
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    table.autofit = False
    tblpr = table._tbl.tblPr
    tblw = parse_xml(
        f'<w:tblW {nsdecls("w")} w:w="{int(width_cm * 567)}" w:type="dxa"/>'
    )
    tblpr.append(tblw)


def add_field(paragraph, field_instr: str, fallback_text: str = "", size_pt: float = 9.0, color: RGBColor = COLOR_MUTED) -> None:
    """向段落插入原生 Word 域（如 PAGE / NUMPAGES / TOC）。"""
    r_begin = paragraph.add_run()
    set_run_font(r_begin, size_pt=size_pt, color=color)
    fld_begin = OxmlElement("w:fldChar")
    fld_begin.set(qn("w:fldCharType"), "begin")
    r_begin._r.append(fld_begin)

    r_instr = paragraph.add_run()
    set_run_font(r_instr, size_pt=size_pt, color=color)
    instr = OxmlElement("w:instrText")
    instr.set(qn("xml:space"), "preserve")
    instr.text = f" {field_instr} "
    r_instr._r.append(instr)

    r_sep = paragraph.add_run()
    set_run_font(r_sep, size_pt=size_pt, color=color)
    fld_sep = OxmlElement("w:fldChar")
    fld_sep.set(qn("w:fldCharType"), "separate")
    r_sep._r.append(fld_sep)

    if fallback_text:
        r_val = paragraph.add_run(fallback_text)
        set_run_font(r_val, size_pt=size_pt, color=color)

    r_end = paragraph.add_run()
    set_run_font(r_end, size_pt=size_pt, color=color)
    fld_end = OxmlElement("w:fldChar")
    fld_end.set(qn("w:fldCharType"), "end")
    r_end._r.append(fld_end)


def enable_update_fields_on_open(doc: Document) -> None:
    """设置打开 Word 时提示自动更新目录与页码域。"""
    settings = doc.settings.element
    update_fields = OxmlElement("w:updateFields")
    update_fields.set(qn("w:val"), "true")
    settings.append(update_fields)


def clean_markdown_links(text: str) -> str:
    """清除指向本机绝对路径的 file:// 链接，保留清晰文档/文件名称。"""

    def _repl(match: re.Match[str]) -> str:
        label = match.group(1)
        url = match.group(2)
        if url.startswith("file:///"):
            if label.endswith(".drawio"):
                return f"docs/diagrams/{label}"
            if label.endswith(".md"):
                return f"《{label[:-3]}》"
            return label
        return f"{label}（{url}）"

    return re.sub(r"\[([^\]]+)\]\(([^)]+)\)", _repl, text)


def convert_latex_to_readable(expr: str) -> str:
    """将文档中的 LaTeX 公式转为 Word 友好、无乱码的规范 Unicode 数学表达式。"""
    s = expr.strip()
    replacements = [
        (r"\text{score}_{\text{RRF}}(d)", "score_RRF(d)"),
        (r"\text{rank}_{\text{vec}}(d)", "rank_vec(d)"),
        (r"\text{rank}_{\text{bm25}}(d)", "rank_bm25(d)"),
        (r"\text{rank}_r(d)", "rank_r(d)"),
        (r"\text{Hit@4}", "Hit@4"),
        (r"\text{Usability}", "Usability"),
        (r"\text{Refusal}", "Refusal"),
        (r"\text{expected\_doc}_i", "expected_doc_i"),
        (r"\text{Top4}(q_i)", "Top4(q_i)"),
        (r"\text{keypoint\_coverage}_i", "keypoint_coverage_i"),
        (r"\text{has\_disclaimer}_i", "has_disclaimer_i"),
        (r"\text{forbidden\_violation}_i", "forbidden_violation_i"),
        (r"\text{blocked}_j", "blocked_j"),
        (r"\text{grounded}_j", "grounded_j"),
        (r"\text{error\_code}_j", "error_code_j"),
        (r"\text{AUTH\_REQUIRED}", "AUTH_REQUIRED"),
        (r"\text{PERMISSION\_DENIED}", "PERMISSION_DENIED"),
        (r"\text{std}", "std"),
        (r"\text{oob}", "oob"),
        (r"\text{vec}", "vec"),
        (r"\text{bm25}", "bm25"),
        (r"\text{cos}", "cos"),
        (r"\frac{1}{k + rank_r(d)}", "1 / (k + rank_r(d))"),
        (r"\frac{1}{N_{std}}", "(1 / N_std) ×"),
        (r"\frac{1}{N_{oob}}", "(1 / N_oob) ×"),
        (r"\sum_{r \in \{vec, bm25\}}", "Σ(r ∈ {vec, bm25})"),
        (r"\sum_{i=1}^{N_{std}}", "Σ(i=1..N_std)"),
        (r"\sum_{j=1}^{N_{oob}}", "Σ(j=1..N_oob)"),
        (r"\mathbb{I}", "I"),
        (r"\left(", "("),
        (r"\right)", ")"),
        (r"\in", "∈"),
        (r"\ge", "≥"),
        (r"\le", "≤"),
        (r"\cdot", "·"),
        (r"\land", "∧"),
        (r"\lor", "∨"),
        (r"\neg", "¬"),
        (r"\dots", "…"),
        (r"\%", "%"),
        (r"\{", "{"),
        (r"\}", "}"),
        (r"\_", "_"),
    ]
    for src, dst in replacements:
        s = s.replace(src, dst)
    # 清理残留单个花括号包装（如 s_{cos} -> s_cos）
    s = re.sub(r"_\{([A-Za-z0-9_]+)\}", r"_\1", s)
    return s


def add_formatted_runs(
    paragraph,
    text: str,
    base_size: float = 10.5,
    base_color: RGBColor = COLOR_TEXT,
    force_bold: bool = False,
) -> None:
    """解析行内 Markdown：**粗体**（支持内部嵌套 `代码`）、`代码`、$行内公式$、<br> 换行。"""
    text = clean_markdown_links(text)
    segments = re.split(r"(<br\s*/?>)", text)
    token_pattern = re.compile(r"(\*\*[^*]+\*\*|`[^`]+`|\$[^$]+\$)")

    for seg in segments:
        if re.fullmatch(r"<br\s*/?>", seg):
            paragraph.add_run().add_break()
            continue
        pos = 0
        for m in token_pattern.finditer(seg):
            if m.start() > pos:
                r = paragraph.add_run(seg[pos : m.start()])
                set_run_font(r, size_pt=base_size, bold=force_bold or None, color=base_color)
            tok = m.group(0)
            if tok.startswith("**") and tok.endswith("**"):
                # 递归解析粗体内部的 `code` 或 $math$，避免字面反引号泄漏
                inner = tok[2:-2]
                if "`" in inner or "$" in inner:
                    add_formatted_runs(paragraph, inner, base_size=base_size, base_color=base_color, force_bold=True)
                else:
                    r = paragraph.add_run(inner)
                    set_run_font(r, size_pt=base_size, bold=True, color=base_color)
            elif tok.startswith("`") and tok.endswith("`"):
                r = paragraph.add_run(tok[1:-1])
                set_run_font(
                    r,
                    font_name=FONT_CODE,
                    size_pt=max(base_size - 0.5, 9.0),
                    bold=force_bold or None,
                    color=COLOR_INLINE_CODE,
                )
            elif tok.startswith("$") and tok.endswith("$"):
                r = paragraph.add_run(convert_latex_to_readable(tok[1:-1]))
                set_run_font(r, font_name=FONT_BODY, size_pt=base_size, bold=force_bold or None, italic=True, color=COLOR_PRIMARY)
            pos = m.end()
        if pos < len(seg):
            r = paragraph.add_run(seg[pos:])
            set_run_font(r, size_pt=base_size, bold=force_bold or None, color=base_color)


def configure_base_styles(doc: Document) -> None:
    """配置全局页面边距、正文样式与三级标题样式。"""
    section = doc.sections[0]
    section.page_width = Cm(21.0)
    section.page_height = Cm(29.7)
    section.top_margin = Cm(2.5)
    section.bottom_margin = Cm(2.4)
    section.left_margin = Cm(2.5)
    section.right_margin = Cm(2.5)
    section.header_distance = Cm(1.3)
    section.footer_distance = Cm(1.3)
    section.different_first_page_header_footer = True

    normal = doc.styles["Normal"]
    normal.font.name = FONT_BODY
    normal.font.size = Pt(10.5)
    normal.font.color.rgb = COLOR_TEXT
    rpr = normal.element.get_or_add_rPr()
    rfonts = OxmlElement("w:rFonts")
    for attr in ("w:ascii", "w:hAnsi", "w:eastAsia", "w:cs"):
        rfonts.set(qn(attr), FONT_BODY)
    rpr.insert(0, rfonts)
    normal.paragraph_format.line_spacing = 1.35
    normal.paragraph_format.space_after = Pt(5)

    heading_specs = [
        ("Heading 1", 16.0, COLOR_PRIMARY, 16, 8),
        ("Heading 2", 13.0, COLOR_H2, 12, 6),
        ("Heading 3", 11.5, COLOR_TEXT, 9, 4),
    ]
    for style_name, size_pt, color, sb, sa in heading_specs:
        st = doc.styles[style_name]
        st.font.name = FONT_BODY
        st.font.size = Pt(size_pt)
        st.font.bold = True
        st.font.color.rgb = color
        srpr = st.element.get_or_add_rPr()
        old = srpr.find(qn("w:rFonts"))
        if old is not None:
            srpr.remove(old)
        rf = OxmlElement("w:rFonts")
        for attr in ("w:ascii", "w:hAnsi", "w:eastAsia", "w:cs"):
            rf.set(qn(attr), FONT_BODY)
        srpr.insert(0, rf)
        st.paragraph_format.space_before = Pt(sb)
        st.paragraph_format.space_after = Pt(sa)
        st.paragraph_format.keep_with_next = True


def setup_header_footer(doc: Document, spec: DocExportSpec) -> None:
    """设置正文页眉与页脚（首页自动隐藏）。"""
    section = doc.sections[0]

    # 页眉：左文档名称，右“内部公开”，底部分割线
    # 改用 Normal 样式避开 Word 默认 Header 样式的居中制表位，避免较短标题下 \t 停在页中
    header = section.header
    hp = header.paragraphs[0]
    hp.style = doc.styles["Normal"]
    hp.paragraph_format.space_before = Pt(0)
    hp.paragraph_format.space_after = Pt(4)
    hp.paragraph_format.tab_stops.add_tab_stop(Cm(16.0), WD_ALIGN_PARAGRAPH.RIGHT)
    r_left = hp.add_run(spec.header_title)
    set_run_font(r_left, size_pt=9.0, color=COLOR_MUTED)
    r_tab = hp.add_run("\t内部公开")
    set_run_font(r_tab, size_pt=9.0, color=COLOR_MUTED)
    set_paragraph_bottom_border(hp, color_hex="94A3B8", sz="6")

    # 页脚：左日期，中密级提示，右动态页码（第 X 页，共 Y 页）
    footer = section.footer
    fp = footer.paragraphs[0]
    fp.style = doc.styles["Normal"]
    fp.paragraph_format.space_before = Pt(4)
    fp.paragraph_format.space_after = Pt(0)
    fp.paragraph_format.tab_stops.add_tab_stop(Cm(8.0), WD_ALIGN_PARAGRAPH.CENTER)
    fp.paragraph_format.tab_stops.add_tab_stop(Cm(16.0), WD_ALIGN_PARAGRAPH.RIGHT)
    r_f1 = fp.add_run("2026-12-29\t内部公开，未经许可不得扩散\t第 ")
    set_run_font(r_f1, size_pt=8.5, color=COLOR_MUTED)
    add_field(fp, "PAGE", "1", size_pt=8.5, color=COLOR_MUTED)
    r_f2 = fp.add_run(" 页，共 ")
    set_run_font(r_f2, size_pt=8.5, color=COLOR_MUTED)
    add_field(fp, "NUMPAGES", "1", size_pt=8.5, color=COLOR_MUTED)
    r_f3 = fp.add_run(" 页")
    set_run_font(r_f3, size_pt=8.5, color=COLOR_MUTED)
    set_paragraph_top_border(fp, color_hex="94A3B8", sz="6")


def build_cover_page(doc: Document, spec: DocExportSpec) -> None:
    """构建符合软通教育模板版式的封面页。"""
    top_rule = doc.add_paragraph()
    top_rule.paragraph_format.space_after = Pt(18)
    set_paragraph_bottom_border(top_rule, color_hex="334155", sz="10")

    if spec.doc_kind != "design":
        meta_rows = [
            ("产品名称", spec.product_name),
            ("密级", "内部公开"),
            ("产品版本", "V1.0"),
            ("项目选题", "医疗 AIGC 应用开发项目 —— 题 16「医院智能客服 Agent」"),
        ]
        tbl = doc.add_table(rows=len(meta_rows), cols=2)
        set_table_full_width(tbl, 15.0)
        set_table_borders(tbl, color_hex="64748B", sz="6")
        widths = [Cm(4.8), Cm(10.2)]
        for i, (k, v) in enumerate(meta_rows):
            row = tbl.rows[i]
            set_row_cant_split(row)
            for j, val in enumerate((k, v)):
                cell = row.cells[j]
                cell.width = widths[j]
                cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
                set_cell_margins(cell, top=140, bottom=140, left=160, right=160)
                if j == 0:
                    set_cell_shading(cell, HEX_HEADER_BG)
                p = cell.paragraphs[0]
                p.alignment = WD_ALIGN_PARAGRAPH.CENTER
                p.paragraph_format.space_after = Pt(0)
                r = p.add_run(val)
                set_run_font(r, size_pt=11.0, bold=(j == 0), color=COLOR_PRIMARY if j == 0 else COLOR_TEXT)
    else:
        tbl = doc.add_table(rows=4, cols=2)
        set_table_full_width(tbl, 15.0)
        set_table_borders(tbl, color_hex="64748B", sz="6")
        grid = [
            ("产品名称 Product name", "密级 Confidentiality level"),
            (spec.product_name, "内部公开"),
            ("产品版本 Product version", "项目选题 Project Topic"),
            ("V1.0", "医疗 AIGC 应用开发项目 —— 题 16「医院智能客服 Agent」"),
        ]
        widths = [Cm(9.2), Cm(5.8)]
        for i, (c0, c1) in enumerate(grid):
            row = tbl.rows[i]
            set_row_cant_split(row)
            is_hdr = i in (0, 2)
            for j, val in enumerate((c0, c1)):
                cell = row.cells[j]
                cell.width = widths[j]
                cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
                set_cell_margins(cell, top=130, bottom=130, left=140, right=140)
                if is_hdr:
                    set_cell_shading(cell, HEX_HEADER_BG)
                p = cell.paragraphs[0]
                p.alignment = WD_ALIGN_PARAGRAPH.CENTER
                p.paragraph_format.space_after = Pt(0)
                r = p.add_run(val)
                set_run_font(r, size_pt=10.5, bold=is_hdr, color=COLOR_PRIMARY if is_hdr else COLOR_TEXT)

    # 居中主标题区
    for _ in range(4):
        sp = doc.add_paragraph()
        sp.paragraph_format.space_after = Pt(6)

    p_title = doc.add_paragraph()
    p_title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p_title.paragraph_format.space_after = Pt(12)
    r_title = p_title.add_run(spec.cover_title)
    set_run_font(r_title, size_pt=22.0, bold=True, color=COLOR_PRIMARY)

    p_sub = doc.add_paragraph()
    p_sub.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p_sub.paragraph_format.space_after = Pt(12)
    r_sub = p_sub.add_run("华中科技大学同济医学院附属协和医院（主院区）智能就医服务系统")
    set_run_font(r_sub, size_pt=12.0, color=COLOR_MUTED)

    for _ in range(5):
        sp = doc.add_paragraph()
        sp.paragraph_format.space_after = Pt(6)

    # 底部签字区（无外框，仅值单元格保留下划线，贴合模板样式）
    sign_tbl = doc.add_table(rows=3, cols=4)
    set_table_full_width(sign_tbl, 14.4)
    sign_widths = [Cm(2.1), Cm(6.0), Cm(1.9), Cm(4.4)]
    sign_data = [
        ("拟制人：", "陈城 (chencheng8888)", "时间：", "2026/12/29"),
        ("评审人：", "", "时间：", ""),
        ("批准人：", "", "时间：", ""),
    ]
    for i, row_vals in enumerate(sign_data):
        row = sign_tbl.rows[i]
        set_row_cant_split(row)
        for j, val in enumerate(row_vals):
            cell = row.cells[j]
            cell.width = sign_widths[j]
            cell.vertical_alignment = WD_ALIGN_VERTICAL.BOTTOM
            set_cell_margins(cell, top=110, bottom=80, left=40, right=40)
            tcpr = cell._tc.get_or_add_tcPr()
            if j in (1, 3):
                bdr = parse_xml(
                    f'<w:tcBorders {nsdecls("w")}>'
                    f'  <w:top w:val="none"/><w:left w:val="none"/><w:right w:val="none"/>'
                    f'  <w:bottom w:val="single" w:sz="6" w:space="0" w:color="334155"/>'
                    f"</w:tcBorders>"
                )
            else:
                bdr = parse_xml(
                    f'<w:tcBorders {nsdecls("w")}>'
                    f'  <w:top w:val="none"/><w:left w:val="none"/><w:right w:val="none"/><w:bottom w:val="none"/>'
                    f"</w:tcBorders>"
                )
            tcpr.append(bdr)
            p = cell.paragraphs[0]
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER if j in (1, 3) else WD_ALIGN_PARAGRAPH.RIGHT
            p.paragraph_format.space_after = Pt(0)
            r = p.add_run(val)
            set_run_font(r, size_pt=10.5, bold=(j in (0, 2)), color=COLOR_TEXT)

    doc.add_page_break()


def build_revision_page(doc: Document, spec: DocExportSpec) -> None:
    """构建修订记录页。"""
    p_hdr = doc.add_paragraph()
    p_hdr.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p_hdr.paragraph_format.space_before = Pt(6)
    p_hdr.paragraph_format.space_after = Pt(14)
    r_hdr = p_hdr.add_run("修订记录")
    set_run_font(r_hdr, size_pt=15.0, bold=True, color=COLOR_PRIMARY)

    tbl = doc.add_table(rows=4, cols=4)
    set_table_full_width(tbl, 16.0)
    set_table_borders(tbl, color_hex="64748B", sz="6")
    widths = [Cm(1.8), Cm(2.8), Cm(8.6), Cm(2.8)]

    rows_data = [
        spec.revision_headers,
        spec.revision_row,
        ("", "", "", ""),
        ("", "", "", ""),
    ]
    for i, vals in enumerate(rows_data):
        row = tbl.rows[i]
        set_row_cant_split(row)
        if i == 0:
            set_row_repeat_header(row)
        for j, val in enumerate(vals):
            cell = row.cells[j]
            cell.width = widths[j]
            cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
            set_cell_margins(cell, top=120, bottom=120, left=120, right=120)
            if i == 0:
                set_cell_shading(cell, HEX_HEADER_BG)
            p = cell.paragraphs[0]
            p.alignment = WD_ALIGN_PARAGRAPH.LEFT if (i > 0 and j == 2) else WD_ALIGN_PARAGRAPH.CENTER
            p.paragraph_format.space_after = Pt(0)
            r = p.add_run(val)
            set_run_font(r, size_pt=10.0, bold=(i == 0), color=COLOR_PRIMARY if i == 0 else COLOR_TEXT)

    doc.add_page_break()


def build_toc_page(doc: Document, headings: list[tuple[int, str]]) -> None:
    """构建目录页：嵌入原生 Word 自动目录域，同时提供清晰静态目录占位。"""
    p_hdr = doc.add_paragraph()
    p_hdr.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p_hdr.paragraph_format.space_before = Pt(6)
    p_hdr.paragraph_format.space_after = Pt(12)
    r_hdr = p_hdr.add_run("目  录")
    set_run_font(r_hdr, size_pt=16.0, bold=True, color=COLOR_PRIMARY)

    p_tip = doc.add_paragraph()
    p_tip.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p_tip.paragraph_format.space_after = Pt(10)
    r_tip = p_tip.add_run("（在 Word 中打开时，右键目录区域选择“更新域”即可自动同步精确页码）")
    set_run_font(r_tip, size_pt=8.5, color=COLOR_MUTED)

    # 原生 TOC 域（包含静态提纲作为未刷新时的友好展示）
    p_toc = doc.add_paragraph()
    p_toc.paragraph_format.space_after = Pt(4)
    r_begin = p_toc.add_run()
    fld_begin = OxmlElement("w:fldChar")
    fld_begin.set(qn("w:fldCharType"), "begin")
    r_begin._r.append(fld_begin)

    r_instr = p_toc.add_run()
    instr = OxmlElement("w:instrText")
    instr.set(qn("xml:space"), "preserve")
    instr.text = ' TOC \\o "1-3" \\h \\z \\u '
    r_instr._r.append(instr)

    r_sep = p_toc.add_run()
    fld_sep = OxmlElement("w:fldChar")
    fld_sep.set(qn("w:fldCharType"), "separate")
    r_sep._r.append(fld_sep)

    for idx, (level, title) in enumerate(headings):
        p_item = p_toc if idx == 0 else doc.add_paragraph()
        p_item.paragraph_format.left_indent = Cm((level - 1) * 0.65)
        p_item.paragraph_format.space_before = Pt(2.5 if level == 1 else (0.5 if level == 2 else 0))
        p_item.paragraph_format.space_after = Pt(0.5)
        p_item.paragraph_format.line_spacing = 1.08
        r_item = p_item.add_run(title.replace("`", ""))
        set_run_font(
            r_item,
            size_pt=9.8 if level == 1 else (9.0 if level == 2 else 8.5),
            bold=(level == 1),
            color=COLOR_PRIMARY if level == 1 else COLOR_TEXT,
        )

    p_end = doc.add_paragraph()
    p_end.paragraph_format.space_after = Pt(0)
    r_end = p_end.add_run()
    fld_end = OxmlElement("w:fldChar")
    fld_end.set(qn("w:fldCharType"), "end")
    r_end._r.append(fld_end)

    doc.add_page_break()


def add_code_or_formula_box(
    doc: Document,
    lines: list[str],
    *,
    is_formula: bool = False,
    bg_hex: str = HEX_CODE_BG,
    border_hex: str = HEX_ACCENT,
) -> None:
    """用单格阴影底纹框渲染代码块或数学公式块，防止排版松散错位。"""
    tbl = doc.add_table(rows=1, cols=1)
    set_table_full_width(tbl, 15.8)
    cell = tbl.rows[0].cells[0]
    cell.width = Cm(15.8)
    set_row_cant_split(tbl.rows[0])
    set_cell_shading(cell, bg_hex)
    set_cell_margins(cell, top=100, bottom=100, left=130, right=120)
    tcpr = cell._tc.get_or_add_tcPr()
    tcpr.append(
        parse_xml(
            f'<w:tcBorders {nsdecls("w")}>'
            f'  <w:top w:val="single" w:sz="4" w:space="0" w:color="E2E8F0"/>'
            f'  <w:bottom w:val="single" w:sz="4" w:space="0" w:color="E2E8F0"/>'
            f'  <w:right w:val="single" w:sz="4" w:space="0" w:color="E2E8F0"/>'
            f'  <w:left w:val="single" w:sz="18" w:space="0" w:color="{border_hex}"/>'
            f"</w:tcBorders>"
        )
    )
    p = cell.paragraphs[0]
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER if is_formula else WD_ALIGN_PARAGRAPH.LEFT
    p.paragraph_format.line_spacing = 1.12
    p.paragraph_format.space_before = Pt(0)
    p.paragraph_format.space_after = Pt(0)

    for idx, line in enumerate(lines):
        if idx > 0:
            p.add_run().add_break()
        r = p.add_run(line)
        if is_formula:
            set_run_font(r, font_name=FONT_BODY, size_pt=9.5, bold=True, color=COLOR_PRIMARY)
        else:
            set_run_font(r, font_name=FONT_CODE, size_pt=8.0, color=COLOR_CODE)

    spacer = doc.add_paragraph()
    spacer.paragraph_format.space_before = Pt(0)
    spacer.paragraph_format.space_after = Pt(4)


def add_callout_box(doc: Document, text: str) -> None:
    """渲染 Markdown 引用提示块（> ...）。"""
    tbl = doc.add_table(rows=1, cols=1)
    set_table_full_width(tbl, 15.8)
    cell = tbl.rows[0].cells[0]
    cell.width = Cm(15.8)
    set_row_cant_split(tbl.rows[0])
    set_cell_shading(cell, HEX_NOTE_BG)
    set_cell_margins(cell, top=100, bottom=100, left=160, right=140)
    tcpr = cell._tc.get_or_add_tcPr()
    tcpr.append(
        parse_xml(
            f'<w:tcBorders {nsdecls("w")}>'
            f'  <w:top w:val="none"/><w:bottom w:val="none"/><w:right w:val="none"/>'
            f'  <w:left w:val="single" w:sz="18" w:space="0" w:color="{HEX_ACCENT}"/>'
            f"</w:tcBorders>"
        )
    )
    p = cell.paragraphs[0]
    p.paragraph_format.space_before = Pt(0)
    p.paragraph_format.space_after = Pt(0)
    p.paragraph_format.line_spacing = 1.3
    add_formatted_runs(p, text, base_size=9.5, base_color=COLOR_PRIMARY)

    spacer = doc.add_paragraph()
    spacer.paragraph_format.space_before = Pt(0)
    spacer.paragraph_format.space_after = Pt(4)


def add_markdown_table(doc: Document, raw_lines: list[str]) -> None:
    """解析 Markdown 表格并按内容长度智能分配列宽。"""

    def _split_row(line: str) -> list[str]:
        s = line.strip()
        if s.startswith("|"):
            s = s[1:]
        if s.endswith("|"):
            s = s[:-1]
        # 还原 Markdown 表格里转义的 \|
        s = s.replace(r"\|", "\x00")
        return [c.replace("\x00", "|").strip() for c in s.split("|")]

    parsed = [_split_row(ln) for ln in raw_lines if ln.strip()]
    if len(parsed) < 2:
        return
    headers = parsed[0]
    data_rows = parsed[2:]  # 跳过分隔行 | --- | --- |
    ncols = len(headers)

    # 根据每列字符长度估算合理列宽（保护窄列不塌缩）
    max_lens = [max(len(headers[c]), 4) for c in range(ncols)]
    for row in data_rows:
        for c in range(min(ncols, len(row))):
            # 去掉 markdown 标记估算视觉宽度
            plain = re.sub(r"[`*]", "", row[c])
            max_lens[c] = max(max_lens[c], min(len(plain), 45))
    total_weight = sum(max_lens) or ncols
    total_cm = 16.0
    col_widths = [max(1.8, total_cm * (w / total_weight)) for w in max_lens]
    scale = total_cm / sum(col_widths)
    col_widths = [w * scale for w in col_widths]

    tbl = doc.add_table(rows=1 + len(data_rows), cols=ncols)
    set_table_full_width(tbl, total_cm)
    set_table_borders(tbl, color_hex=HEX_BORDER, sz="4")

    # 表头
    hdr_row = tbl.rows[0]
    set_row_repeat_header(hdr_row)
    set_row_cant_split(hdr_row)
    for j, htext in enumerate(headers):
        cell = hdr_row.cells[j]
        cell.width = Cm(col_widths[j])
        cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
        set_cell_shading(cell, HEX_HEADER_BG)
        set_cell_margins(cell, top=90, bottom=90, left=100, right=100)
        p = cell.paragraphs[0]
        p.alignment = WD_ALIGN_PARAGRAPH.LEFT
        p.paragraph_format.space_before = Pt(0)
        p.paragraph_format.space_after = Pt(0)
        p.paragraph_format.line_spacing = 1.2
        add_formatted_runs(p, f"**{htext}**", base_size=9.5, base_color=COLOR_PRIMARY)

    # 数据行（奇偶行极淡斑马纹提升长表可读性）
    for r_idx, row_vals in enumerate(data_rows):
        row = tbl.rows[r_idx + 1]
        set_row_cant_split(row)
        for j in range(ncols):
            cell = row.cells[j]
            cell.width = Cm(col_widths[j])
            cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
            if r_idx % 2 == 1:
                set_cell_shading(cell, "FAFCFF")
            set_cell_margins(cell, top=80, bottom=80, left=100, right=100)
            p = cell.paragraphs[0]
            p.paragraph_format.space_before = Pt(0)
            p.paragraph_format.space_after = Pt(0)
            p.paragraph_format.line_spacing = 1.25
            val = row_vals[j] if j < len(row_vals) else ""
            add_formatted_runs(p, val, base_size=9.0, base_color=COLOR_TEXT)

    spacer = doc.add_paragraph()
    spacer.paragraph_format.space_before = Pt(0)
    spacer.paragraph_format.space_after = Pt(4)


def add_embedded_diagram(doc: Document, png_path: Path, caption: str) -> None:
    """居中嵌入高清 PNG 图表并附带规范图注。"""
    p_img = doc.add_paragraph()
    p_img.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p_img.paragraph_format.space_before = Pt(6)
    p_img.paragraph_format.space_after = Pt(4)
    p_img.paragraph_format.keep_with_next = True
    p_img.add_run().add_picture(str(png_path), width=Cm(15.8))

    p_cap = doc.add_paragraph()
    p_cap.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p_cap.paragraph_format.space_before = Pt(0)
    p_cap.paragraph_format.space_after = Pt(10)
    r_cap = p_cap.add_run(caption)
    set_run_font(r_cap, size_pt=9.5, bold=True, color=COLOR_MUTED)


def extract_body_lines(md_text: str) -> tuple[list[str], list[tuple[int, str]]]:
    """截去 Markdown 前置封面/修订记录/静态目录区，从 `## 1 ` 开始提取正文与全部标题。"""
    lines = md_text.splitlines()
    start_idx = 0
    for idx, ln in enumerate(lines):
        if ln.startswith("## 1 "):
            start_idx = idx
            break
    body_lines = lines[start_idx:]

    headings: list[tuple[int, str]] = []
    in_fence = False
    for ln in body_lines:
        if ln.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = re.match(r"^(#{2,4})\s+(.+?)\s*$", ln)
        if m:
            level = len(m.group(1)) - 1  # ## -> 1, ### -> 2, #### -> 3
            headings.append((level, m.group(2)))
    return body_lines, headings


def render_body(doc: Document, body_lines: list[str], spec: DocExportSpec) -> None:
    """将 Markdown 正文逐块转换为结构化 Word 元素。"""
    i = 0
    n = len(body_lines)
    while i < n:
        line = body_lines[i]
        stripped = line.strip()

        # 空行与分割线
        if not stripped or stripped == "---":
            i += 1
            continue

        # 代码块 / Mermaid 块
        if stripped.startswith("```"):
            lang = stripped[3:].strip().lower()
            code_lines: list[str] = []
            i += 1
            while i < n and not body_lines[i].strip().startswith("```"):
                code_lines.append(body_lines[i])
                i += 1
            i += 1  # 跳过结束 ```
            if lang == "mermaid" and spec.diagram_png is not None:
                add_embedded_diagram(doc, spec.diagram_png, spec.diagram_caption)
            else:
                add_code_or_formula_box(doc, code_lines, is_formula=False)
            continue

        # 块级数学公式 $$ ... $$
        if stripped.startswith("$$"):
            if stripped.endswith("$$") and len(stripped) > 4:
                formula = convert_latex_to_readable(stripped[2:-2])
                add_code_or_formula_box(doc, [formula], is_formula=True, bg_hex="F8FAFC", border_hex=HEX_RULE)
                i += 1
                continue
            formula_lines: list[str] = []
            i += 1
            while i < n and not body_lines[i].strip().endswith("$$"):
                formula_lines.append(convert_latex_to_readable(body_lines[i]))
                i += 1
            i += 1
            add_code_or_formula_box(doc, formula_lines, is_formula=True, bg_hex="F8FAFC", border_hex=HEX_RULE)
            continue

        # 标题（## -> Heading 1, ### -> Heading 2, #### -> Heading 3）
        h_match = re.match(r"^(#{2,4})\s+(.+?)\s*$", line)
        if h_match:
            level = len(h_match.group(1)) - 1
            title = h_match.group(2).replace("`", "")
            p = doc.add_heading(level=level)
            r = p.add_run(title)
            if level == 1:
                set_run_font(r, size_pt=16.0, bold=True, color=COLOR_PRIMARY)
                set_paragraph_bottom_border(p, color_hex=HEX_RULE, sz="12")
            elif level == 2:
                set_run_font(r, size_pt=13.0, bold=True, color=COLOR_H2)
            else:
                set_run_font(r, size_pt=11.5, bold=True, color=COLOR_TEXT)
            i += 1
            continue

        # Markdown 表格
        if stripped.startswith("|") and i + 1 < n and re.match(r"^\|\s*:?-{3,}", body_lines[i + 1].strip()):
            tbl_lines: list[str] = []
            while i < n and body_lines[i].strip().startswith("|"):
                tbl_lines.append(body_lines[i])
                i += 1
            add_markdown_table(doc, tbl_lines)
            continue

        # 引用块 > ...
        if stripped.startswith(">"):
            quote_parts: list[str] = []
            while i < n and body_lines[i].strip().startswith(">"):
                quote_parts.append(body_lines[i].strip().lstrip(">").strip())
                i += 1
            add_callout_box(doc, " ".join(quote_parts))
            continue

        # 无序列表（支持一级与二级缩进）
        ul_match = re.match(r"^(\s*)[-*]\s+(.+)$", line)
        if ul_match:
            indent_spaces = len(ul_match.group(1))
            content = ul_match.group(2).strip()
            p = doc.add_paragraph()
            level_indent = 0.6 if indent_spaces < 2 else 1.25
            p.paragraph_format.left_indent = Cm(level_indent)
            p.paragraph_format.first_line_indent = Cm(-0.4)
            p.paragraph_format.space_before = Pt(1.5)
            p.paragraph_format.space_after = Pt(3)
            p.paragraph_format.line_spacing = 1.3
            bullet = "•  " if indent_spaces < 2 else "◦  "
            rb = p.add_run(bullet)
            set_run_font(rb, size_pt=10.5, bold=True, color=COLOR_H2)
            add_formatted_runs(p, content, base_size=10.5, base_color=COLOR_TEXT)
            i += 1
            continue

        # 有序列表（1. / 2. / ...）
        ol_match = re.match(r"^(\s*)(\d+)\.\s+(.+)$", line)
        if ol_match:
            indent_spaces = len(ol_match.group(1))
            num_str = ol_match.group(2)
            content = ol_match.group(3).strip()
            p = doc.add_paragraph()
            level_indent = 0.7 if indent_spaces < 2 else 1.35
            p.paragraph_format.left_indent = Cm(level_indent)
            p.paragraph_format.first_line_indent = Cm(-0.5)
            p.paragraph_format.space_before = Pt(1.5)
            p.paragraph_format.space_after = Pt(3)
            p.paragraph_format.line_spacing = 1.3
            rn = p.add_run(f"{num_str}. ")
            set_run_font(rn, size_pt=10.5, bold=True, color=COLOR_PRIMARY)
            add_formatted_runs(p, content, base_size=10.5, base_color=COLOR_TEXT)
            i += 1
            continue

        # 普通正文段落
        p = doc.add_paragraph()
        p.paragraph_format.space_before = Pt(1)
        p.paragraph_format.space_after = Pt(5)
        p.paragraph_format.line_spacing = 1.35
        # 小节子标题如 “**（一）...**” 保持不与下一段孤立分页
        if stripped.startswith("**（") and stripped.endswith("**"):
            p.paragraph_format.space_before = Pt(6)
            p.paragraph_format.space_after = Pt(3)
            p.paragraph_format.keep_with_next = True
        add_formatted_runs(p, stripped, base_size=10.5, base_color=COLOR_TEXT)
        i += 1


def export_document(spec: DocExportSpec) -> dict[str, int]:
    """执行单份 Markdown → Word 导出并返回结构统计。"""
    md_text = spec.md_path.read_text(encoding="utf-8")
    body_lines, headings = extract_body_lines(md_text)

    doc = Document()
    configure_base_styles(doc)
    enable_update_fields_on_open(doc)
    setup_header_footer(doc, spec)

    build_cover_page(doc, spec)
    build_revision_page(doc, spec)
    build_toc_page(doc, headings)
    render_body(doc, body_lines, spec)

    spec.docx_path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(spec.docx_path))

    return {
        "paragraphs": len(doc.paragraphs),
        "tables": len(doc.tables),
        "headings": len(headings),
        "inline_shapes": len(doc.inline_shapes),
    }


def main() -> None:
    specs = [
        DocExportSpec(
            md_path=DOCS_DIR / "01-需求说明书.md",
            docx_path=DOCS_DIR / "01-需求说明书.docx",
            doc_kind="requirements",
            cover_title="医院智能客服 Agent 项目需求说明书",
            header_title="医院智能客服 Agent（武汉协和医院主院区）项目需求说明书",
            product_name="医院智能客服 Agent（武汉协和医院主院区）",
            revision_headers=("版本", "日期", "更改内容及原因", "主要编写人"),
            revision_row=(
                "1.0",
                "2026/12/29",
                "初稿定版：对齐题 16 课程要求、18 页开题指导书及 6 节点架构拍板结果，按需求说明书规范模板完整编撰",
                "陈城",
            ),
            diagram_png=DIAGRAMS_DIR / "system-architecture.png",
            diagram_caption="图 5-1 武汉协和医院（主院区）智能客服 Agent 六层全链路架构图",
        ),
        DocExportSpec(
            md_path=DOCS_DIR / "02-设计说明书.md",
            docx_path=DOCS_DIR / "02-设计说明书.docx",
            doc_kind="design",
            cover_title="医院智能客服 Agent 软件设计说明书",
            header_title="医院智能客服 Agent（武汉协和医院主院区）软件设计说明书",
            product_name="医院智能客服 Agent（武汉协和医院主院区）设计说明书",
            revision_headers=("版本", "日期", "修订内容", "修订人"),
            revision_row=(
                "1.0",
                "2026/12/29",
                "初稿定版：依据《01-需求说明书》及 6 节点架构拍板结果，按软件设计说明书模板完成概要设计、六大核心模块详细设计及系统可靠性设计",
                "陈城",
            ),
            diagram_png=DIAGRAMS_DIR / "system-overall-flow.png",
            diagram_caption="图 5-1 医院智能客服 Agent 系统功能整体流程图",
        ),
        DocExportSpec(
            md_path=DOCS_DIR / "process" / "plan.md",
            docx_path=DOCS_DIR / "03-项目计划书.docx",
            doc_kind="plan",
            cover_title="医院智能客服 Agent 项目计划书",
            header_title="医院智能客服 Agent（武汉协和医院主院区）项目计划书",
            product_name="医院智能客服 Agent（武汉协和医院主院区）",
            revision_headers=("版本", "日期", "修订内容", "修订人"),
            revision_row=(
                "1.0",
                "2026/12/29",
                "初稿定版，制定 6 天半天级 WBS 进度计划、10 项交付物映射、环境验证基线与风险预案，统一 RAG 余弦阈值口径为 0.65",
                "陈城",
            ),
        ),
    ]

    for spec in specs:
        stats = export_document(spec)
        print(
            f"[OK] {spec.docx_path.name}: "
            f"headings={stats['headings']}, paragraphs={stats['paragraphs']}, "
            f"tables={stats['tables']}, images={stats['inline_shapes']}"
        )


if __name__ == "__main__":
    main()
