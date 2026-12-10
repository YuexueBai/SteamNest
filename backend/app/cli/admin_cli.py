"""管理员账号命令行工具。

管理员账号不提供任何 HTTP 注册入口，只能由运维在服务器本地预先创建：

    python -m app.cli.admin_cli create-admin <username>
    python -m app.cli.admin_cli reset-password <username>
    python -m app.cli.admin_cli list-admins

密码通过 getpass 交互输入两次，任何命令输出与数据库都不会出现明文密码
（数据库中只保存 Argon2 哈希）。
"""

import argparse
import getpass
import sys

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import select

from app.core.database import SessionLocal, upgrade_database_schema
from app.domains.account.features import ensure_feature_defaults
from app.core.models import AdminUser  # noqa: F401 - 注册 admin_users / admin_tokens
from app.core.schemas import Password, Username
from app.core.security import hash_password, utc_now

_username_adapter = TypeAdapter(Username)
_password_adapter = TypeAdapter(Password)


def _parse_username(raw: str) -> str | None:
    try:
        return _username_adapter.validate_python(raw)
    except ValidationError:
        print(
            "Invalid username: use 3-32 characters from letters, digits, '_', '.' or '-'.",
            file=sys.stderr,
        )
        return None


def _prompt_password() -> str | None:
    password = getpass.getpass("Password (at least 8 characters): ")
    try:
        password = _password_adapter.validate_python(password)
    except ValidationError:
        print("Invalid password: use 8-128 characters.", file=sys.stderr)
        return None

    confirm = getpass.getpass("Repeat password: ")
    if password != confirm:
        print("Passwords do not match.", file=sys.stderr)
        return None
    return password


def _prepare_database() -> None:
    upgrade_database_schema()
    # 管理后台依赖的开关默认值；补齐缺失 key，不覆盖已有值。
    with SessionLocal() as db:
        ensure_feature_defaults(db)


def create_admin(username: str) -> int:
    normalized = _parse_username(username)
    if normalized is None:
        return 1

    with SessionLocal() as db:
        if db.scalar(select(AdminUser).where(AdminUser.username == normalized)) is not None:
            print(f"Admin '{normalized}' already exists; password was not changed.", file=sys.stderr)
            return 1

        password = _prompt_password()
        if password is None:
            return 1

        now = utc_now()
        db.add(
            AdminUser(
                username=normalized,
                password_hash=hash_password(password),
                updated_at=now,
            )
        )
        db.commit()

    print(f"Admin '{normalized}' created.")
    return 0


def reset_password(username: str) -> int:
    normalized = _parse_username(username)
    if normalized is None:
        return 1

    with SessionLocal() as db:
        admin = db.scalar(select(AdminUser).where(AdminUser.username == normalized))
        if admin is None:
            print(f"Admin '{normalized}' does not exist.", file=sys.stderr)
            return 1

        password = _prompt_password()
        if password is None:
            return 1

        admin.password_hash = hash_password(password)
        admin.updated_at = utc_now()
        # 改密后让该管理员现有的登录 Token 立即失效。
        admin.token = None
        db.commit()

    print(f"Password for admin '{normalized}' updated.")
    return 0


def list_admins() -> int:
    with SessionLocal() as db:
        admins = db.scalars(select(AdminUser).order_by(AdminUser.id)).all()
        if not admins:
            print("No administrators. Use create-admin to create one.")
            return 0
        for admin in admins:
            print(f"{admin.id}\t{admin.username}\tcreated_at={admin.created_at.isoformat()}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli.admin_cli",
        description="Manage SteamNest administrator accounts (no HTTP registration).",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    create_parser = subparsers.add_parser("create-admin", help="Create an administrator")
    create_parser.add_argument("username")

    reset_parser = subparsers.add_parser(
        "reset-password", help="Reset an administrator's password"
    )
    reset_parser.add_argument("username")

    subparsers.add_parser("list-admins", help="List administrator usernames")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    _prepare_database()

    if args.command == "create-admin":
        return create_admin(args.username)
    if args.command == "reset-password":
        return reset_password(args.username)
    if args.command == "list-admins":
        return list_admins()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
