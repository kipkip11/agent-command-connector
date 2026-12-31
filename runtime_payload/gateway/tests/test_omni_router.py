from __future__ import annotations

import asyncio
from pathlib import Path

import openpyxl
import pytest
from docx import Document
from pptx import Presentation

from agent_gateway.freefall_bridge import FreefallBridge
from agent_gateway.omni_router import (
    OmniCommandRouter,
    classify_omni_intent,
    detect_requested_office_formats,
    normalize_omni_text,
)


def test_omni_intent_classification_and_stt_normalization() -> None:
    norm, corr = normalize_omni_text("tạo báo cáo ích xeo và pao boi doanh thu quý 4")
    assert "Excel" in norm
    assert "PowerPoint" in norm
    assert corr

    d_office = classify_omni_intent(norm)
    assert d_office.lane == "office_report"
    assert set(d_office.office_formats) == {"xlsx", "pptx"}

    d_word = classify_omni_intent("soạn hợp đồng word hợp tác dự án")
    assert d_word.lane == "office_report"
    assert d_word.office_formats == ["docx"]

    d_search = classify_omni_intent("tìm kiếm hướng dẫn python trên youtube")
    assert d_search.lane == "browser_web"
    assert "youtube.com/results" in d_search.browser_url

    d_gui = classify_omni_intent("chụp và đọc nội dung đang mở trên màn hình")
    assert d_gui.lane == "desktop_gui"

    assert detect_requested_office_formats("tạo báo cáo tháng 12") == ["docx", "xlsx"]


def test_omni_generates_real_excel_word_pptx_and_records_memory(tmp_path: Path) -> None:
    opened_files: list[Path] = []
    opened_urls: list[str] = []

    async def fake_open_file(p: Path) -> bool:
        opened_files.append(p)
        return True

    async def fake_open_url(u: str) -> bool:
        opened_urls.append(u)
        return True

    async def fake_blueprint(prompt: str, formats: list[str]):
        return None  # exercise deterministic executive blueprint builder

    router = OmniCommandRouter(
        reports_dir=tmp_path / "HQ_Reports",
        blueprint_provider=fake_blueprint,
        open_file_handler=fake_open_file,
        open_url_handler=fake_open_url,
    )

    async def _run() -> None:
        bridge = FreefallBridge(
            lambda: None,
            state_dir=tmp_path / "state",
            freefall_toml_path=tmp_path / "freefall.toml",
            freefall_data_dir=tmp_path / "ff_data",
            omni_router=router,
        )
        try:
            # 1. Generate Excel + Word + PowerPoint in ONE single command!
            res = await bridge.run_task(
                text="Tạo báo cáo doanh thu Q4 ra file Excel, Word và slide PowerPoint",
                mode="drive",
            )
            assert res["ok"] is True
            assert res["lane"] == "office_report"
            artifacts = res["artifacts"]
            assert len(artifacts) == 3
            kinds = {a["kind"] for a in artifacts}
            assert kinds == {"xlsx", "docx", "pptx"}
            assert len(opened_files) == 3

            # Verify every generated file is structurally valid!
            for a in artifacts:
                p = Path(a["path"])
                assert p.is_file() and p.stat().st_size > 1000
                if a["kind"] == "xlsx":
                    wb = openpyxl.load_workbook(str(p))
                    assert len(wb.sheetnames) >= 2
                    ws = wb.active
                    assert any(
                        isinstance(ws.cell(r, c).value, str) and ws.cell(r, c).value.startswith("=SUM(")
                        for r in range(1, ws.max_row + 1)
                        for c in range(1, ws.max_column + 1)
                    )
                elif a["kind"] == "docx":
                    doc = Document(str(p))
                    assert len(doc.paragraphs) >= 3
                    assert len(doc.tables) >= 1
                elif a["kind"] == "pptx":
                    prs = Presentation(str(p))
                    assert len(prs.slides) >= 3

            # Safe download path resolution blocks path traversal
            resolved = router.resolve_safe_report_path(artifacts[0]["filename"])
            assert resolved.is_file()
            with pytest.raises(ValueError):
                router.resolve_safe_report_path("../../etc/passwd")

            # 2. Direct browser search works in < 1s
            res_web = await bridge.run_task(
                text="Tìm kiếm tin tức AI trên Google",
                mode="drive",
            )
            assert res_web["ok"] is True
            assert res_web["lane"] == "browser_web"
            assert len(opened_urls) == 1
            assert "google.com/search" in opened_urls[0]

            # 3. Episodic memory automatically learned both!
            mem = bridge.get_memory()
            assert mem["counts"]["episodes"] >= 2
        finally:
            await bridge.shutdown()

    asyncio.run(_run())
