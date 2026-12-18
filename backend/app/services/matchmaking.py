import logging
import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.core.sessions import verify_session_active
from app.db import SessionLocal, run_after_commit
from app.models import ActivePlayer, Game, User
from app.redis import redis_client
from app.services.economy import lock_user_lifecycle
from app.services.games import create_game
from app.services.items import ensure_loadout_complete, loadout_complete
from app.services.settings import get_setting

logger = logging.getLogger("app.matchmaking")

_QUEUE_TTL_S = 10
_UNSET = object()

_INVALID_TIME_CONTROL = AppError(400, "INVALID_TIME_CONTROL", "Недопустимый контроль времени")

_SET_TICKET_LUA = """
redis.call('SET', KEYS[1], ARGV[1], 'EX', tonumber(ARGV[3]))
redis.call('SET', KEYS[2], ARGV[2], 'EX', tonumber(ARGV[3]))
return 1
"""

_RENEW_TICKET_LUA = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then
    return 0
end
redis.call('EXPIRE', KEYS[1], tonumber(ARGV[2]))
if redis.call('EXISTS', KEYS[2]) == 1 then
    redis.call('EXPIRE', KEYS[2], tonumber(ARGV[2]))
end
return 1
"""

_DELETE_TICKET_LUA = """
if ARGV[1] == '' then
    if redis.call('EXISTS', KEYS[2]) == 0 then
        redis.call('DEL', KEYS[1])
        return 1
    end
    return 0
end
if redis.call('GET', KEYS[2]) == ARGV[1] then
    redis.call('DEL', KEYS[1], KEYS[2])
    return 1
end
return 0
"""


def _user_key(user_id: int) -> str:
    return f"mm:user:{user_id}"


def _ticket_key(user_id: int) -> str:
    return f"mm:ticket:{user_id}"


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


async def _set_ticket(user_id: int, queue_val: str, ticket: str) -> None:
    await redis_client.eval(
        _SET_TICKET_LUA,
        2,
        _user_key(user_id),
        _ticket_key(user_id),
        queue_val,
        ticket,
        str(_QUEUE_TTL_S),
    )


async def _renew_ticket(user_id: int, expected_val: str) -> bool:
    res = await redis_client.eval(
        _RENEW_TICKET_LUA,
        2,
        _user_key(user_id),
        _ticket_key(user_id),
        expected_val,
        str(_QUEUE_TTL_S),
    )
    return bool(res)


async def _delete_ticket(user_id: int, expected_ticket: object = _UNSET) -> None:
    if expected_ticket is _UNSET:
        await redis_client.delete(_user_key(user_id), _ticket_key(user_id))
        return
    expected_arg = "" if expected_ticket is None else str(expected_ticket)
    await redis_client.eval(
        _DELETE_TICKET_LUA,
        2,
        _user_key(user_id),
        _ticket_key(user_id),
        expected_arg,
    )


async def enqueue(
    db: AsyncSession,
    user,
    tc: str,
    mode: str = "dep",
    *,
    session_id: int | None = None,
) -> None:
    if mode not in ("dep", "classic"):
        raise AppError(400, "INVALID_MODE", "Недопустимый режим игры")
    time_controls = await get_setting(db, "time_controls")
    if tc not in time_controls:
        raise _INVALID_TIME_CONTROL
    await lock_user_lifecycle(db, user.id)
    is_banned = await db.scalar(select(User.is_banned).where(User.id == user.id))
    if is_banned:
        raise AppError(403, "USER_BANNED", "Аккаунт заблокирован")
    if session_id is not None and not await verify_session_active(db, user.id, session_id):
        raise AppError(401, "UNAUTHENTICATED", "Требуется вход")
    await ensure_loadout_complete(db, user.id)
    active = await db.get(ActivePlayer, user.id)
    if active is not None:
        raise AppError(409, "ALREADY_IN_GAME", "У вас уже есть активная партия")
    queue_val = _make_user_queue_val(tc, mode)
    q_key = _queue_key(tc, mode)
    queued_val = await redis_client.get(_user_key(user.id))
    if queued_val is not None:
        queued_tc, queued_mode = _parse_user_queue_val(queued_val)
        in_list = await redis_client.lpos(_queue_key(queued_tc, queued_mode), str(user.id)) is not None
        if in_list:
            if queued_tc != tc or queued_mode != mode:
                raise AppError(409, "QUEUE_CONFLICT", "Вы уже находитесь в другой очереди")
            # Уже в очереди с теми же параметрами: продлить heartbeat, сохраняя ticket и FIFO.
            if await _renew_ticket(user.id, queued_val):
                return
    ticket = uuid.uuid4().hex
    await _set_ticket(user.id, queue_val, ticket)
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
    if val is not None:
        tc, mode = _parse_user_queue_val(val)
        await redis_client.lrem(_queue_key(tc, mode), 0, str(user.id))
    await redis_client.delete(_user_key(user.id), _ticket_key(user.id))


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
        if await _renew_ticket(user.id, val):
            await _ensure_in_list(user.id, tc, mode)
            return {"status": "queued", "time_control": tc, "game_id": None, "mode": mode}
    return {"status": "idle", "time_control": None, "game_id": None, "mode": None}


async def _pop_live_ticket(
    queue_key: str, tc: str, mode: str = "dep", *, exclude: str | None = None
) -> tuple[str, str | None] | None:
    while True:
        user_id = await redis_client.lpop(queue_key)
        if user_id is None:
            return None
        if exclude is not None and user_id == exclude:
            continue
        val, ticket = await redis_client.mget(_user_key(int(user_id)), _ticket_key(int(user_id)))
        if val is not None:
            user_tc, user_mode = _parse_user_queue_val(val)
            if user_tc == tc and user_mode == mode:
                return user_id, ticket
        # Игрок сбежал или его heartbeat истёк — пропускаем.


async def _pop_live(
    queue_key: str, tc: str, mode: str = "dep", *, exclude: str | None = None
) -> str | None:
    popped = await _pop_live_ticket(queue_key, tc, mode, exclude=exclude)
    return popped[0] if popped is not None else None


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


async def _is_ticket_live(
    user_id: int, tc: str, mode: str, expected_ticket: object = _UNSET
) -> bool:
    val, cur_ticket = await redis_client.mget(_user_key(user_id), _ticket_key(user_id))
    if val is None:
        return False
    user_tc, user_mode = _parse_user_queue_val(val)
    if user_tc != tc or user_mode != mode:
        return False
    if expected_ticket is not _UNSET and cur_ticket != expected_ticket:
        return False
    return True


async def _requeue_front(queue_key: str, user_id: str) -> None:
    await redis_client.lrem(queue_key, 0, user_id)
    await redis_client.lpush(queue_key, user_id)


async def _match_pair(
    a: str,
    b: str,
    tc: str,
    now: datetime,
    queue_key: str,
    mode: str = "dep",
    *,
    a_ticket: object = _UNSET,
    b_ticket: object = _UNSET,
) -> None:
    if a == b:
        await _requeue_front(queue_key, a)
        return
    try:
        async with SessionLocal() as db:
            async with db.begin():
                # Перепроверяем заявки и их ticket под lock_user_lifecycle, чтобы отменённый
                # или перезапущенный поиск не сматчился по старому элементу очереди.
                for uid in sorted((int(a), int(b))):
                    await lock_user_lifecycle(db, uid)
                a_live = await _is_ticket_live(int(a), tc, mode, a_ticket)
                b_live = await _is_ticket_live(int(b), tc, mode, b_ticket)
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
            for user_id, ticket in ((a, a_ticket), (b, b_ticket)):
                if int(user_id) in incomplete:
                    await _delete_ticket(int(user_id), ticket)
                elif await _is_ticket_live(int(user_id), tc, mode, ticket):
                    await _requeue_front(queue_key, user_id)
            return
        if isinstance(exc, AppError) and exc.code == "USER_BANNED":
            banned = await _banned_ids([int(a), int(b)])
            for user_id, ticket in ((a, a_ticket), (b, b_ticket)):
                if int(user_id) in banned:
                    await _delete_ticket(int(user_id), ticket)
                elif await _is_ticket_live(int(user_id), tc, mode, ticket):
                    await _requeue_front(queue_key, user_id)
            return
        if not (isinstance(exc, AppError) and exc.code == "ALREADY_IN_GAME"):
            # Любой другой сбой: вернуть в очередь только ещё актуальные заявки в исходном порядке.
            if await _is_ticket_live(int(b), tc, mode, b_ticket):
                await _requeue_front(queue_key, b)
            if await _is_ticket_live(int(a), tc, mode, a_ticket):
                await _requeue_front(queue_key, a)
            raise
        # Откат уже произошёл.
        # Кто-то из пары уже в партии.
        in_game = await _in_game_ids([int(a), int(b)])
        for user_id, ticket in ((a, a_ticket), (b, b_ticket)):
            if int(user_id) in in_game:
                await _delete_ticket(int(user_id), ticket)
            elif await _is_ticket_live(int(user_id), tc, mode, ticket):
                await _requeue_front(queue_key, user_id)
        return
    # Пара создана: удаляем только совпавшие ticket-ы (новый поиск после abort не трогаем).
    await _delete_ticket(int(a), a_ticket)
    await _delete_ticket(int(b), b_ticket)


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
                popped_a = await _pop_live_ticket(queue_key, tc, mode)
                if popped_a is None:
                    break
                a, a_ticket = popped_a
                popped_b = await _pop_live_ticket(queue_key, tc, mode, exclude=a)
                if popped_b is None:
                    if await _is_ticket_live(int(a), tc, mode, a_ticket):
                        await _requeue_front(queue_key, a)
                    break
                b, b_ticket = popped_b
                await _match_pair(
                    a,
                    b,
                    tc,
                    now,
                    queue_key,
                    mode=mode,
                    a_ticket=a_ticket,
                    b_ticket=b_ticket,
                )
