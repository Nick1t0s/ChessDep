from sqlalchemy import select

from app.cli import make_admin
from app.models import AdminAudit, User
from tests.conftest import register


async def test_make_admin(client, db) -> None:
    resp = await register(client, login="bob")
    assert resp.status_code == 201

    assert await make_admin("bob") is True

    async with db.begin():
        user = await db.scalar(select(User).where(User.login == "bob"))
        audits = (await db.scalars(select(AdminAudit))).all()
    assert user is not None
    assert user.role == "admin"
    assert len(audits) == 1
    assert audits[0].action == "cli_make_admin"
    assert audits[0].target == "bob"
    assert audits[0].admin_id is None


async def test_make_admin_banned_single_error(client, db, capsys) -> None:
    resp = await register(client, login="banned_user", email="banned@example.com")
    assert resp.status_code == 201

    async with db.begin():
        user = await db.scalar(select(User).where(User.login == "banned_user"))
        user.is_banned = True

    assert await make_admin("banned_user") is False
    err = capsys.readouterr().err
    assert "заблокированному" in err
    assert "не найден" not in err.lower()


def test_cli_main_banned_single_error(monkeypatch, capsys) -> None:
    from app import cli

    async def fake_make_admin(login: str) -> bool:
        print("Нельзя выдать права администратора заблокированному пользователю", file=sys.stderr)
        return False

    import sys

    monkeypatch.setattr(cli, "make_admin", fake_make_admin)
    rc = cli.main(["make-admin", "banned_user"])
    assert rc == 1
    err = capsys.readouterr().err
    assert err.strip().splitlines() == [
        "Нельзя выдать права администратора заблокированному пользователю"
    ]
