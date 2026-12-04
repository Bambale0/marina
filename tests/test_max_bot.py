"""MAX parity at the real Flask/webhook and SQLite boundaries."""

from marina.db import connect
from tests.test_identity import app, login


def configure(app):
    app.config.update(
        MAX_BOT_ENABLED=True,
        MAX_BOT_TOKEN="fixture-max-token",
        MAX_WEBHOOK_SECRET="fixture-secret",
        MAX_ADMIN_IDS={99},
    )
    calls = []

    def transport(method, url, data, headers):
        calls.append((method, url, data, headers))
        if "platform-api2.max.ru" in url:
            return {"success": True, "message": {"body": {"mid": "mid.result"}}}
        return {"ok": True, "result": {"message_id": 42}}

    app.config["HTTP_TRANSPORT"] = transport
    return calls


def event(user=1, mid="mid.1", text="/menu", chat_type="dialog"):
    return {
        "update_type": "message_created",
        "timestamp": 1800000000000,
        "message": {
            "sender": {"user_id": user, "first_name": "MAX client", "is_bot": False},
            "recipient": {"chat_type": chat_type, "chat_id": 123},
            "body": {"mid": mid, "text": text, "attachments": []},
        },
    }


def post(app, update, secret="fixture-secret"):
    return app.test_client().post(
        "/api/webhooks/max", json=update, headers={"X-Max-Bot-Api-Secret": secret}
    )


def work(app):
    from marina.max_bot import work_once

    return work_once(app)


def test_webhook_disabled_and_forged(app):
    assert post(app, event()).status_code == 503
    configure(app)
    assert post(app, event(), "wrong").status_code == 401
    with connect(app.config["DATABASE"]) as db:
        assert db.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 0


def test_private_menu_and_duplicate_and_identity_isolation(app):
    login(app, 1)
    calls = configure(app)
    assert post(app, event()).status_code == 200
    assert post(app, event()).status_code == 200
    assert not calls
    assert work(app) == 1
    assert work(app) == 0
    method, url, body, headers = calls[-1]
    assert method == "POST"
    assert url.endswith("/messages?user_id=1")
    assert headers["Authorization"] == "fixture-max-token"
    assert len(body["attachments"][0]["payload"]["buttons"]) == 4
    with connect(app.config["DATABASE"]) as db:
        accounts = db.execute("SELECT * FROM accounts").fetchall()
        assert len(accounts) == 2
        roles = {a["telegram_id"]: a["role"] for a in accounts}
        assert roles == {1: "admin", "max:1": "client"}


def test_group_events_are_ignored(app):
    calls = configure(app)
    assert post(app, event(chat_type="chat")).status_code == 200
    assert work(app) == 0
    assert not calls


def test_callback_belongs_to_correct_account(app):
    calls = configure(app)
    assert post(app, event(2)).status_code == 200
    assert work(app) == 1
    token = calls[-1][2]["attachments"][0]["payload"]["buttons"][3][0]["payload"]
    callback = {
        "update_type": "message_callback",
        "timestamp": 1800000000001,
        "callback": {"callback_id": "cb-1", "payload": token, "user": {"user_id": 3}},
        "message": {"recipient": {"chat_type": "dialog"}, "body": {"mid": "mid.result"}},
    }
    assert post(app, callback).status_code == 200
    assert work(app) == 1
    assert calls[-1][1].endswith("user_id=3")
    assert "Кошелёк" not in calls[-1][2]["text"]


def test_max_admin_is_separate(app):
    calls = configure(app)
    assert post(app, event(99, text="/admin")).status_code == 200
    assert work(app) == 1
    assert "Админка" in calls[-1][2]["text"]
    assert post(app, event(1, mid="mid.2", text="/admin")).status_code == 200
    assert work(app) == 1
    assert "Недостаточно прав" in calls[-1][2]["text"]


def test_max_transport_disabled_sales_and_return_link(app):
    from marina.bot import Bot

    configure(app)
    bot = Bot(app, {"id": "max:1"}, "max:1", "test")
    assert bot.client.post("/api/funnel-runs/unknown/purchase", json={}).status_code == 403
    assert bot.client.post("/api/funnel-bookings/unknown/quote", json={}).status_code == 403
    assert bot.client.post("/api/wallet/topups", json={}).status_code == 403
    assert bot.client.post("/api/quotes", json={}).status_code == 403
    assert app.test_client().get("/bot/max").status_code == 503
    app.config["MAX_BOT_USERNAME"] = "fixture_bot"
    response = app.test_client().get("/bot/max?payment=success")
    assert response.status_code == 302
    assert response.location == "https://max.ru/fixture_bot"


def test_max_privacy_approval_required(app):
    from marina.bot import Bot
    from tests.test_screening import publish

    configure(app)
    admin = login(app)
    policy = publish(
        admin,
        "policy",
        {
            "type": "privacy",
            "terms": "Fixture",
            "media_max_bytes": 1000000,
            "retention_days": 30,
        },
    )
    bot = Bot(app, {"id": "max:8"}, "max:8", "test")
    assert bot.client.post("/api/consents", json={"policy_id": policy["id"]}).status_code == 403


def test_revoking_max_admin_allowlist_revokes_existing_session(app):
    from marina.bot import Bot

    configure(app)
    bot = Bot(app, {"id": "max:99"}, "max:99", "test")
    assert bot.client.get("/api/admin/accounts").status_code == 200
    app.config["MAX_ADMIN_IDS"] = set()
    assert bot.client.get("/api/admin/accounts").status_code == 403
    assert bot.client.get("/api/me").json["account"]["role"] == "client"


def test_max_event_payload_removed_after_processing(app):
    configure(app)
    assert post(app, event()).status_code == 200
    assert work(app) == 1
    with connect(app.config["DATABASE"]) as db:
        row = db.execute("SELECT * FROM max_inbox").fetchone()
        assert row["status"] == "done"
        assert row["payload"] is None
        assert row["route"] == ""


def test_max_message_edit_and_outbound_pdf(app):
    from marina.bot import Bot, send_file

    calls = configure(app)
    uploaded = []
    app.config["MAX_FILE_UPLOAD_TRANSPORT"] = lambda *args: uploaded.append(args) or {
        "token": "file-token"
    }

    def remote(method, url, data, headers):
        calls.append((method, url, data, headers))
        if "/uploads?" in url:
            return {"url": "https://files.max.ru/upload"}
        return {"success": True, "message": {"body": {"mid": "mid.result"}}}

    app.config["HTTP_TRANSPORT"] = remote
    bot = Bot(app, {"id": "max:2"}, "max:2", "test")
    assert bot.send("Привет")["message_id"] == "mid.result"
    bot.edit("mid.result", "Результат")
    assert calls[-1][0] == "PUT"
    assert calls[-1][1].endswith("message_id=mid.result")
    send_file(app, "max:2", "report.pdf", b"%PDF-1.7", "application/pdf")
    assert uploaded[0] == (
        "https://files.max.ru/upload",
        "report.pdf",
        b"%PDF-1.7",
        "application/pdf",
    )
    assert calls[-1][2]["attachments"] == [{"type": "file", "payload": {"token": "file-token"}}]


def test_max_download_validates_host_and_size(app):
    import pytest
    from marina import Problem
    from marina.max_media import download, incoming_message, media_url

    calls = configure(app)
    downloaded = []
    app.config["MAX_FILE_DOWNLOAD_TRANSPORT"] = (
        lambda url, limit: downloaded.append(url) or b"media"
    )
    message = incoming_message(
        {
            "user": {"id": "max:2"},
            "route": "max:2",
            "text": "Caption",
            "attachments": [
                {
                    "type": "file",
                    "payload": {
                        "filename": "test.mp4",
                        "size": 5,
                        "url": "https://files.max.ru/media",
                    },
                }
            ],
        }
    )
    assert download(app, message["document"], 10) == b"media"
    assert downloaded == ["https://files.max.ru/media"]
    assert not calls
    for url in (
        "http://files.max.ru/a",
        "https://max.ru.evil.test/a",
        "https://127.0.0.1/a",
        "https://user:pass@files.max.ru/a",
    ):
        with pytest.raises(Problem):
            media_url(app, url)
    with pytest.raises(Problem):
        download(app, message["document"], 3)
