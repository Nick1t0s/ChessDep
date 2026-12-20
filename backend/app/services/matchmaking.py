import logging
import uuid
from datetime import datetime

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.core.sessions import verify_session_active
from app.db import SessionLocal, run_after_commit
from app.models import ActivePlayer, Game, User
from app.models.social import UserBlock
from app.redis import redis_client
from app.services.economy import lock_user_lifecycle
from app.services.games import create_game
from app.services.items import ensure_loadout_complete, loadout_complete
from app.services.settings import get_setting
from app.services.social_settings import lock_social_user

logger = logging.getLogger("app.matchmaking")

_QUEUE_TTL_S = 10
_CLAIM_TTL_S = 5
_UNSET = object()

_INVALID_TIME_CONTROL = AppError(400, "INVALID_TIME_CONTROL", "Недопустимый контроль времени")

_QUEUE_KEY_HELPER_LUA = """
local function queue_key_from_val(val)
    if string.sub(val, 1, 8) == 'classic:' then
        return 'mm:queue:classic:' .. string.sub(val, 9)
    end
    return 'mm:queue:' .. val
end
local function ticket_is_claimed(ticket, claim)
    if not claim then
        return false
    end
    if ticket then
        return claim == ticket
    end
    return claim == '__LEGACY__'
end
local function ticket_is_consumed(ticket, current_gen)
    if not ticket or current_gen < 0 then
        return false
    end
    local sep = string.find(ticket, ':', 1, true)
    if not sep then
        return false
    end
    local tgen = tonumber(string.sub(ticket, 1, sep - 1))
    if not tgen then
        return false
    end
    return tgen < current_gen
end
"""

_ENQUEUE_LUA = (
    _QUEUE_KEY_HELPER_LUA
    + """
local uid = ARGV[1]
local target_val = ARGV[2]
local new_ticket = ARGV[3]
local ttl = tonumber(ARGV[4])
local current_gen = tonumber(ARGV[5])
local cur_val = redis.call('GET', KEYS[1])
if cur_val then
    local cur_q = queue_key_from_val(cur_val)
    local cur_ticket = redis.call('GET', KEYS[2])
    local cur_claim = redis.call('GET', KEYS[3])
    local in_list = redis.call('LPOS', cur_q, uid) ~= false
    local is_claimed = ticket_is_claimed(cur_ticket, cur_claim)
    if (in_list or is_claimed) and not ticket_is_consumed(cur_ticket, current_gen) then
        local cur_allowed = true
        if #ARGV >= 6 then
            local cur_tc = cur_val
            if string.sub(cur_tc, 1, 8) == 'classic:' then
                cur_tc = string.sub(cur_tc, 9)
            end
            cur_allowed = false
            for i = 6, #ARGV do
                if ARGV[i] == cur_tc then
                    cur_allowed = true
                    break
                end
            end
        end
        if cur_allowed then
            if cur_val ~= target_val then
                return 'conflict'
            end
            redis.call('EXPIRE', KEYS[1], ttl)
            if cur_ticket then
                redis.call('EXPIRE', KEYS[2], ttl)
            end
            return 'renewed'
        end
    end
    if cur_q ~= KEYS[4] then
        redis.call('LREM', cur_q, 0, uid)
    end
end
redis.call('SET', KEYS[1], target_val, 'EX', ttl)
redis.call('SET', KEYS[2], new_ticket, 'EX', ttl)
redis.call('DEL', KEYS[3])
redis.call('LREM', KEYS[4], 0, uid)
redis.call('RPUSH', KEYS[4], uid)
return 'enqueued'
"""
)

_DEQUEUE_LUA = (
    _QUEUE_KEY_HELPER_LUA
    + """
local cur_val = redis.call('GET', KEYS[1])
if cur_val then
    redis.call('LREM', queue_key_from_val(cur_val), 0, ARGV[1])
end
redis.call('DEL', KEYS[1], KEYS[2], KEYS[3])
return 1
"""
)

_STATUS_POLL_LUA = (
    _QUEUE_KEY_HELPER_LUA
    + """
local cur_val = redis.call('GET', KEYS[1])
if not cur_val then
    return nil
end
local uid = ARGV[1]
local ttl = tonumber(ARGV[2])
local current_gen = tonumber(ARGV[3])
local cur_ticket = redis.call('GET', KEYS[2])
if ticket_is_consumed(cur_ticket, current_gen) then
    redis.call('LREM', queue_key_from_val(cur_val), 0, uid)
    redis.call('DEL', KEYS[1], KEYS[2], KEYS[3])
    return nil
end
if #ARGV >= 4 then
    local tc = cur_val
    if string.sub(tc, 1, 8) == 'classic:' then
        tc = string.sub(tc, 9)
    end
    local allowed = false
    for i = 4, #ARGV do
        if ARGV[i] == tc then
            allowed = true
            break
        end
    end
    if not allowed then
        redis.call('LREM', queue_key_from_val(cur_val), 0, uid)
        redis.call('DEL', KEYS[1], KEYS[2], KEYS[3])
        return nil
    end
end
local cur_claim = redis.call('GET', KEYS[3])
redis.call('EXPIRE', KEYS[1], ttl)
if cur_ticket then
    redis.call('EXPIRE', KEYS[2], ttl)
end
if not ticket_is_claimed(cur_ticket, cur_claim) then
    local cur_q = queue_key_from_val(cur_val)
    if redis.call('LPOS', cur_q, uid) == false then
        redis.call('RPUSH', cur_q, uid)
    end
end
return cur_val
"""
)

_POP_LIVE_LUA = """
local expected_val = ARGV[1]
local exclude = ARGV[2]
local claim_ttl = tonumber(ARGV[3])
local exclude_ticket = ARGV[4]
while true do
    local uid = redis.call('LPOP', KEYS[1])
    if not uid then
        return nil
    end
    local ukey = 'mm:user:' .. uid
    local val = redis.call('GET', ukey)
    local tkey = 'mm:ticket:' .. uid
    local ticket = redis.call('GET', tkey)
    if exclude ~= '' and uid == exclude then
        if val == expected_val and exclude_ticket ~= '__ANY__' then
            local same_ticket = (exclude_ticket == '' and not ticket) or (exclude_ticket ~= '' and ticket == exclude_ticket)
            if not same_ticket then
                redis.call('LPUSH', KEYS[1], uid)
                return nil
            end
        end
    elseif val == expected_val then
        local claim = ticket or '__LEGACY__'
        redis.call('SET', 'mm:claim:' .. uid, claim, 'EX', claim_ttl)
        return {uid, ticket or ''}
    end
end
"""

_REQUEUE_FRONT_LUA = """
local uid = ARGV[1]
local expected_val = ARGV[2]
local expected_ticket = ARGV[3]
local cur_val = redis.call('GET', KEYS[2])
if not cur_val then
    return 0
end
if expected_val ~= '' and cur_val ~= expected_val then
    return 0
end
if expected_ticket ~= '__ANY__' then
    local cur_ticket = redis.call('GET', KEYS[3])
    if expected_ticket == '' then
        if cur_ticket then
            return 0
        end
    elseif cur_ticket ~= expected_ticket then
        return 0
    end
end
redis.call('DEL', KEYS[4])
redis.call('LREM', KEYS[1], 0, uid)
redis.call('LPUSH', KEYS[1], uid)
return 1
"""

_DELETE_TICKET_LUA = """
if ARGV[1] == '' then
    if redis.call('EXISTS', KEYS[2]) == 0 then
        redis.call('DEL', KEYS[1], KEYS[3])
        return 1
    end
    return 0
end
if redis.call('GET', KEYS[2]) == ARGV[1] then
    redis.call('DEL', KEYS[1], KEYS[2], KEYS[3])
    return 1
end
return 0
"""


def _user_key(user_id: int) -> str:
    return f"mm:user:{user_id}"


def _ticket_key(user_id: int) -> str:
    return f"mm:ticket:{user_id}"


def _claim_key(user_id: int) -> str:
    return f"mm:claim:{user_id}"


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


async def _delete_ticket(user_id: int, expected_ticket: object = _UNSET) -> None:
    if expected_ticket is _UNSET:
        await redis_client.delete(_user_key(user_id), _ticket_key(user_id), _claim_key(user_id))
        return
    expected_arg = "" if expected_ticket is None else str(expected_ticket)
    await redis_client.eval(
        _DELETE_TICKET_LUA,
        3,
        _user_key(user_id),
        _ticket_key(user_id),
        _claim_key(user_id),
        expected_arg,
    )


async def _user_games_count(db: AsyncSession, user_id: int) -> int:
    white_cnt = await db.scalar(
        select(func.count()).select_from(Game).where(Game.white_id == user_id)
    )
    black_cnt = await db.scalar(
        select(func.count()).select_from(Game).where(Game.black_id == user_id)
    )
    return int(white_cnt or 0) + int(black_cnt or 0)


def _ticket_gen(ticket: object) -> int | None:
    if not isinstance(ticket, str) or ":" not in ticket:
        return None
    prefix, _, _ = ticket.partition(":")
    return int(prefix) if prefix.isdigit() else None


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
    current_gen = await _user_games_count(db, user.id)
    queue_val = _make_user_queue_val(tc, mode)
    q_key = _queue_key(tc, mode)
    res = await redis_client.eval(
        _ENQUEUE_LUA,
        4,
        _user_key(user.id),
        _ticket_key(user.id),
        _claim_key(user.id),
        q_key,
        str(user.id),
        queue_val,
        f"{current_gen}:{uuid.uuid4().hex}",
        str(_QUEUE_TTL_S),
        str(current_gen),
        *time_controls,
    )
    if res == "conflict":
        raise AppError(409, "QUEUE_CONFLICT", "Вы уже находитесь в другой очереди")


async def dequeue(user) -> None:
    await redis_client.eval(
        _DEQUEUE_LUA,
        3,
        _user_key(user.id),
        _ticket_key(user.id),
        _claim_key(user.id),
        str(user.id),
    )


async def _active_game_status(db: AsyncSession, user_id: int) -> dict | None:
    active = await db.get(ActivePlayer, user_id)
    if active is not None:
        game = await db.get(Game, active.game_id)
        return {
            "status": "matched",
            "time_control": game.time_control,
            "game_id": str(game.id),
            "mode": game.mode,
        }
    return None


async def status(db: AsyncSession, user) -> dict:
    matched = await _active_game_status(db, user.id)
    if matched is not None:
        return matched
    if await redis_client.exists(_user_key(user.id)):
        current_gen = await _user_games_count(db, user.id)
        time_controls = list(await get_setting(db, "time_controls"))
        val = await redis_client.eval(
            _STATUS_POLL_LUA,
            3,
            _user_key(user.id),
            _ticket_key(user.id),
            _claim_key(user.id),
            str(user.id),
            str(_QUEUE_TTL_S),
            str(current_gen),
            *time_controls,
        )
        if val is not None:
            tc, mode = _parse_user_queue_val(val)
            return {"status": "queued", "time_control": tc, "game_id": None, "mode": mode}
    # Между первым чтением и проверкой Redis воркер мог создать партию и убрать заявку.
    matched = await _active_game_status(db, user.id)
    if matched is not None:
        return matched
    return {"status": "idle", "time_control": None, "game_id": None, "mode": None}


async def _pop_live_ticket(
    queue_key: str,
    tc: str,
    mode: str = "dep",
    *,
    exclude: str | None = None,
    exclude_ticket: object = _UNSET,
) -> tuple[str, str | None] | None:
    exclude_ticket_arg = (
        "__ANY__"
        if exclude_ticket is _UNSET
        else ("" if exclude_ticket is None else str(exclude_ticket))
    )
    res = await redis_client.eval(
        _POP_LIVE_LUA,
        1,
        queue_key,
        _make_user_queue_val(tc, mode),
        exclude or "",
        str(_CLAIM_TTL_S),
        exclude_ticket_arg,
    )
    if not res:
        return None
    return res[0], (res[1] or None)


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


async def _blocked_ids_for_db(db: AsyncSession, user_id: int) -> set[int]:
    blocked = set(
        (
            await db.scalars(
                select(UserBlock.blocked_id).where(UserBlock.blocker_id == user_id)
            )
        ).all()
    )
    blocked.update(
        (
            await db.scalars(
                select(UserBlock.blocker_id).where(UserBlock.blocked_id == user_id)
            )
        ).all()
    )
    return blocked


async def _is_blocked_pair(db: AsyncSession, a_id: int, b_id: int) -> bool:
    row = await db.scalar(
        select(UserBlock.id)
        .where(
            or_(
                and_(UserBlock.blocker_id == a_id, UserBlock.blocked_id == b_id),
                and_(UserBlock.blocker_id == b_id, UserBlock.blocked_id == a_id),
            )
        )
        .limit(1)
    )
    return row is not None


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


async def _requeue_front(
    queue_key: str,
    user_id: str,
    expected_val: str | None = None,
    expected_ticket: object = _UNSET,
) -> bool:
    uid = int(user_id)
    ticket_arg = (
        "__ANY__"
        if expected_ticket is _UNSET
        else ("" if expected_ticket is None else str(expected_ticket))
    )
    res = await redis_client.eval(
        _REQUEUE_FRONT_LUA,
        4,
        queue_key,
        _user_key(uid),
        _ticket_key(uid),
        _claim_key(uid),
        str(user_id),
        expected_val or "",
        ticket_arg,
    )
    return bool(res)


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
) -> bool:
    queue_val = _make_user_queue_val(tc, mode)
    if a == b:
        await _requeue_front(queue_key, a, queue_val, a_ticket)
        return True
    try:
        async with SessionLocal() as db:
            async with db.begin():
                # Строгий порядок блокировок: сначала lock_social_user по возрастанию ID,
                # затем lock_user_lifecycle по возрастанию ID (как в ban_user/accept_invite),
                # чтобы избежать дедлока и гонки с block_user.
                pair_ids = sorted((int(a), int(b)))
                for uid in pair_ids:
                    await lock_social_user(db, uid)
                for uid in pair_ids:
                    await lock_user_lifecycle(db, uid)
                a_live = await _is_ticket_live(int(a), tc, mode, a_ticket)
                if a_live:
                    a_gen = _ticket_gen(a_ticket)
                    if a_gen is not None and a_gen < await _user_games_count(db, int(a)):
                        await _delete_ticket(int(a), a_ticket)
                        a_live = False
                b_live = await _is_ticket_live(int(b), tc, mode, b_ticket)
                if b_live:
                    b_gen = _ticket_gen(b_ticket)
                    if b_gen is not None and b_gen < await _user_games_count(db, int(b)):
                        await _delete_ticket(int(b), b_ticket)
                        b_live = False
                if not (a_live and b_live):
                    if b_live:
                        await _requeue_front(queue_key, b, queue_val, b_ticket)
                    if a_live:
                        await _requeue_front(queue_key, a, queue_val, a_ticket)
                    return True
                if await _is_blocked_pair(db, int(a), int(b)):
                    await _requeue_front(queue_key, b, queue_val, b_ticket)
                    await _requeue_front(queue_key, a, queue_val, a_ticket)
                    return True
                await create_game(db, int(a), int(b), tc, now, mode=mode)
            await run_after_commit(db)
    except Exception as exc:
        if isinstance(exc, AppError) and exc.code == "INVALID_TIME_CONTROL":
            await _delete_ticket(int(a), a_ticket)
            await _delete_ticket(int(b), b_ticket)
            return False
        if isinstance(exc, AppError) and exc.code == "LOADOUT_INCOMPLETE":
            # Откат уже произошёл. Неполную экипировку — из очереди, второго — обратно.
            async with SessionLocal() as db2:
                incomplete = {
                    int(user_id)
                    for user_id in (a, b)
                    if not await loadout_complete(db2, int(user_id))
                }
            for user_id, ticket in ((b, b_ticket), (a, a_ticket)):
                if int(user_id) in incomplete:
                    await _delete_ticket(int(user_id), ticket)
                else:
                    await _requeue_front(queue_key, user_id, queue_val, ticket)
            return True
        if isinstance(exc, AppError) and exc.code == "USER_BANNED":
            banned = await _banned_ids([int(a), int(b)])
            for user_id, ticket in ((b, b_ticket), (a, a_ticket)):
                if int(user_id) in banned:
                    await _delete_ticket(int(user_id), ticket)
                else:
                    await _requeue_front(queue_key, user_id, queue_val, ticket)
            return True
        if not (isinstance(exc, AppError) and exc.code == "ALREADY_IN_GAME"):
            # Любой другой сбой: вернуть в очередь только ещё актуальные заявки в исходном порядке.
            await _requeue_front(queue_key, b, queue_val, b_ticket)
            await _requeue_front(queue_key, a, queue_val, a_ticket)
            raise
        # Откат уже произошёл.
        # Кто-то из пары уже в партии.
        in_game = await _in_game_ids([int(a), int(b)])
        for user_id, ticket in ((b, b_ticket), (a, a_ticket)):
            if int(user_id) in in_game:
                await _delete_ticket(int(user_id), ticket)
            else:
                await _requeue_front(queue_key, user_id, queue_val, ticket)
        return True
    # Пара создана: удаляем только совпавшие ticket-ы (новый поиск после abort не трогаем).
    await _delete_ticket(int(a), a_ticket)
    await _delete_ticket(int(b), b_ticket)
    return True


async def tick(now: datetime) -> None:
    async with SessionLocal() as db:
        time_controls = list(await get_setting(db, "time_controls"))
    for mode in ("dep", "classic"):
        for tc in time_controls:
            queue_key = _queue_key(tc, mode)
            queue_val = _make_user_queue_val(tc, mode)
            max_iters = max(1, await redis_client.llen(queue_key))
            unmatched: list[tuple[str, str | None]] = []
            try:
                for _ in range(max_iters):
                    if await redis_client.llen(queue_key) < 2:
                        break
                    popped_a = await _pop_live_ticket(queue_key, tc, mode)
                    if popped_a is None:
                        break
                    a, a_ticket = popped_a
                    async with SessionLocal() as db:
                        blocked_for_a = await _blocked_ids_for_db(db, int(a))
                    skipped: list[tuple[str, str | None]] = []
                    popped_b: tuple[str, str | None] | None = None
                    try:
                        while True:
                            cand = await _pop_live_ticket(
                                queue_key, tc, mode, exclude=a, exclude_ticket=a_ticket
                            )
                            if cand is None:
                                break
                            cand_id, cand_ticket = cand
                            if int(cand_id) in blocked_for_a:
                                skipped.append((cand_id, cand_ticket))
                                continue
                            popped_b = (cand_id, cand_ticket)
                            break
                    finally:
                        for sk_id, sk_ticket in reversed(skipped):
                            await _requeue_front(queue_key, sk_id, queue_val, sk_ticket)
                    if popped_b is None:
                        unmatched.append((a, a_ticket))
                        if await redis_client.llen(queue_key) < 2:
                            break
                        continue
                    b, b_ticket = popped_b
                    matched_ok = await _match_pair(
                        a,
                        b,
                        tc,
                        now,
                        queue_key,
                        mode=mode,
                        a_ticket=a_ticket,
                        b_ticket=b_ticket,
                    )
                    if not matched_ok:
                        break
            finally:
                for um_id, um_ticket in reversed(unmatched):
                    await _requeue_front(queue_key, um_id, queue_val, um_ticket)
