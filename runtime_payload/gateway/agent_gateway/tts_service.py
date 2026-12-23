from __future__ import annotations

import asyncio
import io
import logging
import shutil
import time
import wave
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

logger = logging.getLogger("agent_gateway.tts")

DEFAULT_VOICE_ID = "vieneu:Trúc Ly"


@dataclass(frozen=True)
class TtsVoiceOption:
    id: str
    name: str
    provider: str
    gender: str
    region: str
    style: str
    locale: str = "vi-VN"

    def to_dict(self) -> dict[str, str]:
        return {
            "id": self.id,
            "name": self.name,
            "provider": self.provider,
            "gender": self.gender,
            "region": self.region,
            "style": self.style,
            "locale": self.locale,
            "subtitle": f"{self.gender} · {self.region} · {self.style}",
        }


CURATED_VOICES: tuple[TtsVoiceOption, ...] = (
    TtsVoiceOption("vieneu:Trúc Ly", "Trúc Ly", "vieneu", "Nữ", "Miền Bắc", "Tự nhiên"),
    TtsVoiceOption("vieneu:Ngọc Huyền", "Ngọc Huyền", "vieneu", "Nữ", "Miền Bắc", "Truyền cảm"),
    TtsVoiceOption("vieneu:Hải Đăng", "Hải Đăng", "vieneu", "Nam", "Miền Bắc", "Tự nhiên"),
    TtsVoiceOption("vieneu:Thiện Minh", "Thiện Minh", "vieneu", "Nam", "Miền Bắc", "Kể chuyện"),
    TtsVoiceOption("vieneu:Mỹ Duyên", "Mỹ Duyên", "vieneu", "Nữ", "Miền Nam", "Kể chuyện"),
    TtsVoiceOption("vieneu:Thùy Dung", "Thùy Dung", "vieneu", "Nữ", "Miền Nam", "Rõ ràng"),
    TtsVoiceOption("vieneu:Thái Sơn", "Thái Sơn", "vieneu", "Nam", "Miền Nam", "Kể chuyện"),
    TtsVoiceOption("vieneu:Adam", "Adam", "vieneu", "Nam", "Miền Nam", "Tự nhiên"),
    TtsVoiceOption("vieneu:Ngọc Trân", "Ngọc Trân", "vieneu", "Nữ", "Miền Trung", "Tự nhiên"),
    TtsVoiceOption("vieneu:Quang Sơn", "Quang Sơn", "vieneu", "Nam", "Miền Trung", "Tự nhiên"),
    TtsVoiceOption("edge:vi-VN-HoaiMyNeural", "Hoài My (Edge)", "edge", "Nữ", "Miền Bắc", "Phát thanh"),
    TtsVoiceOption("edge:vi-VN-NamMinhNeural", "Nam Minh (Edge)", "edge", "Nam", "Miền Bắc", "Trầm ấm"),
    TtsVoiceOption(
        "edge:en-US-AndrewMultilingualNeural",
        "Andrew (Song ngữ)",
        "edge",
        "Nam",
        "Quốc tế",
        "Việt–Anh",
        locale="en-US",
    ),
)

_VOICE_MAP: dict[str, TtsVoiceOption] = {v.id: v for v in CURATED_VOICES}


@dataclass(frozen=True)
class TtsSynthesisResult:
    audio_bytes: bytes
    media_type: str
    voice_id: str
    provider: str
    elapsed_ms: int


def _find_ffmpeg() -> str | None:
    for candidate in (
        shutil.which("ffmpeg"),
        "/Users/hoangquoc/.local/bin/ffmpeg",
        "/opt/homebrew/bin/ffmpeg",
        "/usr/local/bin/ffmpeg",
    ):
        if candidate and Path(candidate).is_file():
            return candidate
    return None


def _float_wav_to_pcm16_bytes(samples: Any, sample_rate: int) -> bytes:
    import numpy as np

    arr = np.asarray(samples, dtype=np.float32)
    if arr.ndim > 1:
        arr = arr.mean(axis=1)
    arr = np.clip(arr, -1.0, 1.0)
    pcm16 = (arr * 32767.0).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(int(sample_rate))
        wf.writeframes(pcm16.tobytes())
    return buf.getvalue()


async def _wav_to_mp3(wav_bytes: bytes, sample_rate: int = 48000) -> tuple[bytes, str]:
    ffmpeg_bin = _find_ffmpeg()
    if not ffmpeg_bin:
        return wav_bytes, "audio/wav"

    try:
        proc = await asyncio.create_subprocess_exec(
            ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "wav",
            "-i",
            "pipe:0",
            "-ac",
            "1",
            "-ar",
            str(sample_rate),
            "-codec:a",
            "libmp3lame",
            "-b:a",
            "96k",
            "-f",
            "mp3",
            "pipe:1",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(input=wav_bytes), timeout=15.0)
        if proc.returncode == 0 and stdout:
            return stdout, "audio/mpeg"
        logger.warning("ffmpeg mp3 transcode failed (%s): %s", proc.returncode, stderr.decode("utf-8", "ignore")[:200])
    except Exception as exc:
        logger.warning("ffmpeg mp3 transcode error: %s", exc)
    return wav_bytes, "audio/wav"


class GatewayTtsService:
    """Expressive local-first TTS service backed by VieNeu-TTS v3 Turbo (48kHz ONNX)
    with automatic Microsoft Edge Neural fallback.
    """

    def __init__(
        self,
        *,
        default_voice: str = DEFAULT_VOICE_ID,
        max_cache_entries: int = 32,
        vieneu_synthesizer: Callable[[str, str, float], Awaitable[tuple[bytes, str]]] | None = None,
        edge_synthesizer: Callable[[str, str], Awaitable[tuple[bytes, str]]] | None = None,
    ) -> None:
        self.default_voice = default_voice if default_voice in _VOICE_MAP else DEFAULT_VOICE_ID
        self._max_cache_entries = max(4, max_cache_entries)
        self._cache: OrderedDict[tuple[str, str], tuple[bytes, str, str]] = OrderedDict()
        self._vieneu_model: Any | None = None
        self._vieneu_load_lock = asyncio.Lock()
        self._vieneu_infer_lock = asyncio.Lock()
        self._custom_vieneu_synth = vieneu_synthesizer
        self._custom_edge_synth = edge_synthesizer

    def list_voices(self) -> list[dict[str, str]]:
        return [v.to_dict() for v in CURATED_VOICES]

    def resolve_voice_id(self, voice_id: str | None, locale: str = "vi-VN") -> str:
        raw = (voice_id or "").strip()
        if raw in _VOICE_MAP:
            return raw
        if raw and ":" not in raw:
            if f"vieneu:{raw}" in _VOICE_MAP:
                return f"vieneu:{raw}"
            if f"edge:{raw}" in _VOICE_MAP:
                return f"edge:{raw}"
        if locale.lower().startswith("en"):
            return "edge:en-US-AndrewMultilingualNeural"
        return self.default_voice

    async def synthesize(
        self,
        text: str,
        *,
        voice_id: str | None = None,
        locale: str = "vi-VN",
        temperature: float = 0.82,
    ) -> TtsSynthesisResult:
        cleaned = " ".join(text.strip().split())
        if not cleaned:
            raise ValueError("text is required")
        if len(cleaned) > 750:
            cleaned = cleaned[:750].rsplit(" ", 1)[0].strip()

        resolved_voice = self.resolve_voice_id(voice_id, locale=locale)
        cache_key = (resolved_voice, cleaned)
        t0 = time.perf_counter()

        cached = self._cache.get(cache_key)
        if cached is not None:
            self._cache.move_to_end(cache_key)
            audio_bytes, media_type, provider = cached
            return TtsSynthesisResult(
                audio_bytes=audio_bytes,
                media_type=media_type,
                voice_id=resolved_voice,
                provider=provider,
                elapsed_ms=int((time.perf_counter() - t0) * 1000),
            )

        provider, voice_name = resolved_voice.split(":", 1)
        audio_bytes: bytes
        media_type: str
        used_provider = provider

        if provider == "vieneu":
            try:
                audio_bytes, media_type = await self._synthesize_vieneu(
                    cleaned, voice_name, temperature=temperature
                )
            except Exception as exc:
                logger.warning("VieNeu synthesis failed (%s), falling back to Edge Neural", exc)
                fallback_voice = (
                    "en-US-AndrewMultilingualNeural"
                    if locale.lower().startswith("en")
                    else "vi-VN-HoaiMyNeural"
                )
                audio_bytes, media_type = await self._synthesize_edge(cleaned, fallback_voice)
                used_provider = "edge-fallback"
        else:
            audio_bytes, media_type = await self._synthesize_edge(cleaned, voice_name)

        self._put_cache(cache_key, (audio_bytes, media_type, used_provider))
        return TtsSynthesisResult(
            audio_bytes=audio_bytes,
            media_type=media_type,
            voice_id=resolved_voice,
            provider=used_provider,
            elapsed_ms=int((time.perf_counter() - t0) * 1000),
        )

    def _put_cache(self, key: tuple[str, str], value: tuple[bytes, str, str]) -> None:
        self._cache[key] = value
        self._cache.move_to_end(key)
        while len(self._cache) > self._max_cache_entries:
            self._cache.popitem(last=False)

    async def _ensure_vieneu_loaded(self) -> Any:
        if self._vieneu_model is not None:
            return self._vieneu_model
        async with self._vieneu_load_lock:
            if self._vieneu_model is not None:
                return self._vieneu_model

            def _load() -> Any:
                from vieneu import Vieneu

                return Vieneu(mode="v3turbo")

            self._vieneu_model = await asyncio.to_thread(_load)
            logger.info("VieNeu-TTS v3 Turbo ONNX model loaded successfully")
            return self._vieneu_model

    async def _synthesize_vieneu(
        self,
        text: str,
        voice_name: str,
        *,
        temperature: float = 0.82,
    ) -> tuple[bytes, str]:
        if self._custom_vieneu_synth is not None:
            return await self._custom_vieneu_synth(text, voice_name, temperature)

        model = await self._ensure_vieneu_loaded()
        clamped_temp = max(0.4, min(1.05, float(temperature)))

        async with self._vieneu_infer_lock:
            def _run_infer() -> tuple[bytes, int]:
                samples = model.infer(
                    text,
                    voice=voice_name,
                    temperature=clamped_temp,
                    apply_watermark=False,
                )
                sr = int(getattr(model, "sample_rate", 48000))
                return _float_wav_to_pcm16_bytes(samples, sr), sr

            wav_bytes, sr = await asyncio.to_thread(_run_infer)
        return await _wav_to_mp3(wav_bytes, sample_rate=sr)

    async def _synthesize_edge(self, text: str, edge_voice: str) -> tuple[bytes, str]:
        if self._custom_edge_synth is not None:
            return await self._custom_edge_synth(text, edge_voice)

        import edge_tts

        communicate = edge_tts.Communicate(text, voice=edge_voice)
        chunks: list[bytes] = []
        async for chunk in communicate.stream():
            if chunk.get("type") == "audio":
                data = chunk.get("data")
                if isinstance(data, (bytes, bytearray)):
                    chunks.append(bytes(data))
        if not chunks:
            raise RuntimeError("Edge TTS returned empty audio stream")
        return b"".join(chunks), "audio/mpeg"
