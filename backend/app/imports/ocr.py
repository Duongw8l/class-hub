"""Nhập điểm từ ảnh chụp sổ điểm giấy bằng mô hình đọc ảnh (D-122).

AI chỉ làm một việc: chép chữ số trong ảnh thành bảng. Mọi thứ sau đó đi đúng luồng nhập tệp có sẵn
(`service.create_preview`): kiểm từng ô, so với điểm đang có, lưu bản xem trước, giáo viên xác nhận
mới ghi. Không có đường nào để kết quả đọc ảnh ghi thẳng vào sổ điểm.

Ẩn danh (nguyên tắc 5): ảnh gửi LLM chỉ là VÙNG giáo viên khoanh (cột STT và các cột điểm, không có
cột họ tên). Máy chủ cắt ảnh theo vùng đó, bỏ mọi siêu dữ liệu (EXIF có thể chứa vị trí, tên máy) và
mã hoá lại thành PNG; ảnh gốc không được lưu ở đâu. Dòng đọc được ghép với học sinh theo STT,
tức thứ tự trong danh sách lớp của hệ thống (theo mã HS, giống tệp mẫu tải từ trang nhập). Mã HS và
họ tên lấy từ database, không bao giờ từ LLM.
"""

import io
import json
import logging
import re
import threading
import time
from collections import defaultdict, deque
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from PIL import Image, ImageOps, UnidentifiedImageError

from app.assistant.llm import ImageInput, LLMError, LLMProvider, Message
from app.imports.prompts import load_ocr_prompt

logger = logging.getLogger(__name__)

MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_IMAGE_PIXELS = 50_000_000  # chặn "bom giải nén" ảnh
MAX_SIDE = 2000  # cạnh dài nhất của vùng cắt sau khi thu nhỏ: đủ đọc chữ viết tay, ít token
MIN_CROP_PIXELS = 40  # vùng khoanh nhỏ hơn thế (theo pixel ảnh gốc) chắc chắn là chọn nhầm
MAX_ROWS = 80  # một trang sổ điểm không có quá chừng này dòng
MAX_CELL_CHARS = 12
ALLOWED_FORMATS = {"JPEG", "PNG", "WEBP"}

STT = "stt"
COLUMN_LABELS = {"midterm": "GK", "final": "CK"}  # tên cột trong bảng dựng lại (khớp bí danh)
COLUMN_NAMES_VI = {STT: "STT", "midterm": "Giữa kỳ (GK)", "final": "Cuối kỳ (CK)"}

_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)
_SCORE = re.compile(r"\d{1,2}(?:[.,]\d{1,2})?")


class OcrError(Exception):
    """Yêu cầu hoặc ảnh không dùng được; `status_code` là mã HTTP nên trả về."""

    def __init__(self, message: str, status_code: int = 422) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


# --- Vùng khoanh và cột -----------------------------------------------------------------------


@dataclass(frozen=True)
class CropBox:
    """Vùng giáo viên khoanh, theo tỉ lệ của ảnh đã xoay đúng chiều (0 đến 1)."""

    x: float
    y: float
    w: float
    h: float

    @classmethod
    def parse(cls, raw: str | None) -> "CropBox":
        try:
            value = json.loads(raw or "")
            box = cls(*(float(value[k]) for k in ("x", "y", "w", "h")))
        except (json.JSONDecodeError, TypeError, KeyError, ValueError):
            raise OcrError(
                'Vùng khoanh phải là JSON dạng {"x": 0.1, "y": 0.2, "w": 0.5, "h": 0.6}.'
            ) from None
        if (
            not (0 <= box.x < 1 and 0 <= box.y < 1 and box.w > 0 and box.h > 0)
            or box.x + box.w > 1.0001
            or box.y + box.h > 1.0001
        ):
            raise OcrError("Vùng khoanh nằm ngoài ảnh.")
        return box


def score_columns(tx_count: int) -> list[str]:
    """Thứ tự cột mặc định của sổ điểm: STT, TX1…TXn, GK, CK."""
    return [STT, *(f"tx{i}" for i in range(1, tx_count + 1)), "midterm", "final"]


def parse_columns(raw: str | None, tx_count: int) -> list[str]:
    """Các cột có trong vùng khoanh, từ trái sang phải. Trống thì là thứ tự mặc định.

    Cột STT nên có (ghép học sinh chắc chắn nhất). Sổ điểm in sẵn thường để cột họ tên nằm giữa STT
    và cột điểm, nên cho phép khoanh chỉ cột điểm: khi đó dòng được đánh số từ trên xuống.
    """
    if not raw:
        return score_columns(tx_count)
    allowed = set(score_columns(tx_count))
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        value = None
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise OcrError('Danh sách cột phải là JSON dạng ["stt", "tx1", "midterm", "final"].')
    if len(set(value)) != len(value) or not set(value) <= allowed:
        raise OcrError("Danh sách cột có cột lạ hoặc bị lặp.")
    if not [c for c in value if c != STT]:
        raise OcrError("Vùng khoanh phải có ít nhất một cột điểm.")
    return value


def column_label(name: str) -> str:
    """Tên cột trong bảng dựng lại: TX1, GK, CK (khớp bí danh ở columns.py)."""
    return COLUMN_LABELS.get(name, name.upper())


# --- Ảnh --------------------------------------------------------------------------------------


def prepare_image(data: bytes, crop: CropBox) -> ImageInput:
    """Kiểm ảnh, xoay đúng chiều, cắt theo vùng khoanh, thu nhỏ, bỏ siêu dữ liệu, mã hoá PNG."""
    if not data:
        raise OcrError("Chưa có ảnh.")
    if len(data) > MAX_IMAGE_BYTES:
        raise OcrError("Ảnh quá lớn (tối đa 10 MB).", status_code=413)
    try:
        with Image.open(io.BytesIO(data)) as probe:
            fmt = probe.format
            width, height = probe.size
    except (UnidentifiedImageError, OSError):
        raise OcrError("Tệp không phải ảnh hoặc ảnh bị hỏng.", status_code=415) from None
    if fmt not in ALLOWED_FORMATS:
        raise OcrError("Chỉ nhận ảnh JPEG, PNG hoặc WEBP.", status_code=415)
    if width * height > MAX_IMAGE_PIXELS:
        raise OcrError("Ảnh có độ phân giải quá lớn.", status_code=413)

    try:
        with Image.open(io.BytesIO(data)) as source:
            # Ảnh điện thoại thường lưu chiều xoay trong EXIF; trình duyệt hiển thị đã xoay, nên
            # vùng khoanh được tính trên ảnh đã xoay.
            image = ImageOps.exif_transpose(source)
            image.load()
    except (OSError, ValueError, Image.DecompressionBombError):
        raise OcrError("Không đọc được ảnh.", status_code=415) from None

    width, height = image.size
    left, top = round(crop.x * width), round(crop.y * height)
    right = min(width, round((crop.x + crop.w) * width))
    bottom = min(height, round((crop.y + crop.h) * height))
    if right - left < MIN_CROP_PIXELS or bottom - top < MIN_CROP_PIXELS:
        raise OcrError("Vùng khoanh quá nhỏ. Hãy khoanh trọn cột STT và các cột điểm.")
    region = image.crop((left, top, right, bottom))
    region = region.convert("L" if region.mode in ("1", "L", "LA", "I", "I;16") else "RGB")
    region.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)
    buffer = io.BytesIO()
    region.save(buffer, format="PNG")  # ảnh mới, không mang theo EXIF hay siêu dữ liệu nào
    return ImageInput("image/png", buffer.getvalue())


# --- Gọi mô hình và đọc kết quả ----------------------------------------------------------------


@dataclass
class OcrRow:
    stt: int
    values: dict[str, str | None]  # cột điểm -> chuỗi đã chuẩn hoá (dấu chấm) hoặc None
    uncertain: list[str] = field(default_factory=list)  # các cột AI không chắc chắn


@dataclass
class OcrResult:
    rows: list[OcrRow]
    skipped_rows: int = 0
    problems: list[str] = field(default_factory=list)  # lời báo cho giáo viên


def user_message(columns: Sequence[str], first_stt: int = 1) -> str:
    score_cols = [c for c in columns if c != STT]
    order = ", ".join(COLUMN_NAMES_VI.get(c, c.upper()) for c in columns)
    numbering = (
        ""
        if STT in columns
        else (
            "Ảnh KHÔNG có cột STT: đánh `stt` theo thứ tự dòng học sinh từ trên xuống, dòng đầu "
            f"tiên là {first_stt}, kể cả dòng có mọi ô trống. "
        )
    )
    return (
        f"Ảnh có {len(columns)} cột, từ trái sang phải: {order}. {numbering}"
        f"Mỗi dòng trả về `stt` và `cells` gồm đúng {len(score_cols)} ô theo thứ tự: "
        + ", ".join(COLUMN_NAMES_VI.get(c, c.upper()) for c in score_cols)
        + ". Chỉ trả về JSON."
    )


def _json_object(text: str | None) -> dict[str, Any] | None:
    if not text:
        return None
    body = _FENCE.sub("", text.strip()).strip()
    start, end = body.find("{"), body.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        data = json.loads(body[start : end + 1])
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def normalize_cell(value: Any) -> tuple[str | None, bool]:
    """(giá trị chuẩn hoá, có đáng ngờ không). Số đọc được thì đổi dấu phẩy thành chấm."""
    if value is None:
        return None, False
    if isinstance(value, bool):
        return None, True
    if isinstance(value, (int, float)):
        value = format(value, "g")
    if not isinstance(value, str):
        return None, True
    text = " ".join(value.split())
    if not text or text in ("-", "—", "null", "None"):
        return None, False
    if _SCORE.fullmatch(text):
        return text.replace(",", "."), False
    # Chữ lạ (ký hiệu, chữ viết): giữ ngắn gọn để bước kiểm báo lỗi đúng ô, và coi là đáng ngờ.
    return text[:MAX_CELL_CHARS], True


def parse_reply(text: str | None, columns: Sequence[str]) -> OcrResult:
    """Đọc JSON mô hình trả về. Sai định dạng thì ném `LLMError` (coi như lỗi nhà cung cấp)."""
    data = _json_object(text)
    if data is None or not isinstance(data.get("rows"), list):
        raise LLMError("Mô hình đọc ảnh trả về sai định dạng.")
    score_cols = [c for c in columns if c != STT]
    result = OcrResult(rows=[])
    skipped = data.get("skipped_rows", 0)
    result.skipped_rows = skipped if isinstance(skipped, int) and skipped >= 0 else 0
    bad_rows = 0
    seen: set[int] = set()
    for entry in data["rows"][:MAX_ROWS]:
        stt = entry.get("stt") if isinstance(entry, dict) else None
        if isinstance(stt, str) and stt.strip().isdigit():
            stt = int(stt.strip())
        cells = entry.get("cells") if isinstance(entry, dict) else None
        if (
            not isinstance(stt, int)
            or isinstance(stt, bool)
            or stt < 1
            or not isinstance(cells, list)
        ):
            bad_rows += 1
            continue
        if stt in seen:
            result.problems.append(f"AI đọc được hai dòng cùng STT {stt}; chỉ giữ dòng đầu tiên.")
            continue
        seen.add(stt)
        flagged_idx = entry.get("uncertain") or []
        flagged = {i for i in flagged_idx if isinstance(i, int) and not isinstance(i, bool)}
        row = OcrRow(stt=stt, values={})
        if len(cells) != len(score_cols):
            result.problems.append(
                f"STT {stt}: AI đọc được {len(cells)} ô thay vì {len(score_cols)}; "
                "hãy so kỹ dòng này với ảnh."
            )
            row.uncertain = list(score_cols)
        for index, name in enumerate(score_cols):
            value, odd = normalize_cell(cells[index] if index < len(cells) else None)
            row.values[name] = value
            if (odd or index in flagged) and name not in row.uncertain:
                row.uncertain.append(name)
        result.rows.append(row)
    if bad_rows:
        result.skipped_rows += bad_rows
    if len(data["rows"]) > MAX_ROWS:
        result.problems.append(f"Ảnh có hơn {MAX_ROWS} dòng; chỉ đọc {MAX_ROWS} dòng đầu.")
    result.rows.sort(key=lambda r: r.stt)
    return result


def read_scores(
    provider: LLMProvider, image: ImageInput, columns: Sequence[str], first_stt: int = 1
) -> OcrResult:
    """Gửi vùng ảnh cho mô hình đọc ảnh và đọc kết quả. Ném `LLMError` khi lỗi."""
    messages = [
        Message("system", load_ocr_prompt()),
        Message("user", user_message(columns, first_stt), images=(image,)),
    ]
    started = time.monotonic()
    reply = provider.chat(messages, [])
    result = parse_reply(reply.text, columns)
    # Nhật ký không chứa ảnh hay điểm: chỉ số dòng và thời gian.
    logger.info(
        "Đọc ảnh sổ điểm: mô hình %s, %d dòng, %d ô đáng ngờ, %.1f giây",
        provider.model,
        len(result.rows),
        sum(len(r.uncertain) for r in result.rows),
        time.monotonic() - started,
    )
    return result


# --- Dựng bảng cho luồng nhập tệp ---------------------------------------------------------------


def build_grid(
    result: OcrResult, codes_in_order: Sequence[str], columns: Sequence[str]
) -> tuple[list[list[str]], list[str]]:
    """Bảng (dòng tiêu đề + mỗi dòng một học sinh) và lời báo cho giáo viên.

    `codes_in_order`: mã HS theo thứ tự danh sách lớp; STT n là em thứ n. STT ngoài danh sách vẫn
    được đưa vào bảng với "mã" là lời báo, để bước kiểm báo lỗi ở đúng dòng đó.
    """
    score_cols = [c for c in columns if c != STT]
    grid: list[list[str]] = [["Mã HS", *(column_label(c) for c in score_cols)]]
    notes: list[str] = [
        f"AI đã đọc {len(result.rows)} dòng từ ảnh. STT là thứ tự trong danh sách lớp của hệ thống "
        "(theo mã HS); họ tên lấy từ hệ thống. Hãy so từng điểm với ảnh trước khi xác nhận."
    ]
    # Dòng của STT n nằm ở dòng n + 1 của bảng (dòng trống được bỏ qua nhưng giữ số dòng), nên số
    # "Dòng" trong bản xem trước luôn là STT + 1, kể cả khi ảnh thiếu vài STT.
    last = max((row.stt for row in result.rows), default=0)
    grid += [[""] * (len(score_cols) + 1) for _ in range(last)]
    for row in result.rows:
        if row.stt <= len(codes_in_order):
            code = codes_in_order[row.stt - 1]
        else:
            code = f"STT {row.stt} (lớp chỉ có {len(codes_in_order)} em)"
        grid[row.stt] = [code, *((row.values.get(c) or "") for c in score_cols)]
    for row in result.rows:
        if row.uncertain:
            labels = ", ".join(column_label(c) for c in row.uncertain)
            notes.append(f"STT {row.stt}: AI không chắc chắn ở ô {labels}; hãy so với ảnh.")
    read = {row.stt for row in result.rows}
    missing = [n for n in range(1, len(codes_in_order) + 1) if n not in read]
    if missing and len(missing) < len(codes_in_order):
        shown = ", ".join(str(n) for n in missing[:15]) + ("…" if len(missing) > 15 else "")
        notes.append(
            f"Ảnh không có dòng cho STT {shown}: điểm của các em này giữ nguyên "
            '(cần bật "Cho phép nhập dở" nếu ảnh chỉ là một phần của lớp).'
        )
    if STT not in columns:
        notes.append(
            "Ảnh không có cột STT nên AI đánh số theo thứ tự dòng từ trên xuống. Hãy kiểm tra kỹ "
            "dòng đầu, dòng cuối và mọi chỗ có dòng trống: lệch một dòng là điểm vào nhầm em."
        )
    if result.skipped_rows:
        notes.append(f"AI bỏ qua {result.skipped_rows} dòng vì không đọc được STT.")
    notes += result.problems
    return grid, notes


# --- Giới hạn số lần gửi ảnh ---------------------------------------------------------------------


class RateLimiter:
    """Đếm số lần gọi của mỗi tài khoản trong 60 giây gần nhất (trong bộ nhớ của tiến trình)."""

    def __init__(self) -> None:
        self._calls: dict[int, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, user_id: int, per_minute: int, now: float | None = None) -> bool:
        moment = time.monotonic() if now is None else now
        with self._lock:
            calls = self._calls[user_id]
            while calls and moment - calls[0] >= 60:
                calls.popleft()
            if len(calls) >= per_minute:
                return False
            calls.append(moment)
            return True


rate_limiter = RateLimiter()
