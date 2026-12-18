import logging
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.db import SessionLocal, run_after_commit
from app.models import ActivePlayer, Game, User
from app.redis import redis_client
from app.services.economy import lock_user_lifecycle
from app.services.games import create_game
from app.services.items import ensure_loadout_complete, loadout_complete
from app.services.settings import get_setting

logger = logging.getLogger("app.matchmaking")

_QUEUE_TTL_S = 10

_INVALID_TIME_CONTROL = AppError(400, "INVALID_TIME_CONTROL", "Недопустимый контроль времени")


def _user_key(user_id: int) -> str:
    return f"mm:user:{user_id}"


def _queue_key(tc: str, mode: str = "dep") -> str:
    if mode == "classic":
        return f"mm:queue:classic:{tc}"
    return f"mm:queue:{tc}"


def _parse_user_queue_val(val: str) -> tuple[str, str]:
    if val.startswith("classic:"):
        return val[len("classic:") :], "classic"
    return val, "dep"


def _make_user_queue_val(tc: str, mode: str) -> str:
    if mode == "classic":
        return f"classic:{tc}"
    return tc


async def enqueue(db: AsyncSession, user, tc: str, mode: str = "dep") -> None:
    if mode not in ("dep", "classic"):
        raise AppError(400, "INVALID_MODE", "Недопустимый режим игры")
    time_controls = await get_setting(db, "time_controls")
    if tc not in time_controls:
        raise _INVALID_TIME_CONTROL
    await lock_user_lifecycle(db, user.id)
    is_banned = await db.scalar(select(User.is_banned).where(User.id == user.id))
    if is_banned:
        raise AppError(403, "USER_BANNED", "Аккаунт заблокирован")
    await ensure_loadout_complete(db, user.id)
    active = await db.get(ActivePlayer, user.id)
    if active is not None:
        raise AppError(409, "ALREADY_IN_GAME", "У вас уже есть активная партия")
    queue_val = _make_user_queue_val(tc, mode)
    q_key = _queue_key(tc, mode)
    acquired = await redis_client.set(_user_key(user.id), queue_val, ex=_QUEUE_TTL_S, nx=True)
    if not acquired:
        queued_val = await redis_client.get(_user_key(user.id))
        if queued_val is not None:
            queued_tc, queued_mode = _parse_user_queue_val(queued_val)
            if queued_tc != tc or queued_mode != mode:
                raise AppError(409, "QUEUE_CONFLICT", "Вы уже находитесь в другой очереди")
            # Уже в очереди с теми же параметрами: продлить heartbeat, не дублировать в списке.
            await redis_client.expire(_user_key(user.id), _QUEUE_TTL_S)
            await _ensure_in_list(user.id, tc, mode)
            return
        await redis_client.set(_user_key(user.id), queue_val, ex=_QUEUE_TTL_S)
    await redis_client.lrem(q_key, 0, str(user.id))
    await redis_client.rpush(q_key, str(user.id))


async def _ensure_in_list(user_id: int, tc: str, mode: str = "dep") -> None:
    # Ключ mm:user жив, а в LIST игрока нет (worker упал посреди пары) —
    # возвращаем в очередь, иначе статус «queued» висел бы вечно.
    q_key = _queue_key(tc, mode)
    if await redis_client.lpos(q_key, str(user_id)) is None:
        await redis_client.rpush(q_key, str(user_id))


async def dequeue(user) -> None:
    val = await redis_client.get(_user_key(user.id))
    if val is None:
        return
    tc, mode = _parse_user_queue_val(val)
    await redis_client.lrem(_queue_key(tc, mode), 0, str(user.id))
    await redis_client.delete(_user_key(user.id))


async def status(db: AsyncSession, user) -> dict:
    active = await db.get(ActivePlayer, user.id)
    if active is not None:
        game = await db.get(Game, active.game_id)
        return {
            "status": "matched",
            "time_control": game.time_control,
            "game_id": str(game.id),
            "mode": game.mode,
        }
    val = await redis_client.get(_user_key(user.id))
    if val is not None:
        tc, mode = _parse_user_queue_val(val)
        await redis_client.expire(_user_key(user.id), _QUEUE_TTL_S)
        await _ensure_in_list(user.id, tc, mode)
        return {"status": "queued", "time_control": tc, "game_id": None, "mode": mode}
    return {"status": "idle", "time_control": None, "game_id": None, "mode": None}


async def _pop_live(
    queue_key: str, tc: str, mode: str = "dep", *, exclude: str | None = None
) -> str | None:
    while True:
        user_id = await redis_client.lpop(queue_key)
        if user_id is None:
            return None
        if exclude is not None and user_id == exclude:
            continue
        val = await redis_client.get(_user_key(int(user_id)))
        if val is not None:
            user_tc, user_mode = _parse_user_queue_val(val)
            if user_tc == tc and user_mode == mode:
                return user_id
        # Игрок сбежал или его heartbeat истёк — пропускаем.


async def _in_game_ids(user_ids: list[int]) -> set[int]:
    async with SessionLocal() as db:
        rows = (
            await db.scalars(
                select(ActivePlayer.user_id).where(ActivePlayer.user_id.in_(user_ids))
            )
        ).all()
    return set(rows)


async def _banned_ids(user_ids: list[int]) -> set[int]:
    async with SessionLocal() as db:
        rows = (
            await db.scalars(
                select(User.id).where(User.id.in_(user_ids), User.is_banned.is_(True))
            )
        ).all()
    return set(rows)


async def _is_queued_for(user_id: int, tc: str, mode: str) -> bool:
    val = await redis_client.get(_user_key(user_id))
    if val is None:
        return False
    user_tc, user_mode = _parse_user_queue_val(val)
    return user_tc == tc and user_mode == mode


async def _requeue_front(queue_key: str, user_id: str) -> None:
    await redis_client.lrem(queue_key, 0, user_id)
    await redis_client.lpush(queue_key, user_id)


async def _match_pair(
    a: str, b: str, tc: str, now: datetime, queue_key: str, mode: str = "dep"
) -> None:
    if a == b:
        await _requeue_front(queue_key, a)
        return
    try:
        async with SessionLocal() as db:
            async with db.begin():
                # Перепроверяем заявки под lock_user_lifecycle: за время между _pop_live и началом
                # создания партии игрока могли забанить/разбанить или он сам вышел из поиска.
                for uid in sorted((int(a), int(b))):
                    await lock_user_lifecycle(db, uid)
                a_live = await _is_queued_for(int(a), tc, mode)
                b_live = await _is_queued_for(int(b), tc, mode)
                if not (a_live and b_live):
                    if b_live:
                        await _requeue_front(queue_key, b)
                    if a_live:
                        await _requeue_front(queue_key, a)
                    return
                await create_game(db, int(a), int(b), tc, now, mode=mode)
            await run_after_commit(db)
    except Exception as exc:
        if isinstance(exc, AppError) and exc.code == "LOADOUT_INCOMPLETE":
            # Откат уже произошёл. Неполную экипировку — из очереди, второго — обратно.
            async with SessionLocal() as db2:
                incomplete = {
                    int(user_id)
                    for user_id in (a, b)
                    if not await loadout_complete(db2, int(user_id))
                }
            for user_id in (a, b):
                if int(user_id) in incomplete:
                    await redis_client.delete(_user_key(int(user_id)))
                elif await _is_queued_for(int(user_id), tc, mode):
                    await _requeue_front(queue_key, user_id)
            return
        if isinstance(exc, AppError) and exc.code == "USER_BANNED":
            banned = await _banned_ids([int(a), int(b)])
            for user_id in (a, b):
                if int(user_id) in banned:
                    await redis_client.delete(_user_key(int(user_id)))
                elif await _is_queued_for(int(user_id), tc, mode):
                    await _requeue_front(queue_key, user_id)
            return
        if not (isinstance(exc, AppError) and exc.code == "ALREADY_IN_GAME"):
            # Любой другой сбой: вернуть пару в начало очереди в исходном порядке.
            await _requeue_front(queue_key, b)
            await _requeue_front(queue_key, a)
            raise
        # Откат уже произошёл.
        # Кто-то из пары уже в партии.
        in_game = await _in_game_ids([int(a), int(b)])
        for user_id in (a, b):
            if int(user_id) in in_game:
                await redis_client.delete(_user_key(int(user_id)))
            elif await _is_queued_for(int(user_id), tc, mode):
                await _requeue_front(queue_key, user_id)
        return
    # Пара создана.
    await redis_client.delete(_user_key(int(a)), _user_key(int(b)))


async def tick(now: datetime) -> None:
    async with SessionLocal() as db:
        time_controls = list(await get_setting(db, "time_controls"))
    for mode in ("dep", "classic"):
        for tc in time_controls:
            queue_key = _queue_key(tc, mode)
            max_iters = max(1, await redis_client.llen(queue_key))
            for _ in range(max_iters):
                if await redis_client.llen(queue_key) < 2:
                    break
                a = await _pop_live(queue_key, tc, mode)
                if a is None:
                    break
                b = await _pop_live(queue_key, tc, mode, exclude=a)
                if b is None:
                    await _requeue_front(queue_key, a)
                    break
                await _match_pair(a, b, tc, now, queue_key, mode=mode)
