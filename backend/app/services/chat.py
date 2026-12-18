import uuid

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.db import after_commit
from app.models import Game, GameMessage, User
from app.models.social import UserBlock
from app.schemas.chat import ChatMessageOut, ChatPageOut
from app.services import pubsub

_GAME_NOT_FOUND = AppError(404, "GAME_NOT_FOUND", "Партия не найдена")
_CONTACT_BLOCKED = AppError(403, "CONTACT_BLOCKED", "Чат недоступен из-за блокировки")


def role_of(game: Game, user_id: int) -> str:
    if user_id == game.white_id:
        return "white"
    if user_id == game.black_id:
        return "black"
    return "spectator"


def _message_out(message: GameMessage, users: dict[int, User], game: Game) -> ChatMessageOut:
    return ChatMessageOut(
        id=message.id,
        login=users[message.user_id].login,
        role=role_of(game, message.user_id),
        body=message.body,
        created_at=message.created_at,
    )


async def post_message(
    db: AsyncSession, user: User, game_id: uuid.UUID, body: str
) -> ChatMessageOut:
    game = await db.get(Game, game_id)
    if game is None:
        raise _GAME_NOT_FOUND
    other_ids = [uid for uid in (game.white_id, game.black_id) if uid != user.id]
    if other_ids:
        blocked = await db.scalar(
            select(UserBlock.id).where(
                or_(
                    and_(UserBlock.blocker_id == user.id, UserBlock.blocked_id.in_(other_ids)),
                    and_(UserBlock.blocker_id.in_(other_ids), UserBlock.blocked_id == user.id),
                )
            )
        )
        if blocked is not None:
            raise _CONTACT_BLOCKED
    message = GameMessage(game_id=game_id, user_id=user.id, body=body)
    db.add(message)
    await db.flush()
    out = ChatMessageOut(
        id=message.id,
        login=user.login,
        role=role_of(game, user.id),
        body=message.body,
        created_at=message.created_at,
    )
    after_commit(
        db,
        lambda: pubsub.publish_game(game_id, {"chat": out.model_dump(mode="json")}),
    )
    return out


async def list_messages(
    db: AsyncSession,
    game_id: uuid.UUID,
    before_id: int | None,
    limit: int,
    viewer_id: int | None = None,
) -> ChatPageOut:
    game = await db.get(Game, game_id)
    if game is None:
        raise _GAME_NOT_FOUND
    query = select(GameMessage).where(GameMessage.game_id == game_id)
    if viewer_id is not None:
        blocked_by_me = select(UserBlock.blocked_id).where(UserBlock.blocker_id == viewer_id)
        blocked_me = select(UserBlock.blocker_id).where(UserBlock.blocked_id == viewer_id)
        query = query.where(
            GameMessage.user_id.notin_(blocked_by_me),
            GameMessage.user_id.notin_(blocked_me),
        )
    if before_id is not None:
        query = query.where(GameMessage.id < before_id)
    query = query.order_by(GameMessage.id.desc()).limit(limit)
    rows = (await db.scalars(query)).all()
    user_ids = {message.user_id for message in rows}
    users = {
        u.id: u
        for u in (await db.scalars(select(User).where(User.id.in_(user_ids)))).all()
    }
    items = [_message_out(message, users, game) for message in reversed(rows)]
    next_cursor = items[0].id if len(items) == limit else None
    return ChatPageOut(items=items, next_cursor=next_cursor)
