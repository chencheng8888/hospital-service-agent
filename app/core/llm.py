"""OpenAI 兼容大模型客户端（默认 DeepSeek）与本地离线降级引擎。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from openai import OpenAI

from app.core.config import Settings
from app.rag.retriever import RetrievalResult


FallbackMode = Literal["online", "offline"]

REFUSAL_NO_EVIDENCE = (
    "未检索到可靠依据，当前知识库中暂未收录与该问题直接相关的武汉协和医院（主院区）公开信息。\n\n"
    "为避免误导，建议您致电武汉协和医院主院区咨询总机 **027-85726114**，"
    "或前往门诊一楼导医咨询台现场核实。"
)


@dataclass
class GenerationResult:
    """回答生成结果（标记在线模式或离线降级模式）。"""

    answer: str
    fallback_mode: FallbackMode
    error: str | None = None


class LLMClient:
    """原生 OpenAI SDK 封装，无有效 Key 或请求失败时自动无缝切换本地离线回答。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._system_prompt = self._load_system_prompt()
        self._client: OpenAI | None = None
        if self.settings.has_valid_llm_key:
            self._client = OpenAI(
                api_key=self.settings.llm_api_key.strip(),
                base_url=self.settings.llm_base_url,
                timeout=float(self.settings.llm_timeout_seconds),
            )

    @property
    def is_online(self) -> bool:
        return self._client is not None

    @property
    def fallback_mode(self) -> FallbackMode:
        return "online" if self.is_online else "offline"

    def _load_system_prompt(self) -> str:
        prompt_path = self.settings.resolve_path(self.settings.system_prompt_path)
        if prompt_path.exists():
            return prompt_path.read_text(encoding="utf-8").strip()
        return (
            "你是武汉协和医院（主院区）智能客服演示助手，请严格基于提供的参考片段作答并标注 [1][2] 引用，"
            "不做临床诊断或用药建议。"
        )

    @staticmethod
    def _build_offline_answer(retrieval: RetrievalResult) -> str:
        """断网或未配置 API Key 时的确定性本地知识库答复，与 citations 编号 1:1 对齐。"""
        lines = [
            "（当前运行于**本地离线知识库模式**，以下内容直接依据武汉协和医院主院区公开资料整理）",
            "",
        ]
        for hit in retrieval.hits:
            snippet = hit.content.strip()
            lines.append(f"**[{hit.citation_id}] {hit.section_title}**（来源：`{hit.source_file}`）")
            lines.append(snippet)
            lines.append("")
        return "\n".join(lines).strip()

    def generate_rag_answer(
        self,
        user_query: str,
        retrieval: RetrievalResult,
        history: list[dict[str, str]] | None = None,
    ) -> GenerationResult:
        """基于检索结果生成带引用答复；低于阈值直接拒答，不交由模型自由发挥。"""
        if not retrieval.grounded or not retrieval.hits:
            return GenerationResult(
                answer=REFUSAL_NO_EVIDENCE,
                fallback_mode=self.fallback_mode,
            )

        if not self._client:
            return GenerationResult(
                answer=self._build_offline_answer(retrieval),
                fallback_mode="offline",
            )

        evidence_blocks = [
            f"[{h.citation_id}] 文档：{h.source_file}｜章节：{h.section_title}\n{h.content}"
            for h in retrieval.hits
        ]
        evidence_text = "\n\n".join(evidence_blocks)

        messages: list[dict[str, Any]] = [{"role": "system", "content": self._system_prompt}]
        if history:
            # 每轮对话含 user + assistant 共 2 条消息，近 6 轮对应最近 12 条消息
            messages.extend(history[-12:])
        messages.append(
            {
                "role": "user",
                "content": (
                    f"用户问题：{user_query}\n\n"
                    f"以下是检索到的武汉协和医院（主院区）公开资料片段，请仅基于这些证据作答，"
                    f"并在对应事实后标注引用编号（如 [1]、[2]）：\n\n{evidence_text}"
                ),
            }
        )

        try:
            completion = self._client.chat.completions.create(
                model=self.settings.llm_model,
                messages=messages,
                temperature=0.2,
            )
            content = (completion.choices[0].message.content or "").strip()
            if not content:
                raise ValueError("LLM returned empty content")
            return GenerationResult(answer=content, fallback_mode="online")
        except Exception as exc:
            # 云端接口超时、限流或断网时自动降级，保障答辩演示不中断
            return GenerationResult(
                answer=self._build_offline_answer(retrieval),
                fallback_mode="offline",
                error=f"{type(exc).__name__}: {exc}",
            )
