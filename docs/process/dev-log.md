| 项目信息 | 内容 |
| --- | --- |
| **产品名称** | 医院智能客服 Agent（武汉协和医院主院区） |
| **项目选题** | 医疗 AIGC 应用开发项目 —— 题 16「医院智能客服 Agent」 |
| **文档类别** | 输出物 4：《研发日志》（过程管理文档，全程按日持续更新） |
| **拟制 / 开发者** | 陈诚（`chencheng8888`） |
| **代码仓库** | `https://github.com/chencheng8888/hospital-service-agent`（`main` 分支） |
| **当前更新日期** | 2026-12-30（已完成 Day 1–Day 2 全部里程碑并推送远端；预推进 Day 3 核心实现并通过全量测试与真网联调） |

# 医院智能客服 Agent 每日研发日志

> 对应《医疗 AIGC 应用开发项目开题指导》第 5 章输出物 4（全程持续提交）。按日如实记录目标、产出、技术排障（含 TDD 红转绿过程）、量化验证结果与未跑项声明。

---

## 阶段进度总览

| 日期 | 对应计划阶段 | 核心里程碑 | 自动化测试状态 | Git 提交留痕 |
| --- | --- | --- | --- | --- |
| **2026-12-29** | Day 1 | 需求/设计/计划书定稿与六层架构对齐 + 最小混合 RAG 闭环落地 | `13/13` 通过 | `c21e887`、`1e795bd`（已推送） |
| **2026-12-30** | Day 2 | 33 篇四格式单院区公开语料扩充 + 来源清单 + 全量建库与 10 题抽检 | `18/18` 通过 | `7ab7bde`、`4213f0b`（已推送） |
| **2026-12-30（下午预推进）** | Day 3 预实现 | SQLite 7 表动态演示库 + 6 工具与 L2 硬鉴权 + 显式路由与 ToolLoop + `deepseek-flash` 真网联调 | `28/28` 通过 + 6 组真网通过 | 本地工作区已验绿（按计划 Day 3 复核提交） |

---

## Day 1（2026-12-29）— 开题基线、六层架构对齐与最小闭环搭建

| 召集人 | 陈诚 | 记录人 | 陈诚 |
| --- | --- | --- | --- |
| **与会人** | 陈诚（一人一题 · 个人独立开发） | **起止时间** | 2026年12月29日 09:00 – 18:30 |
| **议题** | Day 1 每日研发进度复盘（开题基线与最小闭环） | **结论** | 完成六层架构文档基线与最小 RAG 闭环（13/13 通过） |

- **当日目标**：
  1. 定稿《01-需求说明书》《02-设计说明书》《03-项目计划书》（含六层架构图、整体流程图、6 天半天级 WBS 进度计划）并导出 3 份规范 Word 提交稿；
  2. 统一本地 `uv` + Python 3.12 虚拟环境与《05-系统提示词》；
  3. 跑通 Day 1 最小可运行闭环（`提问 → 混合 RAG 检索 → 在线/离线回答 → L1/L3 护栏 → JSONL 留痕`）与 `pytest` 单元/集成测试。
- **核心产出**：
  - 文档：`docs/01-需求说明书.md`、`docs/02-设计说明书.md`、`docs/05-系统提示词.md`、`docs/process/plan.md`、`docs/diagrams/`、`scripts/export_docs_to_docx.py`、`README.md`；
  - 代码：`app/rag/`（多格式加载、双策略切分与去重、Chroma + BM25 + RRF 检索与阈值拒答）、`scripts/build_kb.py`、`app/core/llm.py`（OpenAI 兼容 DeepSeek 客户端 + 离线兜底）、`app/main.py`（`/health`、`/api/chat`、极简测试页）；
  - 测试：`tests/test_day1_api.py`、`tests/test_day1_guardrail.py`、`tests/test_day1_rag.py`。
- **遇到的问题与解决**：
  1. 发现系统默认 `python3` 为 `3.15.3`，存在生态 wheel 兼容风险 → 切换为 `uv` 锁定 `CPython 3.12.16` 独立 `.venv`，与后续 Docker `python:3.12-slim` 基线一致；
  2. 对照 18 页《开题指导》发现初版架构图将“数据层”与“基础设施层”合并为五层、需求说明书缺 6 天进度计划 → 当日立即拆回标准六层架构并补齐进度计划表、刷新 Word 提交稿；
  3. 经双轴 `/code-review` 实测发现三类高危缺陷并按 TDD 先红后绿修复：① `BAAI/bge-small-zh-v1.5` 对含院名的同域无关问句（如“食堂今天有什么菜”）余弦基线高达 `0.57–0.64`，将默认阈值实测校准为 `0.65` 并收紧高辨识专词保护（排除“武汉/协和/医院”泛词）；② 修复 L1 护栏误杀“医生开药后去几楼取药”与漏拦“言语不清/停药”，并提前补齐 18 位身份证/11 位手机号 PII 脱敏；③ 修复 `_recursive_split` 突破 400 字上限及顶层 `# 标题` 空壳噪点切片，并统一 `trace.jsonl` 字段 Schema 与 6 轮历史截断（12 条消息）。
- **验证状态（实测通过）**：
  - `.venv/bin/pytest -v`：**13/13 通过**（2.80s，纯离线零外部 Key）；
  - `.venv/bin/python scripts/build_kb.py`（真实 `fastembed` `BAAI/bge-small-zh-v1.5`）：3 篇初始语料（1,775 有效中文字）构建 **12 个有效切片**（含 5 条 FAQ，剔除 2 个空壳标题切片）并落盘 ChromaDB + `bm25_index.json`；
  - **当日未跑项声明**：Day 1 暂未配置真实 `.env` `LLM_API_KEY`，在线 DeepSeek 真实网络生成链路延后联调。
- **当日 Git 提交**：
  - `c21e887` `docs: establish requirements, design specs, 6-day plan and diagrams`
  - `1e795bd` `feat(day1): implement minimal hybrid RAG Q&A loop with guardrails and tests`
- **当日遗留问题**：

| 序号 | 遗留问题 | 责任人 |
| --- | --- | --- |
| 1 | 将武汉协和主院区公开语料扩充至 32–35 篇（四格式齐全、≥100 FAQ）并建立 `data/source_manifest.csv` | 陈诚 |
| 2 | 补齐 `.docx` / `.pdf` 解析单元测试与全量 10 题混合检索抽检 | 陈诚 |
| 3 | 配置本地 `.env` 真实 API Key 后验证云端 DeepSeek 联调链路 | 陈诚 |

---

## Day 2（2026-12-30）— 单院区全量四格式语料扩充与混合检索验收

| 召集人 | 陈诚 | 记录人 | 陈诚 |
| --- | --- | --- | --- |
| **与会人** | 陈诚（一人一题 · 个人独立开发） | **起止时间** | 2026年12月30日 09:30 – 15:30 |
| **议题** | Day 2 每日研发进度复盘（全量语料验收与 Day 3 预推进） | **结论** | 完成 Day 2 全量语料推送并跑通 Day 3 真网联调（28/28 通过） |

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
  2. 首次全量建库后发现 8 份 `.docx`/`.pdf` 顶部的 `# 标题 + 来源：...`（无 Markdown `>` 前缀）未被过滤，导致 8 个空壳噪点切片进入索引且在同域超纲提问中排入 Top-4 → 先在 `test_whuh_full_corpus_meets_scale_format_and_manifest_contract` 补空壳零容忍断言确认报红，再扩展 `_is_metadata_only_section` 识别顶部 `来源：` 元数据段（容忍 PDF 自动折行），重跑建库后空壳切片归零（最终全量 **203** 个有效切片）且红转绿。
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
  - 附加检索复核（“从新华路过来走哪个门进协和主院区比较方便？”）：`grounded=True`，`max_cos=0.6571`，Top-1 精准命中 `04_whuh_campus_transport_and_parking.md`；
  - Day 2 收口测试套件（`.venv/bin/pytest -v`）：**18/18 全部通过**（8.75s，纯离线零外部 Key）。
- **当日 Git 提交（已推送 `origin/main`）**：
  - `7ab7bde` `data(day2): expand WHUH main-campus corpus to 33 multi-format docs with manifest`
  - `4213f0b` `fix(day2): preserve docx table order, filter metadata shells and add Day 2 RAG tests`

### Day 2 下午预推进记录（Day 3 模块提前落地与真网 DeepSeek 联调，计划明日正式提交）

- **提前落地模块**：
  - `app/db/demo_db.py`（SQLite WAL、7 张公开/演示/会话表、启动自动滚动生成 T+0..T+6 确定性演示号源、内置虚构演示患者 `WHUH-DEMO-1001/1002`）与 SQLite 持久化 `app/session/store.py`；
  - `app/tools/` 全部 6 个标准化工具（`search_knowledge_base`、`get_hospital_navigation`、`query_department_info`、`query_appointment_slots`、`verify_patient_auth`、`query_patient_card_and_reports` 含 L2 代码层硬鉴权）及 `registry.py`（域裁剪导出、8s 超时与重试 1 次）；
  - `app/agent/router.py`（4 类显式意图域裁剪路由）与 `app/agent/orchestrator.py`（原生 OpenAI ToolLoop `max_steps=5` + 离线确定性多步引擎），并接入 `app/main.py`；
  - 新增 `tests/test_day3_tools_and_db.py`（5 项单测）与 `tests/test_day3_orchestrator.py`（5 项端到端集成测试）以及过程交付文档 `docs/process/test-cases.md`。
- **真网联调发现的问题与 TDD 修复**：
  1. 核查 DeepSeek 官方 API 发现旧模型名 `deepseek-chat` 已于 2026 年 7 月下线，官方 V4.1 对应有效 Model ID 为 `deepseek-flash` → 同步更新 `app/core/config.py`、`.env.example` 与本地 `.env`（仅本地忽略，不入库）；
  2. 真实 `deepseek-flash` 联调脚本 2 时发现：模型仅调 SQLite 业务工具而未调 `search_knowledge_base`（`citations=[]`）时，仍在正文中自造了 `[1]` 悬空角标 → 先补失败回归测试确认报红，再在 `docs/05-系统提示词.md` 与 `app/agent/orchestrator.py` 增加提示词约束与 `_strip_dangling_citations` 出站清理，重跑单测与真网复测全部通过（`dangling=set()`）。
- **最新全量验证结果**：
  - 全量自动化测试 `.venv/bin/pytest -v`：**28/28 全部通过**（21.10s，纯离线零外部 Key）；
  - 真实 `https://api.deepseek.com` / `deepseek-flash` 6 组在线联调（脚本 1 放射科导航、脚本 2 两轮槽位继承与动态号源、脚本 3 朋友隐私 3ms 拦截 + 模拟授权查报告 + 跨卡拒答）：**6/6 全部通过**；
  - **未跑项声明**：Day 4 的 SSE 流式接口（`/api/chat/stream`）、双栏前端交互、Day 5 的 Docker 10 分钟冷启动与 30+10 对比评测尚未进入对应施工日，按计划顺延执行。
- **当日遗留问题**：

| 序号 | 遗留问题 | 责任人 |
| --- | --- | --- |
| 1 | Day 3 复核审查本地已验绿的 SQLite、6 工具与编排器代码并执行 Day 3 正式 Git 提交 | 陈诚 |
| 2 | Day 4 落地 SSE 流式接口（`/api/chat/stream`）、`/api/traces` 与双栏可解释性 Web 前端界面 | 陈诚 |
| 3 | Day 5 构建预打包 `fastembed` 权重的 Docker 单容器镜像，完成 10 分钟冷启动实测与 30+10 对比评测 | 陈诚 |
