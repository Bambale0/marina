"""Approved, immutable platform-specific copies of published PDF materials."""

import hashlib
import json
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from flask import redirect

from . import Problem, require
from .db import connect

MAX_PDF_BYTES = 20 * 1024 * 1024


def variant(app, original):
    """Fail closed for shared catalogue PDFs; private result PDFs are not rewritten."""
    digest = hashlib.sha256(original).hexdigest()
    with connect(app.config["DATABASE"]) as db:
        assets = {
            row["id"]
            for row in db.execute(
                "SELECT b.id FROM blobs b JOIN objects o ON o.id=b.case_id "
                "WHERE o.kind='material' AND b.mime='application/pdf' AND b.digest=?",
                (digest,),
            )
        }
    if not assets:
        return original
    manifest = app.config.get("MAX_PDF_MANIFEST")
    require(manifest, "Версия материала для MAX ещё не утверждена", 503)
    try:
        path = Path(manifest)
        require(
            path.is_file() and path.stat().st_size <= 1024 * 1024,
            "Реестр PDF для MAX недоступен",
            503,
        )
        entries = json.loads(path.read_text(encoding="utf-8"))
        require(isinstance(entries, list), "Некорректный реестр MAX", 503)
        matches = [
            entry
            for entry in entries
            if isinstance(entry, dict)
            and entry.get("sha256") == digest
            and entry.get("asset_id") in assets
            and entry.get("status") == "approved"
        ]
        require(len(matches) == 1, "Версия материала для MAX ещё не утверждена", 503)
        item = matches[0]
        asset_id = item["asset_id"]
        require(re.fullmatch(r"[a-f0-9]{32}", asset_id), "Некорректный PDF MAX", 503)
        pdf = path.parent / (asset_id + ".pdf")
        require(
            not pdf.is_symlink() and pdf.is_file() and pdf.stat().st_size <= MAX_PDF_BYTES,
            "PDF для MAX недоступен",
            503,
        )
        data = pdf.read_bytes()
        require(
            data.startswith(b"%PDF-")
            and hashlib.sha256(data).hexdigest() == item.get("max_sha256"),
            "Контрольная сумма PDF для MAX не совпадает",
            503,
        )
        return data
    except (OSError, ValueError, TypeError):
        raise Problem("Версия материала для MAX недоступна", 503) from None


def register_max_documents(app):
    app.config.setdefault("MAX_PDF_MANIFEST", os.getenv("MAX_PDF_MANIFEST", ""))

    @app.get("/bot/max/group")
    @app.get("/bot/max/contact")
    def max_document_link():
        from flask import request
        from .commerce import policies

        require(app.config.get("MAX_BOT_ENABLED"), "MAX не настроен", 503)
        key = "max_group_url" if request.path.endswith("/group") else "max_specialist_contact_url"
        from .messenger import max_specialist, max_username

        with connect(app.config["DATABASE"]) as db:
            ops = policies(db, "operations")
            value = ops["data"].get(key) if ops else None
            if key == "max_specialist_contact_url" and not value:
                username = max_username(app)
                if username and max_specialist(app, db):
                    value = f"https://max.ru/{username}?start=contact_specialist"
        require(isinstance(value, str) and value, "Ссылка MAX ещё не опубликована", 503)
        try:
            url = urlsplit(value)
            require(
                url.scheme == "https"
                and url.hostname == "max.ru"
                and not url.username
                and not url.password
                and url.port in (None, 443)
                and bool(url.path.strip("/"))
                and not any(c.isspace() for c in value),
                "Ссылка MAX ещё не опубликована",
                503,
            )
        except ValueError:
            raise Problem("Ссылка MAX ещё не опубликована", 503) from None
        response = redirect(value)
        response.headers["Cache-Control"] = "no-store"
        return response
