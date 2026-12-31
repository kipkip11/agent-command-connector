"""CorelDRAW Triple-Engine Agency Studio (v2.33.0).

Combines three studio-grade design engines inside CorelDRAW 2024+ (Windows COM):
1. **AI Art & PowerClip Layer**: Embeds high-resolution, text-free AI studio backgrounds/artwork
   (e.g. Nano Banana / Gemini Image) with aspect-cover PowerClip masking & translucent scrims.
2. **Native Precision Vector + Typography**: Millimeter-accurate CMYK/RGB shapes, `FountainFill`
   gradients, `UniformTransparency` glassmorphism cards, exact `CenterX/CenterY` alignment,
   editorial `CharSpacing` tracking, native vector QR codes, crisp SVG icons, and Windows' real
   Vietnamese/pro font library (`UTM Avo`, `UTM Bebas`, `UTM Trajan Pro Bold`, `Inter`, etc.).
3. **HTML/CSS Studio -> Headless Chrome -> CorelDRAW Import** + **Freefall Visual Control**:
   Renders complex CSS Grid/Flexbox layouts at 300 DPI / PDF and brings them cleanly into
   CorelDRAW for `.cdr` + `.png` + `.pdf` prepress export and Freefall visual review.
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import tempfile
import time
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import httpx

# CorelDRAW COM constants (verified live on CorelDRAW Graphics Suite 2024 / v25.1)
CDR_MILLIMETER = 3
CDR_PNG = 802
CDR_RGB_COLOR_IMAGE = 4
CDR_CURRENT_PAGE = 1
CDR_ALIGN_LEFT = 1
CDR_ALIGN_RIGHT = 2
CDR_ALIGN_CENTER = 3
CDR_FOUNTAIN_LINEAR = 1
CDR_FOUNTAIN_RADIAL = 2

PAGE_PRESETS_MM: dict[str, tuple[float, float]] = {
    "namecard": (90.0, 55.0),
    "name_card": (90.0, 55.0),
    "danh_thiep": (90.0, 55.0),
    "a4": (210.0, 297.0),
    "a4_portrait": (210.0, 297.0),
    "a4_landscape": (297.0, 210.0),
    "a3": (297.0, 420.0),
    "a3_landscape": (420.0, 297.0),
    "a5": (148.0, 210.0),
    "poster_3x4": (210.0, 280.0),
    "standee": (800.0, 1800.0),
    "standee_60x160": (600.0, 1600.0),
    "banner": (3000.0, 1000.0),
    "backdrop": (4000.0, 2500.0),
    "square": (200.0, 200.0),
    "social_post": (200.0, 200.0),
    "label": (80.0, 50.0),
}

# Crisp Lucide-style 24x24 vector icon paths (colorized dynamically at import time)
STUDIO_ICON_PATHS: dict[str, str] = {
    "phone": '<path d="M22 16.92v3a2 2 0 0 1-2.18 2 19.79 19.79 0 0 1-8.63-3.07 19.5 19.5 0 0 1-6-6 19.79 19.79 0 0 1-3.07-8.67A2 2 0 0 1 4.11 2h3a2 2 0 0 1 2 1.72c.127.96.362 1.903.7 2.81a2 2 0 0 1-.45 2.11L8.09 9.91a16 16 0 0 0 6 6l1.27-1.27a2 2 0 0 1 2.11-.45c.907.338 1.85.573 2.81.7A2 2 0 0 1 22 16.92z"/>',
    "mail": '<rect width="20" height="16" x="2" y="4" rx="2"/><path d="m22 7-8.97 5.7a1.94 1.94 0 0 1-2.06 0L2 7"/>',
    "globe": '<circle cx="12" cy="12" r="10"/><path d="M12 2a14.5 14.5 0 0 0 0 20 14.5 14.5 0 0 0 0-20"/><path d="M2 12h20"/>',
    "map_pin": '<path d="M20 10c0 6-8 12-8 12s-8-6-8-12a8 8 0 0 1 16 0Z"/><circle cx="12" cy="10" r="3"/>',
    "calendar": '<rect width="18" height="18" x="3" y="4" rx="2"/><line x1="16" x2="16" y1="2" y2="6"/><line x1="8" x2="8" y1="2" y2="6"/><line x1="3" x2="21" y1="10" y2="10"/>',
    "clock": '<circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/>',
    "sparkles": '<path d="m12 3-1.9 5.8a2 2 0 0 1-1.3 1.3L3 12l5.8 1.9a2 2 0 0 1 1.3 1.3L12 21l1.9-5.8a2 2 0 0 1 1.3-1.3L21 12l-5.8-1.9a2 2 0 0 1-1.3-1.3Z"/>',
    "star": '<polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/>',
    "award": '<circle cx="12" cy="8" r="6"/><path d="M15.477 12.89 17 22l-5-3-5 3 1.523-9.11"/>',
    "arrow_right": '<path d="M5 12h14"/><path d="m12 5 7 7-7 7"/>',
    "building": '<rect width="16" height="20" x="4" y="2" rx="2"/><path d="M9 22v-4h6v4"/><path d="M8 6h.01"/><path d="M16 6h.01"/><path d="M12 6h.01"/><path d="M12 10h.01"/><path d="M12 14h.01"/><path d="M16 10h.01"/><path d="M16 14h.01"/><path d="M8 10h.01"/><path d="M8 14h.01"/>',
}


def parse_hex_rgb(hex_str: str | None) -> tuple[int, int, int] | None:
    if not hex_str:
        return None
    s = str(hex_str).strip().lstrip("#")
    if len(s) == 3:
        s = "".join(ch * 2 for ch in s)
    if len(s) != 6 or not re.fullmatch(r"[0-9a-fA-F]{6}", s):
        return None
    return int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)


def parse_cmyk(val: Any) -> tuple[int, int, int, int] | None:
    if isinstance(val, (list, tuple)) and len(val) == 4:
        try:
            return tuple(max(0, min(100, int(round(float(x))))) for x in val)  # type: ignore[return-value]
        except (TypeError, ValueError):
            return None
    return None


def resolve_page_size_mm(page_cfg: dict[str, Any] | None) -> tuple[float, float, float]:
    """Resolve (width_mm, height_mm, bleed_mm) from preset or explicit dimensions."""
    cfg = page_cfg if isinstance(page_cfg, dict) else {}
    preset = str(cfg.get("preset") or "").strip().lower().replace("-", "_").replace(" ", "_")
    base_w, base_h = PAGE_PRESETS_MM.get(preset, (210.0, 297.0))
    w = float(cfg.get("width_mm") or base_w)
    h = float(cfg.get("height_mm") or base_h)
    bleed = float(cfg.get("bleed_mm") or 0.0)
    w = max(10.0, min(10000.0, w))
    h = max(10.0, min(10000.0, h))
    bleed = max(0.0, min(50.0, bleed))
    return w, h, bleed


def top_left_to_corel_bottom(page_h_mm: float, y_top_mm: float, elem_h_mm: float = 0.0) -> float:
    """Convert intuitive top-left Y (mm, like SVG/Figma) into CorelDRAW bottom-left Y (mm)."""
    return round(page_h_mm - y_top_mm - elem_h_mm, 4)


def sanitize_filename(name: str, default: str = "corel_design") -> str:
    clean = re.sub(r"[^a-zA-Z0-9_\-]+", "_", (name or "").strip()).strip("_")
    return clean[:64] if clean else default


_UTM_UNSAFE_PUNCT_MAP = str.maketrans(
    {
        "\u00b7": "|",
        "\u2022": "|",
        "\u2013": "-",
        "\u2014": "-",
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u2026": "...",
    }
)


def sanitize_text_for_font(text: str, font_name: str) -> str:
    """Replace punctuation codepoints that Vietnamese UTM fonts map to VNI warning glyphs."""
    if not text:
        return text
    if (font_name or "").strip().upper().startswith("UTM"):
        return text.translate(_UTM_UNSAFE_PUNCT_MAP)
    return text


def build_icon_svg(icon_name: str, *, color_hex: str = "#E2B857", stroke_width: float = 1.9) -> str | None:
    key = (icon_name or "").strip().lower().replace("-", "_")
    inner = STUDIO_ICON_PATHS.get(key)
    if not inner:
        return None
    col = color_hex if parse_hex_rgb(color_hex) else "#E2B857"
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" '
        f'fill="none" stroke="{col}" stroke-width="{stroke_width}" '
        f'stroke-linecap="round" stroke-linejoin="round">{inner}</svg>'
    )


def build_qr_svg(data: str, *, fill_hex: str = "#0B1324", bg_hex: str | None = "#FFFFFF") -> str:
    """Generate a crisp pure-vector SVG QR code using the installed `qrcode` package."""
    import qrcode  # type: ignore[import-untyped]

    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=2,
    )
    qr.add_data(data)
    qr.make(fit=True)
    matrix = qr.get_matrix()
    n = len(matrix)
    fg = fill_hex if parse_hex_rgb(fill_hex) else "#0B1324"
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{n * 10}" height="{n * 10}" viewBox="0 0 {n} {n}">'
    ]
    if bg_hex and parse_hex_rgb(bg_hex):
        parts.append(f'<rect x="0" y="0" width="{n}" height="{n}" fill="{bg_hex}"/>')
    rects: list[str] = []
    for r, row in enumerate(matrix):
        for c, cell in enumerate(row):
            if cell:
                rects.append(f'<rect x="{c}" y="{r}" width="1.05" height="1.05" fill="{fg}"/>')
    parts.extend(rects)
    parts.append("</svg>")
    return "".join(parts)


def find_local_headless_browser() -> str | None:
    """Locate Chrome / Edge / Chromium binary across macOS, Windows, and Linux."""
    candidates: list[str] = []
    if os.name == "nt":
        candidates = [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        ]
    elif os.uname().sysname == "Darwin":
        candidates = [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
            "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        ]
    else:
        candidates = ["/usr/bin/google-chrome", "/usr/bin/chromium", "/usr/bin/chromium-browser"]
    for c in candidates:
        if Path(c).is_file():
            return c
    return None


def render_html_to_image_bytes(
    html: str,
    *,
    width_mm: float,
    height_mm: float,
    dpi: int = 300,
    timeout: float = 25.0,
) -> bytes:
    """Render exact-dimension HTML/CSS studio layout via headless Chrome to crisp 300 DPI PNG bytes."""
    browser = find_local_headless_browser()
    if not browser:
        raise RuntimeError("Không tìm thấy trình duyệt Chrome/Edge headless để render HTML.")
    px_w = max(320, min(4800, int(round(width_mm / 25.4 * dpi))))
    px_h = max(240, min(6400, int(round(height_mm / 25.4 * dpi))))
    # Use scale factor 2 for crisp font hinting & shadows while matching target print pixels
    scale = 2 if max(px_w, px_h) <= 2600 else 1
    win_w = max(160, int(round(px_w / scale)))
    win_h = max(120, int(round(px_h / scale)))

    with tempfile.TemporaryDirectory(prefix="hq_corel_html_") as td:
        tdir = Path(td)
        html_path = tdir / "design.html"
        png_path = tdir / "design.png"
        prof_dir = tdir / "profile"
        html_path.write_text(html, encoding="utf-8")
        cmd = [
            browser,
            "--headless=new",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            "--hide-scrollbars",
            f"--user-data-dir={prof_dir}",
            f"--force-device-scale-factor={scale}",
            f"--window-size={win_w},{win_h}",
            f"--screenshot={png_path}",
            html_path.as_uri(),
        ]
        subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
        if not png_path.is_file() or png_path.stat().st_size < 1000:
            raise RuntimeError("Chrome headless không xuất được ảnh thiết kế HTML.")
        return png_path.read_bytes()


class CorelDrawEngine:
    """Triple-Engine CorelDRAW Studio with Hub Relay auto-routing & unified MCP server."""

    def __init__(
        self,
        *,
        state_dir: Path,
        gateway_port: int = 8765,
        api_token: str = "",
        relay_machines_provider: Callable[[], list[dict[str, Any]]] | None = None,
        freefall_bridge: Any | None = None,
    ) -> None:
        self._state_dir = Path(state_dir)
        self._output_dir = self._state_dir / "corel_designs"
        self._output_dir.mkdir(parents=True, exist_ok=True)
        self._gateway_port = int(gateway_port)
        self._api_token = api_token
        self._relay_machines_provider = relay_machines_provider
        self._freefall = freefall_bridge
        self._vector_engine: Any | None = None

    def set_vector_engine(self, vector_engine: Any) -> None:
        self._vector_engine = vector_engine

    @property
    def output_dir(self) -> Path:
        self._output_dir.mkdir(parents=True, exist_ok=True)
        return self._output_dir

    def _is_windows(self) -> bool:
        return os.name == "nt"

    def _find_online_windows_machine(self, preferred: str | None = None) -> str | None:
        pref = (preferred or "").strip()
        if pref and pref.lower() not in ("local", "hub", "auto", "windows"):
            return pref
        machines: list[dict[str, Any]] = []
        if self._relay_machines_provider is not None:
            try:
                machines = self._relay_machines_provider() or []
            except Exception:
                machines = []
        for m in machines:
            if not m.get("online"):
                continue
            os_name = str(m.get("os") or m.get("platform") or "").lower()
            if "win" in os_name:
                mid = str(m.get("machine_id") or m.get("id") or "").strip()
                if mid:
                    return mid
        return None

    def _should_proxy_remote(self, machine_id: str | None) -> tuple[bool, str | None]:
        req_m = (machine_id or "").strip()
        if req_m and req_m.lower() not in ("local", "hub", "auto"):
            if req_m.lower() == "windows":
                if self._is_windows():
                    return False, None
                return True, self._find_online_windows_machine(None)
            return True, req_m
        if not self._is_windows():
            return True, self._find_online_windows_machine(None)
        return False, None

    def _proxy_to_spoke(
        self,
        *,
        machine_id: str,
        method: str,
        subpath: str,
        payload: dict[str, Any] | None = None,
        timeout: float = 120.0,
    ) -> dict[str, Any]:
        url = f"http://127.0.0.1:{self._gateway_port}/relay/m/{urllib.parse.quote(machine_id)}/{subpath.lstrip('/')}"
        headers: dict[str, str] = {}
        if self._api_token:
            headers["Authorization"] = f"Bearer {self._api_token}"
        body = dict(payload or {})
        body["machine"] = "local"
        try:
            with httpx.Client(timeout=timeout) as client:
                if method.upper() == "GET":
                    resp = client.get(url, headers=headers)
                else:
                    resp = client.post(url, headers=headers, json=body)
            if resp.status_code == 404:
                return {
                    "ok": False,
                    "error": (
                        f"Máy Windows '{machine_id}' chưa cập nhật Gateway v2.33.0+ (thiếu API /{subpath})."
                    ),
                    "machine": machine_id,
                }
            data = resp.json() if resp.content else {}
            if isinstance(data, dict):
                data.setdefault("routed_machine", machine_id)
                if resp.status_code >= 400 and "ok" not in data:
                    data["ok"] = False
                    data.setdefault("error", str(data.get("detail") or f"HTTP {resp.status_code}"))
                return data
            return {"ok": resp.is_success, "routed_machine": machine_id, "data": data}
        except Exception as exc:
            return {
                "ok": False,
                "routed_machine": machine_id,
                "error": f"Không thể định tuyến CorelDRAW tới máy '{machine_id}': {type(exc).__name__}: {exc}",
            }

    # ------------------------------------------------------------------
    # Windows COM helpers (only executed when os.name == 'nt')
    # ------------------------------------------------------------------

    def _connect_corel_com(self) -> tuple[Any, str]:
        import win32com.client  # type: ignore[import-untyped]

        last_err: Exception | None = None
        for prog_id in (
            "CorelDRAW.Application",
            "CorelDRAW.Application.25",
            "CorelDRAW.Application.24",
            "CorelDRAW.Application.23",
            "CorelDRAW.Application.22",
        ):
            try:
                app = win32com.client.Dispatch(prog_id)
                try:
                    app.Visible = True
                except Exception:
                    pass
                return app, prog_id
            except Exception as exc:
                last_err = exc
        raise RuntimeError(f"Không thể kết nối CorelDRAW COM Automation: {last_err}")

    def _make_color(self, app: Any, *, cmyk: Any = None, hex_str: str | None = None) -> Any | None:
        cmyk_t = parse_cmyk(cmyk)
        if cmyk_t is not None:
            return app.CreateCMYKColor(*cmyk_t)
        rgb_t = parse_hex_rgb(hex_str)
        if rgb_t is not None:
            return app.CreateRGBColor(*rgb_t)
        return None

    def _apply_fill_and_stroke(
        self,
        app: Any,
        shape: Any,
        *,
        fill_cmyk: Any = None,
        fill_hex: str | None = None,
        fill_gradient: dict[str, Any] | None = None,
        stroke_cmyk: Any = None,
        stroke_hex: str | None = None,
        stroke_mm: float | None = None,
        opacity: float | None = None,
    ) -> None:
        applied_fill = False
        if isinstance(fill_gradient, dict):
            c1 = self._make_color(
                app,
                cmyk=fill_gradient.get("start_cmyk"),
                hex_str=fill_gradient.get("start_hex"),
            )
            c2 = self._make_color(
                app,
                cmyk=fill_gradient.get("end_cmyk"),
                hex_str=fill_gradient.get("end_hex"),
            )
            if c1 is not None and c2 is not None:
                gtype = CDR_FOUNTAIN_RADIAL if str(fill_gradient.get("type") or "").lower() == "radial" else CDR_FOUNTAIN_LINEAR
                angle = float(fill_gradient.get("angle", 45.0))
                try:
                    shape.Fill.ApplyFountainFill(c1, c2, gtype, angle)
                    applied_fill = True
                except Exception:
                    try:
                        shape.Fill.ApplyUniformFill(c1)
                        applied_fill = True
                    except Exception:
                        pass

        if not applied_fill:
            fill_color = self._make_color(app, cmyk=fill_cmyk, hex_str=fill_hex)
            if fill_color is not None:
                shape.Fill.ApplyUniformFill(fill_color)
            else:
                try:
                    shape.Fill.ApplyNoFill()
                except Exception:
                    pass

        stroke_color = self._make_color(app, cmyk=stroke_cmyk, hex_str=stroke_hex)
        if stroke_color is not None and (stroke_mm is None or float(stroke_mm) > 0):
            w_mm = float(stroke_mm if stroke_mm is not None else 0.35)
            try:
                shape.Outline.SetProperties(w_mm, Color=stroke_color)
            except Exception:
                try:
                    shape.Outline.Width = w_mm
                    shape.Outline.Color.CopyAssign(stroke_color)
                except Exception:
                    pass
        else:
            try:
                shape.Outline.SetNoOutline()
            except Exception:
                pass

        if opacity is not None:
            try:
                op = max(0, min(100, int(round(float(opacity)))))
                if op < 100:
                    shape.Transparency.ApplyUniformTransparency(100 - op)
            except Exception:
                pass

    def _decode_image_to_file(self, *, b64_data: str | None = None, file_path: str | None = None, stem: str = "art") -> Path | None:
        if file_path and Path(file_path).is_file():
            return Path(file_path)
        if not b64_data:
            return None
        raw_b64 = str(b64_data).strip()
        ext = "png"
        if raw_b64.startswith("data:"):
            hdr, _, payload = raw_b64.partition(",")
            if "jpeg" in hdr or "jpg" in hdr:
                ext = "jpg"
            elif "webp" in hdr:
                ext = "webp"
            raw_b64 = payload
        raw_bytes = base64.b64decode(raw_b64)
        if raw_bytes[:3] == b"\xff\xd8\xff":
            ext = "jpg"
        elif raw_bytes[:4] == b"\x89PNG":
            ext = "png"
        out_path = self.output_dir / f"_{sanitize_filename(stem, 'art')}_{int(time.time() * 1000)}.{ext}"
        out_path.write_bytes(raw_bytes)
        return out_path

    def _import_file(self, app: Any, layer: Any, file_path: Path) -> None:
        """Import JPG/PNG/SVG/PDF cleanly via CorelDRAW 25 late-bound `ImportEx` + `StructImportOptions`."""
        imp_opt = app.CreateStructImportOptions()
        flt = layer.ImportEx(str(file_path), 0, imp_opt)
        flt.Finish()

    def _import_and_place_image(
        self,
        *,
        app: Any,
        layer: Any,
        img_path: Path,
        x_mm: float,
        y_top_mm: float,
        w_mm: float,
        h_mm: float,
        page_h_mm: float,
        fit: str = "cover",
        powerclip_container: Any | None = None,
        name: str = "Artwork",
    ) -> Any | None:
        before = int(layer.Shapes.Count)
        self._import_file(app, layer, img_path)
        if int(layer.Shapes.Count) <= before:
            return None
        sh = layer.Shapes.Item(1)
        cur_w = max(0.01, float(sh.SizeWidth))
        cur_h = max(0.01, float(sh.SizeHeight))
        scale = max(w_mm / cur_w, h_mm / cur_h) if fit == "cover" else min(w_mm / cur_w, h_mm / cur_h)
        new_w = cur_w * scale
        new_h = cur_h * scale
        sh.SetSize(new_w, new_h)
        cx = x_mm + w_mm / 2.0
        cy = top_left_to_corel_bottom(page_h_mm, y_top_mm, h_mm) + h_mm / 2.0
        sh.CenterX = cx
        sh.CenterY = cy
        sh.Name = name
        if powerclip_container is not None:
            try:
                sh.AddToPowerClip(powerclip_container, 0)
            except Exception:
                pass
        return sh

    # ------------------------------------------------------------------
    # Public Operations (local on Windows OR auto-relayed from Hub)
    # ------------------------------------------------------------------

    def status(self, *, machine: str | None = None) -> dict[str, Any]:
        proxy, target = self._should_proxy_remote(machine)
        if proxy:
            if not target:
                return {
                    "ok": False,
                    "installed": False,
                    "error": "Không tìm thấy máy Windows đang online có cài CorelDRAW trong Hub Relay.",
                }
            return self._proxy_to_spoke(machine_id=target, method="GET", subpath="v1/studio/corel/status", timeout=25.0)

        import winreg  # type: ignore[import-not-found]

        prog_ids: list[str] = []
        for cand in ("CorelDRAW.Application", "CorelDRAW.Application.25", "CorelDRAW.Application.24", "CorelDRAW.Application.23"):
            try:
                with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, cand):
                    prog_ids.append(cand)
            except OSError:
                pass

        exe_paths: list[str] = []
        for base in (Path(r"C:\Program Files\Corel"), Path(r"C:\Program Files (x86)\Corel")):
            if base.is_dir():
                for found in base.rglob("CorelDRW.exe"):
                    exe_paths.append(str(found))

        try:
            import win32com.client  # noqa: F401
            has_win32com = True
        except Exception:
            has_win32com = False

        running = False
        version = ""
        open_docs = 0
        if has_win32com and prog_ids:
            import pythoncom  # type: ignore[import-untyped]
            import win32com.client  # type: ignore[import-untyped]

            pythoncom.CoInitialize()
            try:
                app = win32com.client.GetActiveObject("CorelDRAW.Application")
                running = True
                version = str(getattr(app, "Version", "") or "")
                try:
                    open_docs = int(app.Documents.Count)
                except Exception:
                    open_docs = 0
            except Exception:
                running = False
            finally:
                pythoncom.CoUninitialize()

        return {
            "ok": bool(prog_ids and has_win32com),
            "installed": bool(prog_ids or exe_paths),
            "has_win32com": has_win32com,
            "com_prog_ids": prog_ids,
            "executables": exe_paths,
            "running": running,
            "version": version,
            "open_documents": open_docs,
            "output_dir": str(self.output_dir),
        }

    def list_fonts(self, *, query: str = "", machine: str | None = None) -> dict[str, Any]:
        """List real installed pro & Vietnamese fonts (UTM, Inter, Roboto, Garamond...) on Windows."""
        proxy, target = self._should_proxy_remote(machine)
        if proxy:
            if not target:
                return {"ok": False, "error": "Không tìm thấy máy Windows online để lấy danh sách font."}
            return self._proxy_to_spoke(
                machine_id=target,
                method="POST",
                subpath="v1/studio/corel/fonts",
                payload={"query": query},
                timeout=20.0,
            )

        import winreg  # type: ignore[import-not-found]

        names: set[str] = set()
        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                with winreg.OpenKey(hive, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts") as k:
                    i = 0
                    while True:
                        try:
                            val_name, _, _ = winreg.EnumValue(k, i)
                            clean = re.sub(r"\s*\((TrueType|OpenType|All res)\)\s*$", "", str(val_name), flags=re.I).strip()
                            if clean:
                                names.add(clean)
                            i += 1
                        except OSError:
                            break
            except OSError:
                pass

        all_fonts = sorted(names)
        q = (query or "").strip().lower()
        if q:
            matched = [f for f in all_fonts if q in f.lower()]
        else:
            curated_re = re.compile(
                r"(UTM |Inter|Roboto|Open Sans|Quicksand|Montserrat|Bahnschrift|Garamond|Georgia|Segoe UI|Franklin Gothic)",
                re.I,
            )
            matched = [f for f in all_fonts if curated_re.search(f)]
        return {
            "ok": True,
            "total_installed": len(all_fonts),
            "returned": len(matched[:150]),
            "fonts": matched[:150],
            "recommended_pairings": [
                {"style": "Luxury Dark Gold", "display": "UTM Trajan Pro Bold", "body": "UTM Avo"},
                {"style": "Modern Tech / AI", "display": "UTM Bebas", "body": "Inter"},
                {"style": "Editorial Swiss", "display": "UTM Swiss 721 Black Condensed", "body": "Open Sans"},
                {"style": "Friendly / F&B", "display": "Quicksand", "body": "Roboto"},
                {"style": "Tết / Thư pháp", "display": "UTM ThuPhap Thien An", "body": "UTM Avo"},
            ],
        }

    def inspect_doc(self, *, machine: str | None = None, max_shapes: int = 40) -> dict[str, Any]:
        proxy, target = self._should_proxy_remote(machine)
        if proxy:
            if not target:
                return {"ok": False, "error": "Không có máy Windows online để kiểm tra CorelDRAW."}
            return self._proxy_to_spoke(
                machine_id=target,
                method="POST",
                subpath="v1/studio/corel/inspect",
                payload={"max_shapes": max_shapes},
                timeout=35.0,
            )

        import pythoncom  # type: ignore[import-untyped]

        pythoncom.CoInitialize()
        try:
            app, prog_id = self._connect_corel_com()
            doc = app.ActiveDocument
            if doc is None:
                return {
                    "ok": True,
                    "prog_id": prog_id,
                    "version": str(getattr(app, "Version", "")),
                    "has_active_document": False,
                    "message": "CorelDRAW đang mở nhưng chưa có tài liệu nào.",
                }
            doc.Unit = CDR_MILLIMETER
            page = doc.ActivePage
            page_w = round(float(page.SizeWidth), 2)
            page_h = round(float(page.SizeHeight), 2)
            layers: list[dict[str, Any]] = []
            for idx in range(1, int(page.Layers.Count) + 1):
                lyr = page.Layers.Item(idx)
                layers.append({
                    "name": str(lyr.Name),
                    "visible": bool(lyr.Visible),
                    "editable": bool(lyr.Editable),
                    "shape_count": int(lyr.Shapes.Count),
                })

            shapes_info: list[dict[str, Any]] = []
            all_shapes = page.Shapes
            limit = min(int(all_shapes.Count), max(1, min(100, int(max_shapes))))
            for idx in range(1, limit + 1):
                sh = all_shapes.Item(idx)
                entry: dict[str, Any] = {
                    "index": idx,
                    "name": str(getattr(sh, "Name", "") or ""),
                    "type": int(getattr(sh, "Type", 0) or 0),
                    "x_mm": round(float(sh.PositionX), 2),
                    "y_top_mm": round(page_h - float(sh.TopY), 2),
                    "w_mm": round(float(sh.SizeWidth), 2),
                    "h_mm": round(float(sh.SizeHeight), 2),
                }
                if entry["type"] == 6:
                    try:
                        entry["text"] = str(sh.Text.Story.Text)[:200]
                    except Exception:
                        pass
                shapes_info.append(entry)

            return {
                "ok": True,
                "prog_id": prog_id,
                "version": str(getattr(app, "Version", "")),
                "has_active_document": True,
                "document_name": str(doc.Name),
                "file_path": str(getattr(doc, "FullFileName", "") or ""),
                "page_width_mm": page_w,
                "page_height_mm": page_h,
                "page_count": int(doc.Pages.Count),
                "layers": layers,
                "shapes": shapes_info,
                "total_shapes": int(all_shapes.Count),
            }
        except Exception as exc:
            return {"ok": False, "error": f"Lỗi kiểm tra CorelDRAW: {type(exc).__name__}: {exc}"}
        finally:
            pythoncom.CoUninitialize()

    def create_design(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Build an agency-grade CorelDRAW vector + AI-art PowerClip design from JSON blueprint."""
        machine = payload.get("machine")
        proxy, target = self._should_proxy_remote(str(machine) if machine else None)
        if proxy:
            if not target:
                return {"ok": False, "error": "Không tìm thấy máy Windows online để chạy CorelDRAW."}
            # If caller passed local Mac file paths for background_image_path / element image_path,
            # auto-inline as base64 before proxying over Hub Relay so Windows receives the artwork!
            fwd = json.loads(json.dumps(payload))
            pcfg = fwd.get("page")
            if isinstance(pcfg, dict) and pcfg.get("background_image_path") and not pcfg.get("background_image_base64"):
                bp = Path(str(pcfg["background_image_path"]))
                if bp.is_file():
                    pcfg["background_image_base64"] = base64.b64encode(bp.read_bytes()).decode("ascii")
                    pcfg.pop("background_image_path", None)
            if isinstance(fwd.get("elements"), list):
                for el in fwd["elements"]:
                    if isinstance(el, dict) and el.get("image_path") and not el.get("image_base64"):
                        ep = Path(str(el["image_path"]))
                        if ep.is_file():
                            el["image_base64"] = base64.b64encode(ep.read_bytes()).decode("ascii")
                            el.pop("image_path", None)
            return self._proxy_to_spoke(
                machine_id=target,
                method="POST",
                subpath="v1/studio/corel/create-design",
                payload=fwd,
                timeout=120.0,
            )

        import pythoncom  # type: ignore[import-untyped]

        t0 = time.perf_counter()
        title = str(payload.get("title") or "HQ_Corel_Design").strip()
        page_w, page_h, bleed_mm = resolve_page_size_mm(payload.get("page"))
        elements = payload.get("elements") if isinstance(payload.get("elements"), list) else []
        page_cfg = payload.get("page") if isinstance(payload.get("page"), dict) else {}
        export_formats = payload.get("export_formats")
        if not isinstance(export_formats, list):
            export_formats = ["cdr", "png", "pdf"]

        pythoncom.CoInitialize()
        try:
            app, prog_id = self._connect_corel_com()
            doc = app.CreateDocument()
            doc.Unit = CDR_MILLIMETER
            doc.Name = title
            page = doc.ActivePage
            page.SetSize(page_w, page_h)
            layer = doc.ActiveLayer

            created_count = 0
            warnings: list[str] = []

            try:
                app.Optimization = True
                app.EventsEnabled = False
            except Exception:
                pass

            try:
                # 1. Full-bleed background frame (solid, gradient, OR PowerClipped AI studio artwork!)
                bg_hex = page_cfg.get("background_hex")
                bg_cmyk = page_cfg.get("background_cmyk")
                bg_grad = page_cfg.get("background_gradient")
                bg_img_path = self._decode_image_to_file(
                    b64_data=page_cfg.get("background_image_base64"),
                    file_path=page_cfg.get("background_image_path"),
                    stem=f"{title}_bg",
                )
                if bg_hex or bg_cmyk or bg_grad or bg_img_path:
                    bg = layer.CreateRectangle2(
                        -bleed_mm,
                        -bleed_mm,
                        page_w + bleed_mm * 2.0,
                        page_h + bleed_mm * 2.0,
                    )
                    bg.Name = "Background"
                    self._apply_fill_and_stroke(
                        app,
                        bg,
                        fill_cmyk=bg_cmyk,
                        fill_hex=bg_hex or ("#0B1324" if bg_img_path else None),
                        fill_gradient=bg_grad,
                    )
                    created_count += 1
                    if bg_img_path is not None:
                        self._import_and_place_image(
                            app=app,
                            layer=layer,
                            img_path=bg_img_path,
                            x_mm=-bleed_mm,
                            y_top_mm=-bleed_mm,
                            w_mm=page_w + bleed_mm * 2.0,
                            h_mm=page_h + bleed_mm * 2.0,
                            page_h_mm=page_h,
                            fit="cover",
                            powerclip_container=bg,
                            name="BackgroundArtwork",
                        )
                        created_count += 1

                    # Optional translucent scrim overlay to guarantee crisp typography legibility
                    ov_hex = page_cfg.get("overlay_hex")
                    ov_op = page_cfg.get("overlay_opacity")
                    if ov_hex and ov_op is not None:
                        ov = layer.CreateRectangle2(
                            -bleed_mm,
                            -bleed_mm,
                            page_w + bleed_mm * 2.0,
                            page_h + bleed_mm * 2.0,
                        )
                        ov.Name = "BackgroundScrim"
                        self._apply_fill_and_stroke(
                            app,
                            ov,
                            fill_hex=str(ov_hex),
                            opacity=float(ov_op),
                        )
                        created_count += 1

                # 2. Design elements (back to front)
                for idx, el in enumerate(elements):
                    if not isinstance(el, dict):
                        continue
                    etype = str(el.get("type") or "").strip().lower()
                    ename = str(el.get("name") or f"{etype}_{idx + 1}")
                    try:
                        if etype in ("rect", "rectangle", "box", "card"):
                            x = float(el.get("x", 0.0))
                            y_top = float(el.get("y", 0.0))
                            w = max(0.2, float(el.get("w", 20.0)))
                            h = max(0.2, float(el.get("h", 10.0)))
                            r = max(0.0, float(el.get("radius_mm", 0.0)))
                            y_bot = top_left_to_corel_bottom(page_h, y_top, h)
                            sh = layer.CreateRectangle2(x, y_bot, w, h, r, r, r, r)
                            sh.Name = ename
                            self._apply_fill_and_stroke(
                                app,
                                sh,
                                fill_cmyk=el.get("fill_cmyk"),
                                fill_hex=el.get("fill_hex"),
                                fill_gradient=el.get("fill_gradient"),
                                stroke_cmyk=el.get("stroke_cmyk"),
                                stroke_hex=el.get("stroke_hex"),
                                stroke_mm=el.get("stroke_mm"),
                                opacity=el.get("opacity"),
                            )
                            created_count += 1

                        elif etype in ("ellipse", "circle", "oval"):
                            x = float(el.get("x", 0.0))
                            y_top = float(el.get("y", 0.0))
                            w = max(0.2, float(el.get("w", 20.0)))
                            h = max(0.2, float(el.get("h", w)))
                            cx = x + w / 2.0
                            cy = top_left_to_corel_bottom(page_h, y_top, h) + h / 2.0
                            sh = layer.CreateEllipse2(cx, cy, w / 2.0, h / 2.0)
                            sh.Name = ename
                            self._apply_fill_and_stroke(
                                app,
                                sh,
                                fill_cmyk=el.get("fill_cmyk"),
                                fill_hex=el.get("fill_hex"),
                                fill_gradient=el.get("fill_gradient"),
                                stroke_cmyk=el.get("stroke_cmyk"),
                                stroke_hex=el.get("stroke_hex"),
                                stroke_mm=el.get("stroke_mm"),
                                opacity=el.get("opacity"),
                            )
                            created_count += 1

                        elif etype == "line":
                            x1 = float(el.get("x1", 0.0))
                            y1 = top_left_to_corel_bottom(page_h, float(el.get("y1", 0.0)), 0.0)
                            x2 = float(el.get("x2", 20.0))
                            y2 = top_left_to_corel_bottom(page_h, float(el.get("y2", 0.0)), 0.0)
                            sh = layer.CreateLineSegment(x1, y1, x2, y2)
                            sh.Name = ename
                            self._apply_fill_and_stroke(
                                app,
                                sh,
                                stroke_cmyk=el.get("stroke_cmyk"),
                                stroke_hex=el.get("stroke_hex") or "#E2B857",
                                stroke_mm=float(el.get("stroke_mm", 0.35)),
                                opacity=el.get("opacity"),
                            )
                            created_count += 1

                        elif etype == "text":
                            font = str(el.get("font") or "UTM Avo")
                            txt = sanitize_text_for_font(str(el.get("text") or ""), font)
                            if not txt:
                                continue
                            x = float(el.get("x", 5.0))
                            y_top = float(el.get("y", 5.0))
                            size_pt = max(4.0, float(el.get("size_pt", 12.0)))
                            bold = bool(el.get("bold", False))
                            italic = bool(el.get("italic", False))
                            align = str(el.get("align") or "left").strip().lower()
                            max_w = el.get("max_width_mm")
                            max_h = el.get("max_height_mm")

                            if max_w is not None and float(max_w) > 0:
                                box_w = float(max_w)
                                box_h = float(max_h) if max_h else max(10.0, size_pt * 0.85 * (txt.count("\n") + 2))
                                y_bot = top_left_to_corel_bottom(page_h, y_top, box_h)
                                sh = layer.CreateParagraphText(x, y_bot, x + box_w, y_bot + box_h, txt)
                            else:
                                approx_h_mm = size_pt * 0.3528
                                y_base = top_left_to_corel_bottom(page_h, y_top, approx_h_mm)
                                sh = layer.CreateArtisticText(x, y_base, txt)

                            sh.Name = ename
                            story = sh.Text.Story
                            story.Font = font
                            story.Size = size_pt
                            story.Bold = bold
                            story.Italic = italic
                            if el.get("letter_spacing") is not None:
                                try:
                                    story.CharSpacing = float(el["letter_spacing"])
                                except Exception:
                                    pass
                            if el.get("line_spacing") is not None:
                                try:
                                    story.LineSpacing = float(el["line_spacing"])
                                except Exception:
                                    pass
                            if align == "center":
                                story.Alignment = CDR_ALIGN_CENTER
                            elif align == "right":
                                story.Alignment = CDR_ALIGN_RIGHT
                            else:
                                story.Alignment = CDR_ALIGN_LEFT

                            t_color = self._make_color(
                                app,
                                cmyk=el.get("color_cmyk") or el.get("fill_cmyk"),
                                hex_str=el.get("color_hex") or el.get("fill_hex") or "#FFFFFF",
                            )
                            if t_color is not None:
                                sh.Fill.ApplyUniformFill(t_color)
                            try:
                                sh.Outline.SetNoOutline()
                            except Exception:
                                pass
                            if el.get("opacity") is not None:
                                try:
                                    op = max(0, min(100, int(round(float(el["opacity"])))))
                                    if op < 100:
                                        sh.Transparency.ApplyUniformTransparency(100 - op)
                                except Exception:
                                    pass

                            # Exact mathematical centering (0.01mm precision!) when requested
                            align_box = el.get("align_box")
                            if isinstance(align_box, (list, tuple)) and len(align_box) == 4:
                                bx, by_top, bw, bh = [float(v) for v in align_box]
                                sh.CenterX = bx + bw / 2.0
                                sh.CenterY = top_left_to_corel_bottom(page_h, by_top, bh) + bh / 2.0
                            else:
                                if el.get("center_x_mm") is not None:
                                    sh.CenterX = float(el["center_x_mm"])
                                if el.get("center_y_mm") is not None:
                                    sh.CenterY = top_left_to_corel_bottom(page_h, float(el["center_y_mm"]), 0.0)
                            created_count += 1

                        elif etype == "image":
                            img_path = self._decode_image_to_file(
                                b64_data=el.get("image_base64"),
                                file_path=el.get("image_path"),
                                stem=ename,
                            )
                            if img_path is None:
                                warnings.append(f"Thiếu image_base64/image_path cho '{ename}'")
                                continue
                            x = float(el.get("x", 0.0))
                            y_top = float(el.get("y", 0.0))
                            w = max(1.0, float(el.get("w", 30.0)))
                            h = max(1.0, float(el.get("h", 30.0)))
                            radius = max(0.0, float(el.get("radius_mm", 0.0)))
                            clip_container = None
                            if bool(el.get("powerclip", True)):
                                y_bot = top_left_to_corel_bottom(page_h, y_top, h)
                                clip_container = layer.CreateRectangle2(x, y_bot, w, h, radius, radius, radius, radius)
                                clip_container.Name = f"{ename}_Frame"
                                self._apply_fill_and_stroke(
                                    app,
                                    clip_container,
                                    stroke_cmyk=el.get("stroke_cmyk"),
                                    stroke_hex=el.get("stroke_hex"),
                                    stroke_mm=el.get("stroke_mm"),
                                )
                            self._import_and_place_image(
                                app=app,
                                layer=layer,
                                img_path=img_path,
                                x_mm=x,
                                y_top_mm=y_top,
                                w_mm=w,
                                h_mm=h,
                                page_h_mm=page_h,
                                fit=str(el.get("fit") or "cover"),
                                powerclip_container=clip_container,
                                name=ename,
                            )
                            created_count += 1

                        elif etype == "qr":
                            qr_data = str(el.get("data") or "").strip()
                            if not qr_data:
                                continue
                            x = float(el.get("x", 65.0))
                            y_top = float(el.get("y", 30.0))
                            size = max(8.0, float(el.get("size_mm", 18.0)))
                            fg = str(el.get("color_hex") or "#0B1324")
                            bg = str(el.get("bg_hex") or "#FFFFFF")
                            pad = float(el.get("pad_mm", 1.2))
                            radius = float(el.get("radius_mm", 1.5))

                            if bg and parse_hex_rgb(bg):
                                y_bot = top_left_to_corel_bottom(page_h, y_top, size)
                                card = layer.CreateRectangle2(x, y_bot, size, size, radius, radius, radius, radius)
                                card.Name = f"{ename}_Card"
                                self._apply_fill_and_stroke(app, card, fill_hex=bg)
                                created_count += 1

                            qr_svg = build_qr_svg(qr_data, fill_hex=fg, bg_hex=None)
                            tmp_qr = self.output_dir / f"_qr_{int(time.time() * 1000)}_{idx}.svg"
                            tmp_qr.write_text(qr_svg, encoding="utf-8")
                            before_n = int(layer.Shapes.Count)
                            self._import_file(app, layer, tmp_qr)
                            if int(layer.Shapes.Count) > before_n:
                                qr_sh = layer.Shapes.Item(1)
                                inner_sz = max(5.0, size - 2.0 * pad)
                                qr_sh.SetSize(inner_sz, inner_sz)
                                qr_sh.CenterX = x + size / 2.0
                                qr_sh.CenterY = top_left_to_corel_bottom(page_h, y_top, size) + size / 2.0
                                qr_sh.Name = ename
                                created_count += 1

                        elif etype == "icon":
                            icon_name = str(el.get("icon") or "sparkles")
                            icon_svg = build_icon_svg(
                                icon_name,
                                color_hex=str(el.get("color_hex") or "#E2B857"),
                                stroke_width=float(el.get("stroke_width", 1.9)),
                            )
                            if not icon_svg:
                                warnings.append(f"Icon '{icon_name}' chưa hỗ trợ.")
                                continue
                            x = float(el.get("x", 10.0))
                            y_top = float(el.get("y", 10.0))
                            size = max(1.5, float(el.get("size_mm", 3.5)))
                            tmp_ic = self.output_dir / f"_icon_{icon_name}_{int(time.time() * 1000)}_{idx}.svg"
                            tmp_ic.write_text(icon_svg, encoding="utf-8")
                            before_n = int(layer.Shapes.Count)
                            self._import_file(app, layer, tmp_ic)
                            if int(layer.Shapes.Count) > before_n:
                                ic_sh = layer.Shapes.Item(1)
                                ic_sh.SetSize(size, size)
                                ic_sh.CenterX = x + size / 2.0
                                ic_sh.CenterY = top_left_to_corel_bottom(page_h, y_top, size) + size / 2.0
                                ic_sh.Name = ename
                                created_count += 1

                        elif etype == "svg":
                            svg_code = str(el.get("svg") or "").strip()
                            if not svg_code:
                                continue
                            tmp_svg = self.output_dir / f"_inline_{int(time.time() * 1000)}_{idx}.svg"
                            tmp_svg.write_text(svg_code, encoding="utf-8")
                            before_n = int(layer.Shapes.Count)
                            self._import_file(app, layer, tmp_svg)
                            after_n = int(layer.Shapes.Count)
                            if after_n > before_n and el.get("x") is not None and el.get("y") is not None:
                                try:
                                    imported = layer.Shapes.Item(1)
                                    target_w = float(el.get("w") or imported.SizeWidth)
                                    target_h = float(el.get("h") or imported.SizeHeight)
                                    if el.get("w") and el.get("h"):
                                        imported.SetSize(target_w, target_h)
                                    elif el.get("w"):
                                        ratio = target_w / max(0.01, float(imported.SizeWidth))
                                        imported.SetSize(target_w, float(imported.SizeHeight) * ratio)
                                    imported.CenterX = float(el["x"]) + float(imported.SizeWidth) / 2.0
                                    imported.CenterY = (
                                        top_left_to_corel_bottom(page_h, float(el["y"]), float(imported.SizeHeight))
                                        + float(imported.SizeHeight) / 2.0
                                    )
                                    imported.Name = ename
                                except Exception as pos_exc:
                                    warnings.append(f"SVG position adjust skipped ({ename}): {pos_exc}")
                            created_count += max(1, after_n - before_n)
                        else:
                            warnings.append(f"Bỏ qua element #{idx + 1} không hỗ trợ type='{etype}'")
                    except Exception as elem_exc:
                        warnings.append(f"Lỗi element '{ename}': {type(elem_exc).__name__}: {elem_exc}")
            finally:
                try:
                    app.Optimization = False
                    app.EventsEnabled = True
                except Exception:
                    pass

            try:
                app.ActiveWindow.ActiveView.ToFitPage()
                app.Refresh()
            except Exception:
                pass

            exports = self._export_doc_internal(
                app=app,
                doc=doc,
                base_name=sanitize_filename(title, "corel_design"),
                formats=export_formats,
                dpi=int(payload.get("dpi") or 300),
            )
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            return {
                "ok": True,
                "prog_id": prog_id,
                "version": str(getattr(app, "Version", "")),
                "title": title,
                "page_mm": {"width": page_w, "height": page_h, "bleed": bleed_mm},
                "created_elements": created_count,
                "warnings": warnings,
                "exports": exports,
                "elapsed_ms": elapsed_ms,
            }
        except Exception as exc:
            return {"ok": False, "error": f"Lỗi tạo thiết kế CorelDRAW: {type(exc).__name__}: {exc}"}
        finally:
            pythoncom.CoUninitialize()

    def import_html_design(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Render rich HTML/CSS Grid/Flexbox studio layout via Headless Chrome (300 DPI)
        and place it cleanly into CorelDRAW (with optional native CorelDRAW vector/text overlay elements)
        exporting `.cdr` + `.png` + `.pdf`."""
        html = str(payload.get("html") or "").strip()
        if not html:
            return {"ok": False, "error": "Thiếu nội dung 'html' để render."}
        page_cfg = payload.get("page") if isinstance(payload.get("page"), dict) else {}
        page_w, page_h, bleed_mm = resolve_page_size_mm(page_cfg)
        dpi = int(payload.get("dpi") or 300)

        # Render on the caller host (Mac mini Chrome renders in <0.8s!) if available, then feed into create_design!
        try:
            png_bytes = render_html_to_image_bytes(
                html,
                width_mm=page_w + bleed_mm * 2.0,
                height_mm=page_h + bleed_mm * 2.0,
                dpi=dpi,
            )
        except Exception as exc:
            return {"ok": False, "error": f"Lỗi render HTML sang 300 DPI: {type(exc).__name__}: {exc}"}

        design_payload: dict[str, Any] = {
            "title": str(payload.get("title") or "HQ_HTML_Studio_Design"),
            "machine": payload.get("machine"),
            "page": {
                **page_cfg,
                "width_mm": page_w,
                "height_mm": page_h,
                "bleed_mm": bleed_mm,
                "background_image_base64": base64.b64encode(png_bytes).decode("ascii"),
            },
            "elements": payload.get("overlay_elements") if isinstance(payload.get("overlay_elements"), list) else [],
            "export_formats": payload.get("export_formats") or ["cdr", "png", "pdf"],
            "dpi": dpi,
        }
        return self.create_design(design_payload)

    def import_svg(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Import clean SVG code directly into CorelDRAW as 100% editable native vector objects."""
        machine = payload.get("machine")
        proxy, target = self._should_proxy_remote(str(machine) if machine else None)
        if proxy:
            if not target:
                return {"ok": False, "error": "Không tìm thấy máy Windows online để import SVG vào CorelDRAW."}
            return self._proxy_to_spoke(
                machine_id=target,
                method="POST",
                subpath="v1/studio/corel/import-svg",
                payload=payload,
                timeout=120.0,
            )

        svg_code = str(payload.get("svg") or "").strip()
        if not svg_code or "<svg" not in svg_code.lower():
            return {"ok": False, "error": "Thiếu nội dung SVG hợp lệ (cần thẻ <svg>...</svg>)."}

        import pythoncom  # type: ignore[import-untyped]

        t0 = time.perf_counter()
        title = str(payload.get("title") or "HQ_SVG_Vector").strip()
        new_doc = bool(payload.get("new_document", True))
        page_w, page_h, _ = resolve_page_size_mm(payload.get("page"))
        export_formats = payload.get("export_formats")
        if not isinstance(export_formats, list):
            export_formats = ["cdr", "png", "pdf"]

        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        slug = sanitize_filename(title, "svg_import")
        svg_path = self.output_dir / f"{slug}_{stamp}.svg"
        svg_path.write_text(svg_code, encoding="utf-8")

        pythoncom.CoInitialize()
        try:
            app, prog_id = self._connect_corel_com()
            if new_doc or app.ActiveDocument is None:
                doc = app.CreateDocument()
                doc.Unit = CDR_MILLIMETER
                doc.Name = title
                doc.ActivePage.SetSize(page_w, page_h)
            else:
                doc = app.ActiveDocument
                doc.Unit = CDR_MILLIMETER
                page_w = float(doc.ActivePage.SizeWidth)
                page_h = float(doc.ActivePage.SizeHeight)

            layer = doc.ActiveLayer
            before_count = int(layer.Shapes.Count)
            self._import_file(app, layer, svg_path)
            after_count = int(layer.Shapes.Count)

            if bool(payload.get("fit_to_page", True)) and after_count > before_count:
                try:
                    sr = doc.ActiveSelectionRange
                    if sr is not None and int(sr.Count) > 0:
                        margin = float(payload.get("margin_mm", 0.0))
                        avail_w = max(5.0, page_w - 2.0 * margin)
                        avail_h = max(5.0, page_h - 2.0 * margin)
                        cur_w = max(0.1, float(sr.SizeWidth))
                        cur_h = max(0.1, float(sr.SizeHeight))
                        scale = min(avail_w / cur_w, avail_h / cur_h)
                        sr.SetSize(cur_w * scale, cur_h * scale)
                        sr.CenterX = page_w / 2.0
                        sr.CenterY = page_h / 2.0
                except Exception:
                    pass

            try:
                app.ActiveWindow.ActiveView.ToFitPage()
                app.Refresh()
            except Exception:
                pass

            exports = self._export_doc_internal(
                app=app,
                doc=doc,
                base_name=f"{slug}_{stamp}",
                formats=export_formats,
                dpi=int(payload.get("dpi") or 240),
            )
            return {
                "ok": True,
                "prog_id": prog_id,
                "svg_path": str(svg_path),
                "imported_shapes": max(1, after_count - before_count),
                "page_mm": {"width": round(page_w, 2), "height": round(page_h, 2)},
                "exports": exports,
                "elapsed_ms": int((time.perf_counter() - t0) * 1000),
            }
        except Exception as exc:
            return {"ok": False, "error": f"Lỗi import SVG vào CorelDRAW: {type(exc).__name__}: {exc}"}
        finally:
            pythoncom.CoUninitialize()

    def export_active(self, payload: dict[str, Any]) -> dict[str, Any]:
        machine = payload.get("machine")
        proxy, target = self._should_proxy_remote(str(machine) if machine else None)
        if proxy:
            if not target:
                return {"ok": False, "error": "Không tìm thấy máy Windows online để xuất file CorelDRAW."}
            return self._proxy_to_spoke(
                machine_id=target,
                method="POST",
                subpath="v1/studio/corel/export",
                payload=payload,
                timeout=90.0,
            )

        import pythoncom  # type: ignore[import-untyped]

        formats = payload.get("formats")
        if not isinstance(formats, list) or not formats:
            formats = ["cdr", "png", "pdf"]
        base_name = sanitize_filename(str(payload.get("name") or ""), "corel_export")
        dpi = int(payload.get("dpi") or 300)

        pythoncom.CoInitialize()
        try:
            app, _ = self._connect_corel_com()
            doc = app.ActiveDocument
            if doc is None:
                return {"ok": False, "error": "CorelDRAW chưa có tài liệu nào đang mở để xuất."}
            exports = self._export_doc_internal(app=app, doc=doc, base_name=base_name, formats=formats, dpi=dpi)
            return {"ok": True, "document_name": str(doc.Name), "exports": exports}
        except Exception as exc:
            return {"ok": False, "error": f"Lỗi xuất file CorelDRAW: {type(exc).__name__}: {exc}"}
        finally:
            pythoncom.CoUninitialize()

    def _export_doc_internal(
        self,
        *,
        app: Any,
        doc: Any,
        base_name: str,
        formats: list[Any],
        dpi: int = 300,
    ) -> dict[str, Any]:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        stem = base_name if re.search(r"_\d{8}_\d{6}$", base_name) else f"{base_name}_{stamp}"
        out: dict[str, Any] = {}
        norm_fmts = {str(f).strip().lower().lstrip(".") for f in formats}

        if "cdr" in norm_fmts:
            cdr_path = self.output_dir / f"{stem}.cdr"
            try:
                save_opt = app.CreateStructSaveAsOptions()
                save_opt.Overwrite = True
                doc.SaveAs(str(cdr_path), save_opt)
                out["cdr"] = {
                    "path": str(cdr_path),
                    "size_bytes": cdr_path.stat().st_size if cdr_path.is_file() else 0,
                }
            except Exception as exc:
                out["cdr"] = {"error": f"{type(exc).__name__}: {exc}"}

        if "png" in norm_fmts:
            png_path = self.output_dir / f"{stem}.png"
            try:
                exp_opt = app.CreateStructExportOptions()
                exp_opt.AntiAliasingType = 1
                exp_opt.ImageType = CDR_RGB_COLOR_IMAGE
                exp_opt.ResolutionX = dpi
                exp_opt.ResolutionY = dpi
                exp_opt.Overwrite = True
                pal_opt = app.CreateStructPaletteOptions()
                flt = doc.ExportEx(
                    str(png_path),
                    CDR_PNG,
                    CDR_CURRENT_PAGE,
                    exp_opt,
                    pal_opt,
                )
                flt.Finish()
                out["png"] = {
                    "path": str(png_path),
                    "size_bytes": png_path.stat().st_size if png_path.is_file() else 0,
                }
            except Exception as exc:
                out["png"] = {"error": f"{type(exc).__name__}: {exc}"}

        if "pdf" in norm_fmts:
            pdf_path = self.output_dir / f"{stem}.pdf"
            try:
                doc.PublishToPDF(str(pdf_path))
                out["pdf"] = {
                    "path": str(pdf_path),
                    "size_bytes": pdf_path.stat().st_size if pdf_path.is_file() else 0,
                }
            except Exception as exc:
                out["pdf"] = {"error": f"{type(exc).__name__}: {exc}"}

        return out

    def _focus_corel_if_running(self) -> str:
        """Non-blocking helper (run in worker thread) to focus an already-running CorelDRAW window."""
        if not self._is_windows():
            return ""
        import pythoncom  # type: ignore[import-untyped]
        import win32com.client  # type: ignore[import-untyped]

        pythoncom.CoInitialize()
        try:
            app = None
            for pid in ("CorelDRAW.Application", "CorelDRAW.Application.25", "CorelDRAW.Application.24"):
                try:
                    app = win32com.client.GetActiveObject(pid)
                    break
                except Exception:
                    continue
            if app is None:
                return "CorelDRAW not running"
            app.Visible = True
            try:
                app.AppWindow.Activate()
            except Exception:
                pass
            try:
                if app.ActiveWindow is not None:
                    app.ActiveWindow.ActiveView.ToFitPage()
            except Exception:
                pass
            return "CorelDRAW focused"
        except Exception as exc:
            return f"focus_warning: {exc}"
        finally:
            pythoncom.CoUninitialize()

    async def freefall_control(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Bring CorelDRAW to front and invoke Freefall visual observation / GUI automation."""
        import asyncio

        machine = payload.get("machine")
        proxy, target = self._should_proxy_remote(str(machine) if machine else None)
        if proxy:
            if not target:
                return {"ok": False, "error": "Không tìm thấy máy Windows online để chạy Freefall trên CorelDRAW."}
            return await asyncio.to_thread(
                self._proxy_to_spoke,
                machine_id=target,
                method="POST",
                subpath="v1/studio/corel/freefall-control",
                payload=payload,
                timeout=120.0,
            )

        focus_note = ""
        if self._is_windows() and payload.get("focus_corel", True):
            try:
                focus_note = await asyncio.wait_for(asyncio.to_thread(self._focus_corel_if_running), timeout=6.0)
            except asyncio.TimeoutError:
                focus_note = "focus_timeout_6s"

        op = str(payload.get("op") or "observe").strip().lower()
        try:
            if op == "observe":
                ff_err = ""
                if self._freefall is not None:
                    try:
                        res = await self._freefall.observe()
                        return {"ok": True, "op": "observe", "provider": "freefall", "focus": focus_note, "result": res}
                    except Exception as exc:
                        ff_err = f"{type(exc).__name__}: {exc}"
                try:
                    from PIL import ImageGrab  # type: ignore[import-untyped]

                    shot_path = self.output_dir / f"corel_screen_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
                    img = ImageGrab.grab()
                    img.save(str(shot_path), format="PNG")
                    return {
                        "ok": True,
                        "op": "observe",
                        "provider": "pil_screen_fallback",
                        "focus": focus_note,
                        "screenshot_path": str(shot_path),
                        "size_px": [img.width, img.height],
                        "size_bytes": shot_path.stat().st_size,
                        "freefall_note": ff_err or "Freefall idle",
                    }
                except Exception as grab_exc:
                    return {
                        "ok": False,
                        "op": "observe",
                        "focus": focus_note,
                        "error": f"Freefall ({ff_err}) & ScreenGrab ({type(grab_exc).__name__}: {grab_exc}) đều thất bại.",
                    }
            if self._freefall is None:
                return {"ok": False, "focus": focus_note, "error": "Freefall bridge chưa sẵn sàng trên Gateway này."}
            if op == "run_task":
                text = str(payload.get("text") or "").strip()
                if not text:
                    return {"ok": False, "error": "Thiếu 'text' cho corel_freefall_control(op='run_task')."}
                mode = str(payload.get("mode") or "guide").strip().lower()
                res = await self._freefall.run_task(
                    text=f"[CorelDRAW] {text}",
                    mode=mode,
                    replace_active=True,
                    engine="freefall",
                )
                return {"ok": True, "op": "run_task", "mode": mode, "focus": focus_note, "result": res}
            if op == "stop":
                res = await self._freefall.stop()
                return {"ok": True, "op": "stop", "result": res}
            return {"ok": False, "error": f"op '{op}' không hợp lệ (dùng: observe, run_task, stop)."}
        except Exception as exc:
            return {"ok": False, "op": op, "focus": focus_note, "error": f"Lỗi Freefall trên CorelDRAW: {type(exc).__name__}: {exc}"}

    # ------------------------------------------------------------------
    # Unified MCP JSON-RPC 2.0 Handler (`/v1/mcp/corel`)
    # ------------------------------------------------------------------

    def list_mcp_tools(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "corel_status",
                "description": "Kiểm tra trạng thái CorelDRAW 2024 COM Automation & máy Windows online.",
                "inputSchema": {"type": "object", "properties": {"machine": {"type": "string"}}},
            },
            {
                "name": "corel_list_fonts",
                "description": "Liệt kê các font Việt hóa / thiết kế chuyên nghiệp đang cài trên Windows (UTM Avo, UTM Bebas, UTM Trajan Pro Bold, Inter, Quicksand...) kèm gợi ý ghép cặp font chuẩn Agency.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Từ khóa lọc font (vd: 'UTM', 'Inter', 'Trajan', 'ThuPhap')."},
                        "machine": {"type": "string"},
                    },
                },
            },
            {
                "name": "corel_inspect",
                "description": "Đọc thông tin tài liệu CorelDRAW đang mở (kích thước mm, layers, tọa độ & chữ của từng shape).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "machine": {"type": "string"},
                        "max_shapes": {"type": "integer", "default": 40},
                    },
                },
            },
            {
                "name": "corel_create_design",
                "description": (
                    "Thiết kế chuẩn Agency trực tiếp trong CorelDRAW 2024: hỗ trợ nền ảnh AI PowerClip (background_image_path/base64), "
                    "overlay scrim, Gradient FountainFill, Glassmorphism opacity, hình khối/ellipse/line, chữ Việt hóa có CharSpacing & "
                    "căn tâm tuyệt đối (align_box / center_x_mm / center_y_mm), Vector QR Code (type='qr'), Vector Icons (type='icon'), "
                    "inline SVG, và xuất .cdr + .png 300 DPI + .pdf in ấn."
                ),
                "inputSchema": {
                    "type": "object",
                    "required": ["title", "elements"],
                    "properties": {
                        "title": {"type": "string"},
                        "machine": {"type": "string"},
                        "page": {"type": "object"},
                        "elements": {"type": "array", "items": {"type": "object"}},
                        "export_formats": {"type": "array", "items": {"type": "string"}, "default": ["cdr", "png", "pdf"]},
                        "dpi": {"type": "integer", "default": 300},
                    },
                },
            },
            {
                "name": "corel_import_html",
                "description": (
                    "Đường ống HTML/CSS Studio -> 300 DPI -> CorelDRAW: render bố cục HTML/CSS Grid/Flexbox phức tạp (Poster, Menu, Brochure, Standee) "
                    "bằng Headless Chrome rồi nhập PowerClip vào CorelDRAW kèm lớp text/vector overlay chỉnh sửa được và xuất .cdr/.png/.pdf."
                ),
                "inputSchema": {
                    "type": "object",
                    "required": ["html"],
                    "properties": {
                        "title": {"type": "string"},
                        "html": {"type": "string"},
                        "page": {"type": "object"},
                        "overlay_elements": {"type": "array", "items": {"type": "object"}},
                        "export_formats": {"type": "array", "items": {"type": "string"}, "default": ["cdr", "png", "pdf"]},
                        "dpi": {"type": "integer", "default": 300},
                        "machine": {"type": "string"},
                    },
                },
            },
            {
                "name": "corel_import_svg",
                "description": "Nhập mã SVG thiết kế vector chuẩn studio trực tiếp vào CorelDRAW thành 100% đối tượng vector gốc chỉnh sửa được.",
                "inputSchema": {
                    "type": "object",
                    "required": ["svg"],
                    "properties": {
                        "title": {"type": "string"},
                        "svg": {"type": "string"},
                        "page": {"type": "object"},
                        "new_document": {"type": "boolean", "default": True},
                        "fit_to_page": {"type": "boolean", "default": True},
                        "margin_mm": {"type": "number", "default": 0},
                        "export_formats": {"type": "array", "items": {"type": "string"}, "default": ["cdr", "png", "pdf"]},
                        "machine": {"type": "string"},
                    },
                },
            },
            {
                "name": "corel_export",
                "description": "Lưu và xuất tài liệu CorelDRAW đang mở ra .cdr, .png (300 DPI) và .pdf chuẩn in ấn.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "formats": {"type": "array", "items": {"type": "string"}, "default": ["cdr", "png", "pdf"]},
                        "dpi": {"type": "integer", "default": 300},
                        "machine": {"type": "string"},
                    },
                },
            },
            {
                "name": "corel_freefall_control",
                "description": "Kết hợp Freefall (đôi mắt & điều khiển GUI trực quan) ngay trên cửa sổ CorelDRAW Windows: observe | run_task | stop.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "op": {"type": "string", "enum": ["observe", "run_task", "stop"], "default": "observe"},
                        "text": {"type": "string"},
                        "mode": {"type": "string", "enum": ["dry-run", "guide", "background", "drive"], "default": "guide"},
                        "machine": {"type": "string"},
                    },
                },
            },
            {
                "name": "vector_status",
                "description": "Kiểm tra trạng thái bộ tách Vector thông minh từ ảnh (vtracer Rust Bezier, rembg AI, Vision Grounding, 5 preset: logo/cnc/silhouette/illustration/lineart).",
                "inputSchema": {"type": "object", "properties": {}},
            },
            {
                "name": "vector_detect_objects",
                "description": "Định vị chính xác tọa độ (bounding box) của đúng đối tượng người dùng muốn tách trong ảnh (vd: 'logo con đại bàng góc phải', 'bông hoa sen', 'chữ HQ') và xuất ảnh đánh dấu kiểm chứng.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "image_path": {"type": "string", "description": "Đường dẫn tuyệt đối tới ảnh nguồn trên máy."},
                        "image_base64": {"type": "string", "description": "Ảnh nguồn dạng base64 (thay cho image_path)."},
                        "target": {"type": "string", "description": "Mô tả đối tượng cần tách (để trống để liệt kê tất cả đối tượng nổi bật trong ảnh)."},
                        "pad_ratio": {"type": "number", "default": 0.04},
                        "title": {"type": "string"},
                    },
                },
            },
            {
                "name": "vector_extract_object",
                "description": (
                    "Tách ĐÚNG 1 đối tượng từ ảnh raster thành vector Bezier sạch (.svg tách lớp màu theo mm thực tế + ảnh mask kiểm chứng + tùy chọn đẩy thẳng vào CorelDRAW 2024 thành .cdr/.pdf). "
                    "Hỗ trợ chọn đối tượng bằng mô tả tự nhiên (`target`) hoặc tọa độ `bbox`, 5 preset (`logo`, `cnc`, `silhouette`, `illustration`, `lineart`), và 4 chế độ tách nền (`auto`, `chroma`, `rembg`, `none`)."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "image_path": {"type": "string", "description": "Đường dẫn ảnh nguồn."},
                        "image_base64": {"type": "string"},
                        "target": {"type": "string", "description": "Mô tả chính xác đối tượng cần tách (vd: 'bông hoa sen màu vàng', 'logo góc trên trái', 'con mèo ngồi bên phải')."},
                        "bbox": {"type": "array", "items": {"type": "number"}, "description": "Tọa độ thủ công [x1, y1, x2, y2] (px hoặc 0..1) nếu không dùng Vision detect."},
                        "object_index": {"type": "integer", "default": 0, "description": "Chọn đối tượng thứ mấy nếu Vision trả về nhiều ứng viên."},
                        "preset": {"type": "string", "enum": ["logo", "cnc", "silhouette", "illustration", "lineart"], "default": "logo"},
                        "mask_mode": {"type": "string", "enum": ["auto", "chroma", "rembg", "none"], "default": "auto"},
                        "rembg_model": {"type": "string", "default": "isnet-general-use"},
                        "max_colors": {"type": "integer", "description": "Số màu tối đa cho preset logo/illustration (mặc định 8 cho logo)."},
                        "fg_color_hex": {"type": "string", "description": "Màu vector đơn sắc cho preset cnc/silhouette/lineart (mặc định #111827)."},
                        "target_width_mm": {"type": "number", "default": 100.0, "description": "Chiều rộng vật lý mm của file SVG xuất ra."},
                        "separate_color_layers": {"type": "boolean", "description": "Gom từng màu thành <g id='layer_N_#HEX'> riêng biệt để dễ sửa/in lụa."},
                        "punch_bg_holes": {"type": "boolean", "default": True},
                        "send_to_corel": {"type": "boolean", "default": False, "description": "Tự động đẩy SVG vào CorelDRAW 2024 trên Windows xuất .cdr + .pdf + .png."},
                        "corel_machine": {"type": "string"},
                        "title": {"type": "string"},
                    },
                },
            },
        ]

    async def handle_mcp_rpc_async(self, payload: dict[str, Any]) -> dict[str, Any]:
        req_id = payload.get("id")
        method = str(payload.get("method") or "")
        params = payload.get("params") or {}

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "hq-studio-corel", "version": "2.0.0"},
                },
            }
        if method == "notifications/initialized":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": self.list_mcp_tools()}}
        if method == "tools/call":
            name = str(params.get("name") or "")
            args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            import asyncio

            if name == "corel_status":
                res = await asyncio.to_thread(self.status, machine=args.get("machine"))
            elif name == "corel_list_fonts":
                res = await asyncio.to_thread(
                    self.list_fonts,
                    query=str(args.get("query") or ""),
                    machine=args.get("machine"),
                )
            elif name == "corel_inspect":
                res = await asyncio.to_thread(
                    self.inspect_doc,
                    machine=args.get("machine"),
                    max_shapes=int(args.get("max_shapes") or 40),
                )
            elif name == "corel_create_design":
                res = await asyncio.to_thread(self.create_design, args)
            elif name == "corel_import_html":
                res = await asyncio.to_thread(self.import_html_design, args)
            elif name == "corel_import_svg":
                res = await asyncio.to_thread(self.import_svg, args)
            elif name == "corel_export":
                res = await asyncio.to_thread(self.export_active, args)
            elif name == "corel_freefall_control":
                res = await self.freefall_control(args)
            elif name == "vector_status":
                if self._vector_engine is None:
                    res = {"ok": False, "error": "VectorExtractionEngine chưa được gắn vào Gateway."}
                else:
                    res = await asyncio.to_thread(self._vector_engine.status)
            elif name == "vector_detect_objects":
                if self._vector_engine is None:
                    res = {"ok": False, "error": "VectorExtractionEngine chưa được gắn vào Gateway."}
                else:
                    res = await asyncio.to_thread(self._vector_engine.detect_objects, args)
            elif name == "vector_extract_object":
                if self._vector_engine is None:
                    res = {"ok": False, "error": "VectorExtractionEngine chưa được gắn vào Gateway."}
                else:
                    res = await asyncio.to_thread(self._vector_engine.extract_object_vector, args)
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unknown CorelDRAW tool: {name}"},
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}],
                    "isError": not bool(res.get("ok", True)),
                },
            }
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Unsupported MCP method: {method}"},
        }

    # ------------------------------------------------------------------
    # Auto-sync `hq-studio-corel` HTTP MCP into ALL Agents
    # ------------------------------------------------------------------

    def sync_corel_mcp_to_all_agents(
        self,
        *,
        gateway_port: int | None = None,
        api_token: str | None = None,
        hermes_home: Path | None = None,
        dsh_home: Path | None = None,
        gemini_config_dir: Path | None = None,
    ) -> dict[str, Any]:
        """Idempotently register `hq-studio-corel` (`/v1/mcp/corel`) into HQ Agent,
        Hermes Agent, Antigravity IDE (+ isolated profiles), and DeepSeek Harness."""
        home = Path.home()
        port = int(gateway_port if gateway_port is not None else self._gateway_port)
        token = (api_token if api_token is not None else self._api_token).strip()
        corel_url = f"http://127.0.0.1:{port}/v1/mcp/corel"
        headers: dict[str, str] = {"Authorization": f"Bearer {token}"} if token else {}
        results: dict[str, Any] = {}

        hq_cfg_path = self._state_dir / "hq_agent.json"
        try:
            hq_cfg = json.loads(hq_cfg_path.read_text(encoding="utf-8")) if hq_cfg_path.is_file() else {}
            if not isinstance(hq_cfg, dict):
                hq_cfg = {}
            servers = hq_cfg.get("mcp_servers")
            if not isinstance(servers, list):
                servers = []
            entry = {
                "id": "hq-studio-corel",
                "name": "HQ Studio CorelDRAW + Freefall Agency Engine",
                "transport": "http",
                "command": "",
                "args": [],
                "env": {},
                "url": corel_url,
                "headers": headers,
                "oauth_token_url": "",
                "oauth_client_id": "",
                "oauth_client_secret": "",
                "enabled": True,
            }
            updated = False
            for idx, srv in enumerate(servers):
                if isinstance(srv, dict) and str(srv.get("id") or "") == "hq-studio-corel":
                    servers[idx] = entry
                    updated = True
                    break
            if not updated:
                servers.append(entry)
            hq_cfg["mcp_servers"] = servers
            hq_cfg_path.parent.mkdir(parents=True, exist_ok=True)
            hq_cfg_path.write_text(json.dumps(hq_cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            results["hq"] = {"ok": True, "path": str(hq_cfg_path)}
        except Exception as exc:
            results["hq"] = {"ok": False, "error": str(exc)}

        h_home = Path(hermes_home) if hermes_home else (home / ".hermes")
        h_cfg_path = h_home / "config.yaml"
        try:
            if h_home.is_dir() or h_cfg_path.is_file():
                import yaml  # type: ignore[import-untyped]

                data = yaml.safe_load(h_cfg_path.read_text(encoding="utf-8")) if h_cfg_path.is_file() else {}
                if not isinstance(data, dict):
                    data = {}
                mcp_map = data.get("mcp_servers")
                if not isinstance(mcp_map, dict):
                    mcp_map = {}
                mcp_entry: dict[str, Any] = {"enabled": True, "url": corel_url}
                if headers:
                    mcp_entry["headers"] = dict(headers)
                mcp_map["hq_studio_corel"] = mcp_entry
                data["mcp_servers"] = mcp_map
                h_cfg_path.parent.mkdir(parents=True, exist_ok=True)
                h_cfg_path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
                results["hermes"] = {"ok": True, "path": str(h_cfg_path)}
            else:
                results["hermes"] = {"ok": False, "skipped": "Hermes home not found"}
        except Exception as exc:
            results["hermes"] = {"ok": False, "error": str(exc)}

        gem_root = Path(gemini_config_dir) if gemini_config_dir else (home / ".gemini" / "config")
        agy_targets: list[Path] = [gem_root / "mcp_config.json"]
        for prof_folder in ("antigravity-profiles", "antigravity_profiles"):
            proot = self._state_dir / prof_folder
            if proot.is_dir():
                for child in sorted(proot.iterdir()):
                    if child.is_dir() and (child / "home").is_dir():
                        agy_targets.append(child / "home" / ".gemini" / "config" / "mcp_config.json")
        agy_updated: list[str] = []
        agy_errors: list[str] = []
        for target in agy_targets:
            try:
                if target.is_file():
                    raw_txt = target.read_text(encoding="utf-8-sig").strip()
                    if raw_txt and not raw_txt.startswith("{") and "{" in raw_txt:
                        raw_txt = raw_txt[raw_txt.index("{") :]
                    doc = json.loads(raw_txt) if raw_txt else {}
                    if not isinstance(doc, dict):
                        doc = {}
                else:
                    doc = {"mcpServers": {}}
                srvs = doc.get("mcpServers")
                if not isinstance(srvs, dict):
                    srvs = {}
                srvs["hq-studio-corel"] = {"serverUrl": corel_url, "headers": dict(headers)}
                doc["mcpServers"] = srvs
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                agy_updated.append(str(target))
            except Exception as exc:
                agy_errors.append(f"{target}: {exc}")
        results["antigravity"] = {"ok": bool(agy_updated) and not agy_errors, "updated": agy_updated, "errors": agy_errors}

        d_home = Path(dsh_home) if dsh_home else (home / ".dsh")
        try:
            d_acp = d_home / "profiles" / "acp"
            d_acp.mkdir(parents=True, exist_ok=True)
            d_mcp_file = d_acp / "hq_corel_mcp.json"
            d_mcp_file.write_text(
                json.dumps(
                    {"mcpServers": {"hq-studio-corel": {"url": corel_url, "headers": dict(headers)}}},
                    indent=2,
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            results["harness"] = {"ok": True, "path": str(d_mcp_file)}
        except Exception as exc:
            results["harness"] = {"ok": False, "error": str(exc)}

        return {"ok": True, "url": corel_url, "results": results}
