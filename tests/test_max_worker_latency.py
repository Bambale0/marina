"""Regression coverage for independent MAX processing and route ordering."""

import threading

from marina import cli, max_bot
from marina.db import connect
from tests.test_max_bot import app, configure, event, post


def test_outbox_worker_does_not_consume_max(monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "create_app", lambda: object())
    monkeypatch.setattr("marina.operations.tick", lambda app: calls.append("tick"))
    monkeypatch.setattr("marina.operations.work_once", lambda app: calls.append("outbox") or 0)
    monkeypatch.setattr(max_bot, "work_once", lambda app: calls.append("max") or 0)
    monkeypatch.setattr("sys.argv", ["marina", "worker", "--once"])
    cli.main()
    assert calls == ["tick", "outbox"]


def test_max_worker_consumes_only_max(monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "create_app", lambda: object())
    monkeypatch.setattr(max_bot, "work_once", lambda app: calls.append("max") or 1)
    monkeypatch.setattr("sys.argv", ["marina", "max-worker", "--once"])
    cli.main()
    assert calls == ["max"]


def test_slow_route_does_not_block_another_route(app, monkeypatch):
    configure(app)
    assert post(app, event(1, "first")).status_code == 200
    assert post(app, event(1, "second")).status_code == 200
    assert post(app, event(2, "third")).status_code == 200
    entered = threading.Event()
    release = threading.Event()
    calls = []
    errors = []

    def dispatch(app, key, payload):
        calls.append(payload["route"])
        if len(calls) == 1:
            entered.set()
            assert release.wait(5)

    def slow():
        try:
            max_bot.work_once(app)
        except Exception as error:
            errors.append(error)

    monkeypatch.setattr(max_bot, "dispatch", dispatch)
    thread = threading.Thread(target=slow)
    thread.start()
    try:
        assert entered.wait(5)
        assert max_bot.work_once(app) == 1
        assert calls == ["max:1", "max:2"]
        assert max_bot.work_once(app) == 0
    finally:
        release.set()
        thread.join(5)
    assert not thread.is_alive()
    assert not errors
    assert max_bot.work_once(app) == 1
    assert calls == ["max:1", "max:2", "max:1"]
    with connect(app.config["DATABASE"]) as db:
        assert db.execute("SELECT COUNT(*) FROM max_inbox WHERE status='done'").fetchone()[0] == 3
