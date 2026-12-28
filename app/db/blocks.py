"""原文读取的统一 ORM 适配器。"""
from app.db.models import DocumentBlock


class ORMBlockStore:
    def load_source_blocks(self, document_id, pages):
        return [row.to_schema() for row in DocumentBlock.objects.filter(
            document_id=document_id, page__in=pages)]


block_store = ORMBlockStore()
