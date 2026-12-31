"""多轮会话状态存储：支持 SQLite 持久化（WAL）与纯内存降级。

身份鉴权唯一口径（对齐 AGENTS.md）：
- SessionState.authorized_patient_id 统一存规范化后的演示就诊卡号（如 WHUH-DEMO-1001），
  作为 L2 工具层硬鉴权的唯一身份凭据。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import threading
from typing import Any

from app.db.demo_db import DemoDatabase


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

    def merge_slots(self, extracted: dict[str, Any]) -> None:
        """增量合并非空槽位，保留历史轮次已确认的日期/无障碍等上下文信息。"""
        for key, value in extracted.items():
            if value is None:
                continue
            if isinstance(value, str) and not value.strip():
                continue
            self.slots[key] = value


class SessionStore:
    """按 session_id 维护并持久化会话历史、结构化槽位与模拟授权态。"""

    def __init__(self, db: DemoDatabase | None = None) -> None:
        self._db = db
        self._sessions: dict[str, SessionState] = {}
        self._lock = threading.Lock()

    def get_or_create(self, session_id: str) -> SessionState:
        with self._lock:
            if session_id in self._sessions:
                return self._sessions[session_id]

            if self._db is not None:
                state = self._load_from_db(session_id)
                if state is not None:
                    self._sessions[session_id] = state
                    return state

            state = SessionState(session_id=session_id)
            self._sessions[session_id] = state
            if self._db is not None:
                self._persist_to_db(state)
            return state

    def save(self, state: SessionState) -> None:
        with self._lock:
            self._sessions[state.session_id] = state
            if self._db is not None:
                self._persist_to_db(state)

    def set_authorized_patient(self, session_id: str, card_no: str | None) -> SessionState:
        normalized = card_no.strip().upper() if card_no and card_no.strip() else None
        state = self.get_or_create(session_id)
        state.authorized_patient_id = normalized
        self.save(state)
        return state

    def reset(self, session_id: str) -> None:
        with self._lock:
            self._sessions.pop(session_id, None)
            if self._db is not None:
                with self._db.connect() as conn:
                    conn.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))

    def _load_from_db(self, session_id: str) -> SessionState | None:
        assert self._db is not None
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT session_id, history_json, slots_json, authorized_patient_id FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        if row is None:
            return None
        try:
            history = json.loads(row["history_json"]) if row["history_json"] else []
        except json.JSONDecodeError:
            history = []
        try:
            slots = json.loads(row["slots_json"]) if row["slots_json"] else {}
        except json.JSONDecodeError:
            slots = {}
        auth_id = row["authorized_patient_id"]
        if isinstance(auth_id, str) and auth_id.strip():
            auth_id = auth_id.strip().upper()
        else:
            auth_id = None
        return SessionState(
            session_id=row["session_id"],
            history=history if isinstance(history, list) else [],
            slots=slots if isinstance(slots, dict) else {},
            authorized_patient_id=auth_id,
        )

    def _persist_to_db(self, state: SessionState) -> None:
        assert self._db is not None
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._db.connect() as conn:
            conn.execute(
                """
                INSERT INTO sessions (session_id, history_json, slots_json, authorized_patient_id, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    history_json = excluded.history_json,
                    slots_json = excluded.slots_json,
                    authorized_patient_id = excluded.authorized_patient_id,
                    updated_at = excluded.updated_at
                """,
                (
                    state.session_id,
                    json.dumps(state.history, ensure_ascii=False),
                    json.dumps(state.slots, ensure_ascii=False),
                    state.authorized_patient_id,
                    now_iso,
                ),
            )
