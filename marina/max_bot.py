"""Authenticated MAX webhook and durable, route-serialized inbox.

Acknowledge only after storage. Do not replay ambiguous business effects after a
crash; mark for review instead. Never log client data or upstream exceptions.
"""

import hashlib
import json
import threading
import time
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait

from flask import request

from . import Problem, object_get, require
from .db import connect, transaction
from .max_transport import MaxTransport, verify_webhook_secret
from .messenger import max_route


def enabled(app):
    return (
        app.config.get("MAX_BOT_ENABLED") is True
        and bool(app.config.get("MAX_BOT_TOKEN"))
        and verify_webhook_secret(
            app.config.get("MAX_WEBHOOK_SECRET"), app.config.get("MAX_WEBHOOK_SECRET")
        )
    )


def normalize(update):
    if not isinstance(update, dict):
        return None
    kind = update.get("update_type")
    if kind not in ("bot_started", "message_created", "message_callback"):
        return None
    if kind == "bot_started":
        user = update.get("user")
        identifier = update.get("timestamp")
        if type(identifier) is not int:
            return None
        text, attachments, callback = (
            "/contact" if update.get("payload") == "contact_specialist" else "/start",
            [],
            None,
        )
    else:
        message = update.get("message")
        if not isinstance(message, dict):
            return None
        recipient, body = message.get("recipient"), message.get("body")
        if not isinstance(recipient, dict) or recipient.get("chat_type") != "dialog":
            return None
        if not isinstance(body, dict):
            return None
        callback = None
        if kind == "message_callback":
            callback = update.get("callback")
            if not isinstance(callback, dict):
                return None
            user, identifier = callback.get("user"), callback.get("callback_id")
            text, attachments = "", []
        else:
            user, identifier = message.get("sender"), body.get("mid")
            text, attachments = body.get("text") or "", body.get("attachments") or []
        if not isinstance(identifier, str) or not 1 <= len(identifier) <= 1024:
            return None
    if not isinstance(user, dict) or user.get("is_bot") or not isinstance(text, str):
        return None
    if type(user.get("user_id")) is not int or not 0 < user["user_id"] < 2**63:
        return None
    route = max_route(user["user_id"])
    if len(text) > 4000 or not isinstance(attachments, list) or len(attachments) > 12:
        return None
    if callback and (
        not isinstance(callback.get("payload"), str) or len(callback["payload"]) > 1024
    ):
        return None
    fingerprint = [kind, route, identifier]
    if callback:
        # Distinguish genuine repeated presses even if a keyboard ID is reused.
        fingerprint.extend(
            (callback.get("timestamp", update.get("timestamp")), callback["payload"])
        )
    key = hashlib.sha256(json.dumps(fingerprint, separators=(",", ":")).encode()).hexdigest()
    result = {
        "route": route,
        "user": {"id": route, "first_name": str(user.get("first_name") or "")[:120]},
        "text": text,
        "attachments": attachments,
    }
    if callback:
        result["callback"] = {"id": identifier, "data": callback["payload"]}
    return key, result


def register_max(app):
    from .max_documents import register_max_documents

    register_max_documents(app)

    @app.post("/api/webhooks/max")
    def webhook():
        require(enabled(app), "MAX не настроен", 503)
        require(
            verify_webhook_secret(
                app.config["MAX_WEBHOOK_SECRET"], request.headers.get("X-Max-Bot-Api-Secret")
            ),
            "Неверный секрет MAX",
            401,
        )
        require(
            request.content_length is None or request.content_length <= 256 * 1024,
            "Событие MAX слишком велико",
            413,
        )
        normalized = normalize(request.get_json(silent=True))
        if normalized:
            key, event = normalized
            payload = json.dumps(event, ensure_ascii=False)
            require(len(payload.encode()) <= 256 * 1024, "Событие MAX слишком велико", 413)
            with transaction(app.config["DATABASE"]) as db:
                db.execute(
                    "INSERT OR IGNORE INTO max_inbox(id,route,payload,status,created) "
                    "VALUES(?,?,?,'pending',?)",
                    (key, event["route"], payload, int(app.config["CLOCK"]())),
                )
        return {"ok": True}


def dispatch(app, key, event):
    from .bot import Bot
    from .providers import telegram

    route = event["route"]
    try:
        bot = Bot(app, event["user"], route, "max:" + key)
    except Problem as error:
        if error.status != 403:
            raise
        telegram(
            app,
            "sendMessage",
            {"chat_id": route, "text": "Доступ к аккаунту ограничен. Обратитесь к специалисту."},
        )
        return
    try:
        callback = event.get("callback")
        if callback:
            value = callback["data"]
            require(value.startswith("b:"), "Откройте меню заново")
            with connect(app.config["DATABASE"]) as db:
                obj = object_get(db, value[2:], "bot_callback", bot.owner)
            require(bot.now - obj["created"] < 7 * 24 * 3600, "Кнопка устарела, откройте /start")
            try:
                MaxTransport(app).answer_callback(callback["id"], "Принято")
            except Problem:
                # A stale transient acknowledgement must not prevent a valid owned action.
                pass
            bot.action(obj["data"]["action"], obj["data"])
        elif event["attachments"]:
            from .max_media import incoming_message

            bot.message(incoming_message(event))
        else:
            bot.message(
                {
                    "text": event["text"],
                    "from": event["user"],
                    "chat": {"id": route, "type": "private"},
                }
            )
    except Problem as error:
        if error.status >= 500:
            raise
        bot.send(error.message, [("В меню", "menu", {})])


# A single dedicated service owns these claims. The DB transaction also
# serializes claims across threads; do not expire a live local claim.
_claim_lock = threading.Lock()
_active_claims = set()


def work_once(app):
    if not enabled(app):
        return 0
    now = int(app.config["CLOCK"]())
    path = app.config["DATABASE"]
    with _claim_lock:
        with transaction(path) as db:
            active = [key for database, key in _active_claims if database == path]
            # Never expire an in-flight local operation even if it exceeds the lease.
            exclusion = " AND id NOT IN (" + ",".join("?" for _ in active) + ")" if active else ""
            db.execute(
                "UPDATE max_inbox SET status='uncertain',payload=NULL "
                "WHERE status='processing' AND leased_until<=?" + exclusion,
                (now, *active),
            )
            db.execute(
                "DELETE FROM max_inbox WHERE status='done' AND created<?", (now - 7 * 86400,)
            )
            row = db.execute(
                "SELECT * FROM max_inbox WHERE status='pending' AND NOT EXISTS "
                "(SELECT 1 FROM max_inbox AS active WHERE active.route=max_inbox.route "
                "AND active.status='processing') ORDER BY created,rowid LIMIT 1"
            ).fetchone()
            if not row:
                return 0
            db.execute(
                "UPDATE max_inbox SET status='processing',leased_until=? WHERE id=?",
                (now + 600, row["id"]),
            )
        _active_claims.add((path, row["id"]))
    started = time.monotonic()
    status = "uncertain"
    try:
        try:
            dispatch(app, row["id"], json.loads(row["payload"]))
            status = "done"
        except Exception:
            # No client payload, upstream exception or credential in logs.
            print("MAX inbox event needs reconciliation", flush=True)
        with transaction(path) as db:
            db.execute(
                "UPDATE max_inbox SET status=?,payload=NULL,leased_until=NULL,route=? "
                "WHERE id=? AND status='processing' AND leased_until=?",
                (status, "" if status == "done" else row["route"], row["id"], now + 600),
            )
    finally:
        with _claim_lock:
            _active_claims.discard((path, row["id"]))
        print(
            json.dumps(
                {
                    "event": "max_inbox_processed",
                    "status": status,
                    "queue_wait_ms": max(0, now - row["created"]) * 1000,
                    "processing_ms": round((time.monotonic() - started) * 1000),
                }
            ),
            flush=True,
        )
    return 1


def run_worker(app, once=False):
    if once:
        return work_once(app)
    stop = threading.Event()

    def loop():
        while not stop.is_set():
            if not work_once(app):
                stop.wait(0.25)

    # Bounded parallelism across routes only. SQLite claims remain atomic.
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="max") as pool:
        futures = [pool.submit(loop) for _ in range(2)]
        try:
            done, _ = wait(futures, return_when=FIRST_EXCEPTION)
            for future in done:
                future.result()
        finally:
            stop.set()


def subscription_status(app, subscribe=False):
    from urllib.parse import urlsplit

    require(enabled(app), "MAX не настроен", 503)
    base = str(app.config.get("PUBLIC_URL", "")).rstrip("/")
    parts = urlsplit(base)
    require(
        parts.scheme == "https"
        and parts.hostname
        and not parts.path
        and not parts.query
        and not parts.fragment
        and not parts.username
        and not parts.password,
        "Укажите публичный HTTPS-домен",
        503,
    )
    url = base + "/api/webhooks/max"
    client = MaxTransport(app)
    info = client.get_me()
    require(
        type(info.get("user_id")) is int and info["user_id"] > 0,
        "MAX не подтвердил данные бота",
        503,
    )
    subscriptions = client.subscriptions().get("subscriptions")
    require(isinstance(subscriptions, list), "MAX не подтвердил подписки", 503)
    require(
        all(isinstance(item, dict) and item.get("url") == url for item in subscriptions),
        "Найдена другая подписка MAX; проверьте её вручную",
        409,
    )
    if subscribe:
        client.subscribe(url, app.config["MAX_WEBHOOK_SECRET"])
        subscriptions = client.subscriptions().get("subscriptions")
        require(
            isinstance(subscriptions, list)
            and any(isinstance(item, dict) and item.get("url") == url for item in subscriptions),
            "Webhook MAX не подтверждён",
            503,
        )
    return {"bot_authenticated": True, "webhook_registered": bool(subscriptions)}
