from __future__ import annotations

import asyncio
import io
import logging
import math
import os
import struct
import tempfile
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

logger = logging.getLogger("agent_gateway.stt")

DEFAULT_WHISPER_MODEL = os.environ.get("STT_WHISPER_MODEL", "small").strip() or "small"

# Known Whisper hallucination phrases occasionally emitted on near-silent clips
_HALLUCINATION_PHRASES = {
    "cảm ơn các bạn đã theo dõi",
    "cảm ơn các bạn đã xem video",
    "cảm ơn đã theo dõi",
    "hãy subscribe cho kênh ghiền mì gõ để không bỏ lỡ những video hấp dẫn",
    "hãy đăng ký kênh",
    "thank you for watching",
    "thanks for watching",
    "subtitles by the amara.org community",
    "you",
    ".",
    "...",
}


@dataclass(frozen=True)
class SttTranscriptionResult:
    text: str
    locale: str
    language: str
    provider: str
    elapsed_ms: int


def _wav_pcm16_rms(audio_bytes: bytes) -> float | None:
    """Return normalized RMS [0..1] for PCM16 WAV payloads, or None if not a readable WAV."""
    if len(audio_bytes) < 44 or audio_bytes[:4] != b"RIFF":
        return None
    try:
        with wave.open(io.BytesIO(audio_bytes), "rb") as wf:
            if wf.getsampwidth() != 2:
                return None
            nframes = wf.getnframes()
            if nframes <= 0:
                return 0.0
            raw = wf.readframes(min(nframes, wf.getframerate() * 60))
            count = len(raw) // 2
            if count <= 0:
                return 0.0
            # Stride by 4 samples for fast O(N) check without numpy overhead
            step = 4
            sum_sq = 0.0
            sampled = 0
            for idx in range(0, count, step):
                sample = struct.unpack_from("<h", raw, idx * 2)[0] / 32768.0
                sum_sq += sample * sample
                sampled += 1
            return math.sqrt(sum_sq / max(1, sampled))
    except Exception:
        return None


def _locale_to_whisper_lang(locale: str) -> str | None:
    clean = (locale or "").strip().lower()
    if not clean or clean == "auto":
        return None
    if clean.startswith("vi"):
        return "vi"
    if clean.startswith("en"):
        return "en"
    return clean.split("-")[0].split("_")[0] or None


def _is_hallucination(text: str) -> bool:
    norm = " ".join(text.strip().lower().rstrip(".!?…,").split())
    if not norm:
        return True
    return norm in _HALLUCINATION_PHRASES


class GatewaySttService:
    """Local-first fast Speech-to-Text service backed by faster-whisper (CTranslate2 INT8)."""

    def __init__(
        self,
        *,
        model_name: str = DEFAULT_WHISPER_MODEL,
        custom_transcriber: Callable[[bytes, str, str], Awaitable[tuple[str, str, str]]] | None = None,
    ) -> None:
        self.model_name = model_name
        self._custom_transcriber = custom_transcriber
        self._model: Any | None = None
        self._load_lock = asyncio.Lock()
        self._infer_lock = asyncio.Lock()

    def is_available(self) -> bool:
        if self._custom_transcriber is not None:
            return True
        try:
            import faster_whisper  # noqa: F401
            return True
        except Exception:
            return False

    async def _ensure_model(self) -> Any:
        if self._model is not None:
            return self._model
        async with self._load_lock:
            if self._model is not None:
                return self._model

            def _load() -> Any:
                from faster_whisper import WhisperModel

                logger.info("Loading faster-whisper model '%s' (int8, cpu)...", self.model_name)
                return WhisperModel(
                    self.model_name,
                    device="cpu",
                    compute_type="int8",
                    cpu_threads=max(2, min(8, os.cpu_count() or 4)),
                )

            self._model = await asyncio.to_thread(_load)
            return self._model

    async def transcribe(
        self,
        audio_bytes: bytes,
        *,
        locale: str = "vi-VN",
        filename: str = "audio.wav",
    ) -> SttTranscriptionResult:
        if not audio_bytes or len(audio_bytes) < 64:
            raise ValueError("audio payload is empty or too short")
        if len(audio_bytes) > 15 * 1024 * 1024:
            raise ValueError("audio payload exceeds 15 MB limit")

        target_locale = (locale or "vi-VN").strip() or "vi-VN"
        t0 = time.perf_counter()

        # Skip pure silence WAV fast so Whisper never hallucinates on silent mic buffers.
        rms = _wav_pcm16_rms(audio_bytes)
        if rms is not None and rms < 0.0022:
            elapsed = int((time.perf_counter() - t0) * 1000)
            return SttTranscriptionResult(
                text="",
                locale=target_locale,
                language=_locale_to_whisper_lang(target_locale) or "vi",
                provider="silence_skip",
                elapsed_ms=elapsed,
            )

        if self._custom_transcriber is not None:
            text, lang, provider = await self._custom_transcriber(audio_bytes, target_locale, filename)
            cleaned = " ".join((text or "").strip().split())
            elapsed = int((time.perf_counter() - t0) * 1000)
            return SttTranscriptionResult(
                text=cleaned,
                locale=target_locale,
                language=lang or (_locale_to_whisper_lang(target_locale) or "vi"),
                provider=provider or "custom",
                elapsed_ms=elapsed,
            )

        model = await self._ensure_model()
        lang_hint = _locale_to_whisper_lang(target_locale)
        suffix = Path(filename).suffix.lower() or ".wav"
        if suffix not in (".wav", ".mp3", ".m4a", ".ogg", ".webm", ".flac"):
            suffix = ".wav"

        def _run_whisper() -> tuple[str, str]:
            with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tf:
                tf.write(audio_bytes)
                tmp_path = tf.name
            try:
                initial_prompt = (
                    "Hội thoại điều khiển AI Agent, Gateway, Windows, macOS, Flutter, GitHub, "
                    "Antigravity, Hermes, đồng ý, từ chối."
                    if lang_hint == "vi"
                    else "AI Agent voice command, Gateway, Windows, macOS, Flutter, GitHub, approve, reject."
                )
                segments, info = model.transcribe(
                    tmp_path,
                    language=lang_hint,
                    beam_size=1,
                    best_of=1,
                    vad_filter=True,
                    vad_parameters={"min_silence_duration_ms": 400},
                    condition_on_previous_text=False,
                    no_speech_threshold=0.72,
                    initial_prompt=initial_prompt,
                )
                parts: list[str] = []
                for seg in segments:
                    seg_text = (getattr(seg, "text", "") or "").strip()
                    no_speech_prob = float(getattr(seg, "no_speech_prob", 0.0) or 0.0)
                    if not seg_text or no_speech_prob > 0.78:
                        continue
                    parts.append(seg_text)
                joined = " ".join(parts).strip()
                if _is_hallucination(joined):
                    joined = ""
                detected_lang = str(getattr(info, "language", "") or lang_hint or "vi")
                return joined, detected_lang
            finally:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

        async with self._infer_lock:
            text, detected_lang = await asyncio.to_thread(_run_whisper)

        elapsed = int((time.perf_counter() - t0) * 1000)
        return SttTranscriptionResult(
            text=" ".join(text.split()),
            locale=target_locale,
            language=detected_lang,
            provider=f"faster-whisper:{self.model_name}",
            elapsed_ms=elapsed,
        )
