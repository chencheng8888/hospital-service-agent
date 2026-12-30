"""统一应用配置（从项目根目录 .env 与环境变量读取，严禁硬编码任何密钥）。"""

from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv
from pydantic_settings import BaseSettings, SettingsConfigDict


PROJECT_ROOT = Path(__file__).resolve().parents[2]
ENV_FILE_PATH = PROJECT_ROOT / ".env"

# 将 .env 中的第三方库环境变量（如 HF_ENDPOINT、FASTEMBED_CACHE_PATH）同步到进程环境，
# 且不覆盖命令行显式传入的环境变量。
load_dotenv(dotenv_path=ENV_FILE_PATH, override=False)


class Settings(BaseSettings):
    """全局运行参数。"""

    model_config = SettingsConfigDict(
        env_file=str(ENV_FILE_PATH),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # 大模型配置（OpenAI 兼容协议，默认 DeepSeek-V4.1-Flash）
    llm_provider: str = "deepseek"
    llm_base_url: str = "https://api.deepseek.com"
    llm_model: str = "deepseek-flash"
    llm_api_key: str = ""
    llm_timeout_seconds: int = 30

    # RAG 检索与切分配置
    embedding_backend: str = "fastembed"  # fastembed | hash（仅用于纯离线单测）
    embedding_model: str = "BAAI/bge-small-zh-v1.5"
    rag_chunk_size: int = 400
    rag_chunk_overlap: int = 60
    rag_top_k: int = 4
    # 基于 BAAI/bge-small-zh-v1.5 在本院语料实测校准：同域无关问句（如食堂/奶茶）余弦约 0.57-0.64，真实命中 >= 0.65
    rag_similarity_threshold: float = 0.65
    rag_enable_hybrid: bool = True

    # 存储与日志路径（相对项目根目录）
    data_raw_dir: str = "data/raw"
    chroma_persist_dir: str = "data/chroma_db"
    sqlite_db_path: str = "data/hospital_demo.db"
    log_dir: str = "logs"
    system_prompt_path: str = "docs/05-系统提示词.md"

    # 服务监听配置
    app_host: str = "0.0.0.0"
    app_port: int = 8000

    @property
    def project_root(self) -> Path:
        return PROJECT_ROOT

    def resolve_path(self, relative_or_abs: str) -> Path:
        p = Path(relative_or_abs)
        return p if p.is_absolute() else self.project_root / p

    @property
    def has_valid_llm_key(self) -> bool:
        key = self.llm_api_key.strip()
        return bool(key) and key != "your_api_key_here"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
