"""Semantic layer ORM models: fewshot_examples, semantic_docs, value_index."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin


class FewshotExample(Base, TimestampMixin):
    __tablename__ = "fewshot_examples"
    __table_args__ = (
        CheckConstraint("status IN ('pending', 'approved', 'rejected')", name="valid_fewshot_status"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    question: Mapped[str] = mapped_column(Text, nullable=False)
    dsl_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    sql: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", index=True)
    embedding: Mapped[list[float] | None] = mapped_column(Vector(1024), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class SemanticDoc(Base, TimestampMixin):
    __tablename__ = "semantic_docs"
    __table_args__ = (
        CheckConstraint("kind IN ('metric', 'term')", name="valid_semantic_kind"),
        UniqueConstraint("kind", "name", name="uq_semantic_docs_kind_name"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    embedding: Mapped[list[float] | None] = mapped_column(Vector(1024), nullable=True)


class ValueIndex(Base):
    __tablename__ = "value_index"
    __table_args__ = (
        UniqueConstraint("table_name", "column_name", "value", name="uq_value_index_col_val"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    table_name: Mapped[str] = mapped_column(String(128), nullable=False)
    column_name: Mapped[str] = mapped_column(String(128), nullable=False)
    value: Mapped[str] = mapped_column(String(256), nullable=False)
    aliases: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False, default=list)
    lang: Mapped[str] = mapped_column(String(16), nullable=False, default="zh")
    embedding: Mapped[list[float] | None] = mapped_column(Vector(1024), nullable=True)
