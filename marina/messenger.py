"""Private chat routing: legacy Telegram IDs remain integers.

MAX IDs are namespaced strings in the existing unique account route column.
SQLite INTEGER affinity retains nonnumeric text. No automatic account linking.
Only authenticated platform adapters may construct routes.
"""

import re

from . import require


def max_route(user_id):
    require(type(user_id) is int and 0 < user_id < 2**63, "Неверный пользователь MAX")
    return "max:" + str(user_id)


def max_id(route):
    if not isinstance(route, str) or not re.fullmatch(r"max:[1-9][0-9]{0,18}", route):
        return None
    value = int(route[4:])
    return value if value < 2**63 else None


def is_admin_route(app, route):
    value = max_id(route)
    if value is not None:
        return bool(app.config.get("MAX_BOT_ENABLED")) and value in app.config.get(
            "MAX_ADMIN_IDS", set()
        )
    return type(route) is int and route in app.config["ADMIN_TELEGRAM_IDS"]


def admin_routes(app):
    routes = sorted(app.config["ADMIN_TELEGRAM_IDS"])
    if app.config.get("MAX_BOT_ENABLED") and app.config.get("MAX_BOT_TOKEN"):
        routes.extend(max_route(value) for value in sorted(app.config.get("MAX_ADMIN_IDS", set())))
    return routes


def account_label(route):
    value = max_id(route)
    return "MAX ID: " + str(value) if value is not None else "Telegram ID: " + str(route)


def contact_link(route):
    # There is no verified public MAX deep link by arbitrary numeric user ID.
    return "tg://user?id=" + str(route) if type(route) is int and route > 0 else None


def max_specialist(app, db):
    value = app.config.get("MAX_SPECIALIST_ID", 0)
    if type(value) is not int or not 0 < value < 2**63:
        return None
    route = max_route(value)
    if not is_admin_route(app, route):
        return None
    row = db.execute(
        "SELECT name FROM accounts WHERE telegram_id=? AND role='admin' AND blocked=0",
        (route,),
    ).fetchone()
    return (value, row["name"]) if row and row["name"] else None


def max_username(app):
    value = str(app.config.get("MAX_BOT_USERNAME", "")).strip().removeprefix("@")
    return value if re.fullmatch(r"[a-zA-Z0-9_]{3,64}", value) else None


def require_max_sales(app, db):
    from .commerce import policies

    ops = policies(db, "operations")
    require(
        app.config.get("MAX_BOT_ENABLED") is True
        and app.config.get("MAX_SALES_ENABLED") is True
        and max_username(app)
        and ops
        and ops["data"].get("max_sales_approved") is True
        and not ops["data"].get("pause_sales"),
        "Продажи в MAX ещё не согласованы",
        403,
    )


def payment_surface(app, db, actor, requested, currency):
    account = db.execute("SELECT telegram_id FROM accounts WHERE id=?", (actor,)).fetchone()
    if account and max_id(account["telegram_id"]) is not None:
        require_max_sales(app, db)
        require(currency == "RUB", "Telegram Stars недоступны в MAX", 403)
        return "max"
    require(requested in ("telegram", "web"), "Укажите поверхность покупки")
    return requested
