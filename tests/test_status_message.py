import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from tie_bot.checker import CheckResult
from tie_bot.notifier import send_status_message


@pytest.mark.asyncio
async def test_send_status_message_omits_raw_status_footer_for_not_ready_result():
    bot = SimpleNamespace(send_message=AsyncMock())
    result = CheckResult(
        is_ready=False,
        your_lot=212,
        current_lot=201,
        status_text="TIE ready for collection",
        raw_header="Tie ready for collection",
    )

    await send_status_message(bot, chat_id=12345, result=result)

    sent_text = bot.send_message.await_args.kwargs["text"]
    assert "ЕЩЁ НЕ ГОТОВ" in sent_text
    assert "TIE ready for collection" not in sent_text
