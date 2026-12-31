"""Smart Object-to-Vector Engine (v1.0.0) for HQ Agent & Multi-Agent MCP.

4-tier precision pipeline to extract ONLY the requested target object from any raster image
and convert it into clean, editable, print/CNC-ready vector graphics (.svg + optional CorelDRAW .cdr/.pdf):

1. Semantic Object Grounding (`detect_objects`):
   Uses the configured Vision LLM (e.g. Gemini Flash via Gateway/HQ Agent provider) or explicit `bbox`
   to locate the exact requested object (e.g. "logo con rồng góc phải", "bông hoa sen", "chữ HQ").
2. Hybrid Precision Masking (`segment_target_object`):
   - `chroma`: Corner-sampled Smart Chroma + Hole-Preserving connected-component mask for crisp flat
     logos, badges, stamps, typography, and sketches (0.05s, razor-sharp corners, preserves interior holes).
   - `rembg`: Local `onnxruntime` AI foreground segmentation (`isnet-general-use` / `birefnet-general` /
     `u2net`) for photos, products, mascots, and complex/textured backgrounds (0 API cost, cross-OS).
   - `auto`: Automatically inspects border color uniformity & preset to choose the cleanest masker.
3. Multi-Preset Bezier Vectorization (`vectorize_rgba_to_svg`):
   Uses Rust-native `vtracer` 1.1+ with tailored pre-processing & post-processing across 4 presets:
   `logo` (quantized cutout + optional color layer groups), `cnc`/`silhouette` (smooth closed monochrome
   Bezier curves with low node count), `illustration` (rich stacked color splines), and `lineart`
   (adaptive ink stroke extraction).
4. Verification & CorelDRAW 2024 Handoff:
   Saves labeled detection overlay, transparent isolated object mask PNG, millimeter-scaled clean SVG
   (with `<g id="layer_N_#HEX">` color groups), and optionally imports directly into CorelDRAW 2024
   via `CorelDrawEngine.import_svg` for editable `.cdr` + print `.pdf` + 300 DPI `.png`.
"""
from __future__ import annotations

import base64
import io
import json
import os
import re
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageOps
from scipy import ndimage

SUPPORTED_PRESETS = ("logo", "cnc", "silhouette", "illustration", "lineart")
SUPPORTED_MASK_MODES = ("auto", "chroma", "rembg", "none")

_REMBG_SESSIONS: dict[str, Any] = {}
_REMBG_LOCK = threading.Lock()


def sanitize_stem(name: str, default: str = "vector_object") -> str:
    clean = re.sub(r"[^a-zA-Z0-9_\-]+", "_", (name or "").strip()).strip("_")
    return clean[:64] if clean else default


def _normalize_hex(col: str | None) -> str | None:
    if not col:
        return None
    s = str(col).strip()
    if s.lower().startswith("rgb(") and s.endswith(")"):
        parts = [p.strip() for p in s[4:-1].split(",")]
        if len(parts) == 3:
            try:
                r, g, b = (max(0, min(255, int(float(p)))) for p in parts)
                return f"#{r:02X}{g:02X}{b:02X}"
            except ValueError:
                return None
    s = s.lstrip("#")
    if len(s) == 3:
        s = "".join(c * 2 for c in s)
    if len(s) == 6 and re.fullmatch(r"[0-9a-fA-F]{6}", s):
        return f"#{s.upper()}"
    return None


def load_source_image(*, image_path: str | None = None, image_base64: str | None = None) -> Image.Image:
    """Load an image from disk path or base64/data-URI, applying EXIF orientation and converting to RGBA."""
    if image_path:
        p = Path(image_path).expanduser()
        if not p.is_file():
            raise FileNotFoundError(f"Không tìm thấy tệp ảnh nguồn: {p}")
        img = Image.open(p)
        img = ImageOps.exif_transpose(img)
        return img.convert("RGBA")
    if image_base64:
        raw = str(image_base64).strip()
        if "," in raw and raw[:64].lower().startswith("data:"):
            raw = raw.split(",", 1)[1]
        data = base64.b64decode(raw)
        img = Image.open(io.BytesIO(data))
        img = ImageOps.exif_transpose(img)
        return img.convert("RGBA")
    raise ValueError("Cần cung cấp `image_path` hoặc `image_base64`.")


def normalize_bbox_to_pixels(
    bbox: list[float] | tuple[float, ...],
    width: int,
    height: int,
    *,
    bbox_format: str = "xyxy",
    pad_ratio: float = 0.0,
) -> tuple[int, int, int, int]:
    """Convert `[x1, y1, x2, y2]` or Gemini `[ymin, xmin, ymax, xmax]` (0..1, 0..1000, or px) into clamped pixel box."""
    if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
        raise ValueError("bbox phải gồm đúng 4 số.")
    vals = [float(v) for v in bbox]
    fmt = (bbox_format or "xyxy").strip().lower()
    if fmt == "yxyx_1000":
        ymin, xmin, ymax, xmax = vals
        x1, y1, x2, y2 = xmin / 1000.0 * width, ymin / 1000.0 * height, xmax / 1000.0 * width, ymax / 1000.0 * height
    elif fmt == "yxyx":
        ymin, xmin, ymax, xmax = vals
        if max(vals) <= 1.05:
            x1, y1, x2, y2 = xmin * width, ymin * height, xmax * width, ymax * height
        elif max(vals) <= 1000.0 and (width > 1000 or height > 1000):
            x1, y1, x2, y2 = xmin / 1000.0 * width, ymin / 1000.0 * height, xmax / 1000.0 * width, ymax / 1000.0 * height
        else:
            x1, y1, x2, y2 = xmin, ymin, xmax, ymax
    else:
        x1, y1, x2, y2 = vals
        if max(vals) <= 1.05:
            x1, y1, x2, y2 = x1 * width, y1 * height, x2 * width, y2 * height

    if x2 < x1:
        x1, x2 = x2, x1
    if y2 < y1:
        y1, y2 = y2, y1

    bw = max(1.0, x2 - x1)
    bh = max(1.0, y2 - y1)
    if pad_ratio > 0:
        px = bw * pad_ratio
        py = bh * pad_ratio
        x1 -= px
        y1 -= py
        x2 += px
        y2 += py

    ix1 = max(0, min(width - 1, int(round(x1))))
    iy1 = max(0, min(height - 1, int(round(y1))))
    ix2 = max(ix1 + 1, min(width, int(round(x2))))
    iy2 = max(iy1 + 1, min(height, int(round(y2))))
    return ix1, iy1, ix2, iy2


def detect_border_background(rgba: Image.Image) -> tuple[tuple[int, int, int], float, bool]:
    """Sample border pixels to estimate dominant background color, color spread (std), and existing transparency."""
    arr = np.asarray(rgba, dtype=np.uint8)
    h, w, _ = arr.shape
    alpha = arr[:, :, 3]
    if float(np.mean(alpha < 20)) > 0.08:
        # Already has real alpha transparency
        return (255, 255, 255), 0.0, True

    bw = max(2, min(12, w // 25))
    bh = max(2, min(12, h // 25))
    strips = [
        arr[:bh, :, :3].reshape(-1, 3),
        arr[h - bh :, :, :3].reshape(-1, 3),
        arr[:, :bw, :3].reshape(-1, 3),
        arr[:, w - bw :, :3].reshape(-1, 3),
    ]
    border = np.concatenate(strips, axis=0)
    median_rgb = np.median(border, axis=0)
    dists = np.linalg.norm(border.astype(np.float32) - median_rgb.astype(np.float32), axis=1)
    # Use 80th percentile distance so small decorative elements touching one edge don't fool uniformity check
    spread = float(np.percentile(dists, 80))
    return (int(round(median_rgb[0])), int(round(median_rgb[1])), int(round(median_rgb[2]))), spread, False


def segment_chroma_smart(
    rgba: Image.Image,
    *,
    tolerance: float = 30.0,
    punch_bg_holes: bool = True,
    bg_rgb_override: tuple[int, int, int] | None = None,
) -> Image.Image:
    """Remove flat/near-uniform background with crisp edges and smart hole handling."""
    arr = np.asarray(rgba, dtype=np.uint8).copy()
    h, w, _ = arr.shape
    alpha = arr[:, :, 3]

    # If image already carries genuine transparency (>8% transparent), just clean faint fringe
    if bg_rgb_override is None and float(np.mean(alpha < 20)) > 0.08:
        out_alpha = np.where(alpha < 24, 0, np.where(alpha > 230, 255, alpha)).astype(np.uint8)
        arr[:, :, 3] = out_alpha
        return Image.fromarray(arr, mode="RGBA")

    if bg_rgb_override is not None:
        bg_rgb = bg_rgb_override
    else:
        bg_rgb, _, _ = detect_border_background(rgba)

    rgb = arr[:, :, :3].astype(np.float32)
    bg_vec = np.array(bg_rgb, dtype=np.float32)
    dist = np.linalg.norm(rgb - bg_vec, axis=2)

    tol = max(6.0, float(tolerance))
    is_bg_candidate = dist <= tol

    if punch_bg_holes:
        # Remove border-connected background AND true interior holes that closely match background
        labeled, _ = ndimage.label(is_bg_candidate)
        border_labels = set(np.unique(labeled[0, :])) | set(np.unique(labeled[h - 1, :])) | set(np.unique(labeled[:, 0])) | set(np.unique(labeled[:, w - 1]))
        border_labels.discard(0)
        bg_mask = np.isin(labeled, list(border_labels))
        # Tighter tolerance for interior holes so light-colored object highlights stay intact
        strict_holes = dist <= (tol * 0.72)
        bg_mask = bg_mask | strict_holes
    else:
        # Strictly flood-fill from image border only (preserves all interior whites/fills)
        labeled, _ = ndimage.label(is_bg_candidate)
        border_labels = set(np.unique(labeled[0, :])) | set(np.unique(labeled[h - 1, :])) | set(np.unique(labeled[:, 0])) | set(np.unique(labeled[:, w - 1]))
        border_labels.discard(0)
        bg_mask = np.isin(labeled, list(border_labels))

    # Remove only tiny isolated dust speckles (<= 3 px) without eroding thin 1-2px logo hairlines
    fg_mask = ~bg_mask
    if min(h, w) >= 80:
        fg_labeled, n_fg = ndimage.label(fg_mask)
        if n_fg > 1:
            sizes = ndimage.sum(fg_mask, fg_labeled, range(1, n_fg + 1))
            keep_ids = [i + 1 for i, sz in enumerate(sizes) if sz >= 4]
            if keep_ids:
                fg_mask = np.isin(fg_labeled, keep_ids)
    new_alpha = np.where(fg_mask, 255, 0).astype(np.uint8)
    arr[:, :, 3] = np.minimum(arr[:, :, 3], new_alpha)
    return Image.fromarray(arr, mode="RGBA")


def _get_rembg_session(model_name: str) -> Any:
    import rembg  # type: ignore[import-untyped]

    key = (model_name or "isnet-general-use").strip()
    with _REMBG_LOCK:
        sess = _REMBG_SESSIONS.get(key)
        if sess is None:
            sess = rembg.new_session(key)
            _REMBG_SESSIONS[key] = sess
        return sess


def segment_rembg_ai(rgba: Image.Image, *, model_name: str = "isnet-general-use") -> Image.Image:
    """Segment complex/photographic object foreground using local onnxruntime rembg model."""
    import rembg  # type: ignore[import-untyped]

    sess = _get_rembg_session(model_name)
    res = rembg.remove(rgba, session=sess)
    out = res.convert("RGBA") if isinstance(res, Image.Image) else Image.open(io.BytesIO(res)).convert("RGBA")
    arr = np.asarray(out, dtype=np.uint8).copy()
    alpha = arr[:, :, 3]
    # Clean faint alpha haze while preserving clean edge transitions
    alpha = np.where(alpha < 36, 0, np.where(alpha > 218, 255, alpha)).astype(np.uint8)
    arr[:, :, 3] = alpha
    return Image.fromarray(arr, mode="RGBA")


def trim_to_alpha_bbox(rgba: Image.Image, *, margin_px: int = 8) -> Image.Image:
    """Trim transparent canvas tightly to the isolated object + small clean margin."""
    arr = np.asarray(rgba, dtype=np.uint8)
    ys, xs = np.where(arr[:, :, 3] > 20)
    if len(xs) == 0 or len(ys) == 0:
        return rgba
    x1, x2 = int(xs.min()), int(xs.max()) + 1
    y1, y2 = int(ys.min()), int(ys.max()) + 1
    cropped = rgba.crop((x1, y1, x2, y2))
    if margin_px <= 0:
        return cropped
    canvas = Image.new("RGBA", (cropped.width + margin_px * 2, cropped.height + margin_px * 2), (0, 0, 0, 0))
    canvas.paste(cropped, (margin_px, margin_px), cropped)
    return canvas


def quantize_opaque_colors(rgba: Image.Image, *, max_colors: int = 8) -> Image.Image:
    """Reduce noisy JPEG gradients on logos/badges into N crisp flat studio colors, preserving alpha."""
    k = max(2, min(32, int(max_colors)))
    arr = np.asarray(rgba, dtype=np.uint8).copy()
    alpha = arr[:, :, 3]
    opaque_mask = alpha > 40
    if not np.any(opaque_mask):
        return rgba

    # Light median smoothing removes JPEG mosquito noise before quantization
    smooth_rgb = rgba.convert("RGB").filter(ImageFilter.MedianFilter(size=3))
    # Quantize ONLY on a compact strip/image of opaque pixels so transparent black (0,0,0) doesn't steal a palette slot
    s_arr = np.asarray(smooth_rgb, dtype=np.uint8)
    opaque_pixels = s_arr[opaque_mask]
    # Build a sample 2D image from opaque pixels (subsampled if huge)
    step = max(1, len(opaque_pixels) // 65536)
    sample = opaque_pixels[::step]
    side = max(2, int(np.ceil(np.sqrt(len(sample)))))
    padded = np.zeros((side * side, 3), dtype=np.uint8)
    padded[: len(sample)] = sample
    if len(sample) < side * side:
        padded[len(sample) :] = sample[0]
    sample_img = Image.fromarray(padded.reshape(side, side, 3), mode="RGB")
    q_pal = sample_img.quantize(colors=k, method=Image.Quantize.FASTOCTREE, dither=Image.Dither.NONE)
    raw_pal = q_pal.getpalette() or []
    palette_rgb = np.array(raw_pal[: k * 3], dtype=np.uint8).reshape(-1, 3)
    if len(palette_rgb) == 0:
        return rgba

    # Map every opaque pixel to nearest palette color
    flat_rgb = s_arr[opaque_mask].astype(np.int32)
    pal_i32 = palette_rgb.astype(np.int32)
    # Chunked nearest-color lookup for low memory footprint
    mapped = np.empty_like(flat_rgb, dtype=np.uint8)
    chunk = 100_000
    for i in range(0, len(flat_rgb), chunk):
        part = flat_rgb[i : i + chunk]
        d2 = np.sum((part[:, None, :] - pal_i32[None, :, :]) ** 2, axis=2)
        idx = np.argmin(d2, axis=1)
        mapped[i : i + chunk] = palette_rgb[idx]

    out = np.zeros_like(arr, dtype=np.uint8)
    out[opaque_mask, :3] = mapped
    out[:, :, 3] = np.where(alpha > 40, 255, 0).astype(np.uint8)
    return Image.fromarray(out, mode="RGBA")


def prepare_cnc_binary_rgba(rgba: Image.Image) -> Image.Image:
    """Create a smooth, high-resolution black-on-white binary mask ideal for CNC/laser/decal Bezier tracing."""
    # Upscale small targets so Bezier curves are ultra-smooth
    w, h = rgba.size
    if max(w, h) < 900:
        scale = min(3.0, 1000.0 / max(1, max(w, h)))
        rgba = rgba.resize((max(2, int(round(w * scale))), max(2, int(round(h * scale)))), Image.Resampling.LANCZOS)

    arr = np.asarray(rgba, dtype=np.uint8)
    fg = arr[:, :, 3] > 96
    # Morphological smoothing removes microscopic sawtooth jaggies that cause CNC chatter
    fg = ndimage.binary_closing(fg, iterations=2)
    fg = ndimage.binary_opening(fg, iterations=1)
    # vtracer `clustering="bw"` traces DARK pixels as foreground on WHITE background
    out = np.full((arr.shape[0], arr.shape[1], 4), 255, dtype=np.uint8)
    out[fg, 0] = 0
    out[fg, 1] = 0
    out[fg, 2] = 0
    out[:, :, 3] = 255
    return Image.fromarray(out, mode="RGBA")


def prepare_lineart_rgba(rgba: Image.Image) -> Image.Image:
    """Extract clean black ink lines from sketches/calligraphy/scanned line art."""
    w, h = rgba.size
    if max(w, h) < 1000:
        scale = min(2.5, 1100.0 / max(1, max(w, h)))
        rgba = rgba.resize((max(2, int(round(w * scale))), max(2, int(round(h * scale)))), Image.Resampling.LANCZOS)
    arr = np.asarray(rgba, dtype=np.uint8)
    alpha = arr[:, :, 3]
    # Composite onto white for luminance thresholding
    white_bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
    comp = Image.alpha_composite(white_bg, rgba).convert("L")
    gray = np.asarray(comp, dtype=np.float32)
    # Local adaptive threshold (Sauvola-like fast box mean) handles uneven paper lighting
    local_mean = ndimage.uniform_filter(gray, size=max(15, (min(w, h) // 18) | 1))
    is_ink = (gray < (local_mean - 14.0)) & (gray < 195.0) & (alpha > 40)
    is_ink = ndimage.binary_opening(is_ink, iterations=1) if min(w, h) >= 300 else is_ink
    out = np.full((arr.shape[0], arr.shape[1], 4), 255, dtype=np.uint8)
    out[is_ink, :3] = 0
    return Image.fromarray(out, mode="RGBA")


def optimize_and_layer_svg(
    raw_svg: str,
    *,
    width_px: int,
    height_px: int,
    target_width_mm: float = 100.0,
    separate_color_layers: bool = True,
    fg_color_hex: str | None = None,
    strip_white_canvas_rect: bool = True,
) -> tuple[str, dict[str, Any]]:
    """Normalize physical mm dimensions, optionally colorize/group paths by color layer, and compute telemetry."""
    svg_ns = "http://www.w3.org/2000/svg"
    ET.register_namespace("", svg_ns)
    root = ET.fromstring(raw_svg)

    vb = root.attrib.get("viewBox")
    if vb:
        parts = [float(p) for p in re.split(r"[\s,]+", vb.strip()) if p]
        vb_w = parts[2] if len(parts) == 4 else float(width_px)
        vb_h = parts[3] if len(parts) == 4 else float(height_px)
    else:
        vb_w = float(width_px)
        vb_h = float(height_px)
        root.set("viewBox", f"0 0 {int(round(vb_w))} {int(round(vb_h))}")

    w_mm = max(5.0, min(5000.0, float(target_width_mm)))
    h_mm = round(w_mm * (vb_h / max(1.0, vb_w)), 2)
    root.set("width", f"{w_mm:.2f}mm")
    root.set("height", f"{h_mm:.2f}mm")

    norm_fg = _normalize_hex(fg_color_hex) if fg_color_hex else None
    all_paths: list[ET.Element] = []
    for elem in list(root):
        tag = elem.tag.split("}")[-1].lower()
        if tag == "path":
            all_paths.append(elem)
            root.remove(elem)
        elif tag == "g":
            for child in list(elem):
                if child.tag.split("}")[-1].lower() == "path":
                    all_paths.append(child)
            root.remove(elem)

    kept_paths: list[tuple[str, ET.Element]] = []
    estimated_nodes = 0
    for p in all_paths:
        d_str = (p.attrib.get("d") or "").strip()
        if not d_str:
            continue
        fill = _normalize_hex(p.attrib.get("fill")) or "#000000"
        if norm_fg:
            fill = norm_fg
            p.set("fill", norm_fg)
        else:
            p.set("fill", fill)

        # Strip accidental full-canvas background rectangle (vtracer occasionally emits a box equal to canvas)
        if strip_white_canvas_rect and fill == "#FFFFFF" and len(d_str) < 80:
            nums = [float(n) for n in re.findall(r"-?\d+(?:\.\d+)?", d_str)]
            if len(nums) >= 4 and max(nums) >= min(vb_w, vb_h) * 0.96 and len(re.findall(r"[MLCQZmlcqz]", d_str)) <= 6:
                continue

        estimated_nodes += len(re.findall(r"[MLHVCSQTAZmlhvcsqtaz]", d_str))
        kept_paths.append((fill, p))

    palette_order: list[str] = []
    grouped: dict[str, list[ET.Element]] = {}
    for col, p in kept_paths:
        if col not in grouped:
            grouped[col] = []
            palette_order.append(col)
        grouped[col].append(p)

    if separate_color_layers and len(grouped) >= 1:
        for idx, col in enumerate(palette_order, start=1):
            g = ET.Element(f"{{{svg_ns}}}g")
            g.set("id", f"layer_{idx}_{col.lstrip('#')}")
            g.set("data-color", col)
            for p in grouped[col]:
                g.append(p)
            root.append(g)
    else:
        for _, p in kept_paths:
            root.append(p)

    xml_str = ET.tostring(root, encoding="unicode")
    final_svg = '<?xml version="1.0" encoding="UTF-8"?>\n' + xml_str
    stats = {
        "path_count": len(kept_paths),
        "color_count": len(palette_order),
        "palette": palette_order,
        "estimated_nodes": estimated_nodes,
        "width_mm": round(w_mm, 2),
        "height_mm": round(h_mm, 2),
        "svg_bytes": len(final_svg.encode("utf-8")),
    }
    return final_svg, stats


def vectorize_rgba_to_svg(
    rgba: Image.Image,
    *,
    preset: str = "logo",
    max_colors: int | None = None,
    target_width_mm: float = 100.0,
    separate_color_layers: bool | None = None,
    fg_color_hex: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Trace an isolated RGBA object image into clean, layered, millimeter-scaled Bezier SVG."""
    import vtracer  # type: ignore[import-untyped]

    p = (preset or "logo").strip().lower()
    if p not in SUPPORTED_PRESETS:
        p = "logo"

    work = trim_to_alpha_bbox(rgba, margin_px=10)
    # Cap huge photos at 1800px for crisp curves & fast tracing without bloated nodes
    if max(work.size) > 1800:
        ratio = 1800.0 / max(work.size)
        work = work.resize(
            (max(2, int(round(work.width * ratio))), max(2, int(round(work.height * ratio)))),
            Image.Resampling.LANCZOS,
        )

    if p in ("cnc", "silhouette"):
        trace_img = prepare_cnc_binary_rgba(work)
        cfg = vtracer.Config(
            clustering="bw",
            hierarchical="stacked",
            mode="spline",
            filter_speckle=10,
            corner_threshold=60,
            length_threshold=4.5,
            max_iterations=10,
            splice_threshold=45,
            path_precision=2,
            optimize=1,
        )
        raw_svg = cfg.convert_pixels(trace_img.tobytes(), trace_img.width, trace_img.height)
        return optimize_and_layer_svg(
            raw_svg,
            width_px=trace_img.width,
            height_px=trace_img.height,
            target_width_mm=target_width_mm,
            separate_color_layers=bool(separate_color_layers) if separate_color_layers is not None else True,
            fg_color_hex=fg_color_hex or "#111827",
            strip_white_canvas_rect=True,
        )

    if p == "lineart":
        trace_img = prepare_lineart_rgba(work)
        cfg = vtracer.Config(
            clustering="bw",
            hierarchical="stacked",
            mode="spline",
            filter_speckle=4,
            corner_threshold=45,
            length_threshold=3.5,
            max_iterations=10,
            splice_threshold=45,
            path_precision=2,
            optimize=1,
        )
        raw_svg = cfg.convert_pixels(trace_img.tobytes(), trace_img.width, trace_img.height)
        return optimize_and_layer_svg(
            raw_svg,
            width_px=trace_img.width,
            height_px=trace_img.height,
            target_width_mm=target_width_mm,
            separate_color_layers=bool(separate_color_layers) if separate_color_layers is not None else True,
            fg_color_hex=fg_color_hex or "#111827",
            strip_white_canvas_rect=True,
        )

    if p == "illustration":
        k_colors = int(max_colors) if max_colors else 24
        cfg = vtracer.Config(
            clustering="color-cluster",
            hierarchical="stacked",
            mode="spline",
            filter_speckle=4,
            color_precision=7,
            layer_difference=12,
            corner_threshold=52,
            length_threshold=4.0,
            max_iterations=10,
            splice_threshold=45,
            path_precision=2,
            max_colors=max(4, min(64, k_colors)),
            optimize=1,
        )
        raw_svg = cfg.convert_pixels(work.tobytes(), work.width, work.height)
        return optimize_and_layer_svg(
            raw_svg,
            width_px=work.width,
            height_px=work.height,
            target_width_mm=target_width_mm,
            separate_color_layers=bool(separate_color_layers) if separate_color_layers is not None else False,
            fg_color_hex=None,
            strip_white_canvas_rect=False,
        )

    # Default: `logo` preset — flat studio colors, cutout non-overlapping paths, named color layers
    k_colors = max(2, min(24, int(max_colors) if max_colors else 8))
    # Upscale small logos (< 700px) so Bezier curves are silky-smooth instead of pixel-stepped
    logo_work = work
    if max(logo_work.size) < 700:
        scale = min(3.0, 760.0 / max(1, max(logo_work.size)))
        logo_work = logo_work.resize(
            (max(2, int(round(logo_work.width * scale))), max(2, int(round(logo_work.height * scale)))),
            Image.Resampling.LANCZOS,
        )
    quant_img = quantize_opaque_colors(logo_work, max_colors=k_colors)
    cfg = vtracer.Config(
        clustering="color-cluster",
        hierarchical="cutout",
        mode="spline",
        filter_speckle=6,
        color_precision=8,
        layer_difference=16,
        corner_threshold=55,
        length_threshold=4.0,
        max_iterations=10,
        splice_threshold=45,
        path_precision=2,
        max_colors=k_colors,
        optimize=1,
    )
    raw_svg = cfg.convert_pixels(quant_img.tobytes(), quant_img.width, quant_img.height)
    return optimize_and_layer_svg(
        raw_svg,
        width_px=quant_img.width,
        height_px=quant_img.height,
        target_width_mm=target_width_mm,
        separate_color_layers=True if separate_color_layers is None else bool(separate_color_layers),
        fg_color_hex=None,
        strip_white_canvas_rect=False,
    )


def _extract_json_block(text: str) -> Any:
    s = (text or "").strip()
    m = re.search(r"```(?:json)?\s*([\s\S]*?)```", s, flags=re.IGNORECASE)
    if m:
        s = m.group(1).strip()
    # Find first '[' or '{'
    for open_ch, close_ch in (("{", "}"), ("[", "]")):
        i = s.find(open_ch)
        j = s.rfind(close_ch)
        if i != -1 and j > i:
            try:
                return json.loads(s[i : j + 1])
            except json.JSONDecodeError:
                continue
    return json.loads(s)


class VectorExtractionEngine:
    """Object-aware image-to-vector engine shared across Gateway REST, MCP, and HQ Agent."""

    def __init__(
        self,
        *,
        state_dir: Path,
        corel_engine: Any | None = None,
    ) -> None:
        self._state_dir = Path(state_dir)
        self._output_dir = self._state_dir / "vector_exports"
        self._output_dir.mkdir(parents=True, exist_ok=True)
        self._corel = corel_engine

    @property
    def output_dir(self) -> Path:
        self._output_dir.mkdir(parents=True, exist_ok=True)
        return self._output_dir

    def _resolve_vision_provider(
        self,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
    ) -> tuple[str, str, str] | None:
        """Locate an OpenAI-compatible Vision LLM endpoint from overrides, env, or ~/.agent-command/hq_agent.json."""
        b = (base_url or os.environ.get("HQ_VECTOR_VISION_BASE_URL") or "").strip().rstrip("/")
        k = (api_key or os.environ.get("HQ_VECTOR_VISION_API_KEY") or "").strip()
        m = (model or os.environ.get("HQ_VECTOR_VISION_MODEL") or "").strip()
        if b and k:
            return b, k, (m or "gemini-2.5-flash")

        hq_cfg = self._state_dir / "hq_agent.json"
        if hq_cfg.is_file():
            try:
                data = json.loads(hq_cfg.read_text(encoding="utf-8"))
                provs = data.get("providers") or []
                # Prefer Google/Gemini proxy (best bounding-box grounding), then OpenAI/Anthropic compatible
                ranked: list[tuple[int, dict[str, Any]]] = []
                for p in provs:
                    if not isinstance(p, dict):
                        continue
                    pu = str(p.get("base_url") or "").strip().rstrip("/")
                    pk = str(p.get("api_key") or "").strip()
                    if not pu or not pk:
                        continue
                    low = (pu + " " + str(p.get("name") or "")).lower()
                    if "toke.hoangquoc.click" in low or "google" in low or "gemini" in low:
                        ranked.append((0, p))
                    elif "openai.com" in low or "openrouter" in low:
                        ranked.append((1, p))
                    elif "deepseek" not in low and "127.0.0.1" not in low:
                        ranked.append((2, p))
                ranked.sort(key=lambda x: x[0])
                if ranked:
                    best = ranked[0][1]
                    pu = str(best.get("base_url") or "").strip().rstrip("/")
                    pk = str(best.get("api_key") or "").strip()
                    pm = m or str(best.get("default_model") or best.get("model") or "").strip()
                    if not pm or pm.lower() in ("ai", "auto", "default") or "deepseek" in pm.lower():
                        pm = "gemini-2.5-flash"
                    return pu, pk, pm
            except Exception:
                pass
        return None

    def status(self) -> dict[str, Any]:
        import importlib.metadata
        import importlib.util

        has_vtracer = importlib.util.find_spec("vtracer") is not None
        vtracer_ver = ""
        if has_vtracer:
            try:
                vtracer_ver = importlib.metadata.version("vtracer")
            except Exception:
                vtracer_ver = "installed"

        has_rembg = importlib.util.find_spec("rembg") is not None
        rembg_ver = ""
        if has_rembg:
            try:
                rembg_ver = importlib.metadata.version("rembg")
            except Exception:
                rembg_ver = "installed"

        prov = self._resolve_vision_provider()
        return {
            "ok": has_vtracer,
            "vtracer": {"installed": has_vtracer, "version": vtracer_ver},
            "rembg": {"installed": has_rembg, "version": rembg_ver},
            "vision_grounding": {
                "available": prov is not None,
                "base_url": prov[0] if prov else "",
                "model": prov[2] if prov else "",
            },
            "corel_connected": self._corel is not None,
            "presets": list(SUPPORTED_PRESETS),
            "mask_modes": list(SUPPORTED_MASK_MODES),
            "output_dir": str(self.output_dir),
        }

    def detect_objects(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Locate exact bounding boxes of the target object (or all distinct objects) via Vision LLM."""
        t0 = time.time()
        img = load_source_image(
            image_path=payload.get("image_path"),
            image_base64=payload.get("image_base64"),
        )
        orig_w, orig_h = img.size
        target = str(payload.get("target") or "").strip()
        pad_ratio = float(payload.get("pad_ratio", 0.04))

        prov = self._resolve_vision_provider(
            base_url=payload.get("vision_base_url"),
            api_key=payload.get("vision_api_key"),
            model=payload.get("vision_model"),
        )
        if prov is None:
            return {
                "ok": False,
                "error": "Không tìm thấy Vision LLM provider để định vị đối tượng. Bạn có thể truyền `bbox` thủ công [x1,y1,x2,y2].",
                "image_size": [orig_w, orig_h],
            }

        base_url, api_key, model = prov
        # Resize copy for fast, accurate Vision localization
        send_img = img.convert("RGB")
        if max(send_img.size) > 1280:
            ratio = 1280.0 / max(send_img.size)
            send_img = send_img.resize(
                (max(2, int(round(send_img.width * ratio))), max(2, int(round(send_img.height * ratio)))),
                Image.Resampling.LANCZOS,
            )
        buf = io.BytesIO()
        send_img.save(buf, format="JPEG", quality=88)
        b64_jpg = base64.b64encode(buf.getvalue()).decode("ascii")

        if target:
            instruction = (
                f'Locate the EXACT object matching this user description: "{target}". '
                "Coordinate system: [ymin, xmin, ymax, xmax] integers in 0..1000 where (0,0) is top-left and (1000,1000) is bottom-right. "
                "Double-check vertical ymin and ymax carefully so the box tightly encloses the ENTIRE target from its topmost tip/edge "
                "to its bottommost edge, NEVER clipping tips and NEVER including unrelated text blocks or cards above/below it. "
                "Return ONLY valid JSON with key `objects` (sorted by best match first), each item having: "
                "`label`, `box_2d` ([ymin, xmin, ymax, xmax]), `confidence` (0..1), and `recommended_preset` (logo|cnc|illustration|lineart)."
            )
        else:
            instruction = (
                "Detect all distinct visual objects/logos/icons/illustrations in this image that a designer "
                "might want to extract as separate vectors. Return ONLY valid JSON with key `objects`: a list "
                "of items each having `label`, `box_2d` ([ymin, xmin, ymax, xmax] integers 0..1000), "
                "`confidence` (0..1), and `recommended_preset` (logo|cnc|illustration|lineart)."
            )

        req_body = {
            "model": model,
            "temperature": 0.0,
            "max_tokens": 1024,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": instruction},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64_jpg}"}},
                    ],
                }
            ],
        }
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        candidates_models = [model]
        for fallback_m in ("gemini-3-flash", "gemini-2.5-flash"):
            if fallback_m not in candidates_models:
                candidates_models.append(fallback_m)

        raw_content = ""
        used_model = model
        last_err = ""
        with httpx.Client(timeout=45.0) as cli:
            for m_try in candidates_models:
                req_body["model"] = m_try
                try:
                    resp = cli.post(f"{base_url}/chat/completions", headers=headers, json=req_body)
                    if resp.status_code == 200:
                        data = resp.json()
                        raw_content = str(((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
                        used_model = m_try
                        break
                    last_err = f"HTTP {resp.status_code}: {resp.text[:240]}"
                except Exception as exc:
                    last_err = f"{type(exc).__name__}: {exc}"

        if not raw_content:
            return {
                "ok": False,
                "error": f"Vision LLM định vị đối tượng thất bại: {last_err}",
                "image_size": [orig_w, orig_h],
            }

        try:
            parsed = _extract_json_block(raw_content)
        except Exception as exc:
            return {
                "ok": False,
                "error": f"Không parse được JSON bounding box từ Vision LLM: {exc}",
                "raw_response": raw_content[:600],
            }

        raw_list = parsed.get("objects") if isinstance(parsed, dict) else parsed
        if not isinstance(raw_list, list):
            raw_list = []

        objects: list[dict[str, Any]] = []
        for idx, item in enumerate(raw_list):
            if not isinstance(item, dict):
                continue
            box = item.get("box_2d") or item.get("bbox")
            if not isinstance(box, (list, tuple)) or len(box) != 4:
                continue
            try:
                x1, y1, x2, y2 = normalize_bbox_to_pixels(
                    box,
                    orig_w,
                    orig_h,
                    bbox_format="yxyx_1000",
                    pad_ratio=pad_ratio,
                )
            except Exception:
                continue
            objects.append(
                {
                    "index": idx,
                    "label": str(item.get("label") or f"object_{idx + 1}"),
                    "confidence": float(item.get("confidence", 0.9)),
                    "box_2d_1000": [int(round(float(v))) for v in box],
                    "bbox_px": [x1, y1, x2, y2],
                    "size_px": [x2 - x1, y2 - y1],
                    "recommended_preset": str(item.get("recommended_preset") or "logo"),
                }
            )

        overlay_path = ""
        if objects and bool(payload.get("save_debug_overlay", True)):
            overlay = img.convert("RGB")
            draw = ImageDraw.Draw(overlay)
            palette_box = ["#10B981", "#F59E0B", "#3B82F6", "#EC4899", "#8B5CF6"]
            stroke_w = max(2, int(round(max(orig_w, orig_h) / 300.0)))
            for i, obj in enumerate(objects):
                c = palette_box[i % len(palette_box)]
                x1, y1, x2, y2 = obj["bbox_px"]
                draw.rectangle([x1, y1, x2, y2], outline=c, width=stroke_w)
                tag = f"#{i}: {obj['label']} ({obj['confidence']:.2f})"
                draw.rectangle([x1, max(0, y1 - 22), min(orig_w, x1 + len(tag) * 7 + 12), max(22, y1)], fill=c)
                draw.text((x1 + 5, max(2, y1 - 19)), tag, fill="#0B1324")
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            stem = sanitize_stem(payload.get("title") or target or "detected")
            opath = self.output_dir / f"{stem}_{ts}_detected.png"
            overlay.save(opath, format="PNG")
            overlay_path = str(opath)

        return {
            "ok": True,
            "target": target,
            "model": used_model,
            "image_size": [orig_w, orig_h],
            "objects": objects,
            "detected_overlay_path": overlay_path,
            "elapsed_ms": int((time.time() - t0) * 1000),
        }

    def extract_object_vector(self, payload: dict[str, Any]) -> dict[str, Any]:
        """End-to-end 4-tier extraction: Locate exact object -> Mask cleanly -> Bezier SVG -> Optional CorelDRAW .cdr."""
        t0 = time.time()
        img = load_source_image(
            image_path=payload.get("image_path"),
            image_base64=payload.get("image_base64"),
        )
        orig_w, orig_h = img.size
        target = str(payload.get("target") or "").strip()
        preset = str(payload.get("preset") or "logo").strip().lower()
        if preset not in SUPPORTED_PRESETS:
            preset = "logo"
        mask_mode_req = str(payload.get("mask_mode") or "auto").strip().lower()
        if mask_mode_req not in SUPPORTED_MASK_MODES:
            mask_mode_req = "auto"

        pad_ratio = float(payload.get("pad_ratio", 0.05))
        bbox_px: tuple[int, int, int, int] = (0, 0, orig_w, orig_h)
        detection_info: dict[str, Any] | None = None
        detected_overlay_path = ""

        # Tier 1: Locate exact target object (manual bbox OR Vision LLM grounding)
        manual_bbox = payload.get("bbox")
        if manual_bbox is not None:
            bbox_fmt = str(payload.get("bbox_format") or "xyxy")
            bbox_px = normalize_bbox_to_pixels(manual_bbox, orig_w, orig_h, bbox_format=bbox_fmt, pad_ratio=pad_ratio)
        elif target:
            det = self.detect_objects(
                {
                    "image_path": payload.get("image_path"),
                    "image_base64": payload.get("image_base64"),
                    "target": target,
                    "pad_ratio": pad_ratio,
                    "title": payload.get("title") or target,
                    "save_debug_overlay": True,
                    "vision_base_url": payload.get("vision_base_url"),
                    "vision_api_key": payload.get("vision_api_key"),
                    "vision_model": payload.get("vision_model"),
                }
            )
            detection_info = det
            detected_overlay_path = str(det.get("detected_overlay_path") or "")
            objs = det.get("objects") or []
            if objs:
                pick_idx = max(0, min(len(objs) - 1, int(payload.get("object_index") or 0)))
                chosen = objs[pick_idx]
                bx = chosen["bbox_px"]
                bbox_px = (int(bx[0]), int(bx[1]), int(bx[2]), int(bx[3]))
                if payload.get("preset") in (None, "", "auto") and chosen.get("recommended_preset") in SUPPORTED_PRESETS:
                    preset = str(chosen["recommended_preset"])

        cropped = img.crop(bbox_px)

        # Tier 2: Hybrid Precision Object Masking
        bg_rgb, border_spread, already_transparent = detect_border_background(cropped)
        if mask_mode_req == "none":
            isolated = cropped
            mask_mode_used = "none"
        elif mask_mode_req == "chroma":
            isolated = segment_chroma_smart(
                cropped,
                tolerance=float(payload.get("bg_tolerance", 30.0)),
                punch_bg_holes=bool(payload.get("punch_bg_holes", preset in ("logo", "cnc", "silhouette", "lineart"))),
            )
            mask_mode_used = "chroma"
        elif mask_mode_req == "rembg":
            isolated = segment_rembg_ai(cropped, model_name=str(payload.get("rembg_model") or "isnet-general-use"))
            mask_mode_used = f"rembg:{payload.get('rembg_model') or 'isnet-general-use'}"
        else:
            # Smart auto selection
            if already_transparent:
                isolated = segment_chroma_smart(cropped, tolerance=24.0, punch_bg_holes=False)
                mask_mode_used = "alpha_clean"
            elif border_spread <= 16.0 and preset in ("logo", "cnc", "silhouette", "lineart"):
                isolated = segment_chroma_smart(
                    cropped,
                    tolerance=float(payload.get("bg_tolerance", 30.0)),
                    punch_bg_holes=bool(payload.get("punch_bg_holes", True)),
                )
                mask_mode_used = "chroma_auto"
            else:
                try:
                    rembg_m = str(payload.get("rembg_model") or "isnet-general-use")
                    isolated = segment_rembg_ai(cropped, model_name=rembg_m)
                    mask_mode_used = f"rembg_auto:{rembg_m}"
                except Exception:
                    isolated = segment_chroma_smart(
                        cropped,
                        tolerance=float(payload.get("bg_tolerance", 36.0)),
                        punch_bg_holes=True,
                    )
                    mask_mode_used = "chroma_fallback"

        isolated = trim_to_alpha_bbox(isolated, margin_px=10)

        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        stem = sanitize_stem(payload.get("title") or target or "extracted_vector")
        mask_path = self.output_dir / f"{stem}_{ts}_mask.png"
        isolated.save(mask_path, format="PNG")

        # Tier 3: Multi-Preset Bezier Vectorization + Layer Grouping
        svg_str, stats = vectorize_rgba_to_svg(
            isolated,
            preset=preset,
            max_colors=payload.get("max_colors"),
            target_width_mm=float(payload.get("target_width_mm") or 100.0),
            separate_color_layers=payload.get("separate_color_layers"),
            fg_color_hex=payload.get("fg_color_hex"),
        )
        svg_path = self.output_dir / f"{stem}_{ts}.svg"
        svg_path.write_text(svg_str, encoding="utf-8")

        # Render crisp SVG raster preview on checkerboard via headless Chrome if available
        svg_preview_path = ""
        try:
            from agent_gateway.corel_engine import render_html_to_image_bytes

            # Inline SVG with 100% responsive viewport avoids macOS Chrome <img data:svg> mm-scaling offset
            inline_svg = re.sub(r'<\?xml[^>]*\?>\s*', "", svg_str, count=1)
            inline_svg = re.sub(r'\s+width="[^"]*"', ' width="100%"', inline_svg, count=1)
            inline_svg = re.sub(r'\s+height="[^"]*"', ' height="100%"', inline_svg, count=1)
            aspect = max(0.35, min(2.8, stats["height_mm"] / max(1.0, stats["width_mm"])))
            # Keep CSS window width >= 560px so macOS Chrome headless never clamps viewport width
            prev_w_mm = 200.0
            prev_h_mm = round(prev_w_mm * aspect, 1)
            preview_html = (
                '<!doctype html><html><head><meta charset="utf-8"><style>'
                "*{margin:0;padding:0;box-sizing:border-box}"
                "html,body{width:100%;height:100%;overflow:hidden;"
                "background:repeating-conic-gradient(#e5e7eb 0% 25%,#f9fafb 0% 50%) 50%/20px 20px}"
                ".wrap{position:fixed;inset:24px;display:flex;align-items:center;justify-content:center}"
                ".wrap svg{width:100%;height:100%;display:block}"
                f"</style></head><body><div class=\"wrap\">{inline_svg}</div></body></html>"
            )
            p_bytes = render_html_to_image_bytes(
                preview_html,
                width_mm=prev_w_mm,
                height_mm=prev_h_mm,
                dpi=150,
                timeout=15.0,
            )
            ppath = self.output_dir / f"{stem}_{ts}_svg_preview.png"
            ppath.write_bytes(p_bytes)
            svg_preview_path = str(ppath)
        except Exception:
            pass

        # Tier 4: Optional direct CorelDRAW 2024 import (.cdr + .pdf + 300 DPI .png)
        corel_result: dict[str, Any] | None = None
        if bool(payload.get("send_to_corel", False)) and self._corel is not None:
            corel_payload = {
                "title": stem,
                "svg": svg_str,
                "page": payload.get("corel_page") or {
                    "width_mm": max(50.0, round(stats["width_mm"] + 20.0, 1)),
                    "height_mm": max(50.0, round(stats["height_mm"] + 20.0, 1)),
                },
                "new_document": bool(payload.get("new_document", True)),
                "fit_to_page": bool(payload.get("fit_to_page", True)),
                "margin_mm": float(payload.get("margin_mm", 8.0)),
                "export_formats": payload.get("export_formats") or ["cdr", "png", "pdf"],
                "machine": payload.get("corel_machine") or payload.get("machine"),
            }
            corel_result = self._corel.import_svg(corel_payload)

        return {
            "ok": True,
            "target": target,
            "preset": preset,
            "mask_mode_used": mask_mode_used,
            "border_spread": round(border_spread, 2),
            "detected_bg_rgb": list(bg_rgb),
            "source_size_px": [orig_w, orig_h],
            "bbox_px": list(bbox_px),
            "isolated_size_px": [isolated.width, isolated.height],
            "files": {
                "svg": str(svg_path),
                "mask_png": str(mask_path),
                "svg_preview_png": svg_preview_path,
                "detected_overlay_png": detected_overlay_path,
            },
            "stats": stats,
            "detection": {
                "used": detection_info is not None,
                "ok": bool(detection_info.get("ok")) if detection_info else False,
                "matched_count": len(detection_info.get("objects") or []) if detection_info else 0,
                "model": detection_info.get("model", "") if detection_info else "",
            },
            "corel": corel_result,
            "elapsed_ms": int((time.time() - t0) * 1000),
        }
