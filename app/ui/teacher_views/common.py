"""教师端视图共享展示辅助函数（仅纯函数，不访问数据库）。"""

from __future__ import annotations

from app.core.schemas import Question


def is_htmx_request(headers: dict[str, str]) -> bool:
    """判断请求是否来自 HTMX 局部刷新。"""
    for k, v in headers.items():
        if k.lower() == "hx-request" and str(v).lower() == "true":
            return True
    return False


def _human_file_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes / (1024 * 1024):.1f} MB"


def _attach_question_meta(q_schema: Question, *, q_doc_id: str, doc_map: dict, kp_title_map: dict, latest_note: str = "") -> None:
    doc = doc_map.get(q_doc_id)
    object.__setattr__(q_schema, "doc_id", q_doc_id)
    object.__setattr__(q_schema, "doc_name", doc.original_name if doc else "未关联课件")
    object.__setattr__(q_schema, "kp_title", kp_title_map.get(q_schema.kp_id, q_schema.kp_id))
    object.__setattr__(q_schema, "latest_note", latest_note)
