"""MAX branded materials must be selected by the immutable original digest."""

import hashlib
import json

import pytest

from marina import Problem
from marina.db import insert, transaction
from tests.test_identity import app, login


def seed_material(app, original):
    client = login(app)
    owner = client.get("/api/me").json["account"]["id"]
    asset_id = "a" * 32
    with transaction(app.config["DATABASE"]) as db:
        material = insert(
            db, "material", {"asset_id": asset_id}, 1800000000, owner, status="published"
        )
        db.execute(
            "INSERT INTO blobs VALUES(?,?,?,?,?,?,?,?)",
            (
                asset_id,
                owner,
                material["id"],
                material["id"],
                "application/pdf",
                hashlib.sha256(original).hexdigest(),
                original,
                1800000000,
            ),
        )
    return asset_id


def test_select_published_max_variant_and_fail_closed(app, tmp_path):
    from marina.max_documents import variant

    original = b"%PDF-1.7 original"
    asset_id = seed_material(app, original)
    with pytest.raises(Problem):
        variant(app, original)
    edited = b"%PDF-1.7 MAX"
    root = tmp_path / "approved"
    root.mkdir()
    (root / (asset_id + ".pdf")).write_bytes(edited)
    manifest = root / "manifest.json"
    app.config["MAX_PDF_MANIFEST"] = str(manifest)
    item = {
        "asset_id": asset_id,
        "sha256": hashlib.sha256(original).hexdigest(),
        "max_sha256": hashlib.sha256(edited).hexdigest(),
        "status": "approved",
    }
    manifest.write_text(json.dumps([item]))
    assert variant(app, original) == edited
    assert variant(app, b"%PDF unrelated report") == b"%PDF unrelated report"
    item["status"] = "draft"
    manifest.write_text(json.dumps([item]))
    with pytest.raises(Problem):
        variant(app, original)
    item["status"] = "approved"
    manifest.write_text(json.dumps([item]))
    (root / (asset_id + ".pdf")).write_bytes(b"tampered")
    with pytest.raises(Problem):
        variant(app, original)


def test_max_document_redirects_use_approved_policy(app):
    app.config["MAX_BOT_ENABLED"] = True
    c = app.test_client()
    assert c.get("/bot/max/group").status_code == 503
    assert c.get("/bot/max/contact").status_code == 503
    with transaction(app.config["DATABASE"]) as db:
        insert(
            db,
            "policy",
            {
                "type": "operations",
                "max_group_url": "https://max.ru/test_channel",
                "max_specialist_contact_url": "https://max.ru/test_contact",
            },
            1800000000,
            status="published",
        )
    assert c.get("/bot/max/group").location == "https://max.ru/test_channel"
    assert c.get("/bot/max/contact").location == "https://max.ru/test_contact"


def test_delivery_sends_original_to_telegram_and_approved_copy_to_max(app, tmp_path):
    from marina.bot import send_file

    original = b"%PDF-1.7 original"
    edited = b"%PDF-1.7 edited MAX"
    asset_id = seed_material(app, original)
    (tmp_path / (asset_id + ".pdf")).write_bytes(edited)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            [
                {
                    "asset_id": asset_id,
                    "sha256": hashlib.sha256(original).hexdigest(),
                    "max_sha256": hashlib.sha256(edited).hexdigest(),
                    "status": "approved",
                }
            ]
        )
    )
    telegram_calls, max_calls = [], []
    app.config.update(
        MAX_PDF_MANIFEST=str(manifest),
        MAX_BOT_ENABLED=True,
        MAX_BOT_TOKEN="fixture",
        FILE_TRANSPORT=lambda *args: telegram_calls.append(args),
        MAX_FILE_UPLOAD_TRANSPORT=lambda url, filename, content, mime: max_calls.append(content)
        or {"token": "file-token"},
        HTTP_TRANSPORT=lambda method, url, data, headers: {"url": "https://files.max.ru/upload"}
        if "/uploads?" in url
        else {"message": {"body": {"mid": "mid.result"}}},
    )
    send_file(app, 1, "guide.pdf", original, "application/pdf")
    send_file(app, "max:1", "guide.pdf", original, "application/pdf")
    assert telegram_calls[0][2] == original
    assert max_calls == [edited]


def test_max_contact_pdf_falls_back_to_verified_bot_and_specialist(app):
    from marina.bot import Bot
    from tests.test_max_bot import configure, post, work

    calls = configure(app)
    app.config.update(MAX_BOT_USERNAME="fixture_bot", MAX_SPECIALIST_ID=99)
    client = app.test_client()
    assert client.get("/bot/max/contact").status_code == 503
    Bot(app, {"id": "max:99", "first_name": "Марина"}, "max:99", "specialist")
    response = client.get("/bot/max/contact")
    assert response.status_code == 302
    assert response.location == "https://max.ru/fixture_bot?start=contact_specialist"
    assert response.headers["Cache-Control"] == "no-store"
    update = {
        "update_type": "bot_started",
        "timestamp": 1800000000000,
        "user": {"user_id": 42, "first_name": "Fixture", "is_bot": False},
        "payload": "contact_specialist",
    }
    assert post(app, update).status_code == 200
    assert post(app, update).status_code == 200
    assert work(app) == 1
    assert work(app) == 0
    messages = [c[2] for c in calls if "/messages?" in c[1]]
    assert len(messages) == 1
    assert messages[0]["format"] == "html"
    assert '<a href="max://user/99">Марина</a>' in messages[0]["text"]
    with transaction(app.config["DATABASE"]) as db:
        db.execute("UPDATE accounts SET blocked=1 WHERE telegram_id='max:99'")
    assert client.get("/bot/max/contact").status_code == 503
