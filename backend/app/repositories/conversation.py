"""Conversation and message repository with strict owner scoping."""

from __future__ import annotations

import uuid

from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Conversation, Message


class ConversationRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def list_for_user(
        self,
        *,
        user_id: int,
        page: int = 1,
        page_size: int = 20,
        kind: str | None = None,
    ) -> tuple[list[Conversation], int]:
        cond = [Conversation.user_id == user_id]
        if kind:
            cond.append(Conversation.kind == kind)

        total_res = await self.db.execute(
            select(func.count()).select_from(Conversation).where(*cond)
        )
        total = int(total_res.scalar_one())

        rows = await self.db.execute(
            select(Conversation)
            .where(*cond)
            .order_by(desc(Conversation.updated_at), desc(Conversation.created_at))
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        return list(rows.scalars().all()), total

    async def create(
        self, *, user_id: int, title: str, kind: str = "chat"
    ) -> Conversation:
        conv = Conversation(user_id=user_id, title=title, kind=kind)
        self.db.add(conv)
        await self.db.flush()
        await self.db.refresh(conv)
        return conv

    async def get_by_id(self, conversation_id: uuid.UUID) -> Conversation | None:
        res = await self.db.execute(
            select(Conversation).where(Conversation.id == conversation_id)
        )
        return res.scalar_one_or_none()

    async def update_title(self, conv: Conversation, title: str) -> Conversation:
        conv.title = title
        await self.db.flush()
        await self.db.refresh(conv)
        return conv

    async def delete(self, conv: Conversation) -> None:
        await self.db.delete(conv)
        await self.db.flush()

    async def list_messages(
        self, *, conversation_id: uuid.UUID, limit: int = 200
    ) -> tuple[list[Message], int]:
        total_res = await self.db.execute(
            select(func.count())
            .select_from(Message)
            .where(Message.conversation_id == conversation_id)
        )
        total = int(total_res.scalar_one())

        rows = await self.db.execute(
            select(Message)
            .where(Message.conversation_id == conversation_id)
            .order_by(Message.created_at.asc(), Message.id.asc())
            .limit(limit)
        )
        return list(rows.scalars().all()), total
