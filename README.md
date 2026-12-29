# 医院智能客服 Agent（题 16 · 武汉协和医院主院区）

基于 **FastAPI + 原生 OpenAI SDK（DeepSeek）+ ChromaDB + jieba BM25（RRF）+ SQLite** 构建的医院智能客服 Agent，服务范围严格锁定**华中科技大学同济医学院附属协和医院（武汉协和医院主院区，解放大道 1277 号）**。

> **免责声明**：本系统仅用于公开就医信息咨询与院内服务演示，不提供临床诊断、处方或用药建议；涉及号源、费用、就诊卡与报告的数据均为内置演示数据，严禁使用任何真实患者隐私信息。

## 六层全链路架构

1. **① 交互层**：单容器原生 Web 页面（`app/static/`，后续迭代为双栏 SSE 对话 + 轨迹面板）
2. **② 接入层**：FastAPI 接口网关与会话状态管理（`app/main.py`、`app/session/store.py`）
3. **③ 编排层**：显式意图路由与原生 ToolLoop 编排（Day 3 落地），DeepSeek 客户端与离线降级兜底（`app/core/llm.py`）
4. **④ 能力层**：混合 RAG 检索引擎（`app/rag/`）、三层安全护栏（`app/guardrail/rules.py`）与院内服务工具集（Day 3 落地）
5. **⑤ 数据层**：武汉协和主院区公开语料（`data/raw/`）与 ChromaDB / BM25 索引；SQLite 演示与会话库（Day 3 落地）
6. **⑥ 基础设施层**：全链路 JSONL 审计日志（`logs/trace.jsonl`）、自动化评测与 Docker 单容器部署（Day 5 落地）

## 快速开始（Python 3.12 + `uv`）

### 1. 环境准备与依赖安装

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements.txt
```

### 2. 配置环境变量（可选）

```bash
cp .env.example .env
# 在 .env 中填入自己的 LLM_API_KEY（不填则自动以本地离线知识库模式运行）
```

### 3. 构建本地知识库

```bash
.venv/bin/python scripts/build_kb.py
```

### 4. 启动本地服务

```bash
.venv/bin/uvicorn app.main:app --reload --port 8000
```

打开浏览器访问 `http://127.0.0.1:8000` 即可体验问答与引用溯源，或访问 `http://127.0.0.1:8000/health` 检查服务与知识库状态。

### 5. 运行自动化测试

测试默认零外部 API Key、纯离线可复现：

```bash
.venv/bin/pytest -v
```

## 项目文档与交付进度

- [需求说明书](docs/01-需求说明书.md) ｜ [设计说明书](docs/02-设计说明书.md) ｜ [系统提示词](docs/05-系统提示词.md)
- [半天级实施计划书](docs/process/plan.md) ｜ [每日研发日志](docs/process/dev-log.md)
- **当前进度**：**Day 1** — 完成开题文档基线、六层架构对齐与“提问 → 混合 RAG 检索 → 在线/离线回答 → 安全护栏 → JSONL 留痕”最小闭环。
