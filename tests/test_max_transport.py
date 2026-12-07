from types import SimpleNamespace

import pytest

from marina import Problem
from marina.max_transport import MaxTransport, verify_webhook_secret


@pytest.fixture
def transport(monkeypatch):
    calls = []

    def remote(app, method, url, data=None, headers=None, timeout=8):
        calls.append((method, url, data, headers))
        return {"message": {"body": {"mid": "mid.123"}}, "success": True}

    monkeypatch.setattr("marina.max_transport.remote", remote)
    app = SimpleNamespace(config={"MAX_BOT_TOKEN": "fixture-token"})
    return MaxTransport(app), calls


def test_send_private_message_with_callback_and_link(transport):
    client, calls = transport
    client.send_message(
        123,
        "Выберите услугу",
        buttons=[
            [{"text": "Начать", "callback_data": "action-token"}],
            [{"text": "Оплата", "url": "https://example.com/pay"}],
        ],
    )
    method, url, body, headers = calls[0]
    assert method == "POST"
    assert url == "https://platform-api2.max.ru/messages?user_id=123"
    assert headers == {"Authorization": "fixture-token"}
    assert body["text"] == "Выберите услугу"
    assert body["attachments"] == [
        {
            "type": "inline_keyboard",
            "payload": {
                "buttons": [
                    [{"type": "callback", "text": "Начать", "payload": "action-token"}],
                    [{"type": "link", "text": "Оплата", "url": "https://example.com/pay"}],
                ]
            },
        }
    ]


def test_subscription_and_callback(transport):
    client, calls = transport
    client.subscribe("https://example.com/api/webhooks/max", "test-secret")
    client.answer_callback("id with spaces", notification="Готово")
    assert calls[0][1].endswith("/subscriptions")
    assert calls[0][2] == {
        "url": "https://example.com/api/webhooks/max",
        "update_types": ["bot_started", "message_created", "message_callback"],
        "secret": "test-secret",
    }
    assert calls[1][1].endswith("/answers?callback_id=id+with+spaces")
    assert calls[1][2] == {"notification": "Готово"}


@pytest.mark.parametrize("recipient", [0, -1, True, "123", 2**63])
def test_invalid_recipient_never_calls_api(transport, recipient):
    client, calls = transport
    with pytest.raises(Problem):
        client.send_message(recipient, "text")
    assert calls == []


def test_invalid_button_never_calls_api(transport):
    client, calls = transport
    with pytest.raises(Problem):
        client.send_message(123, "text", buttons=[[{"text": "Unsupported"}]])
    assert calls == []


def test_secret_fails_closed():
    assert verify_webhook_secret("fixture-secret", "fixture-secret")
    assert not verify_webhook_secret("", "")
    assert not verify_webhook_secret("fixture-secret", "wrong")
    assert not verify_webhook_secret("fixture-secret", "секрет")
    assert not verify_webhook_secret("fixture-secret", None)


def test_missing_token_fails_closed():
    client = MaxTransport(SimpleNamespace(config={}))
    with pytest.raises(Problem):
        client.send_message(123, "text")
