import logging
from functools import wraps

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)

from .checker import (
    LotRemoteStatus,
    TieOption,
    build_result_from_remote_status,
    fetch_office_options,
    fetch_province_options,
    fetch_remote_lot_status_with_retry,
)
from .config import Settings
from .notifier import send_ready_notification, send_status_message
from . import state

logger = logging.getLogger(__name__)

ACCESS_ALLOW = "allow"
ACCESS_DENY = "deny"
ACCESS_IGNORE = "ignore"
ACCESS_DENIED_TEXT = "Access denied."
PAGE_SIZE = 10
STEP_SELECT_PROVINCE = "select_province"
STEP_SEARCH_PROVINCE = "search_province"
STEP_SELECT_OFFICE = "select_office"
STEP_SEARCH_OFFICE = "search_office"
STEP_AWAITING_YEAR = "awaiting_year"
STEP_AWAITING_LOT = "awaiting_lot"
STEP_CONFIRM = "confirm"
YEAR_MIN = 2020
YEAR_MAX = 2100


def classify_chat_access(update: Update, owner_chat_id: int | None = None) -> str:
    chat = update.effective_chat
    if chat is None:
        return ACCESS_IGNORE
    if chat.type != "private":
        return ACCESS_IGNORE
    if owner_chat_id is not None and chat.id != owner_chat_id:
        return ACCESS_DENY
    return ACCESS_ALLOW


async def _reject_or_ignore(update: Update, context: ContextTypes.DEFAULT_TYPE, cfg: Settings) -> None:
    decision = classify_chat_access(update)
    if decision == ACCESS_ALLOW:
        return
    if decision == ACCESS_DENY:
        message = update.effective_message
        if message is not None:
            await message.reply_text(ACCESS_DENIED_TEXT)
        elif update.effective_chat is not None:
            await context.bot.send_message(chat_id=update.effective_chat.id, text=ACCESS_DENIED_TEXT)
    raise ApplicationHandlerStop


def _only_owner(cfg: Settings):
    """Decorator-factory: allow private chats and ignore groups."""
    def decorator(handler):
        @wraps(handler)
        async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
            decision = classify_chat_access(update)
            if decision == ACCESS_DENY:
                if update.effective_message is not None:
                    await update.effective_message.reply_text(ACCESS_DENIED_TEXT)
                return
            if decision == ACCESS_IGNORE:
                return
            await handler(update, context)
        return wrapper
    return decorator


def _norm_query(text: str) -> str:
    return " ".join(text.strip().casefold().split())


def _parse_int_input(raw_text: str) -> int | None:
    normalized_text = (raw_text or "").strip()
    if not normalized_text:
        return None
    try:
        return int(normalized_text)
    except ValueError:
        return None


def _validate_year_input(raw_text: str) -> tuple[int | None, str | None]:
    year = _parse_int_input(raw_text)
    if year is None:
        return None, "Введите год целым числом, например 2026."
    if not YEAR_MIN <= year <= YEAR_MAX:
        return None, f"Год должен быть в диапазоне {YEAR_MIN}-{YEAR_MAX}."
    return year, None


def _validate_lot_input(raw_text: str) -> tuple[int | None, str | None]:
    lot_number = _parse_int_input(raw_text)
    if lot_number is None:
        return None, "Введите номер лота целым числом."
    if lot_number <= 0:
        return None, "Номер лота должен быть больше 0."
    return lot_number, None


def filter_options(options: list[TieOption], query: str) -> list[TieOption]:
    needle = _norm_query(query)
    if not needle:
        return options
    return [option for option in options if needle in _norm_query(option.label)]


def make_options_keyboard(
    options: list[TieOption],
    prefix: str,
    page: int,
    page_size: int = PAGE_SIZE,
) -> tuple[InlineKeyboardMarkup, bool, bool]:
    page = max(page, 0)
    start = page * page_size
    page_options = options[start:start + page_size]
    rows = [
        [InlineKeyboardButton(option.label, callback_data=f"{prefix}:pick:{start + idx}")]
        for idx, option in enumerate(page_options)
    ]
    rows.append([InlineKeyboardButton("Поиск", callback_data=f"{prefix}:search")])
    nav = []
    has_previous = page > 0
    has_next = start + page_size < len(options)
    if has_previous:
        nav.append(InlineKeyboardButton("Назад", callback_data=f"{prefix}:page:{page - 1}"))
    if has_next:
        nav.append(InlineKeyboardButton("Вперёд", callback_data=f"{prefix}:page:{page + 1}"))
    if nav:
        rows.append(nav)
    return InlineKeyboardMarkup(rows), has_previous, has_next


def _option_to_dict(option: TieOption) -> dict:
    return {"value": option.value, "label": option.label}


def _option_from_dict(payload: dict) -> TieOption:
    return TieOption(value=str(payload["value"]), label=str(payload["label"]))


def _remote_status_from_cache(entry: state.LotCacheEntry) -> LotRemoteStatus:
    return LotRemoteStatus(
        current_lot=entry.current_lot,
        status_text=entry.status_text,
        raw_header=entry.raw_header,
        current_year=getattr(entry, "year", None),
    )


def _next_backoff_seconds(current_error_count: int, cfg: Settings) -> int:
    multiplier = 2 ** max(current_error_count, 0)
    return min(cfg.source_backoff_max_seconds, cfg.source_backoff_base_seconds * multiplier)


async def _run_manual_check(profile: state.SearchProfile, cfg: Settings):
    cache_entry = state.get_lot_cache_entry(
        profile.province_value,
        profile.office_value,
        profile.year,
    )
    if cache_entry:
        cached_remote_status = _remote_status_from_cache(cache_entry)
        cached_result = build_result_from_remote_status(
            cached_remote_status,
            profile.lot_number,
            lot_year=profile.year,
        )
        if cached_result.is_ready:
            logger.info(
                "Manual check profile=%s source=cache_ready ready=%s your=%s current=%s",
                profile.id,
                cached_result.is_ready,
                cached_result.your_lot,
                cached_result.current_lot,
            )
            return cached_result

    try:
        remote_status = await fetch_remote_lot_status_with_retry(
            province=profile.province_value,
            office=profile.office_value,
            year=profile.year,
            attempts=cfg.source_retry_attempts,
            base_delay_seconds=cfg.source_retry_base_seconds,
            max_delay_seconds=cfg.source_retry_max_seconds,
        )
    except Exception as exc:
        backoff_seconds = _next_backoff_seconds(cache_entry.error_count if cache_entry else 0, cfg)
        state.mark_lot_cache_error(
            province_value=profile.province_value,
            office_value=profile.office_value,
            year=profile.year,
            error_message=str(exc),
            backoff_seconds=backoff_seconds,
        )
        raise

    state.upsert_lot_cache_success(
        province_value=profile.province_value,
        office_value=profile.office_value,
        year=profile.year,
        current_lot=remote_status.current_lot,
        raw_header=remote_status.raw_header,
        status_text=remote_status.status_text,
    )
    result = build_result_from_remote_status(
        remote_status,
        profile.lot_number,
        lot_year=profile.year,
    )
    logger.info(
        "Manual check profile=%s source=remote ready=%s your=%s current=%s",
        profile.id,
        result.is_ready,
        result.your_lot,
        result.current_lot,
    )
    return result


async def _send_check_result(bot, profile: state.SearchProfile, result) -> None:
    if result.is_ready and not state.was_ready_notified_for_profile(profile.id):
        await send_ready_notification(bot, profile.chat_id, profile.office_label, result)
        state.mark_ready_notified_for_profile(profile.id)
        return
    await send_status_message(bot, profile.chat_id, result)


async def _get_province_options(browser, force_refresh: bool = False) -> list[TieOption]:
    cached = None if force_refresh else state.get_cached_options("province")
    if cached is not None:
        return [_option_from_dict(item) for item in cached]
    options = await fetch_province_options(browser)
    state.set_cached_options("province", None, [_option_to_dict(option) for option in options])
    return options


async def _get_office_options(browser, province_value: str, force_refresh: bool = False) -> list[TieOption]:
    cached = None if force_refresh else state.get_cached_options("office", province_value)
    if cached is not None:
        return [_option_from_dict(item) for item in cached]
    options = await fetch_office_options(browser, province_value)
    state.set_cached_options("office", province_value, [_option_to_dict(option) for option in options])
    return options


async def _reply_or_edit(update: Update, text: str, reply_markup=None) -> None:
    if update.callback_query is not None:
        await update.callback_query.edit_message_text(text=text, reply_markup=reply_markup)
    elif update.effective_message is not None:
        await update.effective_message.reply_text(text=text, reply_markup=reply_markup)


def _upsert_effective_user(update: Update) -> None:
    chat = update.effective_chat
    user = update.effective_user
    if chat is None:
        return
    state.upsert_user(
        chat_id=chat.id,
        username=user.username if user else None,
        first_name=user.first_name if user else None,
        last_name=user.last_name if user else None,
    )


def build_application(cfg: Settings, browser, scheduler) -> Application:
    app = Application.builder().token(cfg.telegram_bot_token).build()

    async def acl_guard(update: Update, context: ContextTypes.DEFAULT_TYPE):
        await _reject_or_ignore(update, context, cfg)
        _upsert_effective_user(update)

    app.add_handler(TypeHandler(Update, acl_guard), group=-1)

    guard = _only_owner(cfg)

    async def start_setup(update: Update, context: ContextTypes.DEFAULT_TYPE, force_refresh: bool = False):
        chat_id = update.effective_chat.id
        try:
            options = await _get_province_options(browser, force_refresh=force_refresh)
        except Exception as exc:
            logger.exception("Could not fetch province options")
            await _reply_or_edit(update, f"Не удалось загрузить список городов: {exc}")
            return
        state.set_conversation_state(
            chat_id,
            STEP_SELECT_PROVINCE,
            {"province_options": [_option_to_dict(option) for option in options], "province_page": 0},
        )
        keyboard, _, _ = make_options_keyboard(options, "province", page=0)
        await _reply_or_edit(update, "Выберите город:", reply_markup=keyboard)

    @guard
    async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
        profile = state.get_search_profile_by_chat_id(update.effective_chat.id)
        if profile is None:
            await update.message.reply_text(
                "Привет! Сначала настроим параметры поиска TIE."
            )
            await start_setup(update, context)
            return
        await update.message.reply_text(
            "TIE Check Bot\n\n"
            "Команды:\n"
            "/check — немедленная проверка\n"
            "/status — последний сохранённый результат\n"
            "/config — текущие настройки\n"
            "/pause — остановить автопроверку\n"
            "/resume — возобновить автопроверку\n"
            "/reset — выбрать параметры заново"
        )

    @guard
    async def cmd_check(update: Update, context: ContextTypes.DEFAULT_TYPE):
        profile = state.get_search_profile_by_chat_id(update.effective_chat.id)
        if profile is None:
            await update.message.reply_text("Сначала нужно настроить параметры поиска.")
            await start_setup(update, context)
            return
        await update.message.reply_text("🔍 Проверяю...")
        try:
            result = await _run_manual_check(profile, cfg)
            state.record_check_for_profile(profile.id, result)
            await _send_check_result(context.bot, profile, result)
        except Exception as exc:
            logger.exception("Manual check failed")
            await update.message.reply_text(f"❌ Ошибка: {exc}")

    @guard
    async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
        profile = state.get_search_profile_by_chat_id(update.effective_chat.id)
        if profile is None:
            await update.message.reply_text("Параметры ещё не настроены. Используй /start.")
            return
        result = state.get_last_check_for_profile(profile.id)
        if result is None:
            await update.message.reply_text("Проверок ещё не было. Используй /check.")
            return
        await send_status_message(context.bot, profile.chat_id, result)

    @guard
    async def cmd_config(update: Update, context: ContextTypes.DEFAULT_TYPE):
        profile = state.get_search_profile_by_chat_id(update.effective_chat.id)
        if profile is None:
            await update.message.reply_text("Параметры ещё не настроены. Используй /start.")
            return
        text = (
            f"City: {profile.province_label}\n"
            f"Office: {profile.office_label}\n"
            f"Year: {profile.year}\n"
            f"Lot: {profile.lot_number}\n"
            f"Paused: {'yes' if profile.is_paused else 'no'}\n"
            f"Interval: {cfg.check_interval_minutes} min"
        )
        await update.message.reply_text(text)

    @guard
    async def cmd_pause(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if state.set_profile_paused(update.effective_chat.id, True):
            await update.message.reply_text("⏸ Автопроверка для вашего профиля приостановлена.")
        else:
            await update.message.reply_text("Параметры ещё не настроены. Используй /start.")

    @guard
    async def cmd_resume(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if state.set_profile_paused(update.effective_chat.id, False):
            await update.message.reply_text("▶️ Автопроверка для вашего профиля возобновлена.")
        else:
            await update.message.reply_text("Параметры ещё не настроены. Используй /start.")

    @guard
    async def cmd_reset(update: Update, context: ContextTypes.DEFAULT_TYPE):
        state.reset_user_profile(update.effective_chat.id)
        await update.message.reply_text(
            "🔄 Настройки сброшены. Чтобы начать настройку заново, используйте /start."
        )

    @guard
    async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
        query = update.callback_query
        await query.answer()
        chat_id = update.effective_chat.id
        current = state.get_conversation_state(chat_id)
        data = current.data if current else {}
        payload = query.data or ""
        parts = payload.split(":")
        if len(parts) < 2:
            return
        prefix, action = parts[0], parts[1]

        if prefix == "province":
            options = [_option_from_dict(item) for item in data.get("province_options", [])]
            if action == "page":
                page = int(parts[2])
                data["province_page"] = page
                state.set_conversation_state(chat_id, STEP_SELECT_PROVINCE, data)
                keyboard, _, _ = make_options_keyboard(options, "province", page=page)
                await query.edit_message_text("Выберите город:", reply_markup=keyboard)
                return
            if action == "search":
                state.set_conversation_state(chat_id, STEP_SEARCH_PROVINCE, data)
                await query.edit_message_text("Введите часть названия города:")
                return
            if action == "pick":
                province = options[int(parts[2])]
                data["province"] = _option_to_dict(province)
                await query.edit_message_text(f"Город: {province.label}\nЗагружаю участки...")
                try:
                    offices = await _get_office_options(browser, province.value)
                except Exception as exc:
                    logger.exception("Could not fetch office options")
                    await query.edit_message_text(f"Не удалось загрузить участки: {exc}")
                    return
                data["office_options"] = [_option_to_dict(option) for option in offices]
                data["office_page"] = 0
                state.set_conversation_state(chat_id, STEP_SELECT_OFFICE, data)
                keyboard, _, _ = make_options_keyboard(offices, "office", page=0)
                await query.edit_message_text("Выберите полицейский участок:", reply_markup=keyboard)
                return

        if prefix == "office":
            options = [_option_from_dict(item) for item in data.get("office_options", [])]
            if action == "page":
                page = int(parts[2])
                data["office_page"] = page
                state.set_conversation_state(chat_id, STEP_SELECT_OFFICE, data)
                keyboard, _, _ = make_options_keyboard(options, "office", page=page)
                await query.edit_message_text("Выберите полицейский участок:", reply_markup=keyboard)
                return
            if action == "search":
                state.set_conversation_state(chat_id, STEP_SEARCH_OFFICE, data)
                await query.edit_message_text("Введите часть названия участка:")
                return
            if action == "pick":
                office = options[int(parts[2])]
                data["office"] = _option_to_dict(office)
                state.set_conversation_state(chat_id, STEP_AWAITING_YEAR, data)
                await query.edit_message_text("Введите год заявки, например 2026:")
                return

        if prefix == "confirm":
            if action == "save":
                province = _option_from_dict(data["province"])
                office = _option_from_dict(data["office"])
                profile = state.save_search_profile(
                    chat_id=chat_id,
                    province_value=province.value,
                    province_label=province.label,
                    office_value=office.value,
                    office_label=office.label,
                    year=int(data["year"]),
                    lot_number=int(data["lot_number"]),
                )
                state.clear_conversation_state(chat_id)
                await query.edit_message_text(
                    "Настройки сохранены.\n\n"
                    f"City: {profile.province_label}\n"
                    f"Office: {profile.office_label}\n"
                    f"Year: {profile.year}\n"
                    f"Lot: {profile.lot_number}\n\n"
                    "Теперь можно использовать /check."
                )
                return
            if action == "edit":
                await start_setup(update, context)
                return
            if action == "cancel":
                state.clear_conversation_state(chat_id)
                await query.edit_message_text("Настройка отменена. Используйте /start, чтобы начать заново.")
                return

    @guard
    async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
        chat_id = update.effective_chat.id
        current = state.get_conversation_state(chat_id)
        if current is None:
            return
        text = (update.message.text or "").strip()
        data = current.data

        if current.step == STEP_SEARCH_PROVINCE:
            options = [_option_from_dict(item) for item in data.get("province_options", [])]
            filtered = filter_options(options, text)
            data["province_options"] = [_option_to_dict(option) for option in filtered]
            data["province_page"] = 0
            state.set_conversation_state(chat_id, STEP_SELECT_PROVINCE, data)
            keyboard, _, _ = make_options_keyboard(filtered, "province", page=0)
            await update.message.reply_text(
                "Ничего не найдено. Используйте /reset, чтобы начать заново." if not filtered else "Выберите город:",
                reply_markup=keyboard if filtered else None,
            )
            return

        if current.step == STEP_SEARCH_OFFICE:
            options = [_option_from_dict(item) for item in data.get("office_options", [])]
            filtered = filter_options(options, text)
            data["office_options"] = [_option_to_dict(option) for option in filtered]
            data["office_page"] = 0
            state.set_conversation_state(chat_id, STEP_SELECT_OFFICE, data)
            keyboard, _, _ = make_options_keyboard(filtered, "office", page=0)
            await update.message.reply_text(
                "Ничего не найдено. Используйте /reset, чтобы начать заново." if not filtered else "Выберите участок:",
                reply_markup=keyboard if filtered else None,
            )
            return

        if current.step == STEP_AWAITING_YEAR:
            year, year_error = _validate_year_input(text)
            if year_error is not None:
                await update.message.reply_text(year_error)
                return
            data["year"] = year
            state.set_conversation_state(chat_id, STEP_AWAITING_LOT, data)
            await update.message.reply_text("Введите номер лота:")
            return

        if current.step == STEP_AWAITING_LOT:
            lot_number, lot_error = _validate_lot_input(text)
            if lot_error is not None:
                await update.message.reply_text(lot_error)
                return
            data["lot_number"] = lot_number
            state.set_conversation_state(chat_id, STEP_CONFIRM, data)
            province = _option_from_dict(data["province"])
            office = _option_from_dict(data["office"])
            keyboard = InlineKeyboardMarkup([
                [InlineKeyboardButton("Сохранить", callback_data="confirm:save")],
                [InlineKeyboardButton("Изменить", callback_data="confirm:edit")],
                [InlineKeyboardButton("Отмена", callback_data="confirm:cancel")],
            ])
            await update.message.reply_text(
                "Проверьте параметры:\n\n"
                f"City: {province.label}\n"
                f"Office: {office.label}\n"
                f"Year: {data['year']}\n"
                f"Lot: {data['lot_number']}",
                reply_markup=keyboard,
            )
            return

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("check", cmd_check))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("config", cmd_config))
    app.add_handler(CommandHandler("pause", cmd_pause))
    app.add_handler(CommandHandler("resume", cmd_resume))
    app.add_handler(CommandHandler("reset", cmd_reset))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    return app
