import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from tie_bot.checker import CheckResult
from tie_bot.notifier import STATUS_URL, _escape_md, send_ready_notification


@pytest.mark.asyncio
async def test_send_ready_notification_escapes_markdown_v2_dynamic_fields():
    bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=321)),
        pin_chat_message=AsyncMock(),
        send_photo=AsyncMock(),
    )
    office = "Barcelona (C. Mallorca 213)"
    result = CheckResult(
        is_ready=True,
        your_lot=212,
        current_lot=215,
        status_text="",
        raw_header="TIE IS READY",
    )

    await send_ready_notification(bot, 12345, office, result)

    first_text = bot.send_message.await_args_list[0].kwargs["text"]
    assert f"📍 {_escape_md(office)}" in first_text
    assert _escape_md(STATUS_URL) in first_text
    assert bot.send_message.await_count == 1


@pytest.mark.asyncio
async def test_send_ready_notification_sends_snapshot_without_extra_text_messages(tmp_path):
    snapshot_path = tmp_path / "result.png"
    snapshot_path.write_bytes(b"fake image bytes")

    bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=321)),
        pin_chat_message=AsyncMock(),
        send_photo=AsyncMock(),
    )
    result = CheckResult(
        is_ready=True,
        your_lot=212,
        current_lot=215,
        status_text="",
        raw_header="TIE IS READY",
        snapshot_path=str(snapshot_path),
    )

    await send_ready_notification(bot, 12345, "Barcelona", result)

    bot.send_message.assert_awaited_once()
    bot.pin_chat_message.assert_awaited_once()
    bot.send_photo.assert_awaited_once()
