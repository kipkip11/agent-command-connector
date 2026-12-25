from __future__ import annotations

import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def infer_context_window(model: str | None = None, engine: str | None = None) -> int:
    """Return the model's context window capacity in tokens (conservative, realistic defaults)."""
    m = (model or "").strip().lower()
    e = (engine or "").strip().lower()

    if any(k in m for k in ("gemini", "neon", "helium", "carbon", "hydrogen", "orchestrator", "flash", "pro")):
        if "1.5" in m:
            return 2_000_000
        return 1_000_000
    if any(k in m for k in ("gpt-4.1", "gpt-5", "o3", "o4")):
        return 1_000_000 if "4.1" in m else 400_000
    if any(k in m for k in ("gpt-4o", "gpt-4", "o1")):
        return 128_000
    if any(k in m for k in ("claude", "sonnet", "opus", "haiku")):
        return 200_000
    if any(k in m for k in ("deepseek", "r1", "v3", "reasoner")):
        return 128_000
    if any(k in m for k in ("qwen", "llama", "mistral", "kimi", "glm")):
        return 128_000

    if e == "antigravity":
        return 1_000_000
    if e in ("harness", "hermes", "hq"):
        return 128_000
    return 128_000


def _extract_int(usage: dict[str, Any], *keys: str) -> int:
    for k in keys:
        val = usage.get(k)
        if val is not None:
            try:
                iv = int(val)
                if iv >= 0:
                    return iv
            except (TypeError, ValueError):
                pass
    return 0


def normalize_usage_dict(raw_usage: Any) -> dict[str, int]:
    """Normalize snake_case / camelCase usage dicts from HQ, Hermes, Harness, OpenAI, Anthropic, Gemini."""
    if not isinstance(raw_usage, dict):
        return {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_tokens": 0,
            "reasoning_tokens": 0,
            "total_tokens": 0,
        }
    inp = _extract_int(raw_usage, "input_tokens", "inputTokens", "prompt_tokens", "promptTokens")
    outp = _extract_int(raw_usage, "output_tokens", "outputTokens", "completion_tokens", "completionTokens")
    cread = _extract_int(
        raw_usage,
        "cache_read_tokens",
        "cacheReadTokens",
        "cached_tokens",
        "cache_read_input_tokens",
    )
    reas = _extract_int(raw_usage, "reasoning_tokens", "reasoningTokens", "thought_tokens")
    tot = _extract_int(raw_usage, "total_tokens", "totalTokens")
    if tot <= 0:
        tot = inp + outp
    return {
        "input_tokens": inp,
        "output_tokens": outp,
        "cache_read_tokens": cread,
        "reasoning_tokens": reas,
        "total_tokens": tot,
    }


@dataclass
class _ActiveTurnState:
    session_id: str
    engine: str
    model: str
    started_at: float
    first_token_at: float | None = None
    last_emit_at: float = 0.0
    input_chars: int = 0
    output_chars: int = 0
    thought_chars: int = 0


class TelemetryTracker:
    """Lightweight SQLite-backed Token & Throughput (tok/s) Telemetry across all 4 Agent Engines."""

    _DELTA_EMIT_INTERVAL_S = 0.35

    def __init__(self, db_path: Path) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._active: dict[str, _ActiveTurnState] = {}
        self._schema_ready = False

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        if not self._schema_ready:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS turn_metrics (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    engine TEXT NOT NULL,
                    model TEXT NOT NULL DEFAULT '',
                    input_tokens INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0,
                    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
                    total_tokens INTEGER NOT NULL DEFAULT 0,
                    context_window_tokens INTEGER NOT NULL DEFAULT 128000,
                    ttft_ms INTEGER NOT NULL DEFAULT 0,
                    duration_ms INTEGER NOT NULL DEFAULT 0,
                    tokens_per_sec REAL NOT NULL DEFAULT 0.0,
                    estimated INTEGER NOT NULL DEFAULT 0,
                    stop_reason TEXT NOT NULL DEFAULT 'completed',
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_turn_metrics_session ON turn_metrics(session_id, id DESC)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_turn_metrics_created ON turn_metrics(id DESC)"
            )
            conn.commit()
            self._schema_ready = True
        return conn

    def close(self) -> None:
        pass

    def on_user_message(self, session_id: str, engine: str, text: str, *, model: str = "") -> None:
        if not session_id:
            return
        with self._lock:
            self._active[session_id] = _ActiveTurnState(
                session_id=session_id,
                engine=engine,
                model=model or "",
                started_at=time.monotonic(),
                input_chars=len(text or ""),
            )

    def on_delta(
        self,
        session_id: str,
        engine: str,
        delta: str,
        *,
        is_thought: bool = False,
        model: str = "",
    ) -> dict[str, Any] | None:
        """Accumulate streamed chars and return throttled live speed payload (~every 350ms)."""
        if not session_id or not delta:
            return None
        now = time.monotonic()
        with self._lock:
            st = self._active.get(session_id)
            if st is None:
                st = _ActiveTurnState(
                    session_id=session_id,
                    engine=engine,
                    model=model or "",
                    started_at=now,
                    last_emit_at=now,
                )
                self._active[session_id] = st
            if st.first_token_at is None:
                st.first_token_at = now
                st.last_emit_at = now
            if is_thought:
                st.thought_chars += len(delta)
            else:
                st.output_chars += len(delta)

            if (now - st.last_emit_at) < self._DELTA_EMIT_INTERVAL_S:
                return None
            st.last_emit_at = now
            gen_elapsed = max(0.05, now - (st.first_token_at or st.started_at))
            est_out_toks = max(1, (st.output_chars + st.thought_chars) // 4)
            live_tps = round(est_out_toks / gen_elapsed, 1)
            return {
                "live": True,
                "output_tokens": est_out_toks,
                "tokens_per_sec": live_tps,
                "duration_ms": int((now - st.started_at) * 1000),
                "ttft_ms": int(((st.first_token_at or now) - st.started_at) * 1000),
                "estimated": True,
            }

    def on_turn_done(
        self,
        session_id: str,
        engine: str,
        *,
        model: str = "",
        raw_usage: Any = None,
        stop_reason: str = "completed",
    ) -> dict[str, Any]:
        """Finalize turn metrics, persist to SQLite, and return full session + system telemetry."""
        now = time.monotonic()
        with self._lock:
            st = self._active.pop(session_id, None)

        eff_model = model or (st.model if st else "")
        norm = normalize_usage_dict(raw_usage)
        estimated = False

        if norm["input_tokens"] == 0 and norm["output_tokens"] == 0:
            estimated = True
            in_chars = st.input_chars if st else 0
            out_chars = (st.output_chars + st.thought_chars) if st else 0
            norm["input_tokens"] = max(1, in_chars // 4) if in_chars > 0 else 0
            norm["output_tokens"] = max(1, out_chars // 4) if out_chars > 0 else 0
            norm["total_tokens"] = norm["input_tokens"] + norm["output_tokens"]

        duration_ms = int((now - st.started_at) * 1000) if st else 0
        ttft_ms = int(((st.first_token_at or now) - st.started_at) * 1000) if st else 0
        # Throughput measures token generation speed from first token (or start if no deltas observed)
        gen_secs = 0.0
        if st and st.first_token_at is not None:
            gen_secs = max(0.05, now - st.first_token_at)
        elif duration_ms > 0:
            gen_secs = max(0.05, duration_ms / 1000.0)
        tps = round(norm["output_tokens"] / gen_secs, 1) if (norm["output_tokens"] > 0 and gen_secs > 0) else 0.0
        ctx_window = infer_context_window(eff_model, engine)

        if norm["total_tokens"] > 0 or duration_ms > 0:
            with self._lock:
                conn = self._connect()
                try:
                    conn.execute(
                        """
                        INSERT INTO turn_metrics (
                            session_id, engine, model,
                            input_tokens, output_tokens, cache_read_tokens, reasoning_tokens, total_tokens,
                            context_window_tokens, ttft_ms, duration_ms, tokens_per_sec,
                            estimated, stop_reason, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            session_id,
                            engine,
                            eff_model,
                            norm["input_tokens"],
                            norm["output_tokens"],
                            norm["cache_read_tokens"],
                            norm["reasoning_tokens"],
                            norm["total_tokens"],
                            ctx_window,
                            ttft_ms,
                            duration_ms,
                            tps,
                            1 if estimated else 0,
                            stop_reason or "completed",
                            _utc_now(),
                        ),
                    )
                    conn.commit()
                finally:
                    conn.close()

        turn_payload = {
            "input_tokens": norm["input_tokens"],
            "output_tokens": norm["output_tokens"],
            "cache_read_tokens": norm["cache_read_tokens"],
            "reasoning_tokens": norm["reasoning_tokens"],
            "total_tokens": norm["total_tokens"],
            "context_window_tokens": ctx_window,
            "ttft_ms": ttft_ms,
            "duration_ms": duration_ms,
            "tokens_per_sec": tps,
            "estimated": estimated,
            "stop_reason": stop_reason or "completed",
        }
        summary = self.get_session_metrics(session_id, model=eff_model, engine=engine)
        summary["last_turn"] = turn_payload
        return summary

    def get_system_avg_tps(self, window: int = 30) -> float:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """
                    SELECT tokens_per_sec FROM turn_metrics
                    WHERE tokens_per_sec > 0.1 AND output_tokens >= 8
                    ORDER BY id DESC LIMIT ?
                    """,
                    (max(1, int(window)),),
                ).fetchall()
            finally:
                conn.close()
        if not rows:
            return 0.0
        vals = [float(r["tokens_per_sec"]) for r in rows]
        return round(sum(vals) / len(vals), 1)

    def get_session_metrics(
        self,
        session_id: str,
        *,
        model: str | None = None,
        engine: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            conn = self._connect()
            try:
                agg = conn.execute(
                    """
                    SELECT
                        COUNT(*) AS turns_count,
                        COALESCE(SUM(input_tokens), 0) AS sum_in,
                        COALESCE(SUM(output_tokens), 0) AS sum_out,
                        COALESCE(SUM(cache_read_tokens), 0) AS sum_cread,
                        COALESCE(SUM(reasoning_tokens), 0) AS sum_reas,
                        COALESCE(AVG(CASE WHEN tokens_per_sec > 0.1 THEN tokens_per_sec END), 0.0) AS avg_tps
                    FROM turn_metrics
                    WHERE session_id = ?
                    """,
                    (session_id,),
                ).fetchone()
                last = conn.execute(
                    """
                    SELECT * FROM turn_metrics
                    WHERE session_id = ?
                    ORDER BY id DESC LIMIT 1
                    """,
                    (session_id,),
                ).fetchone()
            finally:
                conn.close()

        eff_model = model or (str(last["model"]) if last and last["model"] else "")
        eff_engine = engine or (str(last["engine"]) if last and last["engine"] else "")
        ctx_window = infer_context_window(eff_model, eff_engine)

        sum_in = int(agg["sum_in"] or 0) if agg else 0
        sum_out = int(agg["sum_out"] or 0) if agg else 0
        sum_cread = int(agg["sum_cread"] or 0) if agg else 0
        sum_reas = int(agg["sum_reas"] or 0) if agg else 0
        turns_count = int(agg["turns_count"] or 0) if agg else 0
        session_avg_tps = round(float(agg["avg_tps"] or 0.0), 1) if agg else 0.0

        # Active context occupancy: when provider reports exact prompt/input_tokens for latest turn,
        # that input_tokens + output_tokens already reflects the current context window occupancy;
        # when estimated from individual prompts, cumulative sum approximates context usage.
        if last is not None and not bool(last["estimated"]) and int(last["input_tokens"] or 0) > 0:
            context_used = int(last["input_tokens"] or 0) + int(last["output_tokens"] or 0)
        else:
            context_used = sum_in + sum_out
        context_used = min(ctx_window, max(0, context_used))
        context_remaining = max(0, ctx_window - context_used)
        used_fraction = round(context_used / ctx_window, 4) if ctx_window > 0 else 0.0

        last_turn: dict[str, Any] | None = None
        if last is not None:
            last_turn = {
                "input_tokens": int(last["input_tokens"] or 0),
                "output_tokens": int(last["output_tokens"] or 0),
                "cache_read_tokens": int(last["cache_read_tokens"] or 0),
                "reasoning_tokens": int(last["reasoning_tokens"] or 0),
                "total_tokens": int(last["total_tokens"] or 0),
                "context_window_tokens": int(last["context_window_tokens"] or ctx_window),
                "ttft_ms": int(last["ttft_ms"] or 0),
                "duration_ms": int(last["duration_ms"] or 0),
                "tokens_per_sec": round(float(last["tokens_per_sec"] or 0.0), 1),
                "estimated": bool(last["estimated"]),
                "stop_reason": str(last["stop_reason"] or "completed"),
            }

        return {
            "session_id": session_id,
            "engine": eff_engine,
            "model": eff_model,
            "context_window_tokens": ctx_window,
            "context_used_tokens": context_used,
            "context_remaining_tokens": context_remaining,
            "context_used_fraction": used_fraction,
            "total_input_tokens": sum_in,
            "total_output_tokens": sum_out,
            "total_cache_read_tokens": sum_cread,
            "total_reasoning_tokens": sum_reas,
            "total_tokens": sum_in + sum_out,
            "turns_count": turns_count,
            "session_avg_tps": session_avg_tps,
            "system_avg_tps": self.get_system_avg_tps(),
            "last_turn": last_turn,
        }
