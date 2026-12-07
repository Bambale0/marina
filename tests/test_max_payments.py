"""MAX and Telegram share the current RUB provider and receipt ledger."""

from marina.bot import Bot
from marina.db import connect, insert, transaction
from marina.operations import work_once
from tests.test_commerce import policy, product, quote
from tests.test_identity import app, login
from tests.test_screening import subject
from tests.test_tbank import settings, notification


def test_max_tbank_checkout_and_duplicate_confirmed_receipt(app):
    settings(app)
    app.config.update(
        MAX_BOT_ENABLED=True,
        MAX_BOT_TOKEN="fixture",
        MAX_BOT_USERNAME="fixture_bot",
        MAX_SALES_ENABLED=True,
        ENABLED_PAYMENT_PROVIDERS=["tbank"],
    )
    admin, telegram = login(app), login(app, 42)
    owner = Bot(app, {"id": "max:42"}, "max:42", "fixture").client
    policy(admin)
    tariff = product(admin, currency="RUB", amount=49000, web_sales_approved=True)
    child = subject(owner, "child")
    data = {"product_id": tariff["id"], "subject_ids": [child["id"]], "surface": "telegram"}
    assert owner.post("/api/quotes", json=data).status_code == 403
    with transaction(app.config["DATABASE"]) as db:
        insert(
            db,
            "policy",
            {"type": "operations", "max_sales_approved": True, "pause_sales": False},
            app.clock[0],
            status="published",
        )
    tg = quote(telegram, tariff, [subject(telegram, "child")])
    assert tg.status_code == 201, tg.json
    response = owner.post("/api/quotes", json=data)
    assert response.status_code == 201, response.json
    q = response.json
    assert q["data"]["surface"] == "max"
    assert q["data"]["provider"] == tg.json["data"]["provider"] == "tbank"
    assert q["data"]["total"] == tg.json["data"]["total"] == 49000
    order = owner.post("/api/orders", json={"quote_id": q["id"], "key": "max-checkout"}).json
    calls = []
    attempt_id = None

    def fake(method, url, data, headers):
        calls.append((method, url, data))
        if url.endswith("/v2/Init"):
            return {
                "Success": True,
                "PaymentId": "100000123",
                "PaymentURL": "https://securepay.tinkoff.ru/fixture",
            }
        if url.endswith("/v2/GetState"):
            return {
                "Success": True,
                "PaymentId": "100000123",
                "OrderId": attempt_id,
                "Amount": 49000,
                "TerminalKey": "TEST_TERMINAL",
                "Status": "CONFIRMED",
            }
        return {
            "ok": True,
            "result": {"message_id": 1},
            "success": True,
            "message": {"body": {"mid": "mid.fixture"}},
        }

    app.config["HTTP_TRANSPORT"] = fake
    checkout = owner.post(
        "/api/orders/" + order["id"] + "/checkout", json={"email": "buyer@example.test"}
    )
    assert checkout.status_code == 202, checkout.json
    attempt_id = checkout.json["id"]
    for _ in range(10):
        if not work_once(app):
            break
    bank_calls = [c for c in calls if c[1].endswith("/v2/Init")]
    assert len(bank_calls) == 1
    assert bank_calls[0][2]["Amount"] == 49000
    assert bank_calls[0][2]["SuccessURL"] == app.config["PUBLIC_URL"] + "/bot/max?payment=success"
    assert bank_calls[0][2]["NotificationURL"] == app.config["PUBLIC_URL"] + "/api/webhooks/tbank"
    event = notification({"id": attempt_id}, amount=49000)
    c = app.test_client()
    assert c.post("/api/webhooks/tbank", json=event).status_code == 200
    assert c.post("/api/webhooks/tbank", json=event).status_code == 200
    assert owner.get("/api/orders/" + order["id"]).json["status"] == "paid"
    assert telegram.get("/api/orders/" + order["id"]).status_code == 404
    with connect(app.config["DATABASE"]) as db:
        assert db.execute("SELECT COUNT(*) FROM receipts").fetchone()[0] == 1
    assert len([r for r in owner.get("/api/history").json["items"] if r["kind"] == "right"]) == 1


def test_max_guide_never_accepts_payment_without_approved_pdf(app, tmp_path):
    import hashlib
    import json
    from tests.funnel_fixtures import configure_funnel_source
    from tests.test_funnel import setup_sale, start, finish, drain

    settings(app)
    configure_funnel_source(app, tmp_path)
    app.config.update(
        MAX_BOT_ENABLED=True,
        MAX_BOT_TOKEN="fixture",
        MAX_BOT_USERNAME="fixture_bot",
        MAX_SALES_ENABLED=True,
    )
    admin, _, _, _, material, _, _ = setup_sale(app, currency="RUB", web_sales_approved=True)
    from marina.content import current_offer
    from tests.test_screening import publish

    with connect(app.config["DATABASE"]) as db:
        base_offer = current_offer(db)
    publish(
        admin,
        "template",
        {
            "type": "offer",
            "scope": "max",
            "source_offer_id": base_offer["id"],
            "text": "MAX fixture offer",
        },
    )
    with transaction(app.config["DATABASE"]) as db:
        insert(
            db,
            "policy",
            {"type": "operations", "max_sales_approved": True, "pause_sales": False},
            app.clock[0],
            status="published",
        )
        asset = db.execute(
            "SELECT id,body FROM blobs WHERE id=?", (material["data"]["asset_id"],)
        ).fetchone()
        asset_id, raw = asset["id"], asset["body"]
    owner = Bot(app, {"id": "max:42"}, "max:42", "fixture").client
    run = finish(owner, start(owner, key="max-run"), ["b"] * 6)
    app.config["HTTP_TRANSPORT"] = lambda *args: {
        "success": True,
        "message": {"body": {"mid": "mid.fixture"}},
        "ok": True,
        "result": {"message_id": 1},
    }
    drain(app)
    app.clock[0] += 30
    drain(app)
    app.clock[0] += 180
    drain(app)
    endpoint = "/api/funnel-runs/" + run["id"] + "/purchase"
    blocked = owner.post(endpoint, json={})
    assert blocked.status_code == 503, blocked.json
    edited = b"%PDF-1.7 reviewed fixture"
    path = tmp_path / "manifest.json"
    app.config["MAX_PDF_MANIFEST"] = str(path)
    (tmp_path / (asset_id + ".pdf")).write_bytes(edited)
    path.write_text(
        json.dumps(
            [
                {
                    "asset_id": asset_id,
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "max_sha256": hashlib.sha256(edited).hexdigest(),
                    "status": "approved",
                }
            ]
        )
    )
    created = owner.post(endpoint, json={})
    assert created.status_code == 200, created.json
    assert created.json["data"]["provider"] == "tbank"
    assert created.json["data"]["surface"] == "max"
    (tmp_path / (asset_id + ".pdf")).unlink()
    blocked = owner.post("/api/orders/" + created.json["id"] + "/checkout", json={})
    assert blocked.status_code == 503, blocked.json
