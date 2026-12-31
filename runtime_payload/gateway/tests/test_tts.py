from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent_gateway.app import GatewayRuntime, create_app
from agent_gateway.config import GatewayConfig
from agent_gateway.tts_service import DEFAULT_VOICE_ID, GatewayTtsService


@pytest.mark.asyncio
async def test_tts_service_synthesizes_caches_and_falls_back_to_edge():
    vieneu_calls: list[tuple[str, str]] = []
    edge_calls: list[tuple[str, str]] = []

    async def fake_vieneu(text: str, voice_name: str, temperature: float):
        vieneu_calls.append((text, voice_name))
        if voice_name == "Broken":
            raise RuntimeError("boom")
        return b"ID3_FAKE_VIENEU_MP3", "audio/mpeg"

    async def fake_edge(text: str, edge_voice: str):
        edge_calls.append((text, edge_voice))
        return b"ID3_FAKE_EDGE_MP3", "audio/mpeg"

    svc = GatewayTtsService(
        vieneu_synthesizer=fake_vieneu,
        edge_synthesizer=fake_edge,
    )

    voices = svc.list_voices()
    assert len(voices) >= 10
    assert any(v["id"] == DEFAULT_VOICE_ID for v in voices)
    assert any(v["provider"] == "edge" for v in voices)

    # First call hits VieNeu
    r1 = await svc.synthesize("Xin chào bạn!", voice_id="vieneu:Trúc Ly")
    assert r1.audio_bytes == b"ID3_FAKE_VIENEU_MP3"
    assert r1.media_type == "audio/mpeg"
    assert r1.provider == "vieneu"
    assert len(vieneu_calls) == 1

    # Second identical call hits LRU cache
    r2 = await svc.synthesize("Xin chào bạn!", voice_id="vieneu:Trúc Ly")
    assert r2.audio_bytes == b"ID3_FAKE_VIENEU_MP3"
    assert len(vieneu_calls) == 1

    # Explicit Edge voice routes to Edge
    r3 = await svc.synthesize("Hello friend", voice_id="edge:en-US-AndrewMultilingualNeural")
    assert r3.audio_bytes == b"ID3_FAKE_EDGE_MP3"
    assert r3.provider == "edge"
    assert edge_calls[-1] == ("Hello friend", "en-US-AndrewMultilingualNeural")

    # Failure in VieNeu automatically falls back to Edge Neural
    async def failing_vieneu(text: str, voice_name: str, temperature: float):
        raise RuntimeError("onnx failed")

    svc_fallback = GatewayTtsService(
        vieneu_synthesizer=failing_vieneu,
        edge_synthesizer=fake_edge,
    )
    r4 = await svc_fallback.synthesize("Thử dự phòng", voice_id="vieneu:Mỹ Duyên")
    assert r4.audio_bytes == b"ID3_FAKE_EDGE_MP3"
    assert r4.provider == "edge-fallback"


def test_tts_http_endpoints_require_auth_and_return_audio(tmp_path: Path):
    cfg = GatewayConfig(
        api_token="secret-tts-token",
        workspace_roots=[tmp_path],
        state_dir=tmp_path / "state",
        hermes_base_url="http://127.0.0.1:19999",
        hermes_home=tmp_path / "hermes",
        antigravity_home=tmp_path / "antigravity",
        dsh_home=tmp_path / "dsh",
        agy_bin="",
        harness_cmd=[],
    )
    rt = GatewayRuntime(cfg)

    async def fake_vieneu(text: str, voice_name: str, temperature: float):
        return f"MP3:{voice_name}:{text}".encode("utf-8"), "audio/mpeg"

    rt.tts_service = GatewayTtsService(vieneu_synthesizer=fake_vieneu)
    app = create_app(rt)
    headers = {"Authorization": "Bearer secret-tts-token"}

    with TestClient(app) as client:
        unauth = client.get("/v1/tts/voices")
        assert unauth.status_code == 401

        voices_resp = client.get("/v1/tts/voices", headers=headers)
        assert voices_resp.status_code == 200
        body = voices_resp.json()
        assert body["default_voice"] == DEFAULT_VOICE_ID
        assert len(body["voices"]) >= 10

        bad = client.post("/v1/tts", headers=headers, json={"text": "   "})
        assert bad.status_code == 400

        ok = client.post(
            "/v1/tts",
            headers=headers,
            json={"text": "Xong rồi bạn ơi!", "voice": "vieneu:Mỹ Duyên"},
        )
        assert ok.status_code == 200
        assert ok.headers["content-type"].startswith("audio/mpeg")
        assert ok.headers["x-tts-provider"] == "vieneu"
        assert ok.headers["x-tts-voice"].startswith("vieneu:")
        assert ok.content == "MP3:Mỹ Duyên:Xong rồi bạn ơi!".encode("utf-8")

        # Also accept JSON sent with text/plain Content-Type (backward compatibility with v4.26.0)
        plain_ok = client.post(
            "/v1/tts",
            headers={**headers, "Content-Type": "text/plain; charset=utf-8"},
            content='{"text":"Thử giọng Trúc Ly","voice":"vieneu:Trúc Ly"}'.encode("utf-8"),
        )
        assert plain_ok.status_code == 200
        assert plain_ok.headers["content-type"].startswith("audio/mpeg")
        assert plain_ok.content == "MP3:Trúc Ly:Thử giọng Trúc Ly".encode("utf-8")
        assert "engine" in voices_resp.json()


def test_tts_rust_slug_resolution_and_engine_info(tmp_path: Path):
    svc = GatewayTtsService(rust_bin_path=tmp_path / "nonexistent_vieneu")
    info = svc.engine_info()
    assert info["rust_installed"] is False
    assert svc._voice_name_to_rust_id("Trúc Ly") == "truc_ly"
    assert svc._voice_name_to_rust_id("Hải Đăng") == "hai_dang"
    assert svc.resolve_voice_id("vieneu:mai_anh") == "vieneu:mai_anh"
