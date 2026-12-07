"""Render existing published customer copy for MAX without altering Telegram records."""

import json
import re
from urllib.parse import urlsplit

from .db import connect


def platform_links(app):
    public = str(app.config.get("PUBLIC_URL", "")).rstrip("/")
    parsed = urlsplit(public)
    if not (
        parsed.scheme == "https"
        and parsed.hostname
        and not parsed.path
        and not parsed.username
        and not parsed.password
        and not parsed.query
        and not parsed.fragment
    ):
        return {}
    links = {}
    username = str(app.config.get("BOT_USERNAME", "")).strip().removeprefix("@")
    if username:
        links["https://t.me/" + username] = public + "/bot/max"
    with connect(app.config["DATABASE"]) as db:
        rows = db.execute(
            "SELECT data FROM objects WHERE status IN ('published','archived') "
            "AND (kind='funnel' OR (kind='policy' AND json_extract(data,'$.type')='consultation_routes'))"
        )
        for row in rows:
            data = json.loads(row["data"])
            for key, path in (
                ("channel_url", "/bot/max/group"),
                ("contact_url", "/bot/max/contact"),
            ):
                url = data.get(key)
                if isinstance(url, str) and re.fullmatch(r"https://t\.me/[A-Za-z0-9_]+", url):
                    links[url] = public + path
    return links


def max_copy(app, text, rows):
    links = platform_links(app)

    def replace(value):
        if not isinstance(value, str):
            return value
        for source, target in sorted(links.items(), key=lambda x: -len(x[0])):
            value = re.sub(
                re.escape(source) + r"(?![A-Za-z0-9_])", lambda _: target, value, flags=re.I
            )
            handle = source.rsplit("/", 1)[1]
            value = re.sub(
                r"(?<![A-Za-z0-9_])@" + re.escape(handle) + r"(?![A-Za-z0-9_])",
                lambda _: target,
                value,
                flags=re.I,
            )
        # Unknown legacy deep links cannot be mapped safely.
        value = re.sub(
            r"https?://(?:t\.me|telegram\.me)/[^\s<>]+",
            "[ссылка MAX уточняется]",
            value,
            flags=re.I,
        )
        value = re.sub(r"Telegram Stars", "Telegram Stars (недоступны в MAX)", value, flags=re.I)
        value = re.sub(r"Telegram(?! Stars| ID)|телеграм(?:е|а|у|ом)?", "MAX", value, flags=re.I)
        return value

    text = replace(text)
    result = []
    for row in rows or []:
        converted = []
        for button in row:
            button = dict(button)
            url = button.get("url")
            if isinstance(url, str):
                if url.startswith("tg://"):
                    continue
                try:
                    host = urlsplit(url).hostname
                except ValueError:
                    continue
                if host in ("t.me", "telegram.me"):
                    mapped = next(
                        (
                            target
                            for source, target in links.items()
                            if source.lower() == url.lower()
                        ),
                        None,
                    )
                    if not mapped:
                        continue
                    button["url"] = mapped
            button["text"] = replace(button.get("text"))
            converted.append(button)
        if converted:
            result.append(converted)
    return text, result or None
