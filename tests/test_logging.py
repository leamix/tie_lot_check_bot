import logging
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import tie_bot.main as main_mod


@pytest.fixture
def restore_httpx_logger(monkeypatch):
    httpx_logger = logging.getLogger("httpx")
    monkeypatch.setattr(httpx_logger, "filters", list(httpx_logger.filters))
    return httpx_logger


@pytest.mark.asyncio
async def test_successful_telegram_httpx_log_hides_token_and_200_status(caplog, monkeypatch, restore_httpx_logger):
    def stop_after_logging_setup(*args, **kwargs):
        raise RuntimeError("stop after logging setup")

    monkeypatch.setattr(
        main_mod,
        "load_config",
        lambda: SimpleNamespace(log_level="INFO", check_interval_minutes=30),
    )
    monkeypatch.setattr(main_mod, "build_application", stop_after_logging_setup)
    monkeypatch.setattr(main_mod.state, "init_db", lambda: None)

    with pytest.raises(RuntimeError, match="stop after logging setup"):
        await main_mod.main()

    with caplog.at_level(logging.INFO, logger="httpx"):
        restore_httpx_logger.info(
            'HTTP Request: %s %s "%s %d %s"',
            "POST",
            "https://api.telegram.org/bot123456:SECRET/getUpdates",
            "HTTP/1.1",
            200,
            "OK",
        )

    message = caplog.records[-1].getMessage()
    assert message == "HTTP Request TELEGRAM_API getUpdates"
    assert "SECRET" not in message
    assert "HTTP/1.1 200 OK" not in message


@pytest.mark.asyncio
async def test_failed_telegram_httpx_log_keeps_endpoint_and_non_200_status(caplog, monkeypatch, restore_httpx_logger):
    def stop_after_logging_setup(*args, **kwargs):
        raise RuntimeError("stop after logging setup")

    monkeypatch.setattr(
        main_mod,
        "load_config",
        lambda: SimpleNamespace(log_level="INFO", check_interval_minutes=30),
    )
    monkeypatch.setattr(main_mod, "build_application", stop_after_logging_setup)
    monkeypatch.setattr(main_mod.state, "init_db", lambda: None)

    with pytest.raises(RuntimeError, match="stop after logging setup"):
        await main_mod.main()

    with caplog.at_level(logging.INFO, logger="httpx"):
        restore_httpx_logger.info(
            'HTTP Request: %s %s "%s %d %s"',
            "POST",
            "https://api.telegram.org/bot123456:SECRET/sendMessage",
            "HTTP/1.1",
            429,
            "Too Many Requests",
        )

    message = caplog.records[-1].getMessage()
    assert message == 'HTTP Request TELEGRAM_API sendMessage "HTTP/1.1 429 Too Many Requests"'
    assert "SECRET" not in message
