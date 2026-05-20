import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import tie_bot.checker as checker


@pytest.mark.asyncio
async def test_fetch_remote_lot_status_with_retry_succeeds_after_retries(monkeypatch):
    calls = {"count": 0}
    sleeps: list[float] = []

    async def fake_fetch_remote_lot_status(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] < 3:
            raise RuntimeError("temporary failure")
        return checker.LotRemoteStatus(current_lot=250, status_text="not ready", raw_header="header")

    async def fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(checker, "fetch_remote_lot_status", fake_fetch_remote_lot_status)
    monkeypatch.setattr(checker.asyncio, "sleep", fake_sleep)

    result = await checker.fetch_remote_lot_status_with_retry(
        province="Barcelona",
        office="office-a",
        year=2026,
        attempts=3,
        base_delay_seconds=1.0,
        max_delay_seconds=2.0,
        jitter_seconds=0.0,
    )

    assert result.current_lot == 250
    assert calls["count"] == 3
    assert sleeps == [1.0, 2.0]


@pytest.mark.asyncio
async def test_fetch_remote_lot_status_with_retry_raises_after_all_attempts(monkeypatch):
    async def always_fail(*args, **kwargs):
        raise RuntimeError("still failing")

    async def fake_sleep(_delay):
        return None

    monkeypatch.setattr(checker, "fetch_remote_lot_status", always_fail)
    monkeypatch.setattr(checker.asyncio, "sleep", fake_sleep)

    with pytest.raises(RuntimeError, match="still failing"):
        await checker.fetch_remote_lot_status_with_retry(
            province="Barcelona",
            office="office-a",
            year=2026,
            attempts=2,
            base_delay_seconds=0.5,
            max_delay_seconds=1.0,
            jitter_seconds=0.0,
        )
