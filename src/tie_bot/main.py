import asyncio
import logging
import signal
import sys

from .checker import fetch_all_lote_options
from .config import load_config
from .bot import build_application
from .logging_utils import install_telegram_httpx_log_filter
from .scheduler import build_scheduler
from . import state


async def main():
    cfg = load_config()
    logging.basicConfig(
        level=cfg.log_level.upper(),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    install_telegram_httpx_log_filter()
    logger = logging.getLogger(__name__)
    logger.info("Starting TIE Check Bot (multi-user, interval=%sm)", cfg.check_interval_minutes)

    state.init_db()

    browser = None
    app = build_application(cfg, browser, None)
    scheduler_real = build_scheduler(cfg, browser, app.bot)
    await app.initialize()

    scheduler_real.start()
    logger.info("Scheduler started, next check in %s min", cfg.check_interval_minutes)

    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()

    def _shutdown(sig):
        logger.info("Received signal %s, shutting down", sig)
        stop_event.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, _shutdown, sig)

    await app.start()
    await app.updater.start_polling(drop_pending_updates=True)
    logger.info("Bot polling started")

    await stop_event.wait()

    logger.info("Stopping...")
    scheduler_real.shutdown(wait=False)
    await app.updater.stop()
    await app.stop()
    await app.shutdown()
    logger.info("Shutdown complete")


def _option_to_dict(option) -> dict:
    return {"value": option.value, "label": option.label}


async def warm_cache() -> None:
    cfg = load_config()
    logging.basicConfig(
        level=cfg.log_level.upper(),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    logger = logging.getLogger(__name__)
    logger.info("Starting cache warmup for provinces/offices")

    state.init_db()
    provinces, office_map = await fetch_all_lote_options()
    state.set_cached_options(
        "province",
        None,
        [_option_to_dict(option) for option in provinces],
    )
    logger.info("Fetched %s provinces", len(provinces))

    office_total = 0
    for province in provinces:
        offices = office_map.get(province.value, [])
        state.set_cached_options(
            "office",
            province.value,
            [_option_to_dict(option) for option in offices],
        )
        office_total += len(offices)
        logger.info("Cached %s offices for %s", len(offices), province.label)

    logger.info(
        "Cache warmup completed: provinces=%s offices=%s failures=%s",
        len(provinces),
        office_total,
        0,
    )


def run():
    if len(sys.argv) > 1 and sys.argv[1] == "warm-cache":
        asyncio.run(warm_cache())
        return
    asyncio.run(main())


if __name__ == "__main__":
    run()
