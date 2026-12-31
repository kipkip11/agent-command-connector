from __future__ import annotations

from pathlib import Path
from PIL import Image, ImageDraw
from fastapi.testclient import TestClient

from agent_gateway.app import GatewayRuntime, create_app
from agent_gateway.config import GatewayConfig
from agent_gateway.vector_engine import (
    VectorExtractionEngine,
    detect_border_background,
    normalize_bbox_to_pixels,
    segment_chroma_smart,
    vectorize_rgba_to_svg,
)


def _make_multi_object_test_image(path: Path) -> Path:
    """Create a synthetic multi-object image: red star (left), gold-ring emblem (center), emerald badge (right)."""
    img = Image.new("RGBA", (900, 420), (248, 250, 252, 255))
    d = ImageDraw.Draw(img)

    # Object 1 (Left): Red circle with white cutout inner ring
    d.ellipse([50, 90, 250, 290], fill=(220, 38, 38, 255))
    d.ellipse([105, 145, 195, 235], fill=(248, 250, 252, 255))

    # Object 2 (Center): Luxury dark-navy & gold geometric diamond emblem
    d.polygon([(450, 70), (570, 210), (450, 350), (330, 210)], fill=(11, 19, 36, 255))
    d.polygon([(450, 115), (530, 210), (450, 305), (370, 210)], fill=(226, 184, 87, 255))
    d.ellipse([420, 180, 480, 240], fill=(11, 19, 36, 255))

    # Object 3 (Right): Emerald rounded square with hole
    d.rounded_rectangle([650, 100, 840, 290], radius=28, fill=(16, 185, 129, 255))
    d.rectangle([710, 160, 780, 230], fill=(248, 250, 252, 255))

    img.save(path, format="PNG")
    return path


def test_bbox_normalization_and_chroma_hole_preservation(tmp_path: Path) -> None:
    assert normalize_bbox_to_pixels([100, 200, 500, 800], 1000, 500, bbox_format="yxyx_1000") == (200, 50, 800, 250)
    assert normalize_bbox_to_pixels([0.1, 0.2, 0.5, 0.8], 1000, 500, bbox_format="xyxy") == (100, 100, 500, 400)

    src = _make_multi_object_test_image(tmp_path / "multi.png")
    img = Image.open(src).convert("RGBA")
    # Crop ONLY left red donut
    crop = img.crop((35, 75, 265, 305))
    bg, spread, has_alpha = detect_border_background(crop)
    assert not has_alpha and spread < 5.0 and bg[0] > 240

    isolated = segment_chroma_smart(crop, tolerance=28.0, punch_bg_holes=True)
    # Corner must be transparent
    assert isolated.getpixel((2, 2))[3] == 0
    # Center interior hole of the donut must also be punched transparent!
    assert isolated.getpixel((isolated.width // 2, isolated.height // 2))[3] == 0
    # Ring body must be opaque red
    assert isolated.getpixel((isolated.width // 2, 35))[3] == 255


def test_vectorize_logo_and_cnc_presets_clean_layers(tmp_path: Path) -> None:
    src = _make_multi_object_test_image(tmp_path / "multi.png")
    eng = VectorExtractionEngine(state_dir=tmp_path / "state")

    # 1. Extract ONLY the center gold/navy diamond emblem with `logo` preset
    res_logo = eng.extract_object_vector(
        {
            "image_path": str(src),
            "bbox": [315, 55, 585, 365],
            "preset": "logo",
            "mask_mode": "auto",
            "max_colors": 4,
            "target_width_mm": 80.0,
            "separate_color_layers": True,
            "title": "gold_diamond",
        }
    )
    assert res_logo["ok"] is True
    assert res_logo["mask_mode_used"] == "chroma_auto"
    svg_path = Path(res_logo["files"]["svg"])
    assert svg_path.is_file()
    svg_text = svg_path.read_text(encoding="utf-8")
    assert 'width="80.00mm"' in svg_text
    assert 'id="layer_1_' in svg_text
    assert 1 <= res_logo["stats"]["color_count"] <= 4
    assert res_logo["stats"]["path_count"] >= 2
    assert Path(res_logo["files"]["mask_png"]).is_file()

    # 2. Extract ONLY the right emerald badge with `cnc` preset (single color clean Bezier)
    res_cnc = eng.extract_object_vector(
        {
            "image_path": str(src),
            "bbox": [635, 85, 855, 305],
            "preset": "cnc",
            "mask_mode": "chroma",
            "fg_color_hex": "#000000",
            "target_width_mm": 120.0,
            "title": "cnc_badge",
        }
    )
    assert res_cnc["ok"] is True
    assert res_cnc["stats"]["color_count"] == 1
    assert res_cnc["stats"]["palette"] == ["#000000"]
    assert res_cnc["stats"]["width_mm"] == 120.0
    assert res_cnc["stats"]["path_count"] >= 1


def test_vector_fastapi_and_mcp_endpoints(tmp_path: Path) -> None:
    cfg = GatewayConfig(
        api_token="test-token-vec",
        state_dir=tmp_path / "state",
        antigravity_home=tmp_path / "agy",
        hermes_home=tmp_path / "hermes",
        dsh_home=tmp_path / "dsh",
        workspace_roots=[tmp_path],
    )
    app = create_app(GatewayRuntime(cfg))
    client = TestClient(app)
    hdrs = {"Authorization": "Bearer test-token-vec"}

    r_status = client.get("/v1/studio/vector/status", headers=hdrs)
    assert r_status.status_code == 200
    st = r_status.json()
    assert st["ok"] is True
    assert st["vtracer"]["installed"] is True

    src = _make_multi_object_test_image(tmp_path / "api_multi.png")
    r_ext = client.post(
        "/v1/studio/vector/extract",
        headers=hdrs,
        json={
            "image_path": str(src),
            "bbox": [315, 55, 585, 365],
            "preset": "logo",
            "max_colors": 3,
            "target_width_mm": 60.0,
        },
    )
    assert r_ext.status_code == 200
    assert r_ext.json()["ok"] is True
    assert r_ext.json()["stats"]["width_mm"] == 60.0

    # Verify MCP tool call works end-to-end
    r_mcp = client.post(
        "/v1/mcp/corel",
        headers=hdrs,
        json={
            "jsonrpc": "2.0",
            "id": 99,
            "method": "tools/call",
            "params": {"name": "vector_status", "arguments": {}},
        },
    )
    assert r_mcp.status_code == 200
    import json as _json
    mcp_payload = _json.loads(r_mcp.json()["result"]["content"][0]["text"])
    assert mcp_payload["vtracer"]["installed"] is True
    assert mcp_payload["rembg"]["installed"] is True
