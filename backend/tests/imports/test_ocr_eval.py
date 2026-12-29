"""Bộ đánh giá eval/ocr_eval.py (D-123): chấm từng ô, trang giả lập tất định, và chạy trọn với mô
hình giả "đọc đúng" (không gọi mô hình thật)."""

import hashlib
import importlib.util
import io
import json
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType

import pytest
from PIL import Image

from app.assistant.llm import LLMReply, Message, ToolSpec
from app.imports import ocr

EVAL_DIR = Path(__file__).resolve().parents[3] / "eval"


@pytest.fixture(scope="module")
def ev() -> ModuleType:
    spec = importlib.util.spec_from_file_location("ocr_eval", EVAL_DIR / "ocr_eval.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_canonical_treats_comma_and_trailing_zero_as_equal(ev: ModuleType) -> None:
    assert ev.canonical("7,50") == ev.canonical("7.5") == "7.5"
    assert ev.canonical("8.0") == ev.canonical("8") == "8"
    assert ev.canonical("") is None and ev.canonical(None) is None
    assert ev.canonical("vắng") == "vắng"


def test_score_page_separates_flagged_and_silent_mistakes(ev: ModuleType) -> None:
    columns = ["stt", "tx1", "midterm"]
    expected = {1: ["8", "7.5"], 2: ["6", None], 3: ["9", "9"]}
    result = ocr.OcrResult(
        rows=[
            ocr.OcrRow(1, {"tx1": "8.0", "midterm": "7,5"}),  # đúng cả hai
            ocr.OcrRow(2, {"tx1": "5", "midterm": None}, ["tx1"]),  # sai có đánh dấu
            ocr.OcrRow(4, {"tx1": "1", "midterm": "1"}),  # dòng thừa
        ]
    )

    score = ev.score_page(expected, result, columns)

    assert (score.cells, score.correct) == (6, 3)
    assert (score.wrong_flagged, score.wrong_silent) == (1, 2)  # STT 3 thiếu: hai ô sai im lặng
    assert (score.rows_found, score.rows_expected, score.extra_rows) == (2, 3, 1)
    assert score.flagged == 1


def test_synthetic_pages_are_deterministic_and_crop_out_the_name_column(ev: ModuleType) -> None:
    first = ev.synthetic_page("viet-tay", 1, 2026)
    again = ev.synthetic_page("viet-tay", 1, 2026)
    other = ev.synthetic_page("viet-tay", 1, 7)

    assert first.data == again.data and first.data != other.data
    assert len(first.expected) == ev.ROWS_PER_PAGE and first.first_stt == 21
    assert first.columns == ["tx1", "tx2", "tx3", "tx4", "midterm", "final"]  # trang lẻ: không STT
    even = ev.synthetic_page("in", 0, 2026)
    assert even.columns[0] == "stt" and even.first_stt == 1
    for page in (first, even):
        # Cột họ tên chiếm x = 150 đến 580; vùng khoanh bắt đầu từ cột TX1 (hoặc cột STT chép sang).
        with Image.open(io.BytesIO(page.data)) as image:
            assert page.crop.x * image.width >= 570
        assert ocr.prepare_image(page.data, page.crop).data


class ReadsTheKey:
    """Mô hình giả trả đúng đáp án của trang đang đọc (tra theo kích thước ảnh vùng khoanh)."""

    model = "doc-dung"

    def __init__(self, pages: Sequence[object]) -> None:
        self.answers = {}
        for page in pages:
            region = ocr.prepare_image(page.data, page.crop).data  # type: ignore[attr-defined]
            rows = [{"stt": s, "cells": c} for s, c in page.expected.items()]  # type: ignore[attr-defined]
            self.answers[hashlib.sha256(region).hexdigest()] = json.dumps({"rows": rows})

    def chat(self, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> LLMReply:
        key = hashlib.sha256(messages[1].images[0].data).hexdigest()
        return LLMReply(self.answers[key], ())


def test_main_scores_a_perfect_reader_as_passing(
    ev: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pages = [ev.synthetic_page(s, n, 2026) for s in ev.STYLES for n in range(1)]
    reader = ReadsTheKey(pages)
    monkeypatch.setattr("app.assistant.providers.get_vision_provider", lambda: reader)

    assert ev.main(["--pages", "1"]) == 0

    out = capsys.readouterr().out
    assert "Độ chính xác theo ô: 480/480 = 100.0%" in out
    assert "Lỗi im lặng: 0/480" in out and "ĐẠT" in out


def test_dry_run_writes_pages_regions_and_answer_keys(ev: ModuleType, tmp_path: Path) -> None:
    assert ev.main(["--dry-run", "--pages", "1", "--out", str(tmp_path)]) == 0

    names = sorted(p.name for p in tmp_path.iterdir())
    assert "in-00.jpg" in names and "in-00-vung-gui-AI.png" in names and "in-00.json" in names
    key = json.loads((tmp_path / "sua-chua-00.json").read_text(encoding="utf-8"))
    assert key["columns"][0] == "stt" and len(key["rows"]) == 20


def test_real_cases_folder_is_read_with_its_answer_key(ev: ModuleType, tmp_path: Path) -> None:
    page = ev.synthetic_page("in", 0, 2026)
    (tmp_path / "anh.jpg").write_bytes(page.data)
    (tmp_path / "anh.json").write_text(
        json.dumps(
            {
                "crop": vars(page.crop),
                "columns": page.columns,
                "rows": [{"stt": s, "cells": c} for s, c in page.expected.items()],
            }
        ),
        encoding="utf-8",
    )

    [loaded] = ev.real_pages(tmp_path)

    assert loaded.style == "anh-that" and loaded.expected == page.expected
