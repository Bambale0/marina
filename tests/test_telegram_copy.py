"""Telegram display regressions against the original specialist copy."""

import json
from pathlib import Path

import pytest

from marina.telegram_copy import SEPARATOR, style_message, utf16_len

SOURCE = Path(__file__).resolve().parents[1] / "docs/content/consultation-remainder-20261105.json"


def plain(text):
    return " ".join(text.replace(SEPARATOR, "").split())


def bold_text(payload):
    raw = payload["text"].encode("utf-16-le")
    return [
        raw[2 * e["offset"] : 2 * (e["offset"] + e["length"])].decode("utf-16-le")
        for e in payload["entities"]
    ]


@pytest.mark.parametrize("group", ["3-4", "5-6", "7-9", "10-14"])
def test_age_card_preserves_all_words_and_formats_parts(group):
    source = json.loads(SOURCE.read_text())["ages"][group]["description"]
    source += "\n\n💳 Стоимость по промокоду ТЕСТ: 3 900 ₽"
    payload = {"chat_id": 1, "text": source, "reply_markup": {"inline_keyboard": []}}
    result = style_message("sendMessage", payload)
    assert plain(result["text"]) == plain(source)
    assert result["text"].count(SEPARATOR) == 4
    assert "\n\n▫" in result["text"]
    assert result["reply_markup"] == payload["reply_markup"]
    assert payload["text"] == source
    assert utf16_len(result["text"]) <= 4096
    bold = bold_text(result)
    assert sum(line.startswith("🔹 ЧАСТЬ") for line in bold) == 3
    assert "💳 Стоимость по промокоду ТЕСТ: 3 900 ₽" in bold
    assert style_message("sendMessage", result) == result


@pytest.mark.parametrize("route", ["baby_0_2", "teen_senior", "adult"])
def test_other_age_cards_preserve_source(route):
    text = json.loads(SOURCE.read_text())["outside"]["routes"][route]["text"]
    text = text.replace("{price}", "4 500 ₽")
    result = style_message("sendMessage", {"text": text})
    assert plain(result["text"]) == plain(text)
    assert bold_text(result)
    assert "\n\n▫" in result["text"]


def test_native_entities_do_not_escape_or_change_plain_copy():
    text = "🎉 Оплата 3 900 ₽ прошла успешно!\n📲 Следующий шаг:\n<a>& * _"
    payload = {"text": text}
    result = style_message("editMessageText", payload)
    assert result["text"] == text
    assert bold_text(result) == ["3 900 ₽", "📲 Следующий шаг:"]
    assert "parse_mode" not in result
    assert payload == {"text": text}


@pytest.mark.parametrize(
    "method,payload",
    [
        ("sendMessage", {"text": "обычный короткий ответ"}),
        ("sendMessage", {"text": '{"price": "3 900 ₽"}'}),
        ("sendMessage", {"text": "💳 3 900 ₽", "parse_mode": "HTML"}),
        ("editMessageText", {"text": "💳 3 900 ₽", "entities": []}),
        ("sendInvoice", {"text": "💳 3 900 ₽"}),
    ],
)
def test_unstyled_and_explicit_payloads_are_preserved(method, payload):
    assert style_message(method, payload) == payload
