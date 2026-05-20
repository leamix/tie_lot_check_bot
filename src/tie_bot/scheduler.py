import asyncio
import logging
import time
from collections import defaultdict

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from .checker import CheckResult, LotRemoteStatus, build_result_from_remote_status, fetch_remote_lot_status_with_retry
from .config import Settings
from .notifier import send_ready_notification
from . import state

logger = logging.getLogger(__name__)


def build_scheduler(cfg: Settings, browser, bot) -> AsyncIOScheduler:
    scheduler = AsyncIOScheduler()

    def _remote_status_from_cache(entry: state.LotCacheEntry) -> LotRemoteStatus:
        return LotRemoteStatus(
            current_lot=entry.current_lot,
            status_text=entry.status_text,
            raw_header=entry.raw_header,
            current_year=entry.year,
        )

    def _next_backoff_seconds(current_error_count: int) -> int:
        multiplier = 2 ** max(current_error_count, 0)
        return min(cfg.source_backoff_max_seconds, cfg.source_backoff_base_seconds * multiplier)

    async def run_check():
        started_at = time.monotonic()
        logger.info("Periodic check starting")
        profiles = state.list_active_profiles()
        if not profiles:
            logger.info("No active profiles to check")
            return

        grouped_profiles: dict[tuple[str, str, int], list[state.SearchProfile]] = defaultdict(list)
        for profile in profiles:
            key = (profile.province_value, profile.office_value, profile.year)
            grouped_profiles[key].append(profile)

        semaphore = asyncio.Semaphore(max(1, int(cfg.lot_fetch_concurrency)))
        stats = {
            "group_count": len(grouped_profiles),
            "cache_hits": 0,
            "cache_misses": 0,
            "remote_calls": 0,
            "remote_errors": 0,
            "cache_fallbacks": 0,
        }

        async def process_group(lot_key: tuple[str, str, int], group_items: list[state.SearchProfile]) -> None:
            province_value, office_value, year = lot_key
            now = time.time()
            cache_entry = state.get_lot_cache_entry(province_value, office_value, year)
            remote_status: LotRemoteStatus | None = None
            source = "remote"

            if cache_entry:
                cached_remote_status = _remote_status_from_cache(cache_entry)
                cache_results = [
                    build_result_from_remote_status(
                        cached_remote_status,
                        profile.lot_number,
                        lot_year=profile.year,
                    )
                    for profile in group_items
                ]
                all_lots_ready_from_cache = all(result.is_ready for result in cache_results)
                cache_is_fresh = (now - cache_entry.fetched_at) <= cfg.lot_cache_ttl_seconds

                if all_lots_ready_from_cache:
                    stats["cache_hits"] += 1
                    source = "cache_ready"
                    remote_status = cached_remote_status
                elif cache_is_fresh:
                    stats["cache_hits"] += 1
                    source = "cache_fresh"
                    remote_status = cached_remote_status

            if remote_status is None:
                stats["cache_misses"] += 1
                async with semaphore:
                    try:
                        remote_status = await fetch_remote_lot_status_with_retry(
                            province=province_value,
                            office=office_value,
                            year=year,
                            attempts=cfg.source_retry_attempts,
                            base_delay_seconds=cfg.source_retry_base_seconds,
                            max_delay_seconds=cfg.source_retry_max_seconds,
                        )
                        stats["remote_calls"] += 1
                        state.upsert_lot_cache_success(
                            province_value=province_value,
                            office_value=office_value,
                            year=year,
                            current_lot=remote_status.current_lot,
                            raw_header=remote_status.raw_header,
                            status_text=remote_status.status_text,
                        )
                    except Exception as exc:
                        stats["remote_errors"] += 1
                        backoff_seconds = _next_backoff_seconds(cache_entry.error_count if cache_entry else 0)
                        state.mark_lot_cache_error(
                            province_value=province_value,
                            office_value=office_value,
                            year=year,
                            error_message=str(exc),
                            backoff_seconds=backoff_seconds,
                        )
                        if cache_entry and (cache_entry.current_lot > 0 or cache_entry.raw_header or cache_entry.status_text):
                            stats["cache_fallbacks"] += 1
                            source = "cache_fallback"
                            remote_status = _remote_status_from_cache(cache_entry)
                        else:
                            for profile in group_items:
                                state.record_check_for_profile(profile.id, CheckResult.error_result(str(exc)))
                            return

            assert remote_status is not None
            for profile in group_items:
                try:
                    result = build_result_from_remote_status(
                        remote_status,
                        profile.lot_number,
                        lot_year=profile.year,
                    )
                    state.record_check_for_profile(profile.id, result)
                    logger.info(
                        "Periodic check profile=%s source=%s ready=%s your=%s current=%s",
                        profile.id,
                        source,
                        result.is_ready,
                        result.your_lot,
                        result.current_lot,
                    )

                    if result.is_ready and not state.was_ready_notified_for_profile(profile.id):
                        logger.info("TIE is ready for profile %s. Sending notification.", profile.id)
                        await send_ready_notification(bot, profile.chat_id, profile.office_label, result)
                        state.mark_ready_notified_for_profile(profile.id)
                except Exception:
                    logger.exception("Periodic check crashed for profile %s", profile.id)

        await asyncio.gather(
            *(process_group(key, group_items) for key, group_items in grouped_profiles.items())
        )

        elapsed = time.monotonic() - started_at
        total_cache_checks = stats["cache_hits"] + stats["cache_misses"]
        cache_hit_ratio = (stats["cache_hits"] / total_cache_checks) if total_cache_checks else 0.0
        logger.info(
            "Periodic check complete: profiles=%s groups=%s elapsed=%.2fs remote_calls=%s "
            "cache_hits=%s cache_misses=%s cache_hit_ratio=%.2f remote_errors=%s "
            "cache_fallbacks=%s",
            len(profiles),
            stats["group_count"],
            elapsed,
            stats["remote_calls"],
            stats["cache_hits"],
            stats["cache_misses"],
            cache_hit_ratio,
            stats["remote_errors"],
            stats["cache_fallbacks"],
        )

    scheduler.add_job(
        run_check,
        "interval",
        minutes=cfg.check_interval_minutes,
        id="periodic_check",
        max_instances=1,
    )
    return scheduler
