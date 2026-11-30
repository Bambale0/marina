"""Full Stars and T-Bank guide refunds; partial or uncertain results require reconciliation."""

from flask import g
from . import body, object_get, protected, reason, require
from .commerce import policies
from .db import audit, connect, emit, insert, update
from .screening import idempotent
from .providers import telegram


def refund_external(app, refund, *, allow_cancel=True):
    if refund["data"]["provider"] == "tbank":
        return refund_tbank(app, refund, allow_cancel=allow_cancel)
    require(allow_cancel, "Требуется сверка незавершённого возврата")
    require(refund["data"]["provider"] == "stars", "Этот возврат требует работы у провайдера")
    d = refund["data"]
    return telegram(
        app,
        "refundStarPayment",
        {"user_id": d["telegram_id"], "telegram_payment_charge_id": d["charge"]},
    )


def tbank_refund_source(db, refund):
    d = refund["data"]
    order = object_get(db, d["order_id"], "order", refund["owner"])
    receipt = db.execute(
        "SELECT * FROM receipts WHERE provider='tbank' AND charge=? AND order_id=?",
        (d["charge"], order["id"]),
    ).fetchone()
    require(
        receipt
        and receipt["status"] == "confirmed"
        and order["status"] in ("paid", "refunded")
        and order["data"].get("provider") == "tbank"
        and order["data"].get("product_snapshot", {}).get("service") == "guide"
        and not order["data"].get("booking_id")
        and type(d["amount"]) is int
        and d["amount"] == receipt["amount"] == order["data"]["total"]
        and d["currency"] == receipt["currency"] == "RUB",
        "Нужна сверка исходного поступления",
    )
    attempts = db.execute(
        "SELECT id FROM objects WHERE kind='payment_attempt' AND owner=? "
        "AND json_extract(data,'$.order_id')=? AND json_extract(data,'$.provider')='tbank' "
        "AND json_extract(data,'$.provider_id')=?",
        (order["owner"], order["id"], d["charge"]),
    ).fetchall()
    require(len(attempts) == 1, "Нужна сверка ID исходного платежа")
    return order, attempts[0]["id"]


def refund_tbank(app, refund, *, allow_cancel=True):
    from .tbank import _api

    d = refund["data"]
    with connect(app.config["DATABASE"]) as db:
        _, attempt_id = tbank_refund_source(db, refund)

    def state():
        result = _api(app, "GetState", {"PaymentId": d["charge"]})
        require(
            isinstance(result, dict)
            and result.get("Success") is True
            and result.get("TerminalKey") == app.config["TBANK_TERMINAL_KEY"]
            and str(result.get("PaymentId")) == d["charge"]
            and result.get("OrderId") == attempt_id,
            "Т-Банк не подтвердил исходный платёж",
            503,
        )
        return result

    result = state()
    if result.get("Status") == "REFUNDED":
        return True
    require(
        allow_cancel
        and result.get("Status") == "CONFIRMED"
        and type(result.get("Amount")) is int
        and result["Amount"] == d["amount"],
        "Возврат требует сверки; повторное списание не выполняется",
        409,
    )
    # Explicit amount and durable merchant id. Never blindly repeat Cancel after sending.
    _api(
        app,
        "Cancel",
        {
            "PaymentId": d["charge"],
            "Amount": d["amount"],
            "ExternalRequestId": refund["id"],
        },
    )
    return state().get("Status") == "REFUNDED"


def confirm_tbank_refund(db, refund, now):
    order, _ = tbank_refund_source(db, refund)
    if refund["status"] == "confirmed":
        return refund
    result = update(db, refund, now, status="confirmed")
    for row in db.execute(
        "SELECT object_id FROM fulfillments WHERE order_id=?", (order["id"],)
    ).fetchall():
        obj = object_get(db, row["object_id"])
        if obj["kind"] == "right" and obj["status"] == "active":
            revoked = update(db, obj, now, status="revoked")
            audit(
                db,
                "provider:tbank",
                "right.refund",
                revoked,
                now,
                "Подтверждён полный возврат исходной оплаты",
                obj["revision"],
            )
    if order["status"] != "refunded":
        update(db, order, now, {**order["data"], "refund_id": refund["id"]}, "refunded")
    audit(
        db,
        "provider:tbank",
        "refund.confirm",
        result,
        now,
        "GetState подтвердил REFUNDED",
        refund["revision"],
    )
    return result


def register_refunds(app):
    @app.post("/api/admin/orders/<id>/refund")
    @protected(admin=True)
    def request_refund(id):
        d = body()
        why = reason(d)
        order = object_get(g.db, id, "order")
        require(d.get("revision") == order["revision"], "Заказ изменён", 409)
        policy = policies(g.db, "commerce")
        require(
            policy and policy["data"].get("refund_policy_approved") is True,
            "Утвердите политику возвратов до запуска операции",
        )
        charge = d.get("charge")
        receipt = g.db.execute(
            "SELECT * FROM receipts WHERE order_id=? AND charge=?", (id, charge)
        ).fetchone()
        require(
            receipt and receipt["provider"] in ("stars", "tbank"),
            "Поддерживается полный возврат Stars и Т-Банка; остальные требуют сверки",
        )
        require(
            d.get("amount") == receipt["amount"],
            "Частичный возврат этим маршрутом не поддерживается",
        )
        account = g.db.execute(
            "SELECT telegram_id FROM accounts WHERE id=?", (order["owner"],)
        ).fetchone()
        payload = {
            "order_id": id,
            "provider": receipt["provider"],
            "charge": receipt["charge"],
            "amount": receipt["amount"],
            "currency": receipt["currency"],
            "telegram_id": account["telegram_id"],
            "source_status": receipt["status"],
            "reason": why,
        }

        if receipt["provider"] == "tbank":
            require(order["status"] == "paid", "Заказ уже возвращён или не оплачен", 409)
            tbank_refund_source(g.db, {"data": payload, "owner": order["owner"]})
            prior = g.db.execute(
                "SELECT * FROM objects WHERE kind='refund' AND json_extract(data,'$.provider')='tbank' "
                "AND json_extract(data,'$.charge')=?",
                (charge,),
            ).fetchone()
            if prior:
                from .db import unpack

                return unpack(prior), 202

        def create():
            obj = insert(g.db, "refund", payload, g.now, order["owner"], status="queued")
            emit(g.db, order["owner"], obj["id"], "refund.create", g.now)
            audit(g.db, g.actor["id"], "refund.request", obj, g.now, why)
            return obj

        return idempotent(g.db, "refund:" + receipt["provider"], charge, payload, create), 202


def confirm_refund(db, payload, now):
    from .db import update, unpack

    order = object_get(db, payload["order_id"], "order")
    receipt = db.execute(
        "SELECT * FROM receipts WHERE provider=? AND charge=?", ("stars", payload["charge"])
    ).fetchone()
    require(receipt, "Поступление пока не сопоставлено; повторите сверку")
    require(
        receipt["order_id"] == order["id"]
        and receipt["amount"] == payload["amount"]
        and receipt["currency"] == payload["currency"],
        "Несоответствие возврата и поступления",
    )
    row = db.execute(
        "SELECT * FROM objects WHERE kind='refund' AND json_extract(data,'$.provider')='stars' AND json_extract(data,'$.charge')=?",
        (payload["charge"],),
    ).fetchone()
    if row:
        refund = unpack(row)
        if refund["status"] == "confirmed":
            return refund
        refund = update(db, refund, now, status="confirmed")
    else:
        refund = insert(
            db,
            "refund",
            {
                "order_id": order["id"],
                "provider": "stars",
                "charge": payload["charge"],
                "amount": payload["amount"],
                "currency": payload["currency"],
                "source": "authenticated_refunded_payment",
            },
            now,
            order["owner"],
            status="confirmed",
        )
    if receipt["status"] == "confirmed":
        for row in db.execute(
            "SELECT object_id FROM fulfillments WHERE order_id=?", (order["id"],)
        ).fetchall():
            obj = object_get(db, row["object_id"])
            if obj["kind"] == "right" and obj["status"] == "active":
                result = update(db, obj, now, status="revoked")
                audit(
                    db,
                    "provider:stars",
                    "right.refund",
                    result,
                    now,
                    "Подтверждён возврат исходного поступления",
                    obj["revision"],
                )
        if order["status"] != "refunded":
            update(db, order, now, {**order["data"], "refund_id": refund["id"]}, "refunded")
    return refund
