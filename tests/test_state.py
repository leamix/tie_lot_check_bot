import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from tie_bot.checker import CheckResult


@pytest.fixture(autouse=True)
def tmp_db(tmp_path, monkeypatch):
    import tie_bot.state as state_mod
    monkeypatch.setattr(state_mod, "DB_PATH", tmp_path / "checks.db")
    monkeypatch.setattr(state_mod, "LOG_PATH", tmp_path / "checks.log")
    state_mod.init_db()


def test_empty_db_returns_none():
    import tie_bot.state as state
    assert state.get_last_check() is None


def test_record_and_retrieve():
    import tie_bot.state as state
    result = CheckResult(
        is_ready=False, your_lot=212, current_lot=208,
        status_text="Almost ready", raw_header="TIE NOT READY YET"
    )
    state.record_check(result)
    last = state.get_last_check()
    assert last is not None
    assert last.your_lot == 212
    assert last.current_lot == 208
    assert last.is_ready is False


def test_ready_notification_flag():
    import tie_bot.state as state
    assert not state.was_ready_notified()
    state.mark_ready_notified()
    assert state.was_ready_notified()
    state.reset_ready_notified()
    assert not state.was_ready_notified()


def test_recording_not_ready_resets_stale_ready_notification_flag():
    import tie_bot.state as state

    state.mark_ready_notified()
    assert state.was_ready_notified()

    state.record_check(CheckResult(
        is_ready=False,
        your_lot=212,
        current_lot=201,
        status_text="TIE NOT READY YET",
        raw_header="Tie not ready yet",
    ))

    assert not state.was_ready_notified()


def test_get_last_check_returns_latest():
    import tie_bot.state as state
    for lot in [200, 205, 210]:
        state.record_check(CheckResult(
            is_ready=False, your_lot=212, current_lot=lot,
            status_text="", raw_header=""
        ))
    last = state.get_last_check()
    assert last.current_lot == 210


def test_create_user_and_search_profile():
    import tie_bot.state as state

    user = state.upsert_user(chat_id=111, username="alice", first_name="Alice")
    profile = state.save_search_profile(
        chat_id=111,
        province_value="BARCELONA",
        province_label="Barcelona",
        office_value="CNP RAMBLA GUIPUSCOA 74, BARCELONA",
        office_label="CNP Rambla Guipuscoa 74, Barcelona",
        year=2026,
        lot_number=212,
    )

    assert user.chat_id == 111
    assert profile.chat_id == 111
    assert profile.province_label == "Barcelona"
    assert profile.office_label == "CNP Rambla Guipuscoa 74, Barcelona"
    assert profile.year == 2026
    assert profile.lot_number == 212
    assert profile.is_active is True


def test_record_and_retrieve_check_by_profile():
    import tie_bot.state as state

    profile_a = state.save_search_profile(
        chat_id=111,
        province_value="BARCELONA",
        province_label="Barcelona",
        office_value="OFFICE A",
        office_label="Office A",
        year=2026,
        lot_number=212,
    )
    profile_b = state.save_search_profile(
        chat_id=222,
        province_value="MADRID",
        province_label="Madrid",
        office_value="OFFICE B",
        office_label="Office B",
        year=2026,
        lot_number=50,
    )

    state.record_check_for_profile(profile_a.id, CheckResult(
        is_ready=False, your_lot=212, current_lot=208,
        status_text="A", raw_header="A"
    ))
    state.record_check_for_profile(profile_b.id, CheckResult(
        is_ready=False, your_lot=50, current_lot=49,
        status_text="B", raw_header="B"
    ))

    assert state.get_last_check_for_profile(profile_a.id).current_lot == 208
    assert state.get_last_check_for_profile(profile_b.id).current_lot == 49


def test_ready_flag_is_scoped_to_profile_and_reset_by_not_ready_check():
    import tie_bot.state as state

    profile_a = state.save_search_profile(
        chat_id=111,
        province_value="BARCELONA",
        province_label="Barcelona",
        office_value="OFFICE A",
        office_label="Office A",
        year=2026,
        lot_number=212,
    )
    profile_b = state.save_search_profile(
        chat_id=222,
        province_value="MADRID",
        province_label="Madrid",
        office_value="OFFICE B",
        office_label="Office B",
        year=2026,
        lot_number=50,
    )

    state.mark_ready_notified_for_profile(profile_a.id)
    assert state.was_ready_notified_for_profile(profile_a.id)
    assert not state.was_ready_notified_for_profile(profile_b.id)

    state.record_check_for_profile(profile_a.id, CheckResult(
        is_ready=False,
        your_lot=212,
        current_lot=201,
        status_text="TIE NOT READY YET",
        raw_header="Tie not ready yet",
    ))

    assert not state.was_ready_notified_for_profile(profile_a.id)


def test_reset_search_profile_clears_active_profile_and_conversation_state():
    import tie_bot.state as state

    state.save_search_profile(
        chat_id=111,
        province_value="BARCELONA",
        province_label="Barcelona",
        office_value="OFFICE A",
        office_label="Office A",
        year=2026,
        lot_number=212,
    )
    state.set_conversation_state(111, "awaiting_lot", {"year": 2026})

    state.reset_user_profile(111)

    assert state.get_search_profile_by_chat_id(111) is None
    assert state.get_conversation_state(111) is None


def test_option_cache_round_trip():
    import tie_bot.state as state

    options = [
        {"value": "BARCELONA", "label": "Barcelona"},
        {"value": "MADRID", "label": "Madrid"},
    ]

    assert state.get_cached_options("province") is None
    state.set_cached_options("province", None, options)

    assert state.get_cached_options("province") == options
