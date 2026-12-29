"""Bộ đánh giá eval/comment_eval.py (D-123): sinh 20 nhận xét qua đường API với LLM giả, phiếu chấm
không có danh tính, và gộp điểm nhiều giáo viên chấm."""

import importlib.util
import json
import re
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from openpyxl import load_workbook
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.assistant.llm import LLMReply, Message, ToolSpec

EVAL_DIR = Path(__file__).resolve().parents[3] / "eval"
SECTION = "Em có ý thức học tập, tích cực tham gia hoạt động của lớp và luôn cố gắng."


@pytest.fixture(scope="module")
def ev() -> ModuleType:
    spec = importlib.util.spec_from_file_location("comment_eval", EVAL_DIR / "comment_eval.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PoliteLLM:
    """Viết cùng một nhận xét không có số cho mọi mã học sinh được hỏi."""

    model = "mo-hinh-gia"

    def __init__(self) -> None:
        self.sent: list[str] = []

    def chat(self, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> LLMReply:
        user = messages[-1].content
        self.sent.append(" ".join(m.content for m in messages))
        codes = sorted(set(re.findall(r"HS_\d+", user)))
        body = {c: {"diem_manh": SECTION, "can_co_gang": SECTION, "goi_y": SECTION} for c in codes}
        return LLMReply(json.dumps(body, ensure_ascii=False), ())


class Borrowed:
    def __init__(self, session: Session) -> None:
        self.session = session

    def __enter__(self) -> Session:
        return self.session

    def __exit__(self, *exc: object) -> None:
        return None


def test_cases_cover_three_types_and_three_grades(ev: ModuleType) -> None:
    assert len(ev.CASES) == 20
    assert {c[0] for c in ev.CASES} == {"contact_slip", "school_record", "subject_comment"}
    assert {c[1][:2] for c in ev.CASES} == {"10", "11", "12"}
    for kind, class_name, code, subject, semester in ev.CASES:
        assert code.startswith(f"HS{class_name[:2]}0{class_name[3]}")
        assert (subject is not None) == (kind == "subject_comment")
        assert semester in ("1", "2", "year") and not (subject and semester == "year")


@pytest.mark.db
def test_generate_writes_a_blind_rubric_and_reports_auto_metrics(
    ev: ModuleType, db_session: Session, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    llm = PoliteLLM()
    args = ev.argparse.Namespace(out=tmp_path, dry_run=False)

    code = ev.run_generate(args, lambda: llm, lambda: Borrowed(db_session))

    assert code == 0
    payload = json.loads((tmp_path / "nhan-xet.json").read_text(encoding="utf-8"))
    assert payload["metrics"]["first_try"] == 20 and payload["metrics"]["final_violations"] == 0
    assert len(llm.sent) == 20

    # Phiếu chấm và dữ liệu gửi LLM không có họ tên, mã học sinh; phiếu không nêu tên mô hình.
    codes = [c[2] for c in ev.CASES]
    names = list(
        db_session.scalars(
            text("SELECT full_name FROM students WHERE student_code = ANY(:c)"), {"c": codes}
        )
    )
    sheet = load_workbook(tmp_path / "phieu-cham-nhan-xet.xlsx")[ev.SHEET]
    cells = " ".join(str(c.value) for row in sheet.iter_rows() for c in row if c.value)
    for value in (*codes, *names, "mo-hinh-gia"):
        assert value not in cells
        assert all(value not in sent for sent in llm.sent if value != "mo-hinh-gia")
    assert sheet.cell(row=ev.FIRST_DATA_ROW + 19, column=1).value == "NX20"
    assert "phieu-cham-nhan-xet.xlsx" in capsys.readouterr().out


def fill(
    ev: ModuleType, source: Path, target: Path, rater: str, scores: Any, negative: Any
) -> Path:
    """Điền phiếu như một giáo viên: `scores(i)` trả 3 điểm, `negative(i)` trả Có/Không."""
    workbook = load_workbook(source)
    sheet = workbook[ev.SHEET]
    sheet["B2"] = rater
    for offset in range(20):
        row = ev.FIRST_DATA_ROW + offset
        for column, value in enumerate(scores(offset), start=8):
            sheet.cell(row=row, column=column, value=value)
        sheet.cell(row=row, column=11, value=negative(offset))
    workbook.save(target)
    return target


@pytest.fixture
def blank_rubric(ev: ModuleType, tmp_path: Path) -> Path:
    items = [
        ev.Generated(
            id=f"NX{i:02d}",
            type="contact_slip",
            class_name="11A2",
            subject=None,
            semester="1",
            facts={"chuyen_can": {"so_buoi_nghi": i}},
            text=SECTION,
            needs_manual=False,
            attempts=1,
        )
        for i in range(1, 21)
    ]
    path = tmp_path / "phieu.xlsx"
    ev.write_rubric(items, path)
    return path


def test_score_averages_criteria_and_measures_agreement(
    ev: ModuleType, blank_rubric: Path, tmp_path: Path
) -> None:
    first = fill(
        ev, blank_rubric, tmp_path / "a.xlsx", "GV A", lambda i: (5, 4, 4), lambda i: "Không"
    )
    second = fill(
        ev,
        blank_rubric,
        tmp_path / "b.xlsx",
        "GV B",
        lambda i: (4, 4, 2 if i == 0 else 5),
        lambda i: "Có" if i == 3 else "Không",
    )

    summary = ev.summarize([ev.read_rubric(first), ev.read_rubric(second)])

    assert summary["raters"] == 2 and summary["items"] == 20
    assert summary["criteria"] == {"accuracy": 4.5, "age_fit": 4.0, "tone": 4.43}
    assert summary["negative_items"] == ["NX04"]
    assert summary["passed"] is False  # một nhận xét bị đánh dấu tiêu cực
    assert summary["within_one"] == round(59 / 60, 3)
    assert summary["per_rater"] == {"GV A": 4.33, "GV B": 4.28}
    report = ev.report_markdown(summary)
    assert "CHƯA ĐẠT" in report and "4,50" in report


def test_score_rejects_incomplete_sheets(
    ev: ModuleType, blank_rubric: Path, tmp_path: Path
) -> None:
    partial = fill(
        ev,
        blank_rubric,
        tmp_path / "c.xlsx",
        "GV C",
        lambda i: (5, 5, None if i == 2 else 6 if i == 5 else 5),
        lambda i: "Không",
    )

    with pytest.raises(ev.RubricError) as caught:
        ev.read_rubric(partial)
    assert "NX03" in str(caught.value) and "NX06" in str(caught.value)


def test_score_command_passes_with_good_marks(
    ev: ModuleType, blank_rubric: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    files = [
        fill(ev, blank_rubric, tmp_path / f"{n}.xlsx", n, lambda i: (5, 4, 5), lambda i: "Không")
        for n in ("gv1", "gv2", "gv3")
    ]
    report = tmp_path / "bao-cao.md"

    assert ev.main(["score", *map(str, files), "--report", str(report)]) == 0
    assert "ĐẠT" in report.read_text(encoding="utf-8")
    assert "3 giáo viên chấm" in capsys.readouterr().out
