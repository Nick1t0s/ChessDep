import argparse
import asyncio
import sys

from sqlalchemy import select

from app.db import SessionLocal, engine
from app.models import AdminAudit, User
from app.services.economy import lock_user, lock_user_lifecycle


async def make_admin(login: str) -> bool:
    try:
        async with SessionLocal() as db:
            async with db.begin():
                user = await db.scalar(select(User).where(User.login == login))
                if user is None:
                    print("Пользователь не найден", file=sys.stderr)
                    return False
                await lock_user_lifecycle(db, user.id)
                locked = await lock_user(db, user.id)
                if locked.is_banned:
                    print("Нельзя выдать права администратора заблокированному пользователю", file=sys.stderr)
                    return False
                locked.role = "admin"
                db.add(
                    AdminAudit(
                        admin_id=None,
                        action="cli_make_admin",
                        target=login,
                    )
                )
        return True
    finally:
        await engine.dispose()


async def revoke_admin(login: str) -> bool:
    try:
        async with SessionLocal() as db:
            async with db.begin():
                user = await db.scalar(select(User).where(User.login == login))
                if user is None:
                    print("Пользователь не найден", file=sys.stderr)
                    return False
                await lock_user_lifecycle(db, user.id)
                locked = await lock_user(db, user.id)
                locked.role = "user"
                db.add(
                    AdminAudit(
                        admin_id=None,
                        action="cli_revoke_admin",
                        target=login,
                    )
                )
        return True
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="app.cli")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("make-admin").add_argument("login")
    sub.add_parser("revoke-admin").add_argument("login")
    args = parser.parse_args(argv)

    if args.command == "make-admin":
        ok = asyncio.run(make_admin(args.login))
    elif args.command == "revoke-admin":
        ok = asyncio.run(revoke_admin(args.login))
    else:  # pragma: no cover
        return 2

    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
