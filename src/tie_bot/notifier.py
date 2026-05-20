import logging
from pathlib import Path

from telegram import Bot
from telegram.constants import ParseMode

from .checker import CheckResult

logger = logging.getLogger(__name__)

async def send_ready_notification(bot: Bot, chat_id: int, office: str, result: CheckResult) -> None:
    main_text = (
        "🚨TIE ГОТОВ 🚨\n\n"
        f"✅ Ваш лот: *{_escape_md(result.your_lot)}*\n"
        f"✅ Текущий лот: *{_escape_md(result.current_lot)}*\n"
        f"📍 {_escape_md(office)}\n"
    )

    msg = await bot.send_message(
        chat_id=chat_id,
        text=main_text,
        parse_mode=ParseMode.MARKDOWN_V2,
        disable_notification=False,
    )

    try:
        await bot.pin_chat_message(chat_id=chat_id, message_id=msg.message_id, disable_notification=False)
    except Exception as e:
        logger.warning("Could not pin message: %s", e)

    if result.snapshot_path and Path(result.snapshot_path).exists():
        try:
            with open(result.snapshot_path, "rb") as f:
                await bot.send_photo(
                    chat_id=chat_id,
                    photo=f,
                    caption="Скриншот результата проверки",
                )
        except Exception as e:
            logger.warning("Could not send snapshot: %s", e)


async def send_status_message(bot: Bot, chat_id: int, result: CheckResult) -> None:
    if result.error:
        text = f"❌ Ошибка проверки:\n`{_escape_md(result.error)}`"
        await bot.send_message(chat_id=chat_id, text=text, parse_mode=ParseMode.MARKDOWN_V2)
        return

    status_icon = "✅" if result.is_ready else "⏳"
    status_label = "ГОТОВ К ПОЛУЧЕНИЮ" if result.is_ready else "ЕЩЁ НЕ ГОТОВ"

    text = (
        f"{status_icon} *{_escape_md(status_label)}*\n\n"
        f"Ваш лот: *{_escape_md(result.your_lot)}*\n"
        f"Текущий лот: *{_escape_md(result.current_lot)}*\n"
    )

    await bot.send_message(chat_id=chat_id, text=text, parse_mode=ParseMode.MARKDOWN_V2)


def _escape_md(text: str) -> str:
    special = r"\_*[]()~`>#+-=|{}.!"
    return "".join(f"\\{c}" if c in special else c for c in str(text))
