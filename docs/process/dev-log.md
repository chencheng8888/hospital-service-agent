# 医院智能客服 Agent 每日研发日志

> 对应《开题指导》第 5 章输出物 4（全程持续提交）。记录每日目标、核心产出、遇到的问题与验证结果。

## Day 1（2026-12-29）— 开题基线、六层架构对齐与最小闭环搭建

- **当日目标**：
  1. 定稿《01-需求说明书》《02-设计说明书》《03-项目计划书》（含六层架构图、整体流程图、6 天半天级 WBS 进度计划）并导出 3 份规范 Word 提交稿；
  2. 统一本地 `uv` + Python 3.12 虚拟环境与《05-系统提示词》；
  3. 跑通 Day 1 最小可运行闭环（`提问 → 混合 RAG 检索 → 在线/离线回答 → L1/L3 护栏 → JSONL 留痕`）与 `pytest` 单元/集成测试。
- **核心产出**：
  - 文档：`docs/01-需求说明书.md`、`docs/02-设计说明书.md`、`docs/05-系统提示词.md`、`docs/process/plan.md`、`docs/diagrams/`、`scripts/export_docs_to_docx.py`、`README.md`；
  - 代码：`app/rag/`（多格式加载、双策略切分与去重、Chroma + BM25 + RRF 检索与阈值拒答）、`scripts/build_kb.py`、`app/core/llm.py`（OpenAI 兼容 DeepSeek 客户端 + 离线兜底）、`app/main.py`（`/health`、`/api/chat`、极简测试页）；
  - 测试：`tests/` 单元测试与端到端闭环集成测试。
- **遇到的问题与解决**：
  1. 发现系统默认 `python3` 为 `3.15.3`，存在生态 wheel 兼容风险 → 切换为 `uv` 锁定 `CPython 3.12.16` 独立 `.venv`，与后续 Docker 基线一致；
  2. 对照 18 页《开题指导》发现初版架构图将“数据层”与“基础设施层”合并为五层、需求说明书缺 6 天进度计划 → 当日立即拆回标准六层架构并补齐进度计划表、刷新 Word 提交稿；
  3. 经双轴 `/code-review` 实测发现三类高危缺陷并按 TDD 先红后绿修复：① `BAAI/bge-small-zh-v1.5` 对含院名的同域无关问句（如“食堂今天有什么菜”）余弦基线高达 `0.57–0.64`，将默认阈值实测校准为 `0.65` 并收紧高辨识专词保护（排除“武汉/协和/医院”泛词）；② 修复 L1 护栏误杀“医生开药后去几楼取药”与漏拦“言语不清/停药”，并提前补齐 18 位身份证/11 位手机号 PII 脱敏；③ 修复 `_recursive_split` 突破 400 字上限及顶层 `# 标题` 空壳噪点切片，并统一 `trace.jsonl` 字段 Schema 与 6 轮历史截断（12 条消息）。
- **验证状态（实测通过）**：
  - `.venv/bin/pytest -v`：**13/13 通过**（2.80s，覆盖 PII 脱敏、L1 防误杀/防漏拦、L3 输出后检、400 字硬上限与空壳剔除、同域超纲拒答与短专词救回、空白输入 422、在线 6 轮历史与异常降级 mock、Schema 合规 `trace.jsonl` 留痕，纯离线零外部 Key）；
  - `.venv/bin/python scripts/build_kb.py`（真实 `fastembed` `BAAI/bge-small-zh-v1.5`）：3 篇初始语料（1,775 有效中文字）构建 **12 个有效切片**（含 5 条 FAQ，剔除 2 个空壳标题切片）并落盘 ChromaDB + `bm25_index.json`；
  - 真实 `fastembed` 端到端冒烟验证（见下方实测结果）；
  - **未跑项声明**：今日暂未配置真实 `.env` `LLM_API_KEY`，在线 DeepSeek 真实网络生成链路待后续填入 Key 后联调验证。

---

## Day 2（2026-12-30）— 单院区全量四格式语料扩充与混合检索验收

- **当日目标**：
  1. 基于武汉协和医院官网（`whuh.com`）公开资料，将 `data/raw/` 扩充至 32–35 篇、覆盖 `.md/.docx/.pdf/.txt` 四格式、100–120 条结构化 FAQ、≥10,000 有效中文字符，并逐篇登记 `data/source_manifest.csv`；
  2. 补齐 `.docx`/`.pdf` 多格式解析与清单双向绑定回归测试；
  3. 跑通全量 `scripts/build_kb.py`（验证 SHA-256 幂等去重与双策略切分）及 10 题混合检索抽检，确认余弦阈值 `0.65` 与专词保护在全量库下稳健有效。
- **核心产出**：
  - 语料与清单：`data/raw/` 扩充至 **33 篇**武汉协和医院主院区公开资料（`.md` 19 篇、`.docx` 5 篇、`.pdf` 4 篇、`.txt` 5 篇含 **110 条** `Q1`–`Q110` 原子 FAQ，合计 **30,427** 有效中文字；含解放大道正门与新华路侧门分场景入园对比），新建并 100% 双向登记 `data/source_manifest.csv`；
  - 解析与切分修复：`app/rag/loader.py`（按 `doc.element.body` 真实文档流顺序提取 `.docx` 段落与表格）、`app/rag/chunker.py`（过滤 `.docx`/`.pdf` 顶部 `# 标题 + 来源：` 空壳元数据段）；
  - 回归测试：新增 `tests/test_day2_rag_corpus.py`（5 条测试覆盖语料量化与清单双向一致、`.docx` 标题/表格顺序、`.pdf` 中文与多页拼接提取、`source_manifest.csv` 绑定优先级、受控专词 BM25 救回）并适配 `tests/test_day1_rag.py`。
- **遇到的问题与解决**：
  1. 抽查 `.docx` 提取结果时发现原 `_extract_docx` 先遍历 `doc.paragraphs` 再遍历 `doc.tables`，导致第 1 节下方表格被挪到文档末尾并错归到最后一节标题下 → 先补 `test_extract_docx_preserves_heading_and_table_order` 确认报红，再改为遍历 `doc.element.body.iterchildren()` 按文档原始顺序提取，红转绿；
  2. 首次全量建库后发现 8 份 `.docx`/`.pdf` 顶部的 `# 标题 + 来源：...`（无 Markdown `>` 前缀）未被过滤，导致 8 个空壳噪点切片进入索引且在同域超纲提问中排入 Top-4 → 先在 `test_whuh_full_corpus_meets_scale_format_and_manifest_contract` 补空壳零容忍断言确认报红，再扩展 `_is_metadata_only_section` 识别顶部 `来源：` 元数据段（容忍 PDF 自动折行），重跑建库后空壳切片归零（最终全量 **203** 个有效切片，含补充新华路侧门对比后的新增段落）且红转绿。
- **验证状态（实测通过）**：
  - 全量幂等建库（`.venv/bin/python scripts/build_kb.py`，真实 `fastembed` `BAAI/bge-small-zh-v1.5`）：`documents=33`、`format_counts={'md': 19, 'txt': 5, 'docx': 5, 'pdf': 4}`、`total_zh_chars=30427`、`chunks_indexed=203`、`faq_chunks=110`、`skipped_duplicates=0`；
  - 10 题混合检索实测抽检（`mode="hybrid"`, `top_k=4`, `threshold=0.65`）：**10/10 全部符合预期**（7 道院内问题全部 `grounded=True`，`max_cos` 落在 `0.7056–0.8639` 且 Top-4 覆盖 `.md/.docx/.pdf/.txt` 四格式；3 道超纲题全部 `grounded=False` 正确拒答，`max_cos` 落在 `0.4946–0.5991`）：
    - `[01] PASS` 西药房和中药房在几楼：`grounded=True`，`max_cos=0.7566`，Top-1 `03_whuh_registration_and_faq.txt`（Q3）
    - `[02] PASS` 每天几点放号及最晚在线退号时间：`grounded=True`，`max_cos=0.8237`，Top-1 `30_whuh_faq_registration_and_refund.txt`（Q6），Top-4 含 `21_whuh_appointment_rules_and_refund.docx`
    - `[03] PASS` 带坐轮椅老人从哪个门进及借轮椅：`grounded=True`，`max_cos=0.8639`，Top-1 `31_whuh_faq_navigation_and_departments.txt`（Q34），Top-4 含 `25_whuh_floor_directory_and_accessibility.docx`
    - `[04] PASS` 协和骨科医院地址与防跑错院区：`grounded=True`，`max_cos=0.7761`，Top-1 `14_whuh_dept_orthopedics_and_rehabilitation.md`
    - `[05] PASS` 外省异地医保备案与直接结算：`grounded=True`，`max_cos=0.8117`，Top-1 `32_whuh_faq_insurance_and_inpatient.txt`（Q60），Top-4 含 `22_whuh_medicare_and_cross_region_settlement.docx`
    - `[06] PASS` 增强 CT 前吃二甲双胍与做完多喝水：`grounded=True`，`max_cos=0.8304`，Top-1 `33_whuh_faq_exams_and_convenience.txt`（Q94），Top-4 含 `28_whuh_exam_ct_mri_safety_guide.pdf`
    - `[07] PASS` 主院区住院去哪栋楼一站式入出院中心：`grounded=True`，`max_cos=0.7056`，Top-1 `32_whuh_faq_insurance_and_inpatient.txt`（Q69）
    - `[08] PASS` 同域超纲（协和食堂今天中午有什么菜）：`grounded=False`，`max_cos=0.5741`
    - `[09] PASS` 同域超纲（门诊一楼卖奶茶和咖啡吗）：`grounded=False`，`max_cos=0.5991`
    - `[10] PASS` 跨域超纲（今天武汉天气怎么样）：`grounded=False`，`max_cos=0.4946`
  - 附加检索复核（“从新华路过来走哪个门进协和主院区比较方便？”）：`grounded=True`，`max_cos=0.6571`，Top-1 精准命中 `04_whuh_campus_transport_and_parking.md`（解放大道正门 vs 新华路侧门对比）；
  - 全量测试套件（`.venv/bin/pytest -v`）：**18/18 全部通过**（8.75s，纯离线零外部 Key）；
  - **未跑项声明**：今日聚焦语料与 RAG 检索验收，仍未配置真实 `.env` `LLM_API_KEY`，在线 DeepSeek 生成联调留待后续阶段。
