"""Đánh giá nhập điểm từ ảnh (D-122, D-123): AI đọc đúng bao nhiêu ô, và sai mà KHÔNG báo bao nhiêu.

Chạy: `make eval-ocr` hoặc `python eval/ocr_eval.py [--dry-run] [--cases THƯ_MỤC] [--pages N]`.

Mỗi trang đi đúng đường của API: `ocr.prepare_image` (xoay, cắt vùng khoanh, bỏ siêu dữ liệu) rồi
`ocr.read_scores` (mô hình đọc ảnh thật, cấu hình như trợ lý: LLM_PROVIDER, LLM_VISION_MODEL...).

Hai nguồn trang:
- Mặc định: trang sổ điểm GIẢ LẬP, sinh tất định (cùng `--seed` là cùng ảnh), có cột họ tên giả bị
  khoanh bỏ như giáo viên làm. Bốn kiểu, mỗi kiểu `--pages` trang 20 dòng:
  `in` (chữ in rõ), `viet-tay` (chữ số lệch cỡ, nghiêng, mực xanh: mô phỏng chữ viết tay),
  `anh-chup` (nghiêng, mờ, nhiễu, sáng không đều, nén JPEG như ảnh điện thoại),
  `sua-chua` (ô trống, điểm bị gạch và viết điểm mới bên cạnh, dấu phẩy thập phân).
  Đây là ảnh tổng hợp, KHÔNG thay được ảnh thật: kết quả chỉ để so mô hình và phát hiện lỗi lớn.
- `--cases THƯ_MỤC`: ảnh chụp thật. Mỗi ảnh `ten.jpg` (hoặc .png) kèm `ten.json`:
  {"crop": {"x": 0.3, "y": 0.1, "w": 0.6, "h": 0.8}, "columns": ["stt", "tx1", "midterm", "final"],
   "first_stt": 1, "rows": [{"stt": 1, "cells": ["8", "7.5", null]}]}
  (`rows` là đáp án do người gõ lại từ ảnh; `cells` theo thứ tự cột điểm, không tính cột STT).

Chỉ số (DESIGN mục 12 chưa có dòng cho phần này; mục tiêu đề xuất ở D-123):
- Độ chính xác theo ô: ô đọc đúng / mọi ô của các dòng có trong đáp án. Mục tiêu ≥ 95%.
- Lỗi im lặng: ô đọc SAI mà AI không đánh dấu "không chắc chắn". Đây là lỗi nguy hiểm vì giáo viên
  dễ bỏ qua; mục tiêu ≤ 1% số ô. Ô sai nhưng được đánh dấu thì giáo viên đã được nhắc kiểm tra.
- Độ phủ dòng: dòng trong đáp án mà AI có trả về (theo STT).
- Tỉ lệ đánh dấu: % ô bị đánh dấu (quá cao thì giáo viên phải soát lại gần hết, mất ích lợi).

Mã thoát 0 nếu đạt hai mục tiêu đầu, 1 nếu chưa, 2 nếu thiếu điều kiện chạy hoặc có trang lỗi.
`--dry-run`: chỉ sinh ảnh và đáp án vào `eval/out/ocr/` để xem, không gọi mô hình.
"""

import argparse
import io
import json
import math
import random
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "backend"))

from PIL import Image, ImageDraw, ImageFilter, ImageFont  # noqa: E402

from app.assistant.llm import LLMError, LLMNotConfigured, LLMProvider  # noqa: E402
from app.imports import ocr  # noqa: E402

FONT = REPO_ROOT / "backend" / "app" / "reports" / "assets" / "NotoSans-Regular.ttf"
FONT_BOLD = REPO_ROOT / "backend" / "app" / "reports" / "assets" / "NotoSans-Bold.ttf"
OUT_DIR = REPO_ROOT / "eval" / "out" / "ocr"
STYLES = ("in", "viet-tay", "anh-chup", "sua-chua")
COLUMNS = ["stt", "tx1", "tx2", "tx3", "tx4", "midterm", "final"]
HEADERS = ["STT", "Họ và tên", "TX1", "TX2", "TX3", "TX4", "GK", "CK"]
ROWS_PER_PAGE = 20
ACCURACY_TARGET = 0.95
SILENT_TARGET = 0.01

# Họ tên GIẢ để trang trông như sổ thật; vùng khoanh luôn bỏ cột này.
FAMILY = ("Nguyễn", "Trần", "Lê", "Phạm", "Hoàng", "Vũ", "Đặng", "Bùi", "Đỗ", "Ngô")
MIDDLE = ("Văn", "Thị", "Minh", "Gia", "Ngọc", "Thu", "Đức", "Khánh", "Hải", "Bảo")
GIVEN = ("An", "Bình", "Chi", "Dũng", "Giang", "Hà", "Khoa", "Linh", "Nam", "Phúc", "Quân", "Vy")


@dataclass
class Page:
    """Một trang cần đọc: ảnh (byte), vùng khoanh, các cột trong vùng và đáp án."""

    name: str
    style: str
    data: bytes
    crop: ocr.CropBox
    columns: list[str]
    first_stt: int
    expected: dict[int, list[str | None]]  # STT -> ô điểm đúng (chuỗi chuẩn "7.5") hoặc None


@dataclass
class PageScore:
    cells: int = 0
    correct: int = 0
    wrong_flagged: int = 0
    wrong_silent: int = 0
    flagged: int = 0
    rows_expected: int = 0
    rows_found: int = 0
    extra_rows: int = 0
    mistakes: list[str] = field(default_factory=list)

    def add(self, other: "PageScore") -> None:
        for name in (
            "cells",
            "correct",
            "wrong_flagged",
            "wrong_silent",
            "flagged",
            "rows_expected",
            "rows_found",
            "extra_rows",
        ):
            setattr(self, name, getattr(self, name) + getattr(other, name))
        self.mistakes += other.mistakes


# --- Chấm một trang ------------------------------------------------------------------------------


def canonical(value: str | None) -> str | None:
    """Dạng chuẩn để so: "7,50", "7.5" là một; "8" và "8.0" là một; chữ lạ giữ nguyên."""
    if value is None or not str(value).strip():
        return None
    text = str(value).strip().replace(",", ".")
    try:
        return format(Decimal(text).normalize(), "f")
    except InvalidOperation:
        return text


def score_page(
    expected: dict[int, list[str | None]], result: ocr.OcrResult, columns: Sequence[str]
) -> PageScore:
    score_cols = [c for c in columns if c != ocr.STT]
    found = {row.stt: row for row in result.rows}
    score = PageScore(rows_expected=len(expected))
    score.extra_rows = len([stt for stt in found if stt not in expected])
    for stt, cells in sorted(expected.items()):
        row = found.get(stt)
        if row is not None:
            score.rows_found += 1
        for index, name in enumerate(score_cols):
            want = canonical(cells[index])
            got = canonical(row.values.get(name)) if row is not None else None
            is_flagged = row is not None and name in row.uncertain
            score.cells += 1
            score.flagged += is_flagged
            if row is not None and got == want:
                score.correct += 1
            elif is_flagged:
                score.wrong_flagged += 1
            else:
                score.wrong_silent += 1
                score.mistakes.append(f"STT {stt} {ocr.column_label(name)}: đúng {want}, AI {got}")
    return score


# --- Sinh trang giả lập -------------------------------------------------------------------------


def _font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(FONT_BOLD if bold else FONT), size)


def _score(rng: random.Random) -> str:
    value = min(10.0, max(0.0, rng.gauss(7.0, 1.6)))
    half = round(value * 2) / 2 if rng.random() < 0.7 else round(value, 1)
    text = f"{half:.1f}"
    return text[:-2] if text.endswith(".0") and rng.random() < 0.6 else text


def _draw_text(
    page: Image.Image,
    xy: tuple[int, int],
    text: str,
    *,
    style: str,
    rng: random.Random,
    size: int = 30,
) -> None:
    """Chữ in, hoặc từng ký tự lệch cỡ, lệch dòng, nghiêng như chữ viết tay."""
    if style != "viet-tay":
        ImageDraw.Draw(page).text(xy, text, font=_font(size), fill=(25, 25, 25), anchor="mm")
        return
    x, y = xy
    width = sum(int(size * (0.35 if ch in ".," else 0.62)) for ch in text)
    cursor = x - width // 2
    for ch in text:
        glyph_size = int(size * rng.uniform(0.92, 1.25))
        tile = Image.new("RGBA", (glyph_size * 2, glyph_size * 2), (0, 0, 0, 0))
        ink = (20 + rng.randint(0, 25), 40 + rng.randint(0, 30), 140 + rng.randint(0, 60), 255)
        ImageDraw.Draw(tile).text(
            (glyph_size, glyph_size), ch, font=_font(glyph_size), fill=ink, anchor="mm"
        )
        tile = tile.transform(
            tile.size, Image.Transform.AFFINE, (1, rng.uniform(-0.25, 0.1), 0, 0, 1, 0)
        ).rotate(rng.uniform(-9, 9), resample=Image.Resampling.BICUBIC)
        dx = int(size * (0.35 if ch in ".," else 0.62))
        position = (cursor + dx // 2 - glyph_size, y + rng.randint(-4, 4) - glyph_size)
        page.paste(tile, position, tile)
        cursor += dx


def synthetic_page(style: str, number: int, seed: int) -> Page:
    """Một trang sổ điểm giả lập: tiêu đề, cột STT, cột họ tên GIẢ, 4 cột TX, GK, CK."""
    rng = random.Random(f"{seed}-{style}-{number}")
    widths = [90, 430, 120, 120, 120, 120, 130, 130]
    left, top, header_h, row_h = 60, 170, 70, 62
    width = left * 2 + sum(widths)
    height = top + header_h + row_h * ROWS_PER_PAGE + 90
    page = Image.new("RGB", (width, height), (250, 248, 240))
    draw = ImageDraw.Draw(page)

    xs = [left]
    for w in widths:
        xs.append(xs[-1] + w)
    y_lines = [top, top + header_h] + [
        top + header_h + row_h * (i + 1) for i in range(ROWS_PER_PAGE)
    ]
    for x in xs:
        draw.line([(x, top), (x, y_lines[-1])], fill=(60, 60, 60), width=2)
    for y in y_lines:
        draw.line([(xs[0], y), (xs[-1], y)], fill=(60, 60, 60), width=2)
    for index, header in enumerate(HEADERS):
        draw.text(
            ((xs[index] + xs[index + 1]) // 2, top + header_h // 2),
            header,
            font=_font(28, True),
            fill=(20, 20, 20),
            anchor="mm",
        )

    first_stt = 1 + ROWS_PER_PAGE * (number % 2)  # trang chẵn lẻ: STT 1–20 hoặc 21–40
    expected: dict[int, list[str | None]] = {}
    # Ảnh chụp: trang lẻ viết tay, trang chẵn chữ in.
    hand = style in ("viet-tay", "sua-chua") or (style == "anh-chup" and number % 2 == 1)
    for row in range(ROWS_PER_PAGE):
        stt = first_stt + row
        cy = top + header_h + row_h * row + row_h // 2
        name = f"{rng.choice(FAMILY)} {rng.choice(MIDDLE)} {rng.choice(GIVEN)}"
        draw.text(
            (xs[0] + widths[0] // 2, cy), str(stt), font=_font(28), fill=(20, 20, 20), anchor="mm"
        )
        draw.text((xs[1] + 16, cy), name, font=_font(28), fill=(20, 20, 20), anchor="lm")
        cells: list[str | None] = []
        for column in range(6):
            cx = (xs[column + 2] + xs[column + 3]) // 2
            value: str | None = _score(rng)
            if style == "sua-chua" and rng.random() < 0.12:
                value = None  # ô trống
            elif style == "sua-chua" and rng.random() < 0.1:
                wrong = _score(rng)
                _draw_text(page, (cx - 28, cy), wrong, style="viet-tay", rng=rng, size=24)
                draw.line([(cx - 55, cy + 8), (cx, cy - 8)], fill=(30, 30, 160), width=3)
                draw.line([(cx - 55, cy - 8), (cx, cy + 8)], fill=(30, 30, 160), width=3)
                _draw_text(
                    page, (cx + 30, cy), value.replace(".", ","), style="viet-tay", rng=rng, size=26
                )
                cells.append(value)
                continue
            if value is not None:
                shown = value.replace(".", ",") if rng.random() < 0.5 else value
                _draw_text(page, (cx, cy), shown, style="viet-tay" if hand else "in", rng=rng)
            cells.append(value)
        expected[stt] = cells

    crop_px = (xs[2] - 8, top + header_h + 4, xs[-1] + 8, y_lines[-1] + 6)  # chỉ cột điểm
    columns = [c for c in COLUMNS if c != ocr.STT]
    if number % 2 == 0:
        # Trang chẵn: bản "phiếu ghi điểm" với cột STT bên phải để khoanh liền STT + điểm. Mô phỏng
        # bằng cách chép cột STT sang sát cột TX1 (cột họ tên vẫn nằm ngoài vùng khoanh).
        strip = page.crop((xs[0], top, xs[1], y_lines[-1]))
        wide = Image.new("RGB", (width + widths[0], height), (250, 248, 240))
        wide.paste(page.crop((0, 0, xs[2], height)), (0, 0))
        wide.paste(strip, (xs[2], top))
        wide.paste(page.crop((xs[2], 0, width, height)), (xs[2] + widths[0], 0))
        page = wide
        width += widths[0]
        crop_px = (xs[2] - 8, top + header_h + 4, xs[-1] + widths[0] + 8, y_lines[-1] + 6)
        columns = list(COLUMNS)

    ImageDraw.Draw(page).text(
        (page.width // 2, 60),
        "SỔ GHI ĐIỂM - MÔN TOÁN",
        font=_font(40, True),
        fill=(20, 20, 20),
        anchor="mm",
    )
    ImageDraw.Draw(page).text(
        (page.width // 2, 115),
        f"Lớp 11A{number % 3 + 1} - Học kỳ I (trang giả lập)",
        font=_font(28),
        fill=(40, 40, 40),
        anchor="mm",
    )
    if style == "anh-chup":
        page = _as_photo(page, rng)
        crop_px = (crop_px[0] - 12, crop_px[1] - 20, crop_px[2] + 20, crop_px[3] + 20)
    buffer = io.BytesIO()
    page.save(buffer, format="JPEG", quality=55 if style == "anh-chup" else 90)
    w, h = page.size
    crop = ocr.CropBox(
        max(0, crop_px[0]) / w,
        max(0, crop_px[1]) / h,
        (min(w, crop_px[2]) - max(0, crop_px[0])) / w,
        (min(h, crop_px[3]) - max(0, crop_px[1])) / h,
    )
    return Page(
        name=f"{style}-{number:02d}",
        style=style,
        data=buffer.getvalue(),
        crop=crop,
        columns=columns,
        first_stt=first_stt,
        expected=expected,
    )


def _as_photo(page: Image.Image, rng: random.Random) -> Image.Image:
    """Nghiêng nhẹ, ánh sáng không đều, mờ, nhiễu: gần với ảnh chụp điện thoại."""
    page = page.rotate(
        rng.uniform(-2.0, 2.0),
        expand=False,
        fillcolor=(120, 115, 105),
        resample=Image.Resampling.BICUBIC,
    )
    w, h = page.size
    shade = Image.linear_gradient("L").resize((w, h)).rotate(rng.choice([0, 90, 180, 270]))
    shade = shade.point(lambda v: 165 + v * 90 // 255)
    page = Image.composite(page, Image.new("RGB", (w, h), (0, 0, 0)), shade)
    page = page.filter(ImageFilter.GaussianBlur(rng.uniform(0.6, 1.3)))
    # Nhiễu lấy từ `rng` (không dùng Image.effect_noise) để cùng seed luôn cho cùng ảnh.
    noise = Image.frombytes("L", (w, h), rng.randbytes(w * h)).convert("RGB")
    return Image.blend(page, noise, 0.06)


def real_pages(folder: Path) -> list[Page]:
    pages: list[Page] = []
    for image_path in sorted(
        [*folder.glob("*.jpg"), *folder.glob("*.jpeg"), *folder.glob("*.png")]
    ):
        key_path = image_path.with_suffix(".json")
        if not key_path.exists():
            print(f"Bỏ qua {image_path.name}: thiếu {key_path.name}", file=sys.stderr)
            continue
        key = json.loads(key_path.read_text(encoding="utf-8"))
        columns = ocr.parse_columns(json.dumps(key["columns"]), tx_count=9)
        pages.append(
            Page(
                name=image_path.stem,
                style="anh-that",
                data=image_path.read_bytes(),
                crop=ocr.CropBox.parse(json.dumps(key["crop"])),
                columns=columns,
                first_stt=int(key.get("first_stt", 1)),
                expected={int(r["stt"]): list(r["cells"]) for r in key["rows"]},
            )
        )
    return pages


# --- Chạy ---------------------------------------------------------------------------------------


def percent(part: int, whole: int) -> str:
    return f"{part}/{whole} = {100 * part / whole:.1f}%" if whole else "—"


def evaluate(provider: LLMProvider, pages: Sequence[Page]) -> tuple[dict[str, PageScore], int]:
    by_style: dict[str, PageScore] = {}
    errors = 0
    for page in pages:
        image = ocr.prepare_image(page.data, page.crop)
        try:
            result = ocr.read_scores(provider, image, page.columns, page.first_stt)
        except LLMError as error:
            errors += 1
            print(f"  {page.name}: LỖI GỌI MÔ HÌNH ({error}), không tính vào tỉ lệ")
            continue
        score = score_page(page.expected, result, page.columns)
        by_style.setdefault(page.style, PageScore()).add(score)
        print(
            f"  {page.name}: đúng {percent(score.correct, score.cells)}, "
            f"sai im lặng {score.wrong_silent}, sai có đánh dấu {score.wrong_flagged}, "
            f"dòng {score.rows_found}/{score.rows_expected}"
        )
        for mistake in score.mistakes[:5]:
            print(f"      {mistake}")
    return by_style, errors


def main(argv: Sequence[str] | None = None) -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    parser = argparse.ArgumentParser(description="Đánh giá nhập điểm từ ảnh.")
    parser.add_argument("--cases", type=Path, help="thư mục ảnh thật kèm đáp án .json")
    parser.add_argument("--pages", type=int, default=2, help="số trang giả lập mỗi kiểu")
    parser.add_argument("--seed", type=int, default=2026)
    parser.add_argument("--out", type=Path, default=OUT_DIR)
    parser.add_argument("--dry-run", action="store_true", help="chỉ sinh ảnh, không gọi mô hình")
    args = parser.parse_args(argv)

    if args.cases:
        pages = real_pages(args.cases)
    else:
        pages = [synthetic_page(s, n, args.seed) for s in STYLES for n in range(args.pages)]
    if not pages:
        print("Không có trang nào để đánh giá.", file=sys.stderr)
        return 2
    print(f"{len(pages)} trang, {sum(len(p.expected) for p in pages)} dòng.")

    if args.dry_run:
        args.out.mkdir(parents=True, exist_ok=True)
        for page in pages:
            (args.out / f"{page.name}.jpg").write_bytes(page.data)
            region = ocr.prepare_image(page.data, page.crop)
            (args.out / f"{page.name}-vung-gui-AI.png").write_bytes(region.data)
            key = {
                "crop": vars(page.crop),
                "columns": page.columns,
                "first_stt": page.first_stt,
                "rows": [{"stt": s, "cells": c} for s, c in page.expected.items()],
            }
            (args.out / f"{page.name}.json").write_text(
                json.dumps(key, ensure_ascii=False), encoding="utf-8"
            )
        print(f"--dry-run: đã ghi ảnh, vùng gửi AI và đáp án vào {args.out}; chưa gọi mô hình.")
        return 0

    from app.assistant.providers import get_vision_provider

    try:
        provider = get_vision_provider()
    except LLMNotConfigured as error:
        print(f"Chưa cấu hình mô hình đọc ảnh: {error}", file=sys.stderr)
        return 2

    by_style, errors = evaluate(provider, pages)
    total = PageScore()
    print(f"\nMô hình: {provider.model}")
    for style, score in by_style.items():
        total.add(score)
        print(
            f"  {style}: đúng {percent(score.correct, score.cells)}; "
            f"sai im lặng {percent(score.wrong_silent, score.cells)}; "
            f"đánh dấu {percent(score.flagged, score.cells)}"
        )
    accuracy = total.correct / total.cells if total.cells else 0.0
    silent = total.wrong_silent / total.cells if total.cells else 1.0
    print(f"Độ chính xác theo ô: {percent(total.correct, total.cells)} (mục tiêu ≥ 95%)")
    print(f"Lỗi im lặng: {percent(total.wrong_silent, total.cells)} (mục tiêu ≤ 1%)")
    print(f"Sai nhưng có đánh dấu: {percent(total.wrong_flagged, total.cells)}")
    print(f"Ô bị đánh dấu: {percent(total.flagged, total.cells)}")
    print(
        f"Độ phủ dòng: {percent(total.rows_found, total.rows_expected)}; dòng thừa: "
        f"{total.extra_rows}"
    )
    if errors:
        print(f"KHÔNG ĐẦY ĐỦ: {errors} trang lỗi gọi mô hình.")
        return 2
    passed = accuracy >= ACCURACY_TARGET and silent <= SILENT_TARGET
    print(f"Kết luận: {'ĐẠT' if passed else 'CHƯA ĐẠT'}")
    if math.isclose(accuracy, 0.0):
        print("Mô hình không đọc được ô nào: kiểm tra mô hình có đọc ảnh không (LLM_VISION_MODEL).")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
