"""Private bounded media transfer for MAX.

Never pass bot Authorization to media/CDN hosts. Only known HTTPS hosts,
no arbitrary user-supplied URL, no redirect to a different trust boundary.
"""

import json
import mimetypes
import re
import secrets
import time
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from . import Problem, require
from .max_transport import MaxTransport, AttachmentNotReady

LIMIT = 20 * 1024 * 1024


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def media_url(app, value):
    require(isinstance(value, str) and len(value) <= 8192, "Неверная ссылка MAX")
    try:
        parts = urlsplit(value)
        host = parts.hostname or ""
        domains = app.config.get("MAX_MEDIA_HOST_SUFFIXES", ("okcdn.ru", "max.ru", "mycdn.me"))
        require(
            parts.scheme == "https"
            and not parts.username
            and not parts.password
            and parts.port in (None, 443)
            and not any(c.isspace() for c in value)
            and any(host == d or host.endswith("." + d) for d in domains),
            "Неподдерживаемый медиа-сервер MAX",
        )
    except ValueError:
        raise Problem("Неверная ссылка MAX") from None
    return value


def incoming_message(event):
    kinds = {"video": "video", "audio": "audio", "file": "document"}
    supported = [a for a in event["attachments"] if isinstance(a, dict) and a.get("type") in kinds]
    require(len(supported) == 1, "Отправьте один видео- или аудиофайл либо документ")
    attachment = supported[0]
    payload = attachment.get("payload")
    require(isinstance(payload, dict), "Некорректное вложение MAX")
    kind = kinds[attachment["type"]]
    name = str(
        payload.get("filename")
        or {"video": "video.mp4", "audio": "audio.mp3"}.get(kind, "document")
    )
    size = payload.get("size", 0)
    require(type(size) is int and 0 <= size <= LIMIT, "Файл превышает допустимый размер")
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    return {
        "from": event["user"],
        "chat": {"id": event["route"], "type": "private"},
        "text": "",
        "caption": event["text"],
        kind: {
            "file_name": name[:200],
            "file_size": size,
            "mime_type": mime,
            "_max_attachment": {"type": attachment["type"], "payload": payload},
        },
    }


def download(app, attachment, limit):
    require(type(limit) is int and 0 < limit <= LIMIT, "Недопустимый размер файла")
    item = attachment["_max_attachment"]
    payload = item["payload"]
    require(attachment.get("file_size", 0) <= limit, "Файл превышает допустимый размер")
    urls = []
    if item["type"] == "video":
        token = payload.get("token")
        if isinstance(token, str) and re.fullmatch(r"[a-zA-Z0-9_-]+", token):
            try:
                info = MaxTransport(app).video_info(token)
                variants = info.get("urls") or {}
                if isinstance(variants, dict):
                    urls.extend(
                        variants.get("mp4_" + str(n)) for n in (1080, 720, 480, 360, 240, 144)
                    )
            except Problem:
                pass
    urls.append(payload.get("url"))
    for url in dict.fromkeys(u for u in urls if isinstance(u, str) and u):
        url = media_url(app, url)
        try:
            if app.config.get("MAX_FILE_DOWNLOAD_TRANSPORT"):
                data = app.config["MAX_FILE_DOWNLOAD_TRANSPORT"](url, limit)
            else:
                with build_opener(NoRedirect()).open(Request(url), timeout=20) as response:
                    size = response.headers.get("Content-Length")
                    if size and int(size) > limit:
                        continue
                    data = response.read(limit + 1)
        except Exception:
            continue
        if isinstance(data, bytes) and 0 < len(data) <= limit:
            return data
    raise Problem("Не удалось скачать файл MAX в допустимом размере. Попробуйте ещё раз.")


def send_file(app, user_id, filename, content, mime, method):
    if mime == "application/pdf":
        from .max_documents import variant

        content = variant(app, content)
    require(
        isinstance(content, bytes) and 0 < len(content) <= LIMIT, "Файл превышает допустимый размер"
    )
    require(isinstance(filename, str) and filename, "Не указано имя файла")
    filename = re.sub(r'[\r\n"\\/]', "_", filename)[:200]
    kind = {"sendVideo": "video", "sendAudio": "audio", "sendVoice": "audio"}.get(method, "file")
    transport = MaxTransport(app)
    upload = transport.create_upload(kind)
    url = media_url(app, upload.get("url"))
    try:
        if app.config.get("MAX_FILE_UPLOAD_TRANSPORT"):
            uploaded = app.config["MAX_FILE_UPLOAD_TRANSPORT"](url, filename, content, mime)
        else:
            boundary = secrets.token_hex(24)
            safe_mime = (
                mime
                if re.fullmatch(r"[a-zA-Z0-9.+-]+/[a-zA-Z0-9.+-]+", mime)
                else "application/octet-stream"
            )
            data = (
                f'--{boundary}\r\nContent-Disposition: form-data; name="data"; filename="{filename}"\r\nContent-Type: {safe_mime}\r\n\r\n'.encode()
                + content
                + f"\r\n--{boundary}--\r\n".encode()
            )
            req = Request(
                url,
                data=data,
                method="POST",
                headers={"Content-Type": "multipart/form-data; boundary=" + boundary},
            )
            with build_opener(NoRedirect()).open(req, timeout=30) as response:
                raw = response.read(64 * 1024)
            uploaded = json.loads(raw) if raw else {}
    except Exception:
        raise Problem("Не удалось загрузить файл в MAX", 503) from None
    token = upload.get("token") if kind in ("video", "audio") else None
    if isinstance(uploaded, dict):
        token = token or uploaded.get("token")
    require(isinstance(token, str) and bool(token), "MAX не вернул токен файла", 503)
    # Retry only explicit attachment-not-ready rejection, not an ambiguous timeout.
    for delay in (0, 1, 2, 4):
        if delay:
            time.sleep(delay)
        try:
            return transport.send_attachment(user_id, kind, token)
        except AttachmentNotReady:
            pass
    raise Problem("MAX ещё обрабатывает вложение; повторите доставку позже", 503)
