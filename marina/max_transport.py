"""MAX external boundary for the shared Marina messenger routes."""

import hmac
import re
from urllib.parse import urlencode, urlsplit

from . import Problem, require
from .providers import remote

DEFAULT_API_BASE = "https://platform-api2.max.ru"
UPDATE_TYPES = ("bot_started", "message_created", "message_callback")


def verify_webhook_secret(expected, supplied):
    """Fail closed for missing or malformed webhook secrets."""
    return (
        isinstance(expected, str)
        and bool(re.fullmatch(r"[a-zA-Z0-9_-]{5,256}", expected))
        and isinstance(supplied, str)
        and supplied.isascii()
        and hmac.compare_digest(expected, supplied)
    )


def _https_url(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 2048:
        return False
    try:
        parts = urlsplit(value)
        return bool(
            parts.scheme == "https"
            and parts.hostname
            and not parts.username
            and not parts.password
            and not any(char.isspace() for char in value)
        )
    except ValueError:
        return False


def _keyboard(rows):
    require(isinstance(rows, list) and 1 <= len(rows) <= 30, "Неверная клавиатура MAX")
    converted = []
    for row in rows:
        require(isinstance(row, list) and 1 <= len(row) <= 7, "Неверный ряд кнопок MAX")
        buttons = []
        for button in row:
            require(isinstance(button, dict), "Неверная кнопка MAX")
            text = button.get("text")
            require(isinstance(text, str) and 1 <= len(text) <= 128, "Неверный текст кнопки MAX")
            require(
                ("callback_data" in button) != ("url" in button),
                "Неподдерживаемое действие кнопки MAX",
            )
            if "callback_data" in button:
                payload = button["callback_data"]
                require(
                    isinstance(payload, str) and 1 <= len(payload) <= 1024,
                    "Неверный callback MAX",
                )
                buttons.append({"type": "callback", "text": text, "payload": payload})
            else:
                require(_https_url(button["url"]), "Неверная ссылка кнопки MAX")
                buttons.append({"type": "link", "text": text, "url": button["url"]})
        require(
            len(buttons) <= 3 or all(button["type"] == "callback" for button in buttons),
            "Слишком много кнопок-ссылок в ряду MAX",
        )
        converted.append(buttons)
    return {"type": "inline_keyboard", "payload": {"buttons": converted}}


class AttachmentNotReady(Problem):
    def __init__(self):
        super().__init__("MAX ещё обрабатывает вложение", 503)


class MaxTransport:
    """Transport for private messages and callbacks, with no automatic POST retries."""

    def __init__(self, app):
        self.app = app

    def _request(self, method, path, data=None, query=None, timeout=8):
        token = self.app.config.get("MAX_BOT_TOKEN")
        require(isinstance(token, str) and bool(token.strip()), "MAX не настроен", 503)
        base = self.app.config.get("MAX_API_BASE_URL", DEFAULT_API_BASE)
        require(
            _https_url(base) and base.rstrip("/") == DEFAULT_API_BASE,
            "Неверный адрес API MAX",
            503,
        )
        url = base.rstrip("/") + path
        if query:
            url += "?" + urlencode(query)
        result = remote(self.app, method, url, data, {"Authorization": token}, timeout=timeout)
        if isinstance(result, dict) and result.get("code") == "attachment.not.ready":
            raise AttachmentNotReady()
        require(
            isinstance(result, dict) and result.get("success") is not False,
            "MAX отклонил запрос",
            503,
        )
        return result

    def _post(self, path, data, query=None):
        return self._request("POST", path, data, query)

    def edit_message(self, message_id, text, buttons=None):
        require(isinstance(message_id, str) and message_id, "Неверное сообщение MAX")
        require(isinstance(text, str) and 1 <= len(text) <= 4000, "Неверный текст MAX")
        body = {"text": text, "attachments": [_keyboard(buttons)] if buttons else []}
        result = self._request("PUT", "/messages", body, {"message_id": message_id})
        require(result.get("success") is True, "MAX не подтвердил изменение сообщения", 503)
        return result

    def send_message(self, user_id, text, buttons=None):
        require(type(user_id) is int and 0 < user_id < 2**63, "Неверный пользователь MAX")
        require(isinstance(text, str) and 1 <= len(text) <= 4000, "Неверный текст MAX")
        body = {"text": text}
        if buttons is not None:
            body["attachments"] = [_keyboard(buttons)]
        result = self._post("/messages", body, {"user_id": user_id})
        message = result.get("message")
        require(isinstance(message, dict), "Неполный ответ MAX", 503)
        return message

    def send_specialist_contact(self, user_id, specialist_id, name):
        from html import escape

        require(type(user_id) is int and 0 < user_id < 2**63, "Неверный пользователь MAX")
        require(type(specialist_id) is int and 0 < specialist_id < 2**63, "Неверный специалист MAX")
        require(isinstance(name, str) and 0 < len(name) <= 120, "Неверное имя специалиста")
        result = self._post(
            "/messages",
            {
                "text": f'Напишите специалисту: <a href="max://user/{specialist_id}">{escape(name)}</a>',
                "format": "html",
            },
            {"user_id": user_id},
        )
        require(isinstance(result.get("message"), dict), "Неполный ответ MAX", 503)
        return result["message"]

    def create_upload(self, kind):
        require(kind in ("file", "video", "audio", "image"), "Неверный тип вложения")
        return self._post("/uploads", None, {"type": kind})

    def video_info(self, token):
        require(
            isinstance(token, str) and re.fullmatch(r"[a-zA-Z0-9_-]+", token),
            "Неверный токен видео",
        )
        return self._request("GET", "/videos/" + token)

    def send_attachment(self, user_id, kind, token):
        require(type(user_id) is int and 0 < user_id < 2**63, "Неверный пользователь MAX")
        require(kind in ("file", "video", "audio", "image"), "Неверный тип вложения")
        require(isinstance(token, str) and bool(token), "Неверный токен вложения")
        result = self._post(
            "/messages",
            {"attachments": [{"type": kind, "payload": {"token": token}}]},
            {"user_id": user_id},
        )
        require(isinstance(result.get("message"), dict), "Неполный ответ MAX", 503)
        return result["message"]

    def subscriptions(self):
        return self._request("GET", "/subscriptions")

    def get_me(self):
        return self._request("GET", "/me")

    def subscribe(self, url, secret):
        require(_https_url(url), "Webhook MAX требует HTTPS")
        require(verify_webhook_secret(secret, secret), "Неверный секрет webhook MAX")
        result = self._post(
            "/subscriptions",
            {"url": url, "update_types": list(UPDATE_TYPES), "secret": secret},
        )
        require(result.get("success") is True, "Подписка MAX не подтверждена", 503)
        return result

    def answer_callback(self, callback_id, notification=None):
        require(isinstance(callback_id, str) and bool(callback_id), "Неверный callback ID MAX")
        body = {}
        if notification is not None:
            require(isinstance(notification, str), "Неверное уведомление MAX")
            body["notification"] = notification
        # A transient acknowledgement must not hold up the actual action for 8 seconds.
        result = self._request("POST", "/answers", body, {"callback_id": callback_id}, timeout=2)
        require(result.get("success") is True, "Callback MAX не подтверждён", 503)
        return result
