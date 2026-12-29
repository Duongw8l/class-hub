"""Nhập điểm từ ảnh (D-122): xử lý ảnh, đọc kết quả mô hình, dựng bảng, và API trên DB seed.

Không gọi mô hình thật: `FakeVision` trả JSON định sẵn và ghi lại tin nhắn nhận được, để khẳng định
ảnh gửi đi là vùng đã cắt (PNG, không EXIF) và chữ gửi đi không có họ tên hay mã học sinh.
"""

import io
import json
from collections.abc import Callable, Iterator, Sequence
from typing import Any

import pytest
from PIL import Image

from app.assistant.llm import ImageInput, LLMError, LLMNotConfigured, LLMReply, Message, ToolSpec
from app.assistant.providers.anthropic_provider import to_anthropic_messages
from app.assistant.providers.gemini_provider import to_gemini_contents
from app.assistant.providers.ollama_provider import to_ollama_messages
from app.imports import ocr
from app.imports.ocr_router import get_vision_factory
from app.main import app
from tests.imports.conftest import ImportApi, ScoreSheet

TOAN_TEACHER = "gv.toan.11@example.com"
VAN_TEACHER = "gv.van.11@example.com"
GDTC_TEACHER = "gv.gdtc.11@example.com"
FULL = ocr.CropBox(0, 0, 1, 1)


def png(width: int = 400, height: int = 300, *, exif_orientation: int | None = None) -> bytes:
    image = Image.new("RGB", (width, height), "white")
    buffer = io.BytesIO()
    if exif_orientation is None:
        image.save(buffer, format="PNG")
    else:
        exif = Image.Exif()
        exif[0x0112] = exif_orientation
        exif[0x010F] = "Hãng máy ảnh"  # Make: phải bị bỏ khi mã hoá lại
        image.save(buffer, format="JPEG", exif=exif)
    return buffer.getvalue()


# --- Vùng khoanh, cột ----------------------------------------------------------------------------


def test_crop_box_parses_fractions_and_rejects_boxes_outside_the_image() -> None:
    assert ocr.CropBox.parse('{"x": 0.1, "y": 0.2, "w": 0.5, "h": 0.6}') == ocr.CropBox(
        0.1, 0.2, 0.5, 0.6
    )
    for raw in ('{"x": 0.6, "y": 0, "w": 0.5, "h": 1}', '{"x": 0, "y": 0, "w": 0, "h": 1}', "[1]"):
        with pytest.raises(ocr.OcrError):
            ocr.CropBox.parse(raw)


def test_columns_default_to_the_score_book_order_and_need_a_score_column() -> None:
    assert ocr.parse_columns(None, 3) == ["stt", "tx1", "tx2", "tx3", "midterm", "final"]
    assert ocr.parse_columns('["stt", "midterm"]', 3) == ["stt", "midterm"]
    assert ocr.parse_columns('["tx1", "midterm"]', 3) == ["tx1", "midterm"]  # không có STT
    for raw in ('["stt"]', '["stt", "tx9"]', '["stt", "tx1", "tx1"]', "x", "[]"):
        with pytest.raises(ocr.OcrError):
            ocr.parse_columns(raw, 3)


# --- Ảnh -----------------------------------------------------------------------------------------


def test_prepare_image_crops_the_marked_region_and_reencodes_as_png() -> None:
    result = ocr.prepare_image(png(400, 300), ocr.CropBox(0.5, 0, 0.5, 0.5))

    assert result.media_type == "image/png"
    with Image.open(io.BytesIO(result.data)) as image:
        assert image.format == "PNG" and image.size == (200, 150)


def test_prepare_image_applies_exif_rotation_and_drops_metadata() -> None:
    # Orientation 6: ảnh 400x300 hiển thị xoay thành 300x400.
    result = ocr.prepare_image(png(400, 300, exif_orientation=6), FULL)

    with Image.open(io.BytesIO(result.data)) as image:
        assert image.size == (300, 400)
        assert not image.getexif()
        assert "exif" not in image.info


def test_prepare_image_shrinks_large_regions() -> None:
    result = ocr.prepare_image(png(4000, 1000), FULL)

    with Image.open(io.BytesIO(result.data)) as image:
        assert max(image.size) == ocr.MAX_SIDE


@pytest.mark.parametrize(
    ("data", "box", "status"),
    [
        (b"", FULL, 422),
        (b"khong phai anh", FULL, 415),
        (png(), ocr.CropBox(0, 0, 0.05, 0.05), 422),  # 20x15 pixel: chọn nhầm
    ],
)
def test_prepare_image_rejects_unusable_input(data: bytes, box: ocr.CropBox, status: int) -> None:
    with pytest.raises(ocr.OcrError) as caught:
        ocr.prepare_image(data, box)
    assert caught.value.status_code == status


def test_prepare_image_rejects_files_over_the_size_limit() -> None:
    with pytest.raises(ocr.OcrError) as caught:
        ocr.prepare_image(b"x" * (ocr.MAX_IMAGE_BYTES + 1), FULL)
    assert caught.value.status_code == 413


# --- Đọc phản hồi của mô hình ---------------------------------------------------------------------

COLUMNS = ["stt", "tx1", "midterm", "final"]


def test_parse_reply_normalizes_cells_and_keeps_uncertain_marks() -> None:
    text = (
        "```json\n"
        + json.dumps(
            {
                "rows": [
                    {"stt": 2, "cells": ["7,5", None, 8], "uncertain": [2]},
                    {"stt": "1", "cells": ["10", "vắng", ""], "uncertain": []},
                ],
                "skipped_rows": 1,
            }
        )
        + "\n```"
    )

    result = ocr.parse_reply(text, COLUMNS)

    assert [r.stt for r in result.rows] == [1, 2]  # sắp theo STT
    first, second = result.rows
    assert first.values == {"tx1": "10", "midterm": "vắng", "final": None}
    assert first.uncertain == ["midterm"]  # chữ lạ luôn bị coi là đáng ngờ
    assert second.values == {"tx1": "7.5", "midterm": None, "final": "8"}
    assert second.uncertain == ["final"]
    assert result.skipped_rows == 1


def test_parse_reply_flags_rows_with_the_wrong_number_of_cells_and_duplicates() -> None:
    text = json.dumps(
        {
            "rows": [
                {"stt": 1, "cells": ["8", "7"]},
                {"stt": 1, "cells": ["1", "1", "1"]},
                {"stt": None, "cells": ["1", "1", "1"]},
            ]
        }
    )

    result = ocr.parse_reply(text, COLUMNS)

    [row] = result.rows
    assert row.values == {"tx1": "8", "midterm": "7", "final": None}
    assert row.uncertain == ["tx1", "midterm", "final"]
    assert result.skipped_rows == 1
    assert any("2 ô thay vì 3" in p for p in result.problems)
    assert any("hai dòng cùng STT 1" in p for p in result.problems)


@pytest.mark.parametrize("text", [None, "", "không phải JSON", '{"rows": 3}', "[1, 2]"])
def test_parse_reply_raises_llm_error_on_malformed_output(text: str | None) -> None:
    with pytest.raises(LLMError):
        ocr.parse_reply(text, COLUMNS)


# --- Dựng bảng -----------------------------------------------------------------------------------


def test_build_grid_puts_stt_n_on_line_n_plus_one_and_maps_codes_by_class_order() -> None:
    result = ocr.OcrResult(
        rows=[
            ocr.OcrRow(1, {"tx1": "8", "midterm": "7", "final": "6.5"}),
            ocr.OcrRow(3, {"tx1": None, "midterm": "9", "final": "9"}, ["midterm"]),
            ocr.OcrRow(5, {"tx1": "1", "midterm": "1", "final": "1"}),
        ]
    )

    grid, notes = ocr.build_grid(result, ["HS01", "HS02", "HS03", "HS04"], COLUMNS)

    assert grid[0] == ["Mã HS", "TX1", "GK", "CK"]
    assert grid[1] == ["HS01", "8", "7", "6.5"]
    assert grid[2] == ["", "", "", ""]  # STT 2 không có trong ảnh: dòng trống, giữ số dòng
    assert grid[3] == ["HS03", "", "9", "9"]
    assert grid[5][0].startswith("STT 5")  # ngoài danh sách lớp: bước kiểm sẽ báo lỗi dòng này
    assert any("STT 3" in n and "GK" in n for n in notes)
    assert any("STT 2, 4" in n for n in notes)


def test_rate_limiter_counts_calls_per_user_in_a_sliding_minute() -> None:
    limiter = ocr.RateLimiter()

    assert all(limiter.allow(1, 2, now=t) for t in (0.0, 1.0))
    assert not limiter.allow(1, 2, now=2.0)
    assert limiter.allow(2, 2, now=2.0)  # tài khoản khác không bị ảnh hưởng
    assert limiter.allow(1, 2, now=60.5)


# --- Nhà cung cấp nhận ảnh ------------------------------------------------------------------------

IMAGE = ImageInput("image/png", b"\x89PNG-anh-gia")


def test_providers_send_the_image_before_the_text() -> None:
    messages = [Message("system", "hệ thống"), Message("user", "đọc ảnh", images=(IMAGE,))]

    _system, anthropic = to_anthropic_messages(messages)
    blocks = anthropic[0]["content"]
    assert [b["type"] for b in blocks] == ["image", "text"]
    assert blocks[0]["source"]["media_type"] == "image/png"

    _system, gemini = to_gemini_contents(messages)
    parts = gemini[0].parts
    assert parts is not None and parts[0].inline_data is not None
    assert parts[0].inline_data.data == IMAGE.data and parts[1].text == "đọc ảnh"

    ollama = to_ollama_messages(messages)
    assert ollama[1]["images"] == [IMAGE.data]


def test_text_only_messages_are_unchanged() -> None:
    _system, anthropic = to_anthropic_messages([Message("user", "chào")])
    assert anthropic == [{"role": "user", "content": "chào"}]
    assert "images" not in to_ollama_messages([Message("user", "chào")])[0]


# --- API trên DB seed ---------------------------------------------------------------------------


class FakeVision:
    """Mô hình đọc ảnh giả: trả JSON định sẵn, ghi lại các tin nhắn đã nhận."""

    model = "mo-hinh-gia"

    def __init__(self, reply: dict[str, Any] | str | Exception) -> None:
        self.reply = reply
        self.calls: list[Sequence[Message]] = []

    def chat(self, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> LLMReply:
        assert not tools
        self.calls.append(messages)
        if isinstance(self.reply, Exception):
            raise self.reply
        text = self.reply if isinstance(self.reply, str) else json.dumps(self.reply)
        return LLMReply(text, ())


def sheet_reply(sheet: ScoreSheet, rows: Sequence[int] | None = None) -> dict[str, Any]:
    """Phản hồi "đọc đúng" của mô hình cho các dòng (STT từ 1) của bảng điểm trong DB."""
    tx = [f"TX{i}" for i in range(1, sheet.tx_count + 1)]
    wanted = range(len(sheet.rows)) if rows is None else [r - 1 for r in rows]
    result = []
    for index in wanted:
        row = sheet.rows[index]
        cells = [row[sheet.column(name)] for name in (*tx, "GK", "CK")]
        result.append({"stt": index + 1, "cells": [None if c is None else str(c) for c in cells]})
    return {"rows": result, "skipped_rows": 0}


@pytest.fixture
def vision(api_client: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., None]]:
    monkeypatch.setattr(ocr, "rate_limiter", ocr.RateLimiter())

    def install(model: FakeVision | None = None, *, error: Exception | None = None) -> None:
        def factory() -> FakeVision:
            if error is not None:
                raise error
            assert model is not None
            return model

        app.dependency_overrides[get_vision_factory] = lambda: factory

    yield install


def upload_image(
    imp: ImportApi,
    email: str,
    *,
    subject: str = "Toán",
    class_name: str = "11A2",
    data: bytes | None = None,
    **form: Any,
) -> Any:
    fields = {
        "subject_id": str(imp.subject_id_of(subject)),
        "semester": "1",
        "crop": json.dumps({"x": 0, "y": 0, "w": 1, "h": 1}),
        **{k: v for k, v in form.items() if v is not None},
    }
    return imp.client.post(
        f"/api/v1/classes/{imp.class_id_of(class_name)}/import/assessments/image",
        headers=imp.auth_headers(email),
        files={"file": ("so-diem.jpg", data or png(), "image/jpeg")},
        data=fields,
    )


@pytest.mark.db
def test_image_import_previews_one_changed_score_then_confirm_writes_it(
    imp: ImportApi, vision: Callable[..., None]
) -> None:
    sheet = imp.score_sheet()
    reply = sheet_reply(sheet)
    old = reply["rows"][4]["cells"][0]
    new = "9" if old != "9.0" else "8"
    reply["rows"][4]["cells"][0] = new  # STT 5, TX1
    reply["rows"][4]["uncertain"] = [0]
    model = FakeVision(reply)
    vision(model)

    response = upload_image(imp, TOAN_TEACHER)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["file_name"] == "Ảnh: so-diem.jpg"
    assert body["summary"]["total_rows"] == 40 and body["summary"]["error_rows"] == 0
    assert body["summary"]["changed_rows"] == 1 and body["summary"]["records_to_update"] == 1
    [changed] = [r for r in body["rows"] if r["action"] == "changed"]
    assert changed["student_code"] == sheet.rows[4][1] and changed["line"] == 6  # STT 5 + 1
    assert any("STT 5" in note and "TX1" in note for note in body["notes"])

    # Gửi đi: một ảnh PNG đã mã hoá lại; chữ không có họ tên hay mã học sinh thật.
    [messages] = model.calls
    sent_text = " ".join(m.content for m in messages)
    assert [img.media_type for img in messages[1].images] == ["image/png"]
    for row in sheet.rows:
        assert row[1] not in sent_text and row[2] not in sent_text

    before = imp.score_snapshot()
    confirmed = imp.confirm(TOAN_TEACHER, body["job_id"])
    assert confirmed.status_code == 200, confirmed.text
    after = imp.score_snapshot()
    assert after[(sheet.rows[4][1], "tx", 1)] == ocr_decimal(new)
    assert {k: v for k, v in after.items() if k[0] != sheet.rows[4][1]} == {
        k: v for k, v in before.items() if k[0] != sheet.rows[4][1]
    }


def ocr_decimal(text: str) -> Any:
    from decimal import Decimal

    return Decimal(text).quantize(Decimal("0.1"))


@pytest.mark.db
def test_partial_image_needs_allow_partial_and_keeps_other_students_unchanged(
    imp: ImportApi, vision: Callable[..., None]
) -> None:
    sheet = imp.score_sheet()
    vision(FakeVision(sheet_reply(sheet, rows=[1, 2, 3])))

    body = upload_image(imp, TOAN_TEACHER, allow_partial="true").json()

    assert body["summary"]["total_rows"] == 3 and body["summary"]["error_rows"] == 0
    assert any("không có dòng cho STT 4, 5" in note for note in body["notes"])


@pytest.mark.db
def test_stt_beyond_the_class_list_is_an_error_row(
    imp: ImportApi, vision: Callable[..., None]
) -> None:
    sheet = imp.score_sheet()
    reply = sheet_reply(sheet, rows=[1])
    reply["rows"].append({"stt": 41, "cells": reply["rows"][0]["cells"]})
    vision(FakeVision(reply))

    body = upload_image(imp, TOAN_TEACHER, allow_partial="true").json()

    assert body["summary"]["error_rows"] == 1 and body["can_confirm"] is False
    [error] = [r for r in body["rows"] if r["status"] == "error"]
    assert error["line"] == 42


@pytest.mark.db
def test_teacher_without_the_assignment_gets_403_before_the_model_is_called(
    imp: ImportApi, vision: Callable[..., None]
) -> None:
    model = FakeVision({"rows": []})
    vision(model)

    response = upload_image(imp, VAN_TEACHER)

    assert response.status_code == 403
    assert model.calls == []


@pytest.mark.db
def test_comment_subjects_are_not_supported(imp: ImportApi, vision: Callable[..., None]) -> None:
    vision(FakeVision({"rows": []}))

    response = upload_image(imp, GDTC_TEACHER, subject="Giáo dục thể chất")

    assert response.status_code == 422
    assert "môn nhận xét" in response.json()["detail"]


@pytest.mark.db
@pytest.mark.parametrize(
    ("error", "status"),
    [(LLMNotConfigured("chưa đặt"), 503), (LLMError("hết hạn mức"), 502)],
)
def test_model_errors_map_to_http_status(
    imp: ImportApi, vision: Callable[..., None], error: Exception, status: int
) -> None:
    if isinstance(error, LLMNotConfigured):
        vision(error=error)
    else:
        vision(FakeVision(error))

    assert upload_image(imp, TOAN_TEACHER).status_code == status


@pytest.mark.db
def test_an_empty_reading_is_reported_instead_of_an_empty_preview(
    imp: ImportApi, vision: Callable[..., None]
) -> None:
    vision(FakeVision({"rows": [], "skipped_rows": 0}))

    response = upload_image(imp, TOAN_TEACHER)

    assert response.status_code == 422
    assert "không đọc được dòng nào" in response.json()["detail"]


def test_without_an_stt_column_the_model_numbers_rows_from_first_stt() -> None:
    message = ocr.user_message(["tx1", "midterm"], first_stt=21)
    assert "KHÔNG có cột STT" in message and "dòng đầu tiên là 21" in message
    assert "STT" not in ocr.user_message(["stt", "tx1"]).split("cột, từ trái sang phải")[0]

    result = ocr.OcrResult(rows=[ocr.OcrRow(1, {"tx1": "8", "midterm": "7"})])
    _grid, notes = ocr.build_grid(result, ["HS01"], ["tx1", "midterm"])
    assert any("không có cột STT" in n for n in notes)


@pytest.mark.db
def test_image_without_stt_column_passes_first_stt_to_the_model(
    imp: ImportApi, vision: Callable[..., None]
) -> None:
    sheet = imp.score_sheet()
    reply = sheet_reply(sheet, rows=[21, 22])
    for row in reply["rows"]:
        row["cells"] = row["cells"][-2:]  # chỉ khoanh hai cột GK, CK
    model = FakeVision(reply)
    vision(model)

    body = upload_image(
        imp,
        TOAN_TEACHER,
        columns=json.dumps(["midterm", "final"]),
        first_stt="21",
        allow_partial="true",
    ).json()

    assert body["summary"]["total_rows"] == 2 and body["summary"]["error_rows"] == 0
    assert {r["student_code"] for r in body["rows"]} == {sheet.rows[20][1], sheet.rows[21][1]}
    assert "dòng đầu tiên là 21" in model.calls[0][1].content


@pytest.mark.db
def test_bad_crop_and_non_images_are_rejected(imp: ImportApi, vision: Callable[..., None]) -> None:
    model = FakeVision({"rows": []})
    vision(model)

    assert upload_image(imp, TOAN_TEACHER, crop='{"x": 2}').status_code == 422
    assert upload_image(imp, TOAN_TEACHER, data=b"%PDF-1.7").status_code == 415
    assert model.calls == []


@pytest.mark.db
def test_sending_images_too_fast_returns_429(
    imp: ImportApi, vision: Callable[..., None], monkeypatch: pytest.MonkeyPatch
) -> None:
    sheet = imp.score_sheet()
    vision(FakeVision(sheet_reply(sheet, rows=[1])))
    monkeypatch.setenv("OCR_RATE_PER_MINUTE", "1")
    from app.core.config import get_settings

    get_settings.cache_clear()
    try:
        assert upload_image(imp, TOAN_TEACHER, allow_partial="true").status_code == 200
        response = upload_image(imp, TOAN_TEACHER, allow_partial="true")
    finally:
        monkeypatch.delenv("OCR_RATE_PER_MINUTE")
        get_settings.cache_clear()
    assert response.status_code == 429
