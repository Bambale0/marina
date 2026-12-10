"""External boundaries. Credentials and upstream bodies are never logged."""

import hashlib
import hmac
import json
import os
import ssl
import time
from functools import lru_cache
from datetime import datetime
from decimal import Decimal, InvalidOperation
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import HTTPSHandler, HTTPRedirectHandler, Request, build_opener, urlopen

from flask import Response, g, request
from . import Problem, body, object_get, protected, reason, require
from .commerce import checkout_open, confirm, provider_enabled
from .db import audit, emit, insert, transaction, unpack, update


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


@lru_cache(maxsize=8)
def _max_tls_context(cafile, revision):
    context = ssl.create_default_context()
    if cafile:
        context.load_verify_locations(cafile=cafile)
    return context


def remote(app, method, url, data=None, headers=None, timeout=8):
    if app.config.get("HTTP_TRANSPORT"):
        return app.config["HTTP_TRANSPORT"](method, url, data, headers or {})
    req = Request(
        url,
        data=json.dumps(data).encode() if data is not None else None,
        method=method,
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    is_max = url.startswith("https://platform-api2.max.ru/")
    started = time.monotonic()
    outcome = "error"
    try:
        if is_max:
            cafile = app.config.get("MAX_CA_FILE") or ""
            revision = os.stat(cafile).st_mtime_ns if cafile else None
            context = _max_tls_context(cafile, revision)
            opener = build_opener(_NoRedirect(), HTTPSHandler(context=context)).open
        else:
            opener = urlopen
        with opener(req, timeout=timeout) as response:
            result = json.load(response)
            outcome = "ok"
            return result
    except HTTPError as error:
        if is_max:
            try:
                payload = json.loads(error.read(16384))
                if payload.get("code") == "attachment.not.ready":
                    return {"success": False, "code": "attachment.not.ready"}
            except (ValueError, AttributeError):
                pass
        raise Problem("Внешний сервис недоступен; операция сохранена для проверки", 503) from None
    except (URLError, TimeoutError, ValueError, OSError) as error:
        # Includes neither URL with bot token nor upstream response body.
        raise Problem("Внешний сервис недоступен; операция сохранена для проверки", 503) from error
    finally:
        if is_max:
            print(
                json.dumps(
                    {
                        "event": "max_api_request",
                        "method": method,
                        "status": outcome,
                        "duration_ms": round((time.monotonic() - started) * 1000),
                    }
                ),
                flush=True,
            )


def telegram(app, method, data):
    from .telegram_copy import style_message

    original_text = data.get("text")
    data = style_message(method, data)
    from .messenger import max_id

    recipient = max_id(data.get("chat_id"))
    if recipient is not None:
        from .max_transport import MaxTransport

        require(app.config.get("MAX_BOT_ENABLED"), "MAX отключён", 503)
        client = MaxTransport(app)
        if (
            isinstance(data.get("text"), str)
            and len(data["text"]) > 4000
            and isinstance(original_text, str)
        ):
            data = {**data, "text": original_text}
        rows = (data.get("reply_markup") or {}).get("inline_keyboard")
        from .max_copy import max_copy

        text, rows = max_copy(app, data.get("text"), rows)
        data = {**data, "text": text}
        if method == "sendMessage":
            message = client.send_message(recipient, data["text"], buttons=rows)
            return {"message_id": message.get("body", {}).get("mid")}
        if method == "editMessageText":
            client.edit_message(data["message_id"], data["text"], buttons=rows)
            return {"message_id": data["message_id"]}
        require(False, "Неподдерживаемая операция MAX", 503)
    require(app.config["BOT_TOKEN"], "Telegram не настроен", 503)
    markup = data.get("reply_markup")
    if isinstance(markup, dict):
        markup = dict(markup)
        for key in ("inline_keyboard", "keyboard"):
            if key in markup:
                markup[key] = [
                    [
                        {
                            **(button if isinstance(button, dict) else {"text": button}),
                            "style": "success",
                        }
                        for button in row
                    ]
                    for row in markup[key]
                ]
        data = {**data, "reply_markup": markup}
    result = remote(
        app,
        "POST",
        "https://api.telegram.org/bot" + app.config["BOT_TOKEN"] + "/" + method,
        data,
    )
    require(result.get("ok"), "Telegram отклонил запрос", 503)
    return result["result"]


def lava(app, method, path, data=None):
    key = app.config.get("LAVA_API_KEY")
    require(key, "Lava.top не настроена", 503)
    return remote(app, method, "https://gate.lava.top" + path, data, {"X-Api-Key": key})


def invoice(app, attempt):
    """Called only after the durable attempt has committed. Never auto-retry Lava POST."""
    d = attempt["data"]
    require(provider_enabled(app, d.get("provider")), "Этот способ оплаты отключён")
    if d["provider"] == "tbank":
        from .tbank import init_invoice

        return init_invoice(app, attempt)
    if d["provider"] == "stars":
        link = telegram(
            app,
            "createInvoiceLink",
            {
                "title": d["title"][:32],
                "description": d["terms"][:255],
                "payload": d["order_id"],
                "provider_token": "",
                "currency": "XTR",
                "prices": [{"label": d["title"][:32], "amount": d["total"]}],
            },
        )
        return {"url": link, "provider_id": None}
    require(type(d["total"]) is int and d["total"] > 0, "Неверная сумма счёта")
    require(d["currency"] == "RUB", "Валюта тарифа не поддерживается")
    try:
        amount = d["total"] / 100
    except OverflowError:
        raise Problem("Сумма счёта слишком велика", 422)
    require(Decimal(str(amount)) * 100 == d["total"], "Сумма счёта теряет точность")
    return_path = d.get("return_path", "/")
    require(return_path in ("/", "/wallet", "/bot/max"), "Неверная страница возврата")
    if return_path == "/wallet":
        from .neurocoins import configured_web_origin

        return_origin = configured_web_origin(app)
        require(
            app.config.get("NEUROCOINS_LAVA_ENABLED") is True and return_origin,
            "Веб-кабинет пополнения недоступен",
            403,
        )
    else:
        return_origin = app.config["PUBLIC_URL"]
    return_base = return_origin.rstrip("/") + return_path
    result = lava(
        app,
        "POST",
        "/api/v3/invoice",
        {
            "email": d["email"],
            "offerId": d["offer_id"],
            "currency": "RUB",
            "amount": amount,
            "periodicity": "ONE_TIME",
            "clientUtm": {"utm_source": attempt["id"]},
            "successful_return_url": return_base + "?payment=success",
            "failure_return_url": return_base + "?payment=failed",
            "cancel_return_url": return_base + "?payment=cancelled",
        },
    )
    require(
        isinstance(result.get("id"), str)
        and str(result.get("paymentUrl", "")).startswith("https://"),
        "Неопределённый ответ Lava.top; нужна сверка",
        503,
    )
    return {"url": result["paymentUrl"], "provider_id": result["id"]}


def check_lava(app, db, attempt, now):
    d = attempt["data"]
    require(d.get("provider_id"), "Сначала сопоставьте внешний счёт")
    remote_invoice = lava(app, "GET", "/api/v1/invoices/" + quote(d["provider_id"], safe=""))
    if str(remote_invoice.get("status", "")).lower() != "completed":
        return {"status": remote_invoice.get("status", "unknown")}
    receipt = remote_invoice.get("receipt", {})
    try:
        value = Decimal(str(receipt["amount"])) * 100
        require(value == value.to_integral_value(), "Некорректная точность суммы")
        paid_at = int(
            datetime.fromisoformat(remote_invoice["datetime"].replace("Z", "+00:00")).timestamp()
        )
    except (ValueError, TypeError, KeyError, InvalidOperation):
        raise Problem("Неполное подтверждение Lava.top", 422)
    require(remote_invoice.get("id") == d["provider_id"], "Несоответствие внешнего счёта")
    order = object_get(db, d["order_id"], "order")
    return confirm(
        db,
        order,
        "lava",
        d["provider_id"],
        int(value),
        receipt.get("currency"),
        paid_at,
        now,
    )


def register_providers(app):
    app.config.setdefault("LAVA_API_KEY", os.getenv("LAVA_API_KEY", ""))
    app.config.setdefault("LAVA_WEBHOOK_SECRET", os.getenv("LAVA_WEBHOOK_SECRET", ""))

    @app.post("/api/orders/<id>/checkout")
    @protected()
    def checkout(id):
        o = object_get(g.db, id, "order", g.actor["id"])
        from .messenger import max_id, require_max_sales

        if max_id(g.actor["telegram_id"]) is not None:
            require_max_sales(app, g.db)
            require(
                o["data"].get("provider") in ("lava", "tbank"),
                "Telegram Stars недоступны в MAX",
                403,
            )
            if o["data"].get("product_snapshot", {}).get("service") == "guide":
                from .max_documents import variant

                asset = g.db.execute(
                    "SELECT body FROM blobs WHERE id=? AND case_id=? AND mime='application/pdf'",
                    (o["data"].get("asset_id"), o["data"].get("material_id")),
                ).fetchone()
                require(asset, "PDF для MAX недоступен", 503)
                variant(app, asset["body"])
        if o["data"].get("product_snapshot", {}).get("service") == "neurocoins":
            from .neurocoins import require_external_checkout

            require(
                app.config.get(
                    "NEUROCOINS_TBANK_ENABLED"
                    if o["data"].get("provider") == "tbank"
                    else "NEUROCOINS_LAVA_ENABLED"
                )
                is True
                and o["data"].get("surface") == "external_web",
                "Нейро-коины через внешние платежи не продаются внутри Telegram",
                403,
            )
            require_external_checkout(app)
        if (
            g.actor["role"] == "admin"
            and o["data"].get("product_snapshot", {}).get("service") != "neurocoins"
        ):
            from .commerce import admin_fulfill

            return admin_fulfill(g.db, o, g.actor["id"], g.now)
        require(
            provider_enabled(app, o["data"].get("provider")),
            "Этот способ оплаты отключён",
        )
        require(
            checkout_open(g.db, o, g.now),
            "Счёт уже оплачен или истёк",
        )
        row = g.db.execute(
            "SELECT * FROM objects WHERE kind='payment_attempt' AND json_extract(data,'$.order_id')=? ORDER BY created DESC LIMIT 1",
            (id,),
        ).fetchone()
        if row:
            return unpack(row)
        d = o["data"]
        request_data = body()
        product = d["product_snapshot"]
        payload = {
            "order_id": id,
            "provider": d["provider"],
            "currency": d["currency"],
            "total": d["total"],
            "title": product["title"],
            "terms": product["terms"],
            "return_path": (
                "/wallet"
                if product.get("service") == "neurocoins"
                else "/bot/max"
                if max_id(g.actor["telegram_id"]) is not None
                else "/"
            ),
        }
        if d["provider"] == "tbank":
            require(
                app.config.get("TBANK_TERMINAL_KEY")
                and app.config.get("TBANK_PASSWORD")
                and str(app.config.get("PUBLIC_URL", "")).startswith("https://"),
                "Настройте терминал Т-Банка и публичный HTTPS адрес",
                503,
            )
            if app.config.get("TBANK_RECEIPT_TAXATION"):
                email = request_data.get("email", "")
                require(
                    isinstance(email, str) and "@" in email and len(email) <= 64,
                    "Укажите email для онлайн-чека",
                )
                payload["email"] = email
        elif d["provider"] == "lava":
            require(
                app.config.get("LAVA_API_KEY") and app.config.get("LAVA_WEBHOOK_SECRET"),
                "Настройте Lava.top и webhook",
                503,
            )
            require(
                product.get("lava_offer_id") and app.config["PUBLIC_URL"].startswith("https://"),
                "Настройте offer ID и HTTPS-адрес",
            )
            email = request_data.get("email", "")
            require(
                isinstance(email, str) and "@" in email and len(email) <= 254,
                "Укажите email для чека",
            )
            payload.update(email=email, offer_id=product["lava_offer_id"])
        elif d["provider"] == "stars":
            require(
                app.config["BOT_TOKEN"] and app.config["TELEGRAM_WEBHOOK_SECRET"],
                "Настройте Telegram и webhook",
                503,
            )
        attempt = insert(g.db, "payment_attempt", payload, g.now, g.actor["id"], status="queued")
        emit(g.db, g.actor["id"], attempt["id"], "invoice.create", g.now)
        return attempt, 202

    @app.post("/api/admin/payments/<id>/<action>")
    @protected(admin=True)
    def payment_action(id, action):
        d = body()
        why = reason(d)
        attempt = object_get(g.db, id, "payment_attempt")
        require(d.get("revision") == attempt["revision"], "Попытка изменена", 409)
        if action == "reconcile":
            require(
                attempt["data"]["provider"] in ("lava", "tbank"),
                "Для Stars используйте журнал подтверждённых событий",
            )
            if attempt["data"]["provider"] == "tbank":
                from .tbank import check_state

                result = check_state(app, g.db, attempt, g.now)
            else:
                result = check_lava(app, g.db, attempt, g.now)
        elif action == "attach-invoice":
            require(
                attempt["data"]["provider"] in ("lava", "tbank")
                and attempt["status"] == "uncertain",
                "Сопоставление недоступно",
            )
            provider_id = d.get("provider_id")
            require(
                isinstance(provider_id, str) and 1 <= len(provider_id) < 200,
                "Укажите ID внешнего счёта",
            )
            result = update(
                g.db,
                attempt,
                g.now,
                {**attempt["data"], "provider_id": provider_id},
                "reconciled",
            )
            # Attaching an ID cannot grant access. The authenticated GET must confirm it.
        else:
            require(False, "Неизвестное действие", 404)
        audit(
            g.db,
            g.actor["id"],
            "payment." + action,
            attempt,
            g.now,
            why,
            attempt["revision"],
        )
        return result

    @app.post("/api/webhooks/tbank")
    def tbank_webhook():
        from .tbank import verify_notification
        from .commerce import process_payment_event, record_payment_event

        require(
            app.config.get("TBANK_TERMINAL_KEY") and app.config.get("TBANK_PASSWORD"),
            "Т-Банк не настроен",
            503,
        )
        data = body()
        require(verify_notification(app, data), "Неверная подпись Т-Банка", 401)
        payment_id = str(data.get("PaymentId", ""))
        attempt_id = data.get("OrderId")
        require(
            payment_id.isdigit()
            and 1 <= len(payment_id) <= 20
            and isinstance(attempt_id, str)
            and 1 <= len(attempt_id) <= 50,
            "Неверные идентификаторы платежа",
        )
        status = data.get("Status")
        if status == "CONFIRMED" and data.get("Success") is True:
            event = record_payment_event(
                app,
                "tbank",
                payment_id,
                {"provider_id": payment_id, "attempt_id": attempt_id},
                g.now,
            )
            try:
                process_payment_event(app, event["id"], g.now)
            except Exception:
                # The event was committed before processing; outbox safely retries.
                pass
        elif status in ("REFUNDED", "PARTIAL_REFUNDED", "REVERSED", "CHARGEBACK"):
            # Do not automatically revoke access: preserve verified adjustment for review.
            from .screening import idempotent

            # Multiple partial refunds can share a PaymentId and Status.
            # Deduplicate the exact signed notification rather than losing later changes.
            payload = {key: value for key, value in data.items() if key != "Token"}
            event_digest = hashlib.sha256(
                json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()
            ).hexdigest()
            with transaction(app.config["DATABASE"]) as db:
                idempotent(
                    db,
                    "tbank-adjustment",
                    event_digest,
                    {"status": status, "payment_id": payment_id, "attempt_id": attempt_id},
                    lambda: insert(
                        db,
                        "reconciliation",
                        {
                            "issue": "tbank_" + str(status).lower(),
                            "payment_id": payment_id,
                            "attempt_id": attempt_id,
                            "amount": data.get("Amount"),
                        },
                        g.now,
                        status="open",
                    ),
                )
        return Response("OK", mimetype="text/plain")

    @app.post("/api/webhooks/lava")
    def lava_webhook():
        secret = app.config["LAVA_WEBHOOK_SECRET"]
        require(secret, "Webhook Lava.top не настроен", 503)
        require(
            hmac.compare_digest(request.headers.get("X-Api-Key", ""), secret),
            "Неверный ключ webhook",
            401,
        )
        d = body()
        if d.get("eventType") == "payment.success":
            from .commerce import record_payment_event, process_payment_event

            event = record_payment_event(
                app,
                "lava",
                d.get("contractId"),
                {"provider_id": d.get("contractId")},
                g.now,
            )
            try:
                process_payment_event(app, event["id"], g.now)
            except Exception:
                return {"ok": True, "queued": True}
            return {"ok": True}
        with transaction(app.config["DATABASE"]) as db:
            event_type = d.get("event_type")
            if event_type in ("refund.success", "chargeback.initiated"):
                # Preserve authenticated financial evidence; policy-sensitive revocation is explicit.
                event_id = d.get("event_id")
                require(
                    isinstance(event_id, str)
                    and 1 <= len(event_id) < 200
                    and isinstance(d.get("created_at"), str)
                    and isinstance(d.get("data"), dict),
                    "Неверное событие",
                )
                from .screening import idempotent

                idempotent(
                    db,
                    "lava-adjustment",
                    event_id,
                    d,
                    lambda: insert(
                        db,
                        "reconciliation",
                        {"issue": event_type, "financial_event": d},
                        g.now,
                        status="open",
                    ),
                )
        return {"ok": True}
