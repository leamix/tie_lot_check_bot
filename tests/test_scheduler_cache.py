import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import tie_bot.scheduler as scheduler_mod
from tie_bot.checker import LotRemoteStatus
from tie_bot.state import LotCacheEntry, SearchProfile


def _cfg():
    return SimpleNamespace(
        check_interval_minutes=30,
        lot_cache_ttl_seconds=120,
        lot_fetch_concurrency=3,
        source_retry_attempts=1,
        source_retry_base_seconds=0.0,
        source_retry_max_seconds=0.0,
        source_backoff_base_seconds=60,
        source_backoff_max_seconds=1800,
    )


def _profile(profile_id: int, lot_number: int) -> SearchProfile:
    return SearchProfile(
        id=profile_id,
        chat_id=1000 + profile_id,
        province_value="Barcelona",
        province_label="Barcelona",
        office_value="office-a",
        office_label="Office A",
        year=2026,
        lot_number=lot_number,
        is_active=True,
        is_paused=False,
        ready_notified=False,
    )


@pytest.mark.asyncio
async def test_scheduler_deduplicates_remote_fetch_for_same_group(monkeypatch):
    profiles = [_profile(1, 300), _profile(2, 310)]
    remote_calls = {"count": 0}
    records: list[tuple[int, int]] = []

    async def fake_fetch_remote_lot_status_with_retry(**kwargs):
        remote_calls["count"] += 1
        return LotRemoteStatus(current_lot=250, status_text="not ready", raw_header="header")

    monkeypatch.setattr(scheduler_mod.state, "list_active_profiles", lambda: profiles)
    monkeypatch.setattr(scheduler_mod.state, "get_lot_cache_entry", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        scheduler_mod,
        "fetch_remote_lot_status_with_retry",
        fake_fetch_remote_lot_status_with_retry,
    )
    monkeypatch.setattr(scheduler_mod.state, "upsert_lot_cache_success", lambda **kwargs: None)
    monkeypatch.setattr(scheduler_mod.state, "mark_lot_cache_error", lambda **kwargs: None)
    monkeypatch.setattr(scheduler_mod.state, "was_ready_notified_for_profile", lambda _pid: False)
    monkeypatch.setattr(scheduler_mod.state, "mark_ready_notified_for_profile", lambda _pid: None)
    monkeypatch.setattr(
        scheduler_mod.state,
        "record_check_for_profile",
        lambda profile_id, result: records.append((profile_id, result.current_lot)),
    )

    send_ready = AsyncMock()
    monkeypatch.setattr(scheduler_mod, "send_ready_notification", send_ready)

    scheduler = scheduler_mod.build_scheduler(_cfg(), browser=None, bot=SimpleNamespace())
    run_check = scheduler.get_job("periodic_check").func
    await run_check()

    assert remote_calls["count"] == 1
    assert sorted(records) == [(1, 250), (2, 250)]
    send_ready.assert_not_awaited()


@pytest.mark.asyncio
async def test_scheduler_uses_fresh_cache_without_remote_call(monkeypatch):
    profiles = [_profile(1, 300)]
    records: list[int] = []
    now = time.time()
    cache_entry = LotCacheEntry(
        province_value="Barcelona",
        office_value="office-a",
        year=2026,
        current_lot=245,
        raw_header="cached header",
        status_text="cached status",
        fetched_at=now,
        error_count=0,
        backoff_until=0.0,
        last_error=None,
    )

    async def should_not_call_remote(**kwargs):
        raise AssertionError("remote fetch should not be called for fresh cache")

    monkeypatch.setattr(scheduler_mod.state, "list_active_profiles", lambda: profiles)
    monkeypatch.setattr(scheduler_mod.state, "get_lot_cache_entry", lambda *args, **kwargs: cache_entry)
    monkeypatch.setattr(scheduler_mod, "fetch_remote_lot_status_with_retry", should_not_call_remote)
    monkeypatch.setattr(scheduler_mod.state, "upsert_lot_cache_success", lambda **kwargs: None)
    monkeypatch.setattr(scheduler_mod.state, "mark_lot_cache_error", lambda **kwargs: None)
    monkeypatch.setattr(scheduler_mod.state, "was_ready_notified_for_profile", lambda _pid: False)
    monkeypatch.setattr(scheduler_mod.state, "mark_ready_notified_for_profile", lambda _pid: None)
    monkeypatch.setattr(
        scheduler_mod.state,
        "record_check_for_profile",
        lambda _profile_id, result: records.append(result.current_lot),
    )
    monkeypatch.setattr(scheduler_mod, "send_ready_notification", AsyncMock())

    scheduler = scheduler_mod.build_scheduler(_cfg(), browser=None, bot=SimpleNamespace())
    run_check = scheduler.get_job("periodic_check").func
    await run_check()

    assert records == [245]


@pytest.mark.asyncio
async def test_scheduler_skips_remote_for_stale_cache_when_all_lots_ready(monkeypatch):
    profiles = [_profile(1, 200), _profile(2, 220)]
    records: list[int] = []
    stale_but_ready_entry = LotCacheEntry(
        province_value="Barcelona",
        office_value="office-a",
        year=2026,
        current_lot=240,
        raw_header="cached header",
        status_text="cached status",
        fetched_at=time.time() - 600,
        error_count=0,
        backoff_until=0.0,
        last_error=None,
    )

    async def should_not_call_remote(**kwargs):
        raise AssertionError("remote fetch should not be called when cache already says ready")

    monkeypatch.setattr(scheduler_mod.state, "list_active_profiles", lambda: profiles)
    monkeypatch.setattr(
        scheduler_mod.state,
        "get_lot_cache_entry",
        lambda *args, **kwargs: stale_but_ready_entry,
    )
    monkeypatch.setattr(scheduler_mod, "fetch_remote_lot_status_with_retry", should_not_call_remote)
    monkeypatch.setattr(scheduler_mod.state, "upsert_lot_cache_success", lambda **kwargs: None)
    monkeypatch.setattr(scheduler_mod.state, "mark_lot_cache_error", lambda **kwargs: None)
    monkeypatch.setattr(scheduler_mod.state, "was_ready_notified_for_profile", lambda _pid: True)
    monkeypatch.setattr(scheduler_mod.state, "mark_ready_notified_for_profile", lambda _pid: None)
    monkeypatch.setattr(
        scheduler_mod.state,
        "record_check_for_profile",
        lambda _profile_id, result: records.append(result.current_lot),
    )
    monkeypatch.setattr(scheduler_mod, "send_ready_notification", AsyncMock())

    scheduler = scheduler_mod.build_scheduler(_cfg(), browser=None, bot=SimpleNamespace())
    run_check = scheduler.get_job("periodic_check").func
    await run_check()

    assert records == [240, 240]


@pytest.mark.asyncio
async def test_scheduler_applies_backoff_and_uses_stale_cache_fallback(monkeypatch):
    profiles = [_profile(1, 300)]
    records: list[int] = []
    errors: list[dict] = []
    stale_entry = LotCacheEntry(
        province_value="Barcelona",
        office_value="office-a",
        year=2026,
        current_lot=240,
        raw_header="stale header",
        status_text="stale status",
        fetched_at=time.time() - 600,
        error_count=2,
        backoff_until=0.0,
        last_error=None,
    )

    async def always_fail_remote(**kwargs):
        raise RuntimeError("source unavailable")

    monkeypatch.setattr(scheduler_mod.state, "list_active_profiles", lambda: profiles)
    monkeypatch.setattr(scheduler_mod.state, "get_lot_cache_entry", lambda *args, **kwargs: stale_entry)
    monkeypatch.setattr(scheduler_mod, "fetch_remote_lot_status_with_retry", always_fail_remote)
    monkeypatch.setattr(scheduler_mod.state, "upsert_lot_cache_success", lambda **kwargs: None)
    monkeypatch.setattr(
        scheduler_mod.state,
        "mark_lot_cache_error",
        lambda **kwargs: errors.append(kwargs),
    )
    monkeypatch.setattr(scheduler_mod.state, "was_ready_notified_for_profile", lambda _pid: False)
    monkeypatch.setattr(scheduler_mod.state, "mark_ready_notified_for_profile", lambda _pid: None)
    monkeypatch.setattr(
        scheduler_mod.state,
        "record_check_for_profile",
        lambda _profile_id, result: records.append(result.current_lot),
    )
    monkeypatch.setattr(scheduler_mod, "send_ready_notification", AsyncMock())

    scheduler = scheduler_mod.build_scheduler(_cfg(), browser=None, bot=SimpleNamespace())
    run_check = scheduler.get_job("periodic_check").func
    await run_check()

    assert records == [240]
    assert len(errors) == 1
    assert errors[0]["backoff_seconds"] == 240
