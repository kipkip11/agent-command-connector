from __future__ import annotations

import io
import math
import struct
import wave
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent_gateway.app import GatewayRuntime, create_app
from agent_gateway.config import GatewayConfig
from agent_gateway.stt_service import GatewaySttService


def _make_wav_bytes(*, amplitude: int = 8000, duration_ms: int = 250, sample_rate: int = 16000) -> bytes:
    nframes = int(sample_rate * duration_ms / 1000)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        samples = [
            int(amplitude * math.sin(2 * math.pi * 440.0 * i / sample_rate))
            for i in range(nframes)
        ]
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return buf.getvalue()


@pytest.mark.asyncio
async def test_stt_service_skips_silence_and_calls_transcriber():
    called = False

    async def _fake_transcribe(data: bytes, locale: str, filename: str) -> tuple[str, str, str]:
        nonlocal called
        called = True
        return ("Mở kiểm tra trạng thái hệ thống giúp tôi", "vi", "fake-whisper")

    svc = GatewaySttService(custom_transcriber=_fake_transcribe)

    # Pure silence should be skipped immediately without calling model
    silent_wav = _make_wav_bytes(amplitude=0, duration_ms=200)
    res_silent = await svc.transcribe(silent_wav, locale="vi-VN")
    assert res_silent.text == ""
    assert res_silent.provider == "silence_skip"
    assert called is False

    # Audible speech invokes transcriber cleanly
    voiced_wav = _make_wav_bytes(amplitude=12000, duration_ms=250)
    res_voiced = await svc.transcribe(voiced_wav, locale="vi-VN")
    assert called is True
    assert "kiểm tra trạng thái" in res_voiced.text
    assert res_voiced.language == "vi"
    assert res_voiced.provider == "fake-whisper"


def test_stt_http_endpoints_require_auth_and_transcribe(tmp_path: Path):
    cfg = GatewayConfig(
        api_token="stt-secret",
        state_dir=tmp_path / "state",
        workspace_roots=[tmp_path],
        antigravity_home=tmp_path / ".gemini" / "antigravity",
        agy_bin="",
        harness_cmd=[],
    )
    rt = GatewayRuntime(cfg)

    async def _fake_transcribe(data: bytes, locale: str, filename: str) -> tuple[str, str, str]:
        return (f"Xin chào AI ({locale})", "vi", "test-stt")

    rt.stt_service = GatewaySttService(custom_transcriber=_fake_transcribe)
    app = create_app(rt)
    headers = {"Authorization": "Bearer stt-secret"}

    with TestClient(app) as client:
        # Unauthorized rejected
        assert client.get("/v1/stt/status").status_code == 401
        assert client.post("/v1/stt", content=b"1234").status_code == 401

        # Status OK
        st = client.get("/v1/stt/status", headers=headers)
        assert st.status_code == 200
        assert st.json()["available"] is True

        # Raw WAV body works
        wav_data = _make_wav_bytes(amplitude=10000, duration_ms=200)
        r_raw = client.post(
            "/v1/stt?locale=vi-VN",
            headers={**headers, "Content-Type": "audio/wav"},
            content=wav_data,
        )
        assert r_raw.status_code == 200
        assert r_raw.json()["ok"] is True
        assert r_raw.json()["text"] == "Xin chào AI (vi-VN)"

        # Multipart file upload also works
        r_mp = client.post(
            "/v1/stt",
            headers=headers,
            data={"locale": "en-US"},
            files={"file": ("voice.wav", wav_data, "audio/wav")},
        )
        assert r_mp.status_code == 200
        assert r_mp.json()["text"] == "Xin chào AI (en-US)"
