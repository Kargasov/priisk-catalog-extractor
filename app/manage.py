"""Управление модераторами из командной строки.

    python -m app.manage create-user moderator@priisk.pro --name "Иван"
    python -m app.manage set-password moderator@priisk.pro
    python -m app.manage disable-user moderator@priisk.pro
    python -m app.manage enable-user moderator@priisk.pro
    python -m app.manage list-users

В Docker то же самое через `docker compose exec app python -m app.manage …`.
Пароль спрашивается интерактивно и не попадает в историю команд.
"""
import argparse
import getpass
import sqlite3
import sys

from .auth import check_new_password, hash_password
from .config import get_settings
from .db import Database


def _ask_password() -> str:
    while True:
        first = getpass.getpass("Пароль: ")
        problem = check_new_password(first)
        if problem:
            print(problem)
            continue
        if getpass.getpass("Повторите пароль: ") != first:
            print("Пароли не совпадают")
            continue
        return first


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.manage", description="Пользователи прИИск: модераторы и поставщики")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("create-user", help="добавить модератора")
    p.add_argument("email")
    p.add_argument("--name", default="")
    p.add_argument("--role", default="moderator", choices=["moderator", "supplier"],
                   help="поставщики обычно регистрируются сами в /account")
    for cmd, text in (("set-password", "сменить пароль"), ("disable-user", "заблокировать"),
                      ("enable-user", "разблокировать")):
        sub.add_parser(cmd, help=text).add_argument("email")
    sub.add_parser("list-users", help="список модераторов")
    args = parser.parse_args(argv)

    db = Database(get_settings().db_path)
    db.init()

    if args.cmd == "create-user":
        try:
            db.create_user(args.email, hash_password(_ask_password()), args.name, args.role)
        except sqlite3.IntegrityError:
            print(f"Пользователь {args.email} уже есть")
            return 1
        print(f"{'Модератор' if args.role == 'moderator' else 'Поставщик'} {args.email} добавлен")
    elif args.cmd == "set-password":
        if not db.set_password(args.email, hash_password(_ask_password())):
            print(f"Модератор {args.email} не найден")
            return 1
        print("Пароль изменён, все его сессии завершены")
    elif args.cmd in ("disable-user", "enable-user"):
        if not db.set_active(args.email, args.cmd == "enable-user"):
            print(f"Модератор {args.email} не найден")
            return 1
        print("Готово")
    elif args.cmd == "list-users":
        for u in db.list_users():
            state = "активен" if u["is_active"] else "заблокирован"
            role = "модератор" if u["role"] == "moderator" else "поставщик"
            print(f"{u['id']:>3}  {u['email']:<35} {u['name']:<20} {role:<10} {state}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
