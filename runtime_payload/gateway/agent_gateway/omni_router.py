from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable

# Additional Office/Omni Vietnamese STT normalization rules
_OMNI_STT_RULES: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (re.compile(r"\b(?:ích\s*xeo|ét\s*xeo|ec\s*seo|execl|exel)\b", re.I), "Excel", "exel -> Excel"),
    (re.compile(r"\b(?:pao\s*boi|pao\s*poi|pao\s*ơ\s*poi|powepoint|power\s*point)\b", re.I), "PowerPoint", "powerpoint -> PowerPoint"),
    (re.compile(r"\b(?:uốt|guốc)\s+(?:văn\s+bản|báo\s+cáo|file)\b", re.I), "Word", "uốt -> Word"),
)

_OFFICE_INTENT_RE = re.compile(
    r"\b(?:excel|xlsx|bảng\s+tính|word|docx|powerpoint|pptx|slide|trình\s+chiếu|thuyết\s+trình|"
    r"tạo\s+báo\s+cáo|viết\s+báo\s+cáo|làm\s+báo\s+cáo|xuất\s+báo\s+cáo|soạn\s+hợp\s+đồng|soạn\s+công\s+văn|soạn\s+văn\s+bản)\b",
    re.I,
)

_BROWSER_SEARCH_RE = re.compile(
    r"^(?:hãy\s+|giúp\s+(?:tôi|mình)\s+|bạn\s+)?"
    r"(?:tìm\s+kiếm|tìm|tra\s+cứu|search)\s+"
    r"(?:trên\s+(?P<site1>google|youtube|tiktok|facebook)\s+)?"
    r"(?P<query>.+?)"
    r"(?:\s+(?:trên|ở)\s+(?P<site2>google|youtube|tiktok|facebook))?[.!?]*$",
    re.I,
)

_BROWSER_WORKFLOW_RE = re.compile(
    r"\b(?:facebook|tiktok|youtube|gmail|google|trình\s+duyệt|website|trang\s+web|https?://)\b",
    re.I,
)


@dataclass
class OmniRouteDecision:
    lane: str  # "fast_path" | "office_report" | "browser_web" | "desktop_gui"
    normalized_text: str
    corrections: list[str] = field(default_factory=list)
    office_formats: list[str] = field(default_factory=list)
    browser_url: str = ""
    reason: str = ""


def normalize_omni_text(text: str) -> tuple[str, list[str]]:
    out = " ".join(str(text or "").strip().split())
    corrections: list[str] = []
    for pat, repl, label in _OMNI_STT_RULES:
        nxt, cnt = pat.subn(repl, out)
        if cnt > 0 and nxt != out:
            out = nxt
            if label not in corrections:
                corrections.append(label)
    return out.strip(), corrections


def detect_requested_office_formats(text: str) -> list[str]:
    low = str(text or "").lower()
    formats: list[str] = []
    if re.search(r"\b(?:excel|xlsx|bảng\s+tính|doanh\s+thu|chi\s+phí|bảng\s+lương|kế\s+hoạch\s+tài\s+chính)\b", low):
        formats.append("xlsx")
    if re.search(r"\b(?:word|docx|hợp\s+đồng|công\s+văn|biên\s+bản|đề\s+xuất|văn\s+bản)\b", low):
        formats.append("docx")
    if re.search(r"\b(?:powerpoint|pptx|slide|trình\s+chiếu|thuyết\s+trình|pitch\s*deck)\b", low):
        formats.append("pptx")
    if not formats and re.search(r"\b(?:tạo|viết|làm|xuất)\s+báo\s+cáo\b", low):
        formats.extend(["docx", "xlsx"])
    return formats


def classify_omni_intent(text: str, *, has_fast_path_match: bool = False) -> OmniRouteDecision:
    norm, corr = normalize_omni_text(text)
    low = norm.lower()

    if has_fast_path_match:
        return OmniRouteDecision(
            lane="fast_path",
            normalized_text=norm,
            corrections=corr,
            reason="Lệnh tức thì 1 bước (OS Fast-Path < 1s)",
        )

    # Office & Report creation lane (Excel / Word / PowerPoint)
    if _OFFICE_INTENT_RE.search(low) and not re.match(r"^(?:mở|đóng|tắt)\s+(?:word|excel|powerpoint)\b", low):
        fmts = detect_requested_office_formats(norm)
        if fmts:
            return OmniRouteDecision(
                lane="office_report",
                normalized_text=norm,
                corrections=corr,
                office_formats=fmts,
                reason=f"Sinh tệp văn phòng chuẩn studio ({', '.join(f.upper() for f in fmts)})",
            )

    # Browser quick search / URL navigation lane
    m_search = _BROWSER_SEARCH_RE.match(norm)
    if m_search:
        site = (m_search.group("site1") or m_search.group("site2") or "google").strip().lower()
        q = m_search.group("query").strip()
        if q:
            enc = urllib.parse.quote_plus(q)
            url_map = {
                "google": f"https://www.google.com/search?q={enc}",
                "youtube": f"https://www.youtube.com/results?search_query={enc}",
                "tiktok": f"https://www.tiktok.com/search?q={enc}",
                "facebook": f"https://www.facebook.com/search/top/?q={enc}",
            }
            return OmniRouteDecision(
                lane="browser_web",
                normalized_text=norm,
                corrections=corr,
                browser_url=url_map.get(site, url_map["google"]),
                reason=f"Tìm kiếm trực tiếp trên {site.title()}",
            )

    m_url = re.search(r"(https?://\S+)", norm)
    if m_url and len(norm.split()) <= 6:
        return OmniRouteDecision(
            lane="browser_web",
            normalized_text=norm,
            corrections=corr,
            browser_url=m_url.group(1).rstrip(".,!?)"),
            reason="Mở URL trực tiếp trên trình duyệt",
        )

    if _BROWSER_WORKFLOW_RE.search(low):
        return OmniRouteDecision(
            lane="browser_web",
            normalized_text=norm,
            corrections=corr,
            reason="Tác vụ trình duyệt / mạng xã hội (Browser + Freefall)",
        )

    return OmniRouteDecision(
        lane="desktop_gui",
        normalized_text=norm,
        corrections=corr,
        reason="Điều khiển trực tiếp phần mềm Desktop (Accessibility + Vision)",
    )


def _slugify_filename(text: str, default: str = "bao_cao") -> str:
    ascii_map = str.maketrans(
        "àáảãạăằắẳẵặâầấẩẫậèéẻẽẹêềếểễệìíỉĩịòóỏõọôồốổỗộơờớởỡợùúủũụưừứửữựỳýỷỹỵđ"
        "ÀÁẢÃẠĂẰẮẲẴẶÂẦẤẨẪẬÈÉẺẼẸÊỀẾỂỄỆÌÍỈĨỊÒÓỎÕỌÔỒỐỔỖỘƠỜỚỞỠỢÙÚỦŨỤƯỪỨỬỮỰỲÝỶỸỴĐ",
        "aaaaaaaaaaaaaaaaaeeeeeeeeeeeiiiiiooooooooooooooooouuuuuuuuuuuyyyyyd"
        "AAAAAAAAAAAAAAAAAEEEEEEEEEEEIIIIIOOOOOOOOOOOOOOOOOUUUUUUUUUUUYYYYYD",
    )
    cleaned = text.translate(ascii_map).lower()
    cleaned = re.sub(r"[^a-z0-9]+", "_", cleaned).strip("_")
    return cleaned[:42] or default


def _default_office_blueprint(prompt: str) -> dict[str, Any]:
    now_str = datetime.now().strftime("%d/%m/%Y")
    title = prompt[:90].strip().capitalize() or "Báo cáo tổng hợp HQ AI Studio"
    return {
        "title": title,
        "subtitle": f"Tạo tự động bởi HQ AI Studio · Ngày {now_str}",
        "executive_summary": (
            f"Tài liệu được khởi tạo tự động theo yêu cầu: \"{prompt}\". "
            "Cấu trúc gồm các chỉ số trọng tâm, bảng số liệu có sẵn công thức tính tổng/trung bình "
            "và các đề xuất hành động cụ thể."
        ),
        "kpis": [
            {"label": "Tiến độ mục tiêu", "value": "94.5%", "delta": "+8.2%"},
            {"label": "Hiệu suất vận hành", "value": "1.28x", "delta": "+14%"},
            {"label": "Chỉ số chất lượng", "value": "98/100", "delta": "+4 điểm"},
            {"label": "Hạng mục hoàn tất", "value": "12 / 14", "delta": "Đúng hạn"},
        ],
        "table": {
            "sheet_name": "Tong_Hop",
            "headers": ["Hạng mục", "Kế hoạch", "Thực hiện", "Tỷ lệ (%)", "Ghi chú"],
            "rows": [
                ["Mảng Kinh doanh & Tăng trưởng", 450, 485, "=IF(B2>0,C2/B2,0)", "Vượt chỉ tiêu"],
                ["Mảng Vận hành & Tự động hóa", 300, 312, "=IF(B3>0,C3/B3,0)", "Tối ưu chi phí"],
                ["Mảng Sản phẩm & Công nghệ", 280, 275, "=IF(B4>0,C4/B4,0)", "Đang hoàn thiện"],
                ["Mảng Chăm sóc Khách hàng", 220, 240, "=IF(B5>0,C5/B5,0)", "Hài lòng cao"],
            ],
            "numeric_cols": [1, 2],
            "percent_cols": [3],
        },
        "sections": [
            {
                "heading": "1. Tổng quan & Bối cảnh",
                "bullets": [
                    f"Phạm vi yêu cầu: {prompt}",
                    "Tổng hợp số liệu trọng yếu theo cấu trúc chuẩn báo cáo điều hành.",
                    "Sẵn sàng chỉnh sửa trực tiếp các con số thực tế trong bảng tính đi kèm.",
                ],
            },
            {
                "heading": "2. Phân tích điểm nổi bật",
                "bullets": [
                    "Nhóm Kinh doanh và Chăm sóc Khách hàng vượt mức kế hoạch đề ra.",
                    "Tự động hóa quy trình giúp rút ngắn thời gian xử lý lặp lại trên hệ thống.",
                ],
            },
            {
                "heading": "3. Kế hoạch hành động tiếp theo",
                "bullets": [
                    "Rà soát số liệu thực tế và cập nhật vào bảng Excel tổng hợp.",
                    "Phân công đầu mối phụ trách cho từng hạng mục ưu tiên trong tuần tới.",
                    "Theo dõi tiến độ định kỳ và tổng kết bằng slide điều hành.",
                ],
            },
        ],
        "slides": [
            {
                "title": "Tổng quan & Chỉ số chính",
                "bullets": [
                    f"Mục tiêu: {prompt}",
                    "Tổng hợp 4 nhóm hạng mục trọng tâm với hiệu suất đạt trên 94%.",
                    "Tất cả số liệu đã được chuẩn hóa đồng bộ để trình bày và chia sẻ ngay.",
                ],
            },
            {
                "title": "So sánh Kế hoạch vs Thực hiện",
                "bullets": [
                    "Kinh doanh & Tăng trưởng: 485 / 450 (+7.8%)",
                    "Vận hành & Tự động hóa: 312 / 300 (+4.0%)",
                    "Chăm sóc Khách hàng: 240 / 220 (+9.1%)",
                ],
            },
            {
                "title": "Trọng tâm & Khuyến nghị",
                "bullets": [
                    "Tập trung nguồn lực hoàn tất 2 hạng mục còn lại đúng tiến độ.",
                    "Nhân rộng quy trình tự động hóa sang các nhóm vận hành khác.",
                    "Đánh giá lại KPI vào cuối kỳ tiếp theo.",
                ],
            },
        ],
    }


def _extract_json_object(raw: str) -> dict[str, Any] | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        parsed = json.loads(text[start : end + 1])
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def _request_llm_office_blueprint(
    prompt: str,
    formats: list[str],
    *,
    base_url: str,
    api_key: str,
    model: str,
    timeout: float = 28.0,
) -> dict[str, Any] | None:
    if not base_url or not model:
        return None
    url = base_url.rstrip("/")
    if not url.endswith("/chat/completions"):
        url = f"{url}/chat/completions"

    system_msg = (
        "Bạn là chuyên gia lập báo cáo điều hành và tài liệu văn phòng cao cấp (Excel, Word, PowerPoint). "
        "Hãy trả về DUY NHẤT 1 JSON object hợp lệ (không thêm giải thích ngoài JSON) bằng tiếng Việt chuyên nghiệp với cấu trúc:\n"
        '{"title":"...","subtitle":"...","executive_summary":"...",'
        '"kpis":[{"label":"...","value":"...","delta":"..."}],'
        '"table":{"sheet_name":"Tong_Hop","headers":["..."],"rows":[["...",100,120,"=IF(B2>0,C2/B2,0)","..."]],"numeric_cols":[1,2],"percent_cols":[3]},'
        '"sections":[{"heading":"...","bullets":["..."]}],'
        '"slides":[{"title":"...","bullets":["..."]}]}\n'
        "Yêu cầu: Nội dung phải sát 100% chủ đề người dùng yêu cầu, số liệu thực tế hợp lý, 4-8 dòng bảng, 3-5 slide rõ ý, không dùng placeholder rỗng."
    )
    user_msg = f"Yêu cầu của người dùng: {prompt}\nĐịnh dạng cần xuất: {', '.join(f.upper() for f in formats)}"
    payload = json.dumps(
        {
            "model": model,
            "temperature": 0.3,
            "max_tokens": 2200,
            "messages": [
                {"role": "system", "content": system_msg},
                {"role": "user", "content": user_msg},
            ],
        },
        ensure_ascii=False,
    ).encode("utf-8")

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "HQ-AI-Studio-Omni/2.31",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8", errors="replace"))
        choices = body.get("choices") or []
        if not choices:
            return None
        content = (choices[0].get("message") or {}).get("content") or ""
        return _extract_json_object(content)
    except Exception:
        return None


def build_excel_report(blueprint: dict[str, Any], out_path: Path) -> Path:
    import openpyxl
    from openpyxl.chart import BarChart, Reference
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    wb = openpyxl.Workbook()
    ws = wb.active
    tbl = blueprint.get("table") if isinstance(blueprint.get("table"), dict) else {}
    raw_sheet = re.sub(r"[\[\]:*?/\\]", "_", str(tbl.get("sheet_name") or "Bao_Cao"))[:28] or "Bao_Cao"
    ws.title = raw_sheet

    navy_fill = PatternFill("solid", fgColor="1E3A5F")
    sub_fill = PatternFill("solid", fgColor="EDF2F7")
    zebra_fill = PatternFill("solid", fgColor="F8FAFC")
    total_fill = PatternFill("solid", fgColor="E2E8F0")
    thin = Side(border_style="thin", color="CBD5E1")
    cell_border = Border(left=thin, right=thin, top=thin, bottom=thin)

    headers = tbl.get("headers") if isinstance(tbl.get("headers"), list) and tbl.get("headers") else ["Hạng mục", "Giá trị 1", "Giá trị 2", "Ghi chú"]
    headers = [str(h) for h in headers]
    n_cols = max(2, len(headers))

    # Title banner
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=n_cols)
    c_title = ws.cell(row=1, column=1, value=str(blueprint.get("title") or "Báo cáo Excel"))
    c_title.font = Font(name="Calibri", size=15, bold=True, color="FFFFFF")
    c_title.fill = navy_fill
    c_title.alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws.row_dimensions[1].height = 30

    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=n_cols)
    c_sub = ws.cell(row=2, column=1, value=str(blueprint.get("subtitle") or ""))
    c_sub.font = Font(name="Calibri", size=10, italic=True, color="475569")
    c_sub.fill = sub_fill
    c_sub.alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws.row_dimensions[2].height = 20

    # Header row (row 4)
    header_row = 4
    ws.row_dimensions[header_row].height = 24
    for col_idx, h in enumerate(headers, start=1):
        cell = ws.cell(row=header_row, column=col_idx, value=h)
        cell.font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="2563EB")
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = cell_border

    raw_rows = tbl.get("rows") if isinstance(tbl.get("rows"), list) else []
    numeric_cols = set(int(x) for x in (tbl.get("numeric_cols") or []) if isinstance(x, int))
    percent_cols = set(int(x) for x in (tbl.get("percent_cols") or []) if isinstance(x, int))

    data_start = header_row + 1
    for r_offset, row_vals in enumerate(raw_rows):
        if not isinstance(row_vals, list):
            continue
        r_idx = data_start + r_offset
        ws.row_dimensions[r_idx].height = 21
        for c_offset in range(n_cols):
            val = row_vals[c_offset] if c_offset < len(row_vals) else ""
            # Shift any formula row refs like B2/C2 if generated assuming row 2 start
            if isinstance(val, str) and val.startswith("="):
                expected_old = str(r_offset + 2)
                val = re.sub(rf"([A-Z]+){expected_old}\b", rf"\g<1>{r_idx}", val)
            cell = ws.cell(row=r_idx, column=c_offset + 1, value=val)
            cell.font = Font(name="Calibri", size=10.5, color="0F172A")
            cell.border = cell_border
            if r_offset % 2 == 1:
                cell.fill = zebra_fill
            if c_offset in percent_cols:
                cell.number_format = "0.0%"
                cell.alignment = Alignment(horizontal="right", vertical="center")
            elif c_offset in numeric_cols or isinstance(val, (int, float)):
                cell.number_format = "#,##0.##"
                cell.alignment = Alignment(horizontal="right", vertical="center")
            else:
                cell.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)

    data_end = data_start + max(0, len(raw_rows) - 1)

    # Total row with real =SUM() formulas
    if raw_rows:
        total_row = data_end + 1
        ws.row_dimensions[total_row].height = 24
        ws.cell(row=total_row, column=1, value="TỔNG CỘNG").font = Font(name="Calibri", size=11, bold=True, color="0F172A")
        for c_offset in range(n_cols):
            c_idx = c_offset + 1
            cell = ws.cell(row=total_row, column=c_idx)
            cell.fill = total_fill
            cell.border = cell_border
            col_let = get_column_letter(c_idx)
            if c_offset in numeric_cols:
                cell.value = f"=SUM({col_let}{data_start}:{col_let}{data_end})"
                cell.font = Font(name="Calibri", size=11, bold=True, color="0F172A")
                cell.number_format = "#,##0.##"
                cell.alignment = Alignment(horizontal="right", vertical="center")
            elif c_offset in percent_cols:
                cell.value = f"=AVERAGE({col_let}{data_start}:{col_let}{data_end})"
                cell.font = Font(name="Calibri", size=11, bold=True, color="0F172A")
                cell.number_format = "0.0%"
                cell.alignment = Alignment(horizontal="right", vertical="center")

        # Add clean BarChart when there are at least 1 numeric column & 2 rows
        if numeric_cols and len(raw_rows) >= 2:
            chart_cols = sorted(c + 1 for c in numeric_cols if c + 1 <= n_cols)
            if chart_cols:
                chart = BarChart()
                chart.type = "col"
                chart.style = 10
                chart.title = str(blueprint.get("title") or "Biểu đồ tổng hợp")[:48]
                chart.y_axis.title = "Giá trị"
                chart.width = 16
                chart.height = 9
                data_ref = Reference(
                    ws,
                    min_col=chart_cols[0],
                    max_col=chart_cols[-1],
                    min_row=header_row,
                    max_row=data_end,
                )
                cats_ref = Reference(ws, min_col=1, min_row=data_start, max_row=data_end)
                chart.add_data(data_ref, titles_from_data=True)
                chart.set_categories(cats_ref)
                ws.add_chart(chart, f"A{total_row + 2}")

    # Auto-fit column widths nicely
    for col_idx in range(1, n_cols + 1):
        col_let = get_column_letter(col_idx)
        max_len = max(
            (len(str(ws.cell(row=r, column=col_idx).value or "")) for r in range(header_row, data_end + 1)),
            default=12,
        )
        ws.column_dimensions[col_let].width = max(14, min(42, max_len + 5))

    # Executive Summary second sheet
    ws2 = wb.create_sheet("Tom_Tat")
    ws2["A1"] = str(blueprint.get("title") or "Tóm tắt điều hành")
    ws2["A1"].font = Font(name="Calibri", size=14, bold=True, color="1E3A5F")
    ws2["A3"] = str(blueprint.get("executive_summary") or "")
    ws2["A3"].alignment = Alignment(wrap_text=True)
    ws2.column_dimensions["A"].width = 86

    out_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(str(out_path))
    return out_path


def build_word_report(blueprint: dict[str, Any], out_path: Path) -> Path:
    from docx import Document
    from docx.enum.table import WD_TABLE_ALIGNMENT
    from docx.shared import Inches, Pt, RGBColor

    doc = Document()
    for section in doc.sections:
        section.top_margin = Inches(0.8)
        section.bottom_margin = Inches(0.8)
        section.left_margin = Inches(0.85)
        section.right_margin = Inches(0.85)

    p_title = doc.add_paragraph()
    r_title = p_title.add_run(str(blueprint.get("title") or "Báo cáo Word"))
    r_title.bold = True
    r_title.font.size = Pt(20)
    r_title.font.color.rgb = RGBColor(0x1E, 0x3A, 0x5F)

    if blueprint.get("subtitle"):
        p_sub = doc.add_paragraph()
        r_sub = p_sub.add_run(str(blueprint["subtitle"]))
        r_sub.italic = True
        r_sub.font.size = Pt(10.5)
        r_sub.font.color.rgb = RGBColor(0x64, 0x74, 0x8B)

    if blueprint.get("executive_summary"):
        doc.add_heading("Tóm tắt điều hành", level=2)
        p_sum = doc.add_paragraph(str(blueprint["executive_summary"]))
        p_sum.paragraph_format.space_after = Pt(10)

    kpis = blueprint.get("kpis") if isinstance(blueprint.get("kpis"), list) else []
    if kpis:
        doc.add_heading("Chỉ số trọng tâm (KPI)", level=2)
        kt = doc.add_table(rows=2, cols=len(kpis))
        kt.alignment = WD_TABLE_ALIGNMENT.CENTER
        kt.style = "Light Grid Accent 1"
        for i, item in enumerate(kpis):
            if not isinstance(item, dict):
                continue
            kt.cell(0, i).text = str(item.get("label") or "")
            val = str(item.get("value") or "")
            delta = str(item.get("delta") or "")
            kt.cell(1, i).text = f"{val}\n({delta})" if delta else val

    tbl = blueprint.get("table") if isinstance(blueprint.get("table"), dict) else {}
    headers = tbl.get("headers") if isinstance(tbl.get("headers"), list) else []
    rows = tbl.get("rows") if isinstance(tbl.get("rows"), list) else []
    if headers and rows:
        doc.add_heading("Bảng dữ liệu chi tiết", level=2)
        wt = doc.add_table(rows=1 + len(rows), cols=len(headers))
        wt.style = "Light Shading Accent 1"
        for c_i, h in enumerate(headers):
            wt.cell(0, c_i).text = str(h)
        for r_i, r_vals in enumerate(rows, start=1):
            if not isinstance(r_vals, list):
                continue
            for c_i in range(len(headers)):
                raw_v = r_vals[c_i] if c_i < len(r_vals) else ""
                if isinstance(raw_v, str) and raw_v.startswith("="):
                    raw_v = "Tự tính (Excel)"
                wt.cell(r_i, c_i).text = str(raw_v)

    sections = blueprint.get("sections") if isinstance(blueprint.get("sections"), list) else []
    for sec in sections:
        if not isinstance(sec, dict):
            continue
        doc.add_heading(str(sec.get("heading") or "Nội dung"), level=2)
        for b in sec.get("bullets") or []:
            doc.add_paragraph(str(b), style="List Bullet")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(out_path))
    return out_path


def build_pptx_report(blueprint: dict[str, Any], out_path: Path) -> Path:
    from pptx import Presentation
    from pptx.dml.color import RGBColor
    from pptx.enum.shapes import MSO_SHAPE
    from pptx.util import Inches, Pt

    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)
    blank = prs.slide_layouts[6]

    bg_dark = RGBColor(0x0F, 0x17, 0x2A)
    card_bg = RGBColor(0x1E, 0x29, 0x3B)
    accent = RGBColor(0x38, 0xBD, 0xF8)
    white = RGBColor(0xF8, 0xFA, 0xFC)
    muted = RGBColor(0x94, 0xA3, 0xB8)

    def _paint_bg(slide: Any) -> None:
        fill = slide.background.fill
        fill.solid()
        fill.fore_color.rgb = bg_dark

    # Slide 1: Executive Cover
    s1 = prs.slides.add_slide(blank)
    _paint_bg(s1)
    bar = s1.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(0.8), Inches(1.5), Inches(1.2), Inches(0.08))
    bar.fill.solid()
    bar.fill.fore_color.rgb = accent
    bar.line.fill.background()

    tb = s1.shapes.add_textbox(Inches(0.8), Inches(1.85), Inches(11.6), Inches(2.4))
    tf = tb.text_frame
    tf.word_wrap = True
    p = tf.paragraphs[0]
    p.text = str(blueprint.get("title") or "Bản trình chiếu điều hành")
    p.font.size = Pt(38)
    p.font.bold = True
    p.font.color.rgb = white

    p2 = tf.add_paragraph()
    p2.text = str(blueprint.get("subtitle") or "")
    p2.space_before = Pt(14)
    p2.font.size = Pt(18)
    p2.font.color.rgb = muted

    if blueprint.get("executive_summary"):
        sb = s1.shapes.add_textbox(Inches(0.8), Inches(4.5), Inches(11.4), Inches(2.0))
        stf = sb.text_frame
        stf.word_wrap = True
        sp = stf.paragraphs[0]
        sp.text = str(blueprint["executive_summary"])
        sp.font.size = Pt(16)
        sp.font.color.rgb = RGBColor(0xCB, 0xD5, 0xE1)

    # Slide 2: KPI Dashboard (if KPIs present)
    kpis = [k for k in (blueprint.get("kpis") or []) if isinstance(k, dict)][:4]
    if kpis:
        s2 = prs.slides.add_slide(blank)
        _paint_bg(s2)
        ht = s2.shapes.add_textbox(Inches(0.8), Inches(0.6), Inches(11.5), Inches(0.8))
        hp = ht.text_frame.paragraphs[0]
        hp.text = "Chỉ số Trọng tâm (KPI)"
        hp.font.size = Pt(28)
        hp.font.bold = True
        hp.font.color.rgb = white

        card_w = (11.7 - 0.35 * (len(kpis) - 1)) / len(kpis)
        for idx, k in enumerate(kpis):
            left = 0.8 + idx * (card_w + 0.35)
            rect = s2.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, Inches(left), Inches(2.0), Inches(card_w), Inches(2.6))
            rect.fill.solid()
            rect.fill.fore_color.rgb = card_bg
            rect.line.color.rgb = RGBColor(0x33, 0x41, 0x55)

            ctb = s2.shapes.add_textbox(Inches(left + 0.25), Inches(2.25), Inches(card_w - 0.5), Inches(2.1))
            ctf = ctb.text_frame
            ctf.word_wrap = True
            lp = ctf.paragraphs[0]
            lp.text = str(k.get("label") or "")
            lp.font.size = Pt(14)
            lp.font.color.rgb = muted

            vp = ctf.add_paragraph()
            vp.text = str(k.get("value") or "")
            vp.space_before = Pt(12)
            vp.font.size = Pt(30)
            vp.font.bold = True
            vp.font.color.rgb = accent

            if k.get("delta"):
                dp = ctf.add_paragraph()
                dp.text = str(k["delta"])
                dp.space_before = Pt(6)
                dp.font.size = Pt(14)
                dp.font.color.rgb = RGBColor(0x4A, 0xDE, 0x80)

    # Content Slides
    slides = [s for s in (blueprint.get("slides") or []) if isinstance(s, dict)]
    if not slides:
        slides = [
            {"title": str(sec.get("heading") or "Nội dung"), "bullets": sec.get("bullets") or []}
            for sec in (blueprint.get("sections") or [])
            if isinstance(sec, dict)
        ]

    for sl in slides[:8]:
        sc = prs.slides.add_slide(blank)
        _paint_bg(sc)
        tbox = sc.shapes.add_textbox(Inches(0.8), Inches(0.6), Inches(11.7), Inches(0.9))
        tp = tbox.text_frame.paragraphs[0]
        tp.text = str(sl.get("title") or "Nội dung trình chiếu")
        tp.font.size = Pt(28)
        tp.font.bold = True
        tp.font.color.rgb = white

        box = sc.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, Inches(0.8), Inches(1.75), Inches(11.7), Inches(4.9))
        box.fill.solid()
        box.fill.fore_color.rgb = card_bg
        box.line.color.rgb = RGBColor(0x33, 0x41, 0x55)

        btb = sc.shapes.add_textbox(Inches(1.15), Inches(2.05), Inches(11.0), Inches(4.3))
        btf = btb.text_frame
        btf.word_wrap = True
        for i, bullet in enumerate(sl.get("bullets") or []):
            bp = btf.paragraphs[0] if i == 0 else btf.add_paragraph()
            bp.text = f"•  {bullet}"
            bp.space_after = Pt(14)
            bp.font.size = Pt(19)
            bp.font.color.rgb = white

    out_path.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(out_path))
    return out_path


class OmniCommandRouter:
    """4-Lane Omni-Command Orchestrator for HQ AI Studio.

    Lanes:
      1. `fast_path`: Instant OS launch & audio/media control (< 0.5s).
      2. `office_report`: Native Excel (.xlsx), Word (.docx), PowerPoint (.pptx) generator
         backed by LLM structured blueprints + openpyxl/python-docx/python-pptx.
      3. `browser_web`: Direct browser search/navigation (BrowserOS / CDP / OS browser).
      4. `desktop_gui`: Native desktop software control via Freefall + Episodic Memory.
    """

    def __init__(
        self,
        *,
        reports_dir: Path | None = None,
        blueprint_provider: Callable[[str, list[str]], Awaitable[dict[str, Any] | None]] | None = None,
        open_file_handler: Callable[[Path], Awaitable[bool]] | None = None,
        open_url_handler: Callable[[str], Awaitable[bool]] | None = None,
    ) -> None:
        self.reports_dir = (
            Path(reports_dir)
            if reports_dir is not None
            else (Path.home() / "Documents" / "HQ_Reports")
        )
        self._blueprint_provider = blueprint_provider
        self._open_file_handler = open_file_handler
        self._open_url_handler = open_url_handler

    def resolve_safe_report_path(self, raw_path: str) -> Path:
        root = self.reports_dir.resolve()
        candidate = Path(raw_path).expanduser()
        if not candidate.is_absolute():
            candidate = root / candidate
        resolved = candidate.resolve()
        if root != resolved and root not in resolved.parents:
            raise ValueError("Chỉ cho phép tải tệp trong thư mục HQ_Reports.")
        if not resolved.is_file():
            raise FileNotFoundError(f"Không tìm thấy tệp báo cáo: {resolved.name}")
        return resolved

    async def _open_path_on_os(self, path: Path) -> bool:
        if self._open_file_handler is not None:
            return await self._open_file_handler(path)
        try:
            if sys.platform == "darwin":
                proc = await asyncio.create_subprocess_exec("open", str(path))
                return (await asyncio.wait_for(proc.wait(), timeout=8.0)) == 0
            if os.name == "nt":
                proc = await asyncio.create_subprocess_exec(
                    "cmd", "/c", "start", "", str(path),
                    creationflags=int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)),
                )
                return (await asyncio.wait_for(proc.wait(), timeout=8.0)) == 0
            if shutil.which("xdg-open"):
                proc = await asyncio.create_subprocess_exec("xdg-open", str(path))
                return (await asyncio.wait_for(proc.wait(), timeout=8.0)) == 0
        except Exception:
            return False
        return False

    async def _open_url_on_os(self, url: str) -> bool:
        if self._open_url_handler is not None:
            return await self._open_url_handler(url)
        try:
            if sys.platform == "darwin":
                proc = await asyncio.create_subprocess_exec("open", url)
                return (await asyncio.wait_for(proc.wait(), timeout=8.0)) == 0
            if os.name == "nt":
                proc = await asyncio.create_subprocess_exec(
                    "cmd", "/c", "start", "", url,
                    creationflags=int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)),
                )
                return (await asyncio.wait_for(proc.wait(), timeout=8.0)) == 0
            if shutil.which("xdg-open"):
                proc = await asyncio.create_subprocess_exec("xdg-open", url)
                return (await asyncio.wait_for(proc.wait(), timeout=8.0)) == 0
        except Exception:
            return False
        return False

    async def execute_office_report(
        self,
        prompt: str,
        formats: list[str],
        *,
        is_live: bool,
        base_url: str = "",
        api_key: str = "",
        model: str = "",
    ) -> dict[str, Any]:
        target_formats = formats or ["docx", "xlsx"]
        blueprint: dict[str, Any] | None = None
        used_llm = False
        if self._blueprint_provider is not None:
            blueprint = await self._blueprint_provider(prompt, target_formats)
            used_llm = blueprint is not None
        elif base_url and model:
            blueprint = await asyncio.to_thread(
                _request_llm_office_blueprint,
                prompt,
                target_formats,
                base_url=base_url,
                api_key=api_key,
                model=model,
            )
            used_llm = blueprint is not None

        if not blueprint:
            blueprint = _default_office_blueprint(prompt)

        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        slug = _slugify_filename(str(blueprint.get("title") or prompt))
        artifacts: list[dict[str, Any]] = []
        opened_any = False

        for fmt in target_formats:
            out_file = self.reports_dir / f"{slug}_{stamp}.{fmt}"
            if fmt == "xlsx":
                await asyncio.to_thread(build_excel_report, blueprint, out_file)
            elif fmt == "docx":
                await asyncio.to_thread(build_word_report, blueprint, out_file)
            elif fmt == "pptx":
                await asyncio.to_thread(build_pptx_report, blueprint, out_file)
            else:
                continue
            artifacts.append(
                {
                    "kind": fmt,
                    "filename": out_file.name,
                    "path": str(out_file),
                    "size_bytes": out_file.stat().st_size,
                    "download_url": f"/v1/studio/omni/download?file={urllib.parse.quote(out_file.name)}",
                }
            )
            if is_live:
                if await self._open_path_on_os(out_file):
                    opened_any = True

        names = ", ".join(a["filename"] for a in artifacts)
        summary = (
            f"Đã tạo xong {len(artifacts)} tệp báo cáo ({names})"
            + (" và mở sẵn trên màn hình." if opened_any else f" tại {self.reports_dir}.")
        )
        return {
            "ok": True,
            "lane": "office_report",
            "used_llm": used_llm,
            "summary": summary,
            "artifacts": artifacts,
            "opened": opened_any,
            "title": str(blueprint.get("title") or prompt),
        }

    async def execute_browser_direct(self, url: str, prompt: str, *, is_live: bool) -> dict[str, Any]:
        if is_live:
            ok = await self._open_url_on_os(url)
            summary = f"Đã mở trình duyệt tới {url}." if ok else f"Không thể tự mở URL {url}."
        else:
            ok = True
            summary = f"[Dry-run] Sẵn sàng mở trình duyệt tới {url} cho yêu cầu: {prompt}"
        return {
            "ok": ok,
            "lane": "browser_web",
            "url": url,
            "summary": summary,
            "artifacts": [],
        }
