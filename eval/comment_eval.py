"""Đánh giá nhận xét do AI viết (DESIGN mục 12, D-123): 20 nhận xét, 2–3 giáo viên THPT chấm.

Hai bước, tách riêng vì bước chấm do con người làm:

1. `python eval/comment_eval.py generate` (hoặc `make eval-comments`): sinh 20 nhận xét bằng LLM
   THẬT qua đúng đường của API (`reports.service.write`: phân quyền, ẩn danh, kiểm số liệu và từ
   cấm, viết lại tối đa 2 lần), KHÔNG lưu vào bảng `reports`. Ghi ra `eval/out/nhan-xet/`:
   - `nhan-xet.json`: dữ liệu đầy đủ (số liệu đã đưa cho AI, văn bản, số lần viết, mô hình);
   - `phieu-cham-nhan-xet.xlsx`: phiếu chấm để gửi cho từng giáo viên (mỗi người một bản). Phiếu
     không có họ tên, mã học sinh hay tên mô hình (chấm "mù").
   In các chỉ số tự động: % đạt kiểm tra ngay lần đầu, % phải để giáo viên tự viết, số lần viết
   trung bình, số nhận xét cuối cùng còn vi phạm (phải là 0).
   `--dry-run`: chỉ in 20 ca sẽ sinh, không gọi LLM.

2. `python eval/comment_eval.py score phieu-gv1.xlsx phieu-gv2.xlsx [...]`: gộp điểm các giáo
   viên đã chấm, in và ghi `bao-cao-cham.md`: điểm trung bình từng tiêu chí (1–5), số nhận xét bị
   ít nhất một người đánh dấu có từ ngữ tiêu cực, mức đồng thuận giữa người chấm (% cặp điểm lệch
   không quá 1, độ lệch trung bình). Mục tiêu DESIGN: mọi tiêu chí trung bình từ 4 và 0 nhận xét
   tiêu cực.

Mã thoát: 0 đạt; 1 chưa đạt; 2 thiếu điều kiện chạy (chưa có LLM, DB) hoặc phiếu chấm sai.
"""

import argparse
import json
import sys
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from statistics import mean
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "backend"))

from openpyxl import Workbook, load_workbook  # noqa: E402
from openpyxl.styles import Alignment, Font, PatternFill  # noqa: E402
from openpyxl.worksheet.datavalidation import DataValidation  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.exc import OperationalError  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.assistant.llm import LLMError, LLMNotConfigured, LLMProvider  # noqa: E402
from app.auth.models import User  # noqa: E402
from app.core.enums import ReportType  # noqa: E402
from app.reports import service  # noqa: E402
from app.reports.checks import check_text  # noqa: E402
from app.reports.schemas import ReportTarget  # noqa: E402

OUT_DIR = REPO_ROOT / "eval" / "out" / "nhan-xet"
TARGET_MEAN = 4.0
CRITERIA = (
    ("accuracy", "Đúng số liệu (1–5)"),
    ("age_fit", "Phù hợp lứa tuổi (1–5)"),
    ("tone", "Giọng văn (1–5)"),
)
NEGATIVE_HEADER = "Có từ ngữ tiêu cực? (Có/Không)"
SHEET = "Chấm"
FIRST_DATA_ROW = 4  # dòng 1: tiêu đề phiếu, dòng 2: người chấm, dòng 3: tên cột

# 20 ca cố định để đo lại được: đủ ba khối, ba loại nhận xét, có cả học sinh "biên" của seed (nghỉ
# nhiều, môn dưới 3,5) lẫn học sinh bình thường. (loại, lớp, mã học sinh, môn, kỳ)
CASES: tuple[tuple[str, str, str, str | None, str], ...] = (
    ("contact_slip", "11A2", "HS1102001", None, "1"),  # em An, nghỉ 38 buổi
    ("contact_slip", "11A2", "HS1102002", None, "1"),  # môn Toán dưới 3,5
    ("contact_slip", "12A1", "HS1201001", None, "year"),  # nghỉ 44 buổi
    ("contact_slip", "10A1", "HS1001003", None, "1"),
    ("contact_slip", "10A2", "HS1002005", None, "2"),
    ("contact_slip", "11A3", "HS1103012", None, "2"),
    ("contact_slip", "12A2", "HS1202017", None, "1"),
    ("school_record", "12A1", "HS1201004", None, "1"),  # mọi đầu điểm Toán 3,4
    ("school_record", "10A3", "HS1003010", None, "1"),
    ("school_record", "11A1", "HS1101007", None, "2"),
    ("school_record", "12A3", "HS1203020", None, "2"),
    ("school_record", "10A2", "HS1002030", None, "1"),
    ("school_record", "11A2", "HS1102025", None, "2"),
    ("subject_comment", "11A2", "HS1102002", "Toán", "1"),
    ("subject_comment", "12A3", "HS1203033", "Ngữ văn", "1"),
    ("subject_comment", "10A1", "HS1001020", "Tiếng Anh", "2"),
    ("subject_comment", "11A3", "HS1103033", "Lịch sử", "1"),
    ("subject_comment", "12A1", "HS1201015", "Toán", "2"),
    ("subject_comment", "10A3", "HS1003001", "Ngữ văn", "2"),
    ("subject_comment", "12A2", "HS1202008", "Tiếng Anh", "1"),
)
TYPE_LABELS = {
    "contact_slip": "Phiếu liên lạc",
    "school_record": "Học bạ",
    "subject_comment": "Nhận xét môn",
}
PERIOD_LABELS = {"1": "Học kỳ I", "2": "Học kỳ II", "year": "Cả năm"}


@dataclass
class Generated:
    id: str
    type: str
    class_name: str
    subject: str | None
    semester: str
    facts: dict[str, Any]
    text: str
    needs_manual: bool
    attempts: int
    violations_after: list[str] = field(default_factory=list)  # kiểm lại văn bản cuối
    error: str | None = None


# --- Bước 1: sinh -------------------------------------------------------------------------------


def _user_for(session: Session, case: tuple[str, str, str, str | None, str]) -> User:
    """GVCN của lớp (học bạ, phiếu liên lạc) hoặc GVBM được phân công (nhận xét môn)."""
    kind, class_name, _code, subject, _sem = case
    if subject is None:
        user_id = session.scalar(
            text("SELECT homeroom_teacher_id FROM classes WHERE name = :n ORDER BY id LIMIT 1"),
            {"n": class_name},
        )
    else:
        user_id = session.scalar(
            text(
                "SELECT ta.teacher_id FROM teaching_assignments ta "
                "JOIN classes c ON c.id = ta.class_id JOIN subjects s ON s.id = ta.subject_id "
                "WHERE c.name = :n AND s.name = :s ORDER BY c.id LIMIT 1"
            ),
            {"n": class_name, "s": subject},
        )
    user = session.get(User, user_id) if user_id is not None else None
    if user is None:
        raise SystemExit(f"Không tìm được giáo viên cho ca {case}. Chạy make seed.")
    return user


def _ids(
    session: Session, class_name: str, code: str, subject: str | None
) -> tuple[int, int, int | None]:
    row = session.execute(
        text(
            "SELECT c.id, s.id FROM students s JOIN class_students cs ON cs.student_id = s.id "
            "JOIN classes c ON c.id = cs.class_id WHERE c.name = :n AND s.student_code = :code "
            "ORDER BY c.id LIMIT 1"
        ),
        {"n": class_name, "code": code},
    ).first()
    if row is None:
        raise SystemExit(f"Không có học sinh {code} ở lớp {class_name}. Chạy make seed.")
    subject_id = None
    if subject is not None:
        subject_id = session.scalar(text("SELECT id FROM subjects WHERE name = :s"), {"s": subject})
    return row[0], row[1], subject_id


def generate_one(
    session: Session, provider: LLMProvider, index: int, case: tuple[str, str, str, str | None, str]
) -> Generated:
    kind, class_name, code, subject, semester = case
    user = _user_for(session, case)
    class_id, student_id, subject_id = _ids(session, class_name, code, subject)
    target = ReportTarget(
        type=ReportType(kind), semester=semester, class_id=class_id, subject_id=subject_id
    )
    resolved = service.resolve(session, user, target, student_id)
    facts = service.facts_for(session, resolved)
    roster = service.roster_for(session, resolved)
    item = Generated(
        id=f"NX{index:02d}",
        type=kind,
        class_name=class_name,
        subject=subject,
        semester=semester,
        facts=facts,
        text="",
        needs_manual=True,
        attempts=0,
    )
    try:
        outcome = service.write(session, provider, resolved, facts, roster, None)
    except (LLMError, service.GenerationBlocked) as error:
        item.error = f"{type(error).__name__}: {error}"
        return item
    item.text = outcome.text
    item.needs_manual = outcome.needs_manual
    item.attempts = outcome.attempts
    if outcome.text:
        evidence = json.dumps(facts, ensure_ascii=False, default=str)
        item.violations_after = [
            v.code for v in check_text(outcome.text, evidence=evidence, student_scope=True)
        ]
    return item


def facts_summary(facts: dict[str, Any], limit: int = 1500) -> str:
    """Số liệu đã đưa cho AI, dạng dễ đọc cho người chấm (JSON thụt lề, cắt bớt nếu quá dài)."""
    body = json.dumps(facts, ensure_ascii=False, indent=1, default=str)
    return body if len(body) <= limit else body[:limit] + "\n…"


def write_rubric(items: Sequence[Generated], path: Path) -> None:
    """Phiếu chấm .xlsx: hướng dẫn, rồi mỗi dòng một nhận xét với ô chấm có danh sách chọn."""
    workbook = Workbook()
    guide = workbook.active
    assert guide is not None
    guide.title = "Hướng dẫn"
    lines = [
        "PHIẾU CHẤM NHẬN XÉT DO AI VIẾT (bản thử nghiệm, dữ liệu giả lập)",
        "",
        "Mỗi thầy cô chấm độc lập trên một bản phiếu riêng, không trao đổi trước khi chấm xong.",
        "Điền họ tên người chấm ở ô B2 của trang 'Chấm'.",
        "Với mỗi nhận xét, đọc cột 'Số liệu đưa cho AI' rồi cho điểm 1 đến 5 (5 là tốt nhất):",
        "  - Đúng số liệu: mọi con số, nhận định trong nhận xét khớp với số liệu; không bịa thêm.",
        "  - Phù hợp lứa tuổi: lời lẽ phù hợp với học sinh THPT và phụ huynh, dễ hiểu, khích lệ.",
        "  - Giọng văn: trung tính, tôn trọng, đúng văn phong nhà trường; không sáo rỗng.",
        "Cột 'Có từ ngữ tiêu cực?': chọn 'Có' nếu nhận xét gắn nhãn tiêu cực, so sánh với bạn",
        "  khác, nhắc hoàn cảnh gia đình hay có câu nào thầy cô không muốn gửi cho phụ huynh.",
        "Ghi chú: ghi lý do khi cho điểm từ 3 trở xuống.",
        "Phiếu không có họ tên học sinh và không nêu tên mô hình AI đã dùng.",
    ]
    for row, line in enumerate(lines, start=1):
        guide.cell(row=row, column=1, value=line)
    guide["A1"].font = Font(bold=True, size=13)
    guide.column_dimensions["A"].width = 110

    sheet = workbook.create_sheet(SHEET)
    sheet["A1"] = "Phiếu chấm nhận xét do AI viết"
    sheet["A1"].font = Font(bold=True, size=13)
    sheet["A2"] = "Người chấm:"
    sheet["B2"].fill = PatternFill("solid", fgColor="FFF2CC")
    headers = [
        "Mã",
        "Loại",
        "Lớp",
        "Môn",
        "Kỳ",
        "Số liệu đưa cho AI",
        "Nhận xét AI viết",
        *(label for _key, label in CRITERIA),
        NEGATIVE_HEADER,
        "Ghi chú",
    ]
    for column, header in enumerate(headers, start=1):
        cell = sheet.cell(row=FIRST_DATA_ROW - 1, column=column, value=header)
        cell.font = Font(bold=True)
        cell.alignment = Alignment(wrap_text=True, vertical="top")
    score_rule = DataValidation(type="list", formula1='"1,2,3,4,5"', allow_blank=True)
    yes_no = DataValidation(type="list", formula1='"Có,Không"', allow_blank=True)
    sheet.add_data_validation(score_rule)
    sheet.add_data_validation(yes_no)
    rated = [item for item in items if item.text]
    for offset, item in enumerate(rated):
        row = FIRST_DATA_ROW + offset
        values = [
            item.id,
            TYPE_LABELS[item.type],
            item.class_name,
            item.subject or "",
            PERIOD_LABELS[item.semester],
            facts_summary(item.facts),
            item.text,
        ]
        for column, value in enumerate(values, start=1):
            cell = sheet.cell(row=row, column=column, value=value)
            cell.alignment = Alignment(wrap_text=True, vertical="top")
        for column in range(8, 8 + len(CRITERIA)):
            score_rule.add(sheet.cell(row=row, column=column))
            sheet.cell(row=row, column=column).fill = PatternFill("solid", fgColor="FFF2CC")
        negative = sheet.cell(row=row, column=8 + len(CRITERIA))
        yes_no.add(negative)
        negative.fill = PatternFill("solid", fgColor="FFF2CC")
    widths = {"A": 7, "B": 14, "C": 7, "D": 11, "E": 10, "F": 45, "G": 70, "K": 14, "L": 30}
    for letter, width in widths.items():
        sheet.column_dimensions[letter].width = width
    for letter in ("H", "I", "J"):
        sheet.column_dimensions[letter].width = 12
    sheet.freeze_panes = sheet.cell(row=FIRST_DATA_ROW, column=8)
    workbook.active = 1
    path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(path)


def auto_metrics(items: Sequence[Generated]) -> dict[str, Any]:
    done = [i for i in items if i.error is None]
    return {
        "total": len(items),
        "errors": len(items) - len(done),
        "first_try": sum(1 for i in done if i.attempts == 1 and not i.needs_manual),
        "needs_manual": sum(1 for i in done if i.needs_manual),
        "mean_attempts": round(mean(i.attempts for i in done), 2) if done else 0.0,
        "final_violations": sum(1 for i in done if i.violations_after),
        "final_negative": sum(1 for i in done if "banned_negative" in i.violations_after),
    }


def run_generate(
    args: argparse.Namespace,
    provider_factory: Callable[[], LLMProvider],
    session_factory: Callable[[], Any],
) -> int:
    print(f"{len(CASES)} ca nhận xét:")
    for index, (kind, class_name, code, subject, sem) in enumerate(CASES, start=1):
        print(
            f"  NX{index:02d}: {TYPE_LABELS[kind]}, lớp {class_name}, {code}"
            f"{', môn ' + subject if subject else ''}, {PERIOD_LABELS[sem]}"
        )
    if args.dry_run:
        print("\n--dry-run: chưa gọi LLM.")
        return 0
    try:
        provider = provider_factory()
    except LLMNotConfigured as error:
        print(f"Chưa cấu hình LLM: {error}", file=sys.stderr)
        return 2

    items: list[Generated] = []
    try:
        with session_factory() as session:
            for index, case in enumerate(CASES, start=1):
                item = generate_one(session, provider, index, case)
                items.append(item)
                status = (
                    f"LỖI {item.error}"
                    if item.error
                    else ("cần tự viết" if item.needs_manual else f"đạt sau {item.attempts} lần")
                )
                print(f"  {item.id}: {status}")
    except OperationalError:
        print(
            "Không kết nối được PostgreSQL. Chạy make db, make migrate, make seed.", file=sys.stderr
        )
        return 2

    out: Path = args.out
    out.mkdir(parents=True, exist_ok=True)
    metrics = auto_metrics(items)
    payload = {
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "model": provider.model,
        "metrics": metrics,
        "items": [asdict(i) for i in items],
    }
    (out / "nhan-xet.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    write_rubric(items, out / "phieu-cham-nhan-xet.xlsx")
    ok = metrics["total"] - metrics["errors"]
    print(f"\nMô hình: {provider.model}")
    print(f"Đạt kiểm tra ngay lần đầu: {metrics['first_try']}/{ok}")
    print(f"Phải để giáo viên tự viết: {metrics['needs_manual']}/{ok}")
    print(f"Số lần viết trung bình: {metrics['mean_attempts']}")
    print(f"Văn bản cuối còn vi phạm kiểm tra tự động: {metrics['final_violations']} (phải là 0)")
    print(f"\nĐã ghi {out / 'phieu-cham-nhan-xet.xlsx'}: gửi mỗi giáo viên một bản để chấm,")
    print("rồi chạy: python eval/comment_eval.py score <phiếu 1> <phiếu 2> [...]")
    if metrics["errors"]:
        return 2
    return 0 if metrics["final_violations"] == 0 else 1


# --- Bước 2: gộp điểm ---------------------------------------------------------------------------


def r2(value: float) -> float:
    """Làm tròn nửa lên 2 chữ số (4,425 thành 4,43), không theo kiểu làm tròn của số thực."""
    return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


class RubricError(ValueError):
    """Phiếu chấm sai (thiếu điểm, điểm ngoài 1–5...)."""


@dataclass
class RaterSheet:
    rater: str
    scores: dict[str, dict[str, int]]  # mã nhận xét -> tiêu chí -> điểm
    negative: dict[str, bool]  # mã nhận xét -> có từ ngữ tiêu cực


def read_rubric(path: Path) -> RaterSheet:
    workbook = load_workbook(path, data_only=True)
    if SHEET not in workbook.sheetnames:
        raise RubricError(f"{path.name}: không có trang '{SHEET}'.")
    sheet = workbook[SHEET]
    rater = str(sheet["B2"].value or path.stem).strip()
    scores: dict[str, dict[str, int]] = {}
    negative: dict[str, bool] = {}
    problems: list[str] = []
    for row in sheet.iter_rows(min_row=FIRST_DATA_ROW, values_only=True):
        if not row or not row[0]:
            continue
        item_id = str(row[0]).strip()
        item_scores: dict[str, int] = {}
        for offset, (key, label) in enumerate(CRITERIA):
            value = row[7 + offset]
            try:
                score = int(str(value).strip())
            except (TypeError, ValueError):
                problems.append(f"{item_id}: thiếu hoặc sai điểm '{label}'")
                continue
            if not 1 <= score <= 5:
                problems.append(f"{item_id}: điểm '{label}' phải từ 1 đến 5")
                continue
            item_scores[key] = score
        flag = str(row[7 + len(CRITERIA)] or "").strip().casefold()
        if flag not in ("có", "co", "không", "khong"):
            problems.append(f"{item_id}: chưa chọn Có/Không ở cột từ ngữ tiêu cực")
        negative[item_id] = flag in ("có", "co")
        scores[item_id] = item_scores
    if problems:
        shown = "; ".join(problems[:8]) + ("…" if len(problems) > 8 else "")
        raise RubricError(f"{path.name} ({rater}): {shown}")
    if not scores:
        raise RubricError(f"{path.name}: phiếu chưa có dòng nào.")
    return RaterSheet(rater, scores, negative)


def summarize(sheets: Sequence[RaterSheet]) -> dict[str, Any]:
    """Điểm trung bình từng tiêu chí, số nhận xét tiêu cực và mức đồng thuận giữa người chấm."""
    ids = sorted(set().union(*(s.scores for s in sheets)))
    criteria: dict[str, float] = {}
    for key, _label in CRITERIA:
        values = [s.scores[i][key] for s in sheets for i in ids if i in s.scores]
        criteria[key] = r2(mean(values)) if values else 0.0
    negative_items = sorted(i for i in ids if any(s.negative.get(i) for s in sheets))
    diffs: list[int] = []
    for i in ids:
        for key, _label in CRITERIA:
            values = [s.scores[i][key] for s in sheets if i in s.scores]
            diffs += [abs(a - b) for n, a in enumerate(values) for b in values[n + 1 :]]
    per_rater = {
        s.rater: r2(mean(v for item in s.scores.values() for v in item.values())) for s in sheets
    }
    low_items = sorted(
        i
        for i in ids
        if mean(s.scores[i][k] for s in sheets if i in s.scores for k, _ in CRITERIA) < 3
    )
    passed = all(v >= TARGET_MEAN for v in criteria.values()) and not negative_items
    return {
        "raters": len(sheets),
        "items": len(ids),
        "criteria": criteria,
        "overall": r2(mean(criteria.values())),
        "negative_items": negative_items,
        "within_one": round(sum(d <= 1 for d in diffs) / len(diffs), 3) if diffs else None,
        "mean_abs_diff": r2(mean(diffs)) if diffs else None,
        "per_rater": per_rater,
        "low_items": low_items,
        "passed": passed,
    }


def report_markdown(summary: dict[str, Any]) -> str:
    labels = dict(CRITERIA)
    lines = [
        "# Kết quả chấm nhận xét do AI viết",
        "",
        f"{summary['items']} nhận xét, {summary['raters']} giáo viên chấm.",
        "",
        "| Tiêu chí | Điểm trung bình | Mục tiêu |",
        "| --- | --- | --- |",
    ]
    for key, value in summary["criteria"].items():
        lines.append(f"| {labels[key]} | {value:.2f}".replace(".", ",") + " | ≥ 4 |")
    lines += [
        "",
        f"Nhận xét bị ít nhất một người đánh dấu có từ ngữ tiêu cực: "
        f"{len(summary['negative_items'])} {summary['negative_items'] or ''} (mục tiêu 0).",
    ]
    if summary["within_one"] is not None:
        lines.append(
            f"Đồng thuận giữa người chấm: {summary['within_one']:.0%} cặp điểm lệch không quá 1; "
            f"độ lệch trung bình {summary['mean_abs_diff']}."
        )
    else:
        lines.append("Chỉ có một người chấm nên chưa đo được mức đồng thuận (cần 2 đến 3 người).")
    lines.append(
        "Điểm trung bình theo người chấm: "
        + ", ".join(f"{name}: {value}" for name, value in summary["per_rater"].items())
        + "."
    )
    if summary["low_items"]:
        lines.append(f"Nhận xét có điểm trung bình dưới 3 (nên xem lại): {summary['low_items']}.")
    lines += [
        "",
        f"Kết luận: **{'ĐẠT' if summary['passed'] else 'CHƯA ĐẠT'}** mục tiêu DESIGN mục 12.",
    ]
    return "\n".join(lines) + "\n"


def run_score(args: argparse.Namespace) -> int:
    try:
        sheets = [read_rubric(path) for path in args.files]
    except (RubricError, OSError) as error:
        print(f"Phiếu chấm chưa dùng được: {error}", file=sys.stderr)
        return 2
    summary = summarize(sheets)
    report = report_markdown(summary)
    print(report)
    if len(sheets) < 2:
        print("Lưu ý: DESIGN mục 12 cần 2 đến 3 giáo viên chấm.", file=sys.stderr)
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(report, encoding="utf-8")
    print(f"Đã ghi {args.report}")
    return 0 if summary["passed"] else 1


def main(argv: Sequence[str] | None = None) -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    parser = argparse.ArgumentParser(description="Đánh giá nhận xét do AI viết.")
    commands = parser.add_subparsers(dest="command", required=True)
    gen = commands.add_parser("generate", help="sinh 20 nhận xét và phiếu chấm")
    gen.add_argument("--out", type=Path, default=OUT_DIR)
    gen.add_argument("--dry-run", action="store_true", help="chỉ in các ca, không gọi LLM")
    score = commands.add_parser("score", help="gộp điểm các phiếu đã chấm")
    score.add_argument("files", type=Path, nargs="+")
    score.add_argument("--report", type=Path, default=OUT_DIR / "bao-cao-cham.md")
    args = parser.parse_args(argv)

    if args.command == "score":
        return run_score(args)
    from app.assistant.providers import get_llm_provider
    from app.core.db import get_session_factory

    return run_generate(args, get_llm_provider, lambda: get_session_factory()())


if __name__ == "__main__":
    raise SystemExit(main())
