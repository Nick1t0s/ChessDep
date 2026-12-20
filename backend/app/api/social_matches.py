import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Path, Response, status
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import current_user
from app.core.errors import AppError
from app.db import get_db
from app.models.user import User
from app.services.social_matches import (
    create_rematch_domain,
    decline_invite_domain,
    get_incoming_rematch_domain,
    handle_notification_action,
)

router = APIRouter(prefix="/api/v1", tags=["social_matches"])

DbDep = Annotated[AsyncSession, Depends(get_db)]
UserDep = Annotated[User, Depends(current_user)]


class RematchOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str
    expires_at: object
    status: str = "sent"


class IncomingRematchInviteOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str
    expires_at: datetime
    from_login: str
    time_control: str
    mode: str
    notification_id: int | None = None


class IncomingRematchOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    invite: IncomingRematchInviteOut | None = None


class NotificationActionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["accept", "decline"]


class NotificationActionOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: str
    game_id: str | None = None


@router.get("/games/{game_id}/rematch/incoming", response_model=IncomingRematchOut)
async def get_incoming_rematch(
    game_id: uuid.UUID,
    user: UserDep,
    db: DbDep,
) -> dict:
    return await get_incoming_rematch_domain(db, game_id, user)


@router.post("/games/{game_id}/rematch", response_model=RematchOut)
async def request_rematch(
    game_id: uuid.UUID,
    user: UserDep,
    db: DbDep,
) -> dict:
    return await create_rematch_domain(db, game_id, user)


@router.post("/invites/{code}/decline", status_code=status.HTTP_204_NO_CONTENT)
async def decline_invite(
    code: str,
    user: UserDep,
    db: DbDep,
) -> Response:
    if "\x00" in code:
        raise AppError(404, "INVITE_NOT_FOUND", "Инвайт не найден")
    await decline_invite_domain(db, code, user)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/notifications/{notification_id}/action", response_model=NotificationActionOut
)
async def process_notification_action(
    notification_id: Annotated[int, Path(ge=1, le=9_223_372_036_854_775_807)],
    body: NotificationActionIn,
    user: UserDep,
    db: DbDep,
) -> dict:
    return await handle_notification_action(db, notification_id, user, body.action)
