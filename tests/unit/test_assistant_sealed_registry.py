"""助理表里的加密内容列要和封存登记对得上：新加的列漏了登记，内容就会明文入库。

清单直接从映射模型扫出来，不手写：手写的那份只能发现「少了旧的」，发现不了「多了新的」。
"""

from __future__ import annotations

from sqlalchemy import LargeBinary, Text
from sqlalchemy.dialects.postgresql import JSONB

from coreman.core.assistants import sealed
from coreman.core.db.base import Base
from coreman.core.db.models import AssistantKey

# 数据密钥本身由平台主密钥包裹，不归内容封存管。
KEY_COLUMNS = {(AssistantKey.__tablename__, "dek_enc")}


def _assistant_content_columns() -> set[tuple[str, str]]:
    return {
        (table.name, column.name)
        for table in Base.metadata.tables.values()
        for column in table.columns
        if table.name.startswith("assistant") and column.name.endswith("_enc")
    }


def test_every_encrypted_column_of_an_assistant_table_is_registered() -> None:
    registered = {
        (model.__tablename__, column)
        for model, columns in sealed.COLUMNS.items()
        for column in columns
    }
    found = _assistant_content_columns()
    # 扫描确实扫到了东西，不是因为表名规则变了而空转。
    assert KEY_COLUMNS < found
    assert found - KEY_COLUMNS - registered == set()


def test_registered_columns_exist_with_a_type_that_holds_the_ciphertext() -> None:
    """登记的名字写错、或文本列按字典列登记，同样封不进去。"""
    storage = {
        sealed.Text: Text,
        sealed.Blob: LargeBinary,
        sealed.Whole: JSONB,
        sealed.JsonSpec: JSONB,
    }
    for model, columns in sealed.COLUMNS.items():
        for name, kind in columns.items():
            column = model.__table__.columns.get(name)
            assert column is not None, (model.__tablename__, name)
            assert isinstance(column.type, storage[type(kind)]), (model.__tablename__, name)
