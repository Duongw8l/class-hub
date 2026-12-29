"""API nhập điểm từ ảnh chụp sổ điểm (D-122): AI đọc ảnh rồi đi đúng luồng xem trước của nhập tệp.

Thứ tự lỗi giống các API khác: 422 thiếu tham số, 403 không được phân công lớp–môn (kiểm TRƯỚC khi
đọc ảnh), 404 lớp không học môn này, 429 gửi quá nhanh, 413/415/422 ảnh không dùng được, 503 chưa
cấu hình mô hình (chỉ dựng nhà cung cấp SAU khi kiểm quyền), 502 lỗi nhà cung cấp. Kết quả là một
bản xem trước bình thường; xác nhận dùng `/imports/{job_id}/confirm` như nhập tệp.
"""

import logging
from collections.abc import Callable
from pathlib import PurePath
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status

from app.analytics import repository as analytics_repo
from app.analytics.config import load_config
from app.assistant.llm import LLMError, LLMNotConfigured, LLMProvider
from app.assistant.providers import get_vision_provider
from app.auth.deps import CurrentUser
from app.core.authorize import authorize_write
from app.core.config import get_settings
from app.core.db import DbSession
from app.core.enums import AssessmentType, ImportKind
from app.imports import ocr, service
from app.imports import repository as repo
from app.imports.parsing import ImportFileError
from app.imports.schemas import PreviewOut

logger = logging.getLogger(__name__)

router = APIRouter(tags=["imports"])

VisionFactory = Callable[[], LLMProvider]


def get_vision_factory() -> VisionFactory:
    """Dependency để test thay bằng mô hình giả (app.dependency_overrides)."""
    return get_vision_provider


VisionFactoryDep = Annotated[VisionFactory, Depends(get_vision_factory)]


@router.post(
    "/classes/{class_id}/import/assessments/image",
    response_model=PreviewOut,
    summary="Nhập điểm từ ảnh chụp sổ điểm: AI đọc vùng đã khoanh, trả bản xem trước (chưa ghi)",
)
def import_scores_from_image(
    class_id: int,
    user: CurrentUser,
    session: DbSession,
    vision_factory: VisionFactoryDep,
    file: Annotated[UploadFile, File(description="Ảnh JPEG, PNG hoặc WEBP, tối đa 10 MB")],
    subject_id: Annotated[int, Form(description="Môn")],
    semester: Annotated[int, Form(ge=1, le=2, description="Học kỳ 1 hoặc 2")],
    crop: Annotated[
        str, Form(description='Vùng khoanh theo tỉ lệ ảnh: {"x", "y", "w", "h"} từ 0 đến 1')
    ],
    columns: Annotated[
        str | None,
        Form(description='Cột trong vùng khoanh, trái sang phải, ví dụ ["stt","tx1","midterm"]'),
    ] = None,
    first_stt: Annotated[
        int,
        Form(ge=1, le=200, description="Khi vùng khoanh không có cột STT: STT của dòng đầu tiên"),
    ] = 1,
    allow_partial: Annotated[bool, Form(description="Cho phép nhập thiếu đầu điểm")] = False,
) -> PreviewOut:
    authorize_write(session, user, class_id=class_id, subject_id=subject_id)
    subject = next(
        (s for s in analytics_repo.class_subjects(session, class_id) if s.id == subject_id), None
    )
    if subject is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Lớp này không học môn này.")
    if subject.assessment_type is AssessmentType.COMMENT:
        raise HTTPException(
            422,
            detail="Nhập từ ảnh hiện chỉ dùng cho môn tính điểm, chưa dùng cho môn nhận xét.",
        )

    tx_count = load_config(session).required_regular(subject.periods_per_year)
    try:
        box = ocr.CropBox.parse(crop)
        wanted = ocr.parse_columns(columns, tx_count)
    except ocr.OcrError as error:
        raise HTTPException(error.status_code, detail=error.message) from error

    if not ocr.rate_limiter.allow(user.id, get_settings().ocr_rate_per_minute):
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Bạn gửi ảnh hơi nhanh. Hãy đợi một lát rồi thử lại.",
            headers={"Retry-After": "60"},
        )

    try:
        image = ocr.prepare_image(file.file.read(ocr.MAX_IMAGE_BYTES + 1), box)
    except ocr.OcrError as error:
        raise HTTPException(error.status_code, detail=error.message) from error

    try:
        provider = vision_factory()
    except LLMNotConfigured as error:
        logger.warning("Nhập điểm từ ảnh chưa được cấu hình: %s", error)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Chức năng đọc ảnh bằng AI chưa được cấu hình. Hãy báo quản trị viên.",
        ) from error
    try:
        result = ocr.read_scores(provider, image, wanted, first_stt)
    except LLMError as error:
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            detail="AI chưa đọc được ảnh lúc này. Hãy thử lại, hoặc nhập bằng tệp Excel.",
        ) from error
    if not result.rows:
        raise HTTPException(
            422,
            detail=(
                "AI không đọc được dòng nào trong vùng đã khoanh. Hãy chụp rõ hơn và khoanh trọn "
                "các cột điểm (và cột STT nếu được)."
            ),
        )

    codes = sorted(repo.students_by_code(session, class_id))
    grid, notes = ocr.build_grid(result, codes, wanted)
    request = service.PreviewRequest(
        class_id=class_id,
        kind=ImportKind.ASSESSMENTS,
        filename=f"Ảnh: {PurePath(file.filename or 'anh').name}"[:200],
        data=b"",
        subject=subject,
        semester=semester,
        header_row=1,
        allow_partial=allow_partial,
        grid=grid,
        extra_notes=tuple(notes),
    )
    try:
        return service.create_preview(session, user, request)
    except ImportFileError as error:
        raise HTTPException(status_code=error.status_code, detail=error.message) from error
