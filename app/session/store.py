"""内存版会话状态存储（第 3 天按需扩展 SQLite 持久化）。"""

from dataclasses import dataclass, field
import threading
from typing import Any


@dataclass
class SessionState:
    """单个会话的上下文状态。"""

    session_id: str
    history: list[dict[str, str]] = field(default_factory=list)
    slots: dict[str, Any] = field(default_factory=dict)
    authorized_patient_id: str | None = None

    def append_turn(self, role: str, content: str, max_messages: int = 20) -> None:
        self.history.append({"role": role, "content": content})
        if len(self.history) > max_messages:
            self.history = self.history[-max_messages:]


class SessionStore:
    """按 session_id 维护会话上下文，支撑 >=3 轮多轮追问与指代识别。"""

    def __init__(self) -> None:
        self._sessions: dict[str, SessionState] = {}
        self._lock = threading.Lock()

    def get_or_create(self, session_id: str) -> SessionState:
        with self._lock:
            if session_id not in self._sessions:
                self._sessions[session_id] = SessionState(session_id=session_id)
            return self._sessions[session_id]
