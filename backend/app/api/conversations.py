"""Conversation CRUD and message listing endpoints with strict owner verification."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import get_current_user
from app.core.errors import AuthorizationError, NotFoundError
from app.models import Conversation, User
from app.repositories.conversation import ConversationRepository
from app.schemas.conversation import (
    ConversationCreate,
    ConversationListOut,
    ConversationOut,
    ConversationUpdate,
    MessageListOut,
    MessageOut,
)

router = APIRouter(prefix="/api/conversations", tags=["conversations"])


async def _get_owned_conversation(
    conversation_id: uuid.UUID,
    current_user: User,
    repo: ConversationRepository,
) -> Conversation:
    conv = await repo.get_by_id(conversation_id)
    if conv is None:
        raise NotFoundError("Conversation not found")
    if conv.user_id != current_user.id:
        raise AuthorizationError("You do not have permission to access this conversation")
    return conv


@router.get("", response_model=ConversationListOut)
async def list_conversations(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    kind: str | None = Query(default=None, pattern="^(chat|alert)$"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ConversationListOut:
    repo = ConversationRepository(db)
    items, total = await repo.list_for_user(
        user_id=current_user.id, page=page, page_size=page_size, kind=kind
    )
    return ConversationListOut(
        items=[ConversationOut.model_validate(item) for item in items],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.post("", response_model=ConversationOut, status_code=status.HTTP_201_CREATED)
async def create_conversation(
    body: ConversationCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ConversationOut:
    repo = ConversationRepository(db)
    conv = await repo.create(user_id=current_user.id, title=body.title, kind="chat")
    await db.commit()
    return ConversationOut.model_validate(conv)


@router.get("/{conversation_id}", response_model=ConversationOut)
async def get_conversation(
    conversation_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ConversationOut:
    repo = ConversationRepository(db)
    conv = await _get_owned_conversation(conversation_id, current_user, repo)
    return ConversationOut.model_validate(conv)


@router.patch("/{conversation_id}", response_model=ConversationOut)
async def update_conversation(
    conversation_id: uuid.UUID,
    body: ConversationUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ConversationOut:
    repo = ConversationRepository(db)
    conv = await _get_owned_conversation(conversation_id, current_user, repo)
    updated = await repo.update_title(conv, body.title)
    await db.commit()
    return ConversationOut.model_validate(updated)


@router.delete("/{conversation_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_conversation(
    conversation_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    repo = ConversationRepository(db)
    conv = await _get_owned_conversation(conversation_id, current_user, repo)
    await repo.delete(conv)
    await db.commit()


@router.get("/{conversation_id}/messages", response_model=MessageListOut)
async def list_messages(
    conversation_id: uuid.UUID,
    limit: int = Query(default=200, ge=1, le=500),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> MessageListOut:
    repo = ConversationRepository(db)
    await _get_owned_conversation(conversation_id, current_user, repo)
    items, total = await repo.list_messages(conversation_id=conversation_id, limit=limit)
    return MessageListOut(
        items=[MessageOut.model_validate(m) for m in items],
        total=total,
    )
