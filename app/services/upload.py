"""教师端课件上传校验与私有落盘服务。"""

from __future__ import annotations

from pathlib import Path
import re
import uuid
import zipfile

from app.core.schemas import DocumentType
from app.repositories.teacher import StoredDocument


MAX_UPLOAD_BYTES = 50 * 1024 * 1024  # 50 MB
_SAFE_FILENAME_RE = re.compile(r"[^0-9A-Za-z\u4e00-\u9fff._-]+")


class UploadValidationError(ValueError):
    """上传课件格式或大小不合法时抛出。"""



def validate_upload_file(filename: str, size_bytes: int) -> DocumentType:
    """校验上传课件类型与大小；旧版 .ppt 给出明确转换提示。"""
    if not filename or "." not in filename:
        raise UploadValidationError("文件名缺少扩展名，请上传 .pptx 或 .pdf 课件。")

    ext = Path(filename).suffix.lower()
    if ext == ".ppt":
        raise UploadValidationError("暂不支持旧版 .ppt 格式，请先另存为 .pptx 后再上传。")
    if ext not in (".pptx", ".pdf"):
        raise UploadValidationError(f"不支持的文件格式 {ext}，仅支持 .pptx 或有文字层的 .pdf。")
    if any(ext.lower() in {".exe", ".bat", ".cmd", ".js", ".ps1", ".sh", ".com"}
           for ext in Path(filename).suffixes[:-1]):
        raise UploadValidationError("不支持带可执行文件扩展名的课件。")
    if size_bytes <= 0:
        raise UploadValidationError("上传文件为空，请检查后重试。")
    if size_bytes > MAX_UPLOAD_BYTES:
        raise UploadValidationError(
            f"文件超过大小上限（{MAX_UPLOAD_BYTES // (1024 * 1024)} MB）。"
        )
    return "pptx" if ext == ".pptx" else "pdf"


def _check_container(path: Path, file_type: str) -> None:
    if file_type == "pdf":
        with path.open("rb") as source:
            if b"%PDF-" not in source.read(1024):
                raise UploadValidationError("文件内容不是 PDF。")
        return
    try:
        with zipfile.ZipFile(path) as package:
            entries = package.infolist()
            if len(entries) > 10000 or sum(e.file_size for e in entries) > 256 * 1024**2:
                raise UploadValidationError("PPTX 展开后超出处理上限。")
            if any(e.flag_bits & 1 for e in entries):
                raise UploadValidationError("请先解除课件加密。")
            if not {"[Content_Types].xml", "ppt/presentation.xml"} <= set(package.namelist()):
                raise UploadValidationError("PPTX 缺少必要的演示文稿结构。")
    except zipfile.BadZipFile as exc:
        raise UploadValidationError("PPTX 文件损坏或已加密。") from exc


def save_private_upload(
    *,
    upload_root: Path,
    class_id: str,
    course_id: str,
    original_filename: str,
    content,
) -> StoredDocument:
    """将课件原件安全保存到服务器私有目录（按 class_id 分目录、生成唯一版本 ID）。"""
    stream = hasattr(content, "chunks")
    size = content.size if stream else len(content)
    file_type = validate_upload_file(original_filename, size)
    doc_id = f"doc_{uuid.uuid4().hex[:12]}"
    safe_name = _SAFE_FILENAME_RE.sub("_", Path(original_filename).stem)[:60] + "." + file_type
    target_dir = (upload_root / class_id).resolve()
    if target_dir.parent != upload_root.resolve():
        raise UploadValidationError("课件目录无效。")
    target_dir.mkdir(parents=True, exist_ok=True)
    storage_path = target_dir / f"{doc_id}_{safe_name}"
    written = 0
    target_file = storage_path.open("xb")
    try:
        with target_file as target:
            for chunk in content.chunks() if stream else (content,):
                written += len(chunk)
                if written > MAX_UPLOAD_BYTES:
                    raise UploadValidationError("文件超过大小上限")
                target.write(chunk)
        if written != size:
            raise UploadValidationError("上传不完整，请重新上传")
        if stream:
            _check_container(storage_path, file_type)
    except Exception:
        storage_path.unlink(missing_ok=True)
        raise

    return StoredDocument(
        document_id=doc_id,
        class_id=class_id,
        course_id=course_id,
        original_filename=original_filename,
        file_type=file_type,
        storage_path=storage_path,
        size_bytes=written,
    )
