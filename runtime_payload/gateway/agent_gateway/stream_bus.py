from __future__ import annotations

import asyncio
import uuid
from collections import defaultdict, deque
from typing import TYPE_CHECKING, Any, AsyncIterator, Awaitable, Callable

from .models import EngineId, PendingApproval, StreamEvent

if TYPE_CHECKING:
    from .session_store import SessionStore


class SessionStreamBus:
    """Per-session event buffer with SQLite backing, ordered replay, and live subscriber fan-out."""

    def __init__(self, max_events_per_session: int = 2000, store: SessionStore | None = None) -> None:
        self._max_events = max_events_per_session
        self._store = store
        self._buffers: dict[str, deque[StreamEvent]] = defaultdict(lambda: deque(maxlen=self._max_events))
        self._seq: dict[str, int] = defaultdict(int)
        self._subscribers: dict[str, set[asyncio.Queue[StreamEvent]]] = defaultdict(set)
        self._approvals: dict[str, PendingApproval] = {}
        self._listeners: list[Callable[[StreamEvent], Awaitable[None] | None]] = []
        self._lock = asyncio.Lock()

    def add_listener(self, cb: Callable[[StreamEvent], Awaitable[None] | None]) -> None:
        self._listeners.append(cb)

    def get_last_assistant_preview(self, session_id: str, max_len: int = 160) -> str:
        buf = self._buffers.get(session_id)
        if not buf:
            return ""
        chunks: list[str] = []
        for ev in reversed(buf):
            if ev.type == "message.final":
                text = str(ev.data.get("text") or "").strip()
                if text:
                    return text[:max_len] + ("…" if len(text) > max_len else "")
            elif ev.type == "message.delta":
                delta = str(ev.data.get("delta") or "")
                if delta:
                    chunks.append(delta)
            elif ev.type == "user.message":
                break
        if chunks:
            joined = "".join(reversed(chunks)).strip()
            if joined:
                return joined[:max_len] + ("…" if len(joined) > max_len else "")
        return ""

    def _next_seq_unlocked(self, session_id: str) -> int:
        if self._seq[session_id] == 0 and self._store is not None:
            self._seq[session_id] = self._store.max_seq(session_id)
        self._seq[session_id] += 1
        return self._seq[session_id]

    async def publish(
        self,
        session_id: str,
        engine: EngineId,
        event_type: str,
        data: dict[str, Any] | None = None,
    ) -> StreamEvent:
        async with self._lock:
            seq = self._next_seq_unlocked(session_id)
            event = StreamEvent(
                seq=seq,
                event_id=uuid.uuid4().hex,
                session_id=session_id,
                engine=engine,
                type=event_type,
                data=data or {},
            )
            self._buffers[session_id].append(event)
            subs = list(self._subscribers.get(session_id, ()))

        if self._store is not None:
            self._store.append_event(event)

        for q in subs:
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                pass

        for cb in list(self._listeners):
            try:
                res = cb(event)
                if asyncio.iscoroutine(res):
                    asyncio.create_task(res)
            except Exception:
                pass
        return event

    async def latest_seq(self, session_id: str) -> int:
        async with self._lock:
            cur = self._seq.get(session_id, 0)
            if cur > 0:
                return cur
            buf = self._buffers.get(session_id)
            if buf:
                return buf[-1].seq
        if self._store is not None:
            return self._store.max_seq(session_id)
        return 0

    async def replay_since(self, session_id: str, after_seq: int = 0) -> list[StreamEvent]:
        async with self._lock:
            buf = self._buffers.get(session_id)
            if buf:
                return [ev for ev in buf if ev.seq > after_seq]
        if self._store is not None:
            return self._store.load_events(session_id, after_seq=after_seq)
        return []

    async def replay_recent_tail(self, session_id: str, max_events: int = 600) -> list[StreamEvent]:
        """Return recent tail events (keeping the full latest turn without truncating mid-tool)."""
        async with self._lock:
            buf = list(self._buffers.get(session_id) or ())
        if not buf and self._store is not None:
            buf = self._store.load_recent_events(session_id, limit=max_events)
        if not buf:
            return []
        if len(buf) <= max_events:
            return buf
        # Keep at least the latest turn (from last user.message) or last `max_events` events.
        last_user_idx = -1
        for i in range(len(buf) - 1, -1, -1):
            if buf[i].type == "user.message":
                last_user_idx = i
                break
        if last_user_idx >= 0 and (len(buf) - last_user_idx) <= max_events:
            return buf[last_user_idx:]
        return buf[-max_events:]

    async def subscribe(self, session_id: str, after_seq: int = 0) -> AsyncIterator[StreamEvent]:
        queue: asyncio.Queue[StreamEvent] = asyncio.Queue(maxsize=1024)
        async with self._lock:
            buf = self._buffers.get(session_id)
            if buf:
                backlog = [ev for ev in buf if ev.seq > after_seq]
            elif self._store is not None:
                backlog = self._store.load_events(session_id, after_seq=after_seq)
            else:
                backlog = []
            if after_seq == 0 and len(backlog) > 200:
                backlog = backlog[-200:]
            self._subscribers[session_id].add(queue)
        last_sent = after_seq
        try:
            for ev in backlog:
                if ev.seq > last_sent:
                    last_sent = ev.seq
                    yield ev
            while True:
                ev = await queue.get()
                if ev.seq > last_sent:
                    last_sent = ev.seq
                    yield ev
        finally:
            async with self._lock:
                self._subscribers[session_id].discard(queue)

    async def add_approval(self, approval: PendingApproval) -> None:
        async with self._lock:
            self._approvals[approval.request_id] = approval

    async def resolve_approval(self, request_id: str) -> PendingApproval | None:
        async with self._lock:
            return self._approvals.pop(request_id, None)

    async def get_approval(self, request_id: str) -> PendingApproval | None:
        async with self._lock:
            return self._approvals.get(request_id)

    async def list_approvals(self, session_id: str | None = None) -> list[PendingApproval]:
        async with self._lock:
            items = list(self._approvals.values())
            if session_id:
                return [item for item in items if item.session_id == session_id]
            return items
