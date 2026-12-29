"""混合 RAG 检索引擎：ChromaDB 向量检索 + jieba BM25 + RRF 融合 + 余弦阈值与专词保护门控。"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any, Literal

import chromadb
import jieba
from rank_bm25 import BM25Okapi

from app.core.config import Settings
from app.rag.chunker import TextChunk, chunk_documents
from app.rag.loader import load_documents


COLLECTION_NAME = "whuh_main_campus_kb"
RetrievalMode = Literal["hybrid", "vector"]

STOPWORDS = {
    "的", "了", "吗", "呢", "啊", "吧", "是", "在", "有", "我", "你", "他", "她",
    "请问", "怎么", "什么", "多少", "哪些", "哪个", "可以", "需要", "一下", "分别",
    "这个", "那个", "一个", "如何", "是否", "和", "与", "或", "？", "?", "。", "，",
    "、", "：", ":", "！", "!", "（", "）", "(", ")", " ", "\n", "\t",
}

# 高辨识医疗/院区专词特征（对齐设计说明书 §6.3.4）：
# 刻意排除“武汉 / 协和 / 医院 / 门诊”等泛高频词，防止同域超纲提问（如食堂菜单、卖奶茶）被误救回。
HIGH_SPECIFICITY_TERM_PATTERN = re.compile(
    r"(?:"
    r"\d{3,4}-\d{7,8}"
    r"|[A-Za-z]\s*层|[A-Za-z]\s*区|\d+\s*号楼"
    r"|PET-CT|MRI|CT|MR|DR|ICU|VIP|B超"
    r"|骨科医院|马场路|神龙大道|环湖路|车谷院区|金银湖院区|解放大道|中山公园"
    r"|特需门诊|名医门诊|国际VIP|输血科|放射科|康复医学科|口腔医疗中心|西药房|中药房|草药房|急诊科"
    r")",
    flags=re.IGNORECASE,
)


@dataclass
class RetrievalHit:
    """单条检索命中结果（含可解释性多路分数）。"""

    citation_id: int
    chunk_id: str
    source_file: str
    source_url: str
    category: str
    section_title: str
    content: str
    cosine_score: float
    bm25_score: float
    rrf_score: float


@dataclass
class _Candidate:
    """内部多路候选合并结构，避免在 search() 中用裸 dict 中转。"""

    chunk_id: str
    source_file: str
    source_url: str
    category: str
    section_title: str
    content: str
    cosine_score: float = 0.0
    bm25_score: float = 0.0
    rrf_score: float = 0.0


@dataclass
class RetrievalResult:
    """一次检索的整体输出及置信度门控判定。"""

    query: str
    grounded: bool
    retrieval_mode: RetrievalMode
    max_cosine_score: float
    exact_term_rescued: bool
    hits: list[RetrievalHit]

    def to_trace_chunks(self) -> list[dict[str, Any]]:
        return [
            {
                "citation_id": h.citation_id,
                "chunk_id": h.chunk_id,
                "source_file": h.source_file,
                "section_title": h.section_title,
                "cosine_score": round(h.cosine_score, 4),
                "bm25_score": round(h.bm25_score, 4),
                "rrf_score": round(h.rrf_score, 6),
            }
            for h in self.hits
        ]


def _tokenize_zh(text: str) -> list[str]:
    """中文检索分词：使用搜索引擎模式并剔除高频虚词与标点。"""
    tokens: list[str] = []
    for tok in jieba.cut_for_search(text.lower()):
        t = tok.strip()
        if not t or t in STOPWORDS:
            continue
        if re.fullmatch(r"[\W_]+", t):
            continue
        tokens.append(t)
    return tokens


def _cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    """带 L2 归一化的余弦相似度计算，避免未归一化向量点积失真。"""
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a <= 0.0 or norm_b <= 0.0:
        return 0.0
    return max(0.0, float(dot / (norm_a * norm_b)))


def _extract_high_specificity_terms(query: str) -> list[str]:
    """提取高辨识院区/医疗专词并标准化空白（使“M层”能匹配正文“M 层”）。"""
    matches = HIGH_SPECIFICITY_TERM_PATTERN.findall(query)
    return [re.sub(r"\s+", "", m).lower() for m in matches if m.strip()]


class EmbeddingAdapter:
    """向量编码适配器：生产默认 fastembed，纯离线单测支持确定性 hash 向量。"""

    def __init__(self, backend: str = "fastembed", model_name: str = "BAAI/bge-small-zh-v1.5") -> None:
        self.backend = backend
        self.model_name = model_name
        self._fastembed_model: Any = None

    def warmup(self) -> None:
        """在服务启动阶段预加载向量模型，避免首条线上请求冷加载尖峰。"""
        if self.backend == "fastembed":
            self._get_fastembed()

    def _get_fastembed(self) -> Any:
        if self._fastembed_model is None:
            from fastembed import TextEmbedding

            self._fastembed_model = TextEmbedding(model_name=self.model_name)
        return self._fastembed_model

    @staticmethod
    def _hash_embed_one(text: str, dim: int = 384) -> list[float]:
        """纯离线确定性特征哈希向量（仅用于无模型权重的纯离线单测）。"""
        vec = [0.0] * dim
        tokens = _tokenize_zh(text)
        zh_chars = "".join(re.findall(r"[\u4e00-\u9fff0-9a-zA-Z]+", text.lower()))
        bigrams = [zh_chars[i : i + 2] for i in range(max(0, len(zh_chars) - 1))]
        features = tokens + bigrams
        if not features:
            return vec

        for feat in features:
            digest = hashlib.blake2b(feat.encode("utf-8"), digest_size=8).digest()
            idx = int.from_bytes(digest[:4], "little") % dim
            sign = 1.0 if (digest[4] & 1) == 0 else -1.0
            vec[idx] += sign

        norm = math.sqrt(sum(v * v for v in vec))
        return [v / norm for v in vec] if norm > 0 else vec

    def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        if self.backend == "hash":
            return [self._hash_embed_one(t) for t in texts]
        model = self._get_fastembed()
        return [vec.tolist() for vec in model.embed(texts)]


class KnowledgeRetriever:
    """持久化混合检索引擎（ChromaDB + jieba BM25 + RRF + 余弦阈值与专词保护）。"""

    def __init__(
        self,
        persist_dir: Path,
        embedding_backend: str = "fastembed",
        embedding_model: str = "BAAI/bge-small-zh-v1.5",
        similarity_threshold: float = 0.65,
        enable_hybrid: bool = True,
        rrf_k: int = 60,
    ) -> None:
        self.persist_dir = Path(persist_dir)
        self.persist_dir.mkdir(parents=True, exist_ok=True)
        self.similarity_threshold = similarity_threshold
        self.enable_hybrid = enable_hybrid
        self.rrf_k = rrf_k

        self.embedder = EmbeddingAdapter(backend=embedding_backend, model_name=embedding_model)
        self.client = chromadb.PersistentClient(path=str(self.persist_dir))
        self.collection = self.client.get_or_create_collection(
            name=COLLECTION_NAME,
            metadata={"hnsw:space": "cosine"},
        )
        self.bm25_store_path = self.persist_dir / "bm25_index.json"
        self._bm25_docs: list[dict[str, Any]] = []
        self._bm25: BM25Okapi | None = None
        self._load_bm25_if_exists()

    @classmethod
    def from_settings(cls, cfg: Settings) -> KnowledgeRetriever:
        """统一工厂方法，避免应用启动与建库脚本重复拼装配置参数。"""
        return cls(
            persist_dir=cfg.resolve_path(cfg.chroma_persist_dir),
            embedding_backend=cfg.embedding_backend,
            embedding_model=cfg.embedding_model,
            similarity_threshold=cfg.rag_similarity_threshold,
            enable_hybrid=cfg.rag_enable_hybrid,
        )

    def _load_bm25_if_exists(self) -> None:
        if not self.bm25_store_path.exists():
            return
        try:
            data = json.loads(self.bm25_store_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        self._bm25_docs = data if isinstance(data, list) else []
        if self._bm25_docs:
            tokenized = [item["tokens"] for item in self._bm25_docs]
            self._bm25 = BM25Okapi(tokenized)

    def count(self) -> int:
        return self.collection.count()

    def is_ready(self) -> bool:
        """确认向量库与（启用混合模式时的）BM25 索引均就绪，防单侧缺失静默退化。"""
        if self.count() == 0:
            return False
        if self.enable_hybrid and self._bm25 is None:
            return False
        return True

    def warmup(self) -> None:
        """预热 fastembed 模型与 jieba 分词词典，消除首条请求冷启动延迟。"""
        self.embedder.warmup()
        jieba.initialize()

    def rebuild(self, chunks: list[TextChunk]) -> int:
        """幂等重建 Chroma 向量索引与 BM25 稀疏索引。"""
        try:
            self.client.delete_collection(name=COLLECTION_NAME)
        except Exception:
            pass
        self.collection = self.client.get_or_create_collection(
            name=COLLECTION_NAME,
            metadata={"hnsw:space": "cosine"},
        )

        if not chunks:
            self._bm25_docs = []
            self._bm25 = None
            self.bm25_store_path.write_text("[]", encoding="utf-8")
            return 0

        embeddings = self.embedder.embed([c.content for c in chunks])
        self.collection.add(
            ids=[c.chunk_id for c in chunks],
            embeddings=embeddings,
            documents=[c.content for c in chunks],
            metadatas=[
                {
                    "doc_id": c.doc_id,
                    "source_file": c.source_file,
                    "file_format": c.file_format,
                    "source_url": c.source_url,
                    "category": c.category,
                    "section_title": c.section_title,
                    "chunk_index": c.chunk_index,
                    "content_hash": c.content_hash,
                }
                for c in chunks
            ],
        )

        # 构建 BM25 索引：正文已含标题行时不再重复拼接 section_title，避免标题词频虚高翻倍
        self._bm25_docs = []
        for c in chunks:
            bm25_text = c.content if c.section_title in c.content[: len(c.section_title) + 12] else f"{c.section_title} {c.content}"
            self._bm25_docs.append({**asdict(c), "tokens": _tokenize_zh(bm25_text)})

        self.bm25_store_path.write_text(
            json.dumps(self._bm25_docs, ensure_ascii=False),
            encoding="utf-8",
        )
        self._bm25 = BM25Okapi([item["tokens"] for item in self._bm25_docs])
        return len(chunks)

    def search(
        self,
        query: str,
        category: str | None = None,
        top_k: int = 4,
        mode: RetrievalMode | None = None,
    ) -> RetrievalResult:
        """执行向量或混合检索，并严格按设计规范执行余弦阈值与高辨识专词保护判定。"""
        want_hybrid = self.enable_hybrid if mode is None else (mode == "hybrid")
        use_hybrid = want_hybrid and (self._bm25 is not None)
        retrieval_mode: RetrievalMode = "hybrid" if use_hybrid else "vector"

        total = self.count()
        if total == 0 or not query.strip():
            return RetrievalResult(
                query=query,
                grounded=False,
                retrieval_mode=retrieval_mode,
                max_cosine_score=0.0,
                exact_term_rescued=False,
                hits=[],
            )

        candidate_n = min(max(top_k * 2, 8), total)
        query_emb = self.embedder.embed([query])[0]
        where_filter = {"category": category} if category else None

        dense_raw = self.collection.query(
            query_embeddings=[query_emb],
            n_results=candidate_n,
            where=where_filter,
            include=["documents", "metadatas", "distances"],
        )

        candidates: dict[str, _Candidate] = {}
        dense_ranks: dict[str, int] = {}
        ids_list = dense_raw.get("ids", [[]])[0]
        docs_list = dense_raw.get("documents", [[]])[0]
        metas_list = dense_raw.get("metadatas", [[]])[0]
        dists_list = dense_raw.get("distances", [[]])[0]

        for rank, (cid, content, meta, dist) in enumerate(
            zip(ids_list, docs_list, metas_list, dists_list), start=1
        ):
            dense_ranks[cid] = rank
            candidates[cid] = _Candidate(
                chunk_id=cid,
                source_file=meta.get("source_file", ""),
                source_url=meta.get("source_url", ""),
                category=meta.get("category", "general"),
                section_title=meta.get("section_title", ""),
                content=content,
                cosine_score=max(0.0, 1.0 - float(dist)),
            )

        bm25_ranks: dict[str, int] = {}
        query_tokens = _tokenize_zh(query)
        if use_hybrid and self._bm25 is not None and query_tokens:
            scores = self._bm25.get_scores(query_tokens)
            scored_items: list[tuple[float, dict[str, Any]]] = []
            for score, item in zip(scores, self._bm25_docs):
                if category and item.get("category") != category:
                    continue
                if score > 0:
                    scored_items.append((float(score), item))
            scored_items.sort(key=lambda x: x[0], reverse=True)
            top_bm25 = scored_items[:candidate_n]

            # 仅由 BM25 召回的片段批量从 Chroma 读取已存向量，避免重复跑 ONNX 编码
            missing_ids = [item["chunk_id"] for _, item in top_bm25 if item["chunk_id"] not in candidates]
            stored_embs: dict[str, list[float]] = {}
            if missing_ids:
                fetched = self.collection.get(ids=missing_ids, include=["embeddings"])
                fetched_ids = fetched.get("ids") or []
                fetched_embs = fetched.get("embeddings")
                if fetched_embs is not None:
                    for fid, femb in zip(fetched_ids, fetched_embs):
                        stored_embs[fid] = list(femb)

            for rank, (score, item) in enumerate(top_bm25, start=1):
                cid = item["chunk_id"]
                bm25_ranks[cid] = rank
                if cid not in candidates:
                    doc_emb = stored_embs.get(cid)
                    cos_score = _cosine_similarity(query_emb, doc_emb) if doc_emb else 0.0
                    candidates[cid] = _Candidate(
                        chunk_id=cid,
                        source_file=item["source_file"],
                        source_url=item["source_url"],
                        category=item["category"],
                        section_title=item["section_title"],
                        content=item["content"],
                        cosine_score=cos_score,
                        bm25_score=score,
                    )
                else:
                    candidates[cid].bm25_score = score

        ranked_entries: list[tuple[float, _Candidate]] = []
        for cid, cand in candidates.items():
            if use_hybrid:
                rrf = 0.0
                if cid in dense_ranks:
                    rrf += 1.0 / (self.rrf_k + dense_ranks[cid])
                if cid in bm25_ranks:
                    rrf += 1.0 / (self.rrf_k + bm25_ranks[cid])
                cand.rrf_score = rrf
                sort_score = rrf + cand.cosine_score * 1e-6
            else:
                cand.rrf_score = cand.cosine_score
                sort_score = cand.cosine_score
            ranked_entries.append((sort_score, cand))

        ranked_entries.sort(key=lambda x: x[0], reverse=True)
        hits = [
            RetrievalHit(
                citation_id=idx,
                chunk_id=cand.chunk_id,
                source_file=cand.source_file,
                source_url=cand.source_url,
                category=cand.category,
                section_title=cand.section_title,
                content=cand.content,
                cosine_score=cand.cosine_score,
                bm25_score=cand.bm25_score,
                rrf_score=cand.rrf_score,
            )
            for idx, (_, cand) in enumerate(ranked_entries[:top_k], start=1)
        ]

        max_cos = max((h.cosine_score for h in hits), default=0.0)
        grounded = max_cos >= self.similarity_threshold
        exact_term_rescued = False

        # 精确医疗/院区专词防误拒保护：
        # 仅当 query 含高辨识院区/科室专词且 Top-K 中存在片段同时满足 bm25>=2.2、专词精确出现、cos>=threshold-0.10 时放行。
        if not grounded and use_hybrid and hits:
            special_terms = _extract_high_specificity_terms(query)
            cos_floor = max(0.0, self.similarity_threshold - 0.10)
            if special_terms:
                for hit in hits:
                    compact_content = re.sub(r"\s+", "", hit.content).lower()
                    if (
                        hit.bm25_score >= 2.2
                        and hit.cosine_score >= cos_floor
                        and any(term in compact_content for term in special_terms)
                    ):
                        grounded = True
                        exact_term_rescued = True
                        break

        return RetrievalResult(
            query=query,
            grounded=grounded,
            retrieval_mode=retrieval_mode,
            max_cosine_score=max_cos,
            exact_term_rescued=exact_term_rescued,
            hits=hits,
        )


def index_corpus(cfg: Settings, retriever: KnowledgeRetriever) -> dict[str, Any]:
    """共享建库流水线：加载 → 双策略切分与去重 → 重建双索引，供冷启动与建库脚本复用。"""
    raw_dir = cfg.resolve_path(cfg.data_raw_dir)
    docs = load_documents(raw_dir)
    chunks, skipped_duplicates = chunk_documents(
        docs,
        chunk_size=cfg.rag_chunk_size,
        chunk_overlap=cfg.rag_chunk_overlap,
    )
    indexed_count = retriever.rebuild(chunks)
    faq_chunks = sum(1 for c in chunks if c.category == "faq")
    return {
        "raw_dir": str(raw_dir),
        "persist_dir": str(retriever.persist_dir),
        "embedding_backend": cfg.embedding_backend,
        "embedding_model": cfg.embedding_model,
        "documents": len(docs),
        "docs": docs,
        "chunks_indexed": indexed_count,
        "faq_chunks": faq_chunks,
        "skipped_duplicates": skipped_duplicates,
    }
