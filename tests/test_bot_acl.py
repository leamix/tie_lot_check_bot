import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import tie_bot.bot as bot_module
from tie_bot.checker import CheckResult, LotRemoteStatus, TieOption
from tie_bot.bot import ACCESS_ALLOW, ACCESS_IGNORE, classify_chat_access, filter_options, make_options_keyboard


def _make_update(chat_id=None, chat_type=None):
    chat = None
    if chat_id is not None or chat_type is not None:
        chat = SimpleNamespace(id=chat_id, type=chat_type)
    return SimpleNamespace(effective_chat=chat)


def _cfg():
    return SimpleNamespace(
        source_retry_attempts=1,
        source_retry_base_seconds=0.0,
        source_retry_max_seconds=0.0,
        source_backoff_base_seconds=60,
        source_backoff_max_seconds=1800,
    )


def test_owner_private_chat_is_allowed():
    update = _make_update(chat_id=345630579, chat_type="private")

    assert classify_chat_access(update) == ACCESS_ALLOW


def test_foreign_private_chat_is_allowed():
    update = _make_update(chat_id=999999, chat_type="private")

    assert classify_chat_access(update) == ACCESS_ALLOW


def test_group_chat_is_ignored():
    update = _make_update(chat_id=-100123, chat_type="supergroup")

    assert classify_chat_access(update) == ACCESS_IGNORE


def test_update_without_chat_is_ignored():
    update = _make_update()

    assert classify_chat_access(update) == ACCESS_IGNORE


def test_filter_options_matches_labels_case_insensitively():
    options = [
        TieOption(value="BARCELONA", label="Barcelona"),
        TieOption(value="MADRID", label="Madrid"),
        TieOption(value="TARRAGONA", label="Tarragona"),
    ]

    assert filter_options(options, "bar") == [TieOption(value="BARCELONA", label="Barcelona")]


def test_make_options_keyboard_paginates_and_adds_navigation():
    options = [TieOption(value=f"value-{i}", label=f"Option {i}") for i in range(12)]

    keyboard, has_previous, has_next = make_options_keyboard(
        options=options,
        prefix="province",
        page=0,
        page_size=10,
    )

    assert has_previous is False
    assert has_next is True
    assert len(keyboard.inline_keyboard) == 12
    assert keyboard.inline_keyboard[0][0].text == "Option 0"
    assert keyboard.inline_keyboard[-2][0].text == "Поиск"
    assert keyboard.inline_keyboard[-1][0].text == "Вперёд"


def test_validate_year_reports_range_for_numeric_value():
    year, error = bot_module._validate_year_input("1991")

    assert year is None
    assert error is not None
    assert "диапазоне" in error.casefold()
    assert "числом" not in error.casefold()


def test_validate_year_rejects_non_numeric_input():
    year, error = bot_module._validate_year_input("19a1")

    assert year is None
    assert error == "Введите год целым числом, например 2026."


def test_validate_lot_rejects_non_numeric_input():
    lot_number, error = bot_module._validate_lot_input("lot42")

    assert lot_number is None
    assert error == "Введите номер лота целым числом."


def test_validate_lot_rejects_non_positive_number():
    lot_number, error = bot_module._validate_lot_input("0")

    assert lot_number is None
    assert error == "Номер лота должен быть больше 0."


def test_validate_lot_accepts_positive_number():
    lot_number, error = bot_module._validate_lot_input("212")

    assert lot_number == 212
    assert error is None


@pytest.mark.asyncio
async def test_send_check_result_prefers_ready_notification_over_status(monkeypatch):
    sent = []
    marked = []

    async def fake_send_ready_notification(bot, chat_id, office, result):
        sent.append("ready")

    async def fake_send_status_message(bot, chat_id, result):
        sent.append("status")

    monkeypatch.setattr(bot_module, "send_ready_notification", fake_send_ready_notification)
    monkeypatch.setattr(bot_module, "send_status_message", fake_send_status_message)
    monkeypatch.setattr(bot_module.state, "was_ready_notified_for_profile", lambda profile_id: False)
    monkeypatch.setattr(bot_module.state, "mark_ready_notified_for_profile", lambda profile_id: marked.append(profile_id))

    result = CheckResult(
        is_ready=True,
        your_lot=212,
        current_lot=213,
        status_text="TIE is ready",
        raw_header="TIE is ready",
    )

    profile = SimpleNamespace(id=7, chat_id=12345, office_label="Barcelona")

    await bot_module._send_check_result(SimpleNamespace(), profile, result)

    assert sent == ["ready"]
    assert marked == [7]


@pytest.mark.asyncio
async def test_run_manual_check_skips_remote_when_cache_says_ready(monkeypatch):
    profile = SimpleNamespace(
        id=7,
        province_value="Barcelona",
        office_value="office-a",
        year=2026,
        lot_number=200,
    )
    cache_entry = SimpleNamespace(
        current_lot=240,
        status_text="cached status",
        raw_header="cached header",
        error_count=0,
    )
    remote_calls = {"count": 0}
    cache_updates: list[dict] = []

    async def fake_fetch_remote_lot_status_with_retry(**kwargs):
        remote_calls["count"] += 1
        return LotRemoteStatus(current_lot=250, status_text="remote", raw_header="remote")

    monkeypatch.setattr(bot_module.state, "get_lot_cache_entry", lambda *args, **kwargs: cache_entry)
    monkeypatch.setattr(
        bot_module,
        "fetch_remote_lot_status_with_retry",
        fake_fetch_remote_lot_status_with_retry,
    )
    monkeypatch.setattr(
        bot_module.state,
        "upsert_lot_cache_success",
        lambda **kwargs: cache_updates.append(kwargs),
    )

    result = await bot_module._run_manual_check(profile, _cfg())

    assert result.is_ready is True
    assert result.current_lot == 240
    assert remote_calls["count"] == 0
    assert cache_updates == []


@pytest.mark.asyncio
async def test_run_manual_check_calls_remote_when_cache_not_ready(monkeypatch):
    profile = SimpleNamespace(
        id=7,
        province_value="Barcelona",
        office_value="office-a",
        year=2026,
        lot_number=260,
    )
    cache_entry = SimpleNamespace(
        current_lot=240,
        status_text="cached status",
        raw_header="cached header",
        error_count=0,
    )
    remote_calls = {"count": 0}
    cache_updates: list[dict] = []

    async def fake_fetch_remote_lot_status_with_retry(**kwargs):
        remote_calls["count"] += 1
        return LotRemoteStatus(current_lot=265, status_text="remote", raw_header="remote")

    monkeypatch.setattr(bot_module.state, "get_lot_cache_entry", lambda *args, **kwargs: cache_entry)
    monkeypatch.setattr(
        bot_module,
        "fetch_remote_lot_status_with_retry",
        fake_fetch_remote_lot_status_with_retry,
    )
    monkeypatch.setattr(
        bot_module.state,
        "upsert_lot_cache_success",
        lambda **kwargs: cache_updates.append(kwargs),
    )

    result = await bot_module._run_manual_check(profile, _cfg())

    assert result.is_ready is True
    assert result.current_lot == 265
    assert remote_calls["count"] == 1
    assert len(cache_updates) == 1
    assert cache_updates[0]["current_lot"] == 265
