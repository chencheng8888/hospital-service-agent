"""全链路结构化日志模块：每次请求留痕意图、检索片段、工具入出参、护栏与回答。"""

from datetime import datetime, timezone
import json
from pathlib import Path
import threading
from typing import Any


class TraceLogger:
    """将单次对话链路以 JSONL 追加落盘，满足开题指导 3.3“日志可解释”证据要求。"""

    def __init__(self, log_dir: Path) -> None:
        self.log_dir = log_dir
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.log_file = self.log_dir / "trace.jsonl"
        self._lock = threading.Lock()

    def record(self, payload: dict[str, Any]) -> dict[str, Any]:
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            **payload,
        }
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        # 加锁保护同步线程池并发追加写入，防止 JSON 行交错损坏
        with self._lock:
            with self.log_file.open("a", encoding="utf-8") as f:
                f.write(line)
        return entry

    def read_by_session(self, session_id: str, limit: int = 20) -> list[dict[str, Any]]:
        if not self.log_file.exists():
            return []
        matched: list[dict[str, Any]] = []
        with self._lock:
            with self.log_file.open("r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        item = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if item.get("session_id") == session_id:
                        matched.append(item)
        return matched[-limit:]
