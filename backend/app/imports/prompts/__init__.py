"""Lời nhắc đọc ảnh sổ điểm (D-122), lưu ở file riêng và có phiên bản như các lời nhắc khác.

Đổi nội dung thì thêm file mới (`ocr_scores_v2.vi.md`) và đổi `PROMPT_VERSION`.
"""

from functools import lru_cache
from pathlib import Path

PROMPT_VERSION = "ocr-v1"
PROMPT_FILE = Path(__file__).with_name("ocr_scores_v1.vi.md")


@lru_cache
def load_ocr_prompt() -> str:
    return PROMPT_FILE.read_text(encoding="utf-8").strip()
