from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
import wave
from collections import OrderedDict
from contextlib import suppress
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
    rust_slug: str = ""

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
    TtsVoiceOption("vieneu:Trúc Ly", "Trúc Ly", "vieneu", "Nữ", "Miền Bắc", "Tự nhiên", rust_slug="truc_ly"),
    TtsVoiceOption("vieneu:Ngọc Huyền", "Ngọc Huyền", "vieneu", "Nữ", "Miền Bắc", "Truyền cảm", rust_slug="ngoc_huyen"),
    TtsVoiceOption("vieneu:Hải Đăng", "Hải Đăng", "vieneu", "Nam", "Miền Bắc", "Tự nhiên", rust_slug="hai_dang"),
    TtsVoiceOption("vieneu:Thiện Minh", "Thiện Minh", "vieneu", "Nam", "Miền Bắc", "Kể chuyện", rust_slug="thien_minh"),
    TtsVoiceOption("vieneu:Mai Anh", "Mai Anh", "vieneu", "Nữ", "Miền Bắc", "Tin tức", rust_slug="mai_anh"),
    TtsVoiceOption("vieneu:Hà My", "Hà My", "vieneu", "Nữ", "Miền Bắc", "Tự nhiên", rust_slug="ha_my"),
    TtsVoiceOption("vieneu:Thiền Tâm Đức", "Thiền Tâm Đức", "vieneu", "Nam", "Miền Bắc", "Kể chuyện", rust_slug="thien_tam_duc"),
    TtsVoiceOption("vieneu:Mỹ Duyên", "Mỹ Duyên", "vieneu", "Nữ", "Miền Nam", "Đọc truyện", rust_slug="my_duyen"),
    TtsVoiceOption("vieneu:Thùy Dung", "Thùy Dung", "vieneu", "Nữ", "Miền Nam", "Tin tức", rust_slug="thuy_dung"),
    TtsVoiceOption("vieneu:Thái Sơn", "Thái Sơn", "vieneu", "Nam", "Miền Nam", "Kể chuyện", rust_slug="thai_son"),
    TtsVoiceOption("vieneu:Adam", "Adam", "vieneu", "Nam", "Miền Nam", "Tự nhiên", rust_slug="adam"),
    TtsVoiceOption("vieneu:Adam bựa", "Adam bựa", "vieneu", "Nam", "Miền Bắc", "Hài hước", rust_slug="adam_bua"),
    TtsVoiceOption("vieneu:Ngọc Trân", "Ngọc Trân", "vieneu", "Nữ", "Miền Trung", "Tự nhiên", rust_slug="ngoc_tran"),
    TtsVoiceOption("vieneu:Quang Sơn", "Quang Sơn", "vieneu", "Nam", "Miền Trung", "Tự nhiên", rust_slug="quang_son"),
    TtsVoiceOption("vieneu:Bảo Trang", "Bảo Trang", "vieneu", "Nữ", "Miền Bắc", "Tự nhiên", rust_slug="bao_trang"),
    TtsVoiceOption("vieneu:Minh Đức", "Minh Đức", "vieneu", "Nam", "Miền Bắc", "Tin tức", rust_slug="minh_duc"),
    TtsVoiceOption("vieneu:Kim Oanh", "Kim Oanh", "vieneu", "Nữ", "Miền Nam", "Đọc truyện", rust_slug="kim_oanh"),
    TtsVoiceOption("vieneu:Đức Trí", "Đức Trí", "vieneu", "Nam", "Miền Nam", "Đọc truyện", rust_slug="duc_tri"),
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
_RUST_SLUG_MAP: dict[str, str] = {
    v.name.casefold(): v.rust_slug for v in CURATED_VOICES if v.rust_slug
}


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


def find_vieneu_rust_binary(explicit_path: str | Path | None = None) -> Path | None:
    """Locate the VieNeu-TTS-Rust binary across macOS, Windows, and Linux."""
    if explicit_path is not None:
        p = Path(explicit_path).expanduser()
        return p if p.is_file() else None
    candidates: list[Path] = []
    env_bin = os.environ.get("VIENEU_RUST_BIN", "").strip()
    if env_bin:
        candidates.append(Path(env_bin).expanduser())
    exe_name = "vieneu.exe" if os.name == "nt" else "vieneu"
    candidates.append(Path.home() / ".agent-command" / "vieneu-rust" / exe_name)
    which_bin = shutil.which("vieneu")
    if which_bin:
        candidates.append(Path(which_bin))
    for p in candidates:
        try:
            if p.is_file():
                return p
        except OSError:
            continue
    return None


def _pick_rust_model_variant(bin_path: Path) -> str:
    env_model = os.environ.get("VIENEU_RUST_MODEL", "").strip()
    if env_model:
        return env_model
    home_dir = bin_path.parent
    q8_path = home_dir / "models" / "vieneu-tts-v3-turbo" / "gguf" / "vieneu-v3-turbo-q8_0.gguf"
    if q8_path.is_file():
        return "q8"
    return "base"


def _pick_free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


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
    """Expressive local-first TTS service backed by VieNeu-TTS-Rust (48kHz Candle Q8,
    on-demand with automatic RAM release), falling back to Python VieNeu ONNX and
    Microsoft Edge Neural.
    """

    def __init__(
        self,
        *,
        default_voice: str = DEFAULT_VOICE_ID,
        max_cache_entries: int = 48,
        vieneu_synthesizer: Callable[[str, str, float], Awaitable[tuple[bytes, str]]] | None = None,
        edge_synthesizer: Callable[[str, str], Awaitable[tuple[bytes, str]]] | None = None,
        rust_bin_path: str | Path | None = None,
        rust_idle_shutdown_sec: float = 240.0,
    ) -> None:
        self.default_voice = default_voice if default_voice in _VOICE_MAP else DEFAULT_VOICE_ID
        self._max_cache_entries = max(4, max_cache_entries)
        self._cache: OrderedDict[tuple[str, str], tuple[bytes, str, str]] = OrderedDict()
        self._vieneu_model: Any | None = None
        self._vieneu_load_lock = asyncio.Lock()
        self._vieneu_infer_lock = asyncio.Lock()
        self._custom_vieneu_synth = vieneu_synthesizer
        self._custom_edge_synth = edge_synthesizer

        # On-demand VieNeu-TTS-Rust local HTTP daemon
        self._rust_bin_override = rust_bin_path
        self._rust_lock = asyncio.Lock()
        self._rust_proc: asyncio.subprocess.Process | None = None
        self._rust_port: int = 0
        self._rust_idle_shutdown_sec = max(30.0, float(rust_idle_shutdown_sec))
        self._rust_last_used_mono: float = 0.0
        self._rust_idle_task: asyncio.Task[None] | None = None

    def engine_info(self) -> dict[str, Any]:
        rust_bin = find_vieneu_rust_binary(self._rust_bin_override)
        return {
            "engine": "vieneu-rust" if rust_bin is not None else "vieneu-python",
            "rust_installed": rust_bin is not None,
            "rust_binary": str(rust_bin) if rust_bin is not None else "",
            "rust_model": _pick_rust_model_variant(rust_bin) if rust_bin is not None else "",
            "rust_running": self._rust_proc is not None and self._rust_proc.returncode is None,
        }

    def list_voices(self) -> list[dict[str, str]]:
        return [v.to_dict() for v in CURATED_VOICES]

    def resolve_voice_id(self, voice_id: str | None, locale: str = "vi-VN") -> str:
        raw = (voice_id or "").strip()
        if raw in _VOICE_MAP:
            return raw
        if raw.startswith("vieneu:") and len(raw) > len("vieneu:"):
            return raw
        if raw and ":" not in raw:
            if f"vieneu:{raw}" in _VOICE_MAP:
                return f"vieneu:{raw}"
            if f"edge:{raw}" in _VOICE_MAP:
                return f"edge:{raw}"
        if locale.lower().startswith("en"):
            return "edge:en-US-AndrewMultilingualNeural"
        return self.default_voice

    def _voice_name_to_rust_id(self, voice_name: str) -> str:
        clean = voice_name.strip()
        return _RUST_SLUG_MAP.get(clean.casefold(), clean)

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
                audio_bytes, media_type, used_provider = await self._synthesize_vieneu(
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

    # --- VieNeu-TTS-Rust Managed On-Demand Server ---

    def _touch_rust_idle(self) -> None:
        self._rust_last_used_mono = time.monotonic()
        if self._rust_idle_task is not None and not self._rust_idle_task.done():
            self._rust_idle_task.cancel()
        try:
            loop = asyncio.get_running_loop()
            self._rust_idle_task = loop.create_task(self._rust_idle_watchdog())
        except RuntimeError:
            self._rust_idle_task = None

    async def _rust_idle_watchdog(self) -> None:
        try:
            await asyncio.sleep(self._rust_idle_shutdown_sec)
            async with self._rust_lock:
                if (
                    self._rust_proc is not None
                    and self._rust_proc.returncode is None
                    and (time.monotonic() - self._rust_last_used_mono) >= self._rust_idle_shutdown_sec - 0.5
                ):
                    await self._terminate_rust_locked()
        except asyncio.CancelledError:
            return

    async def _terminate_rust_locked(self) -> None:
        proc = self._rust_proc
        self._rust_proc = None
        self._rust_port = 0
        if self._rust_idle_task is not None and not self._rust_idle_task.done():
            if self._rust_idle_task is not asyncio.current_task():
                self._rust_idle_task.cancel()
        self._rust_idle_task = None
        if proc is None:
            return
        if proc.returncode is None:
            with suppress(ProcessLookupError, PermissionError, OSError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except (asyncio.TimeoutError, TimeoutError):
                with suppress(ProcessLookupError, PermissionError, OSError):
                    proc.kill()
                with suppress(Exception):
                    await asyncio.wait_for(proc.wait(), timeout=2.0)

    async def shutdown(self) -> None:
        async with self._rust_lock:
            await self._terminate_rust_locked()

    async def _ensure_rust_server_locked(self, bin_path: Path) -> int:
        if self._rust_proc is not None and self._rust_proc.returncode is None and self._rust_port > 0:
            self._touch_rust_idle()
            return self._rust_port

        port = _pick_free_local_port()
        model_variant = _pick_rust_model_variant(bin_path)
        args = [
            "serve",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--model",
            model_variant,
            "--idle-timeout",
            "45",
        ]
        env = dict(os.environ)
        env.setdefault("VIENEU_HOME", str(bin_path.parent))
        ffmpeg_bin = _find_ffmpeg()
        if ffmpeg_bin:
            ff_dir = str(Path(ffmpeg_bin).parent)
            if ff_dir not in env.get("PATH", ""):
                env["PATH"] = f"{ff_dir}{os.pathsep}{env.get('PATH', '')}"

        kwargs: dict[str, Any] = {
            "cwd": str(bin_path.parent),
            "stdout": asyncio.subprocess.DEVNULL,
            "stderr": asyncio.subprocess.PIPE,
            "env": env,
        }
        if os.name == "nt":
            kwargs["creationflags"] = int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))

        self._rust_proc = await asyncio.create_subprocess_exec(str(bin_path), *args, **kwargs)
        self._rust_port = port

        health_url = f"http://127.0.0.1:{port}/health"

        def _probe() -> bool:
            try:
                with urllib.request.urlopen(health_url, timeout=1.0) as resp:
                    return resp.status == 200
            except Exception:
                return False

        deadline = time.monotonic() + 8.0
        ready = False
        while time.monotonic() < deadline:
            if self._rust_proc.returncode is not None:
                break
            if await asyncio.to_thread(_probe):
                ready = True
                break
            await asyncio.sleep(0.15)

        if not ready:
            await self._terminate_rust_locked()
            raise RuntimeError("VieNeu-TTS-Rust server failed to become healthy")

        self._touch_rust_idle()
        logger.info("VieNeu-TTS-Rust server ready on 127.0.0.1:%d (model=%s)", port, model_variant)
        return port

    async def _synthesize_vieneu_rust(
        self,
        bin_path: Path,
        text: str,
        voice_name: str,
        *,
        temperature: float = 0.82,
    ) -> tuple[bytes, str]:
        clamped_temp = max(0.4, min(1.05, float(temperature)))
        rust_voice = self._voice_name_to_rust_id(voice_name)
        async with self._rust_lock:
            port = await self._ensure_rust_server_locked(bin_path)
            url = f"http://127.0.0.1:{port}/v1/audio/speech"
            wants_mp3 = _find_ffmpeg() is not None
            fmt = "mp3" if wants_mp3 else "wav"
            payload = json.dumps(
                {
                    "voice": rust_voice,
                    "input": text,
                    "response_format": fmt,
                    "temperature": clamped_temp,
                    "prosody": "auto",
                },
                ensure_ascii=False,
            ).encode("utf-8")

            def _post(body: bytes) -> tuple[bytes, str]:
                req = urllib.request.Request(
                    url,
                    data=body,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=25.0) as resp:
                    ctype = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip()
                    data = resp.read()
                    if not data:
                        raise RuntimeError("VieNeu-TTS-Rust returned empty audio")
                    return data, ctype or ("audio/mpeg" if fmt == "mp3" else "audio/wav")

            try:
                audio_bytes, media_type = await asyncio.to_thread(_post, payload)
            except Exception:
                # Retry once on fresh daemon if previous server crashed or restarted
                await self._terminate_rust_locked()
                port = await self._ensure_rust_server_locked(bin_path)
                url = f"http://127.0.0.1:{port}/v1/audio/speech"
                audio_bytes, media_type = await asyncio.to_thread(_post, payload)

            self._touch_rust_idle()
            return audio_bytes, media_type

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
    ) -> tuple[bytes, str, str]:
        if self._custom_vieneu_synth is not None:
            audio, mime = await self._custom_vieneu_synth(text, voice_name, temperature)
            return audio, mime, "vieneu"

        rust_bin = find_vieneu_rust_binary(self._rust_bin_override)
        if rust_bin is not None:
            try:
                audio, mime = await self._synthesize_vieneu_rust(
                    rust_bin,
                    text,
                    voice_name,
                    temperature=temperature,
                )
                return audio, mime, "vieneu-rust"
            except Exception as exc:
                logger.warning("VieNeu-TTS-Rust failed (%s), falling back to Python VieNeu", exc)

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
        audio, mime = await _wav_to_mp3(wav_bytes, sample_rate=sr)
        return audio, mime, "vieneu"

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
