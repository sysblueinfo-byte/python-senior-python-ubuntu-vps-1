from types import SimpleNamespace

import pytest

import main


@pytest.mark.asyncio
async def test_browser_is_closed_when_telegram_startup_fails(monkeypatch, tmp_path) -> None:
    events: list[str] = []
    settings = SimpleNamespace(
        log_level="INFO",
        log_file=tmp_path / "relay.log",
        state_file=tmp_path / "state.json",
    )

    class FakePublisher:
        def __init__(self, settings, logger):
            pass

        async def start(self):
            events.append("publisher-start")

        async def close(self):
            events.append("publisher-close")

    class FakeRelay:
        def __init__(self, settings, publisher, store, logger):
            pass

        async def start(self):
            events.append("relay-start")
            raise RuntimeError("Telegram startup failed")

        async def close(self):
            events.append("relay-close")

        async def run_forever(self):
            raise AssertionError("must not run")

    monkeypatch.setattr(main.Settings, "from_env", lambda: settings)
    monkeypatch.setattr(main, "FacebookPublisher", FakePublisher)
    monkeypatch.setattr(main, "TelegramRelay", FakeRelay)

    with pytest.raises(RuntimeError, match="Telegram startup failed"):
        await main.run()

    assert events == [
        "publisher-start",
        "relay-start",
        "relay-close",
        "publisher-close",
    ]
