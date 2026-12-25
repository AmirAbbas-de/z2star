"""نقطه ورود برنامه: پنل وب + بات تلگرام در یک پروسه."""
import asyncio
import logging

import uvicorn

from app.config import settings
from app.database import init_db
from app.services.scheduler import setup_scheduler

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s | %(message)s",
)
log = logging.getLogger("main")


async def main() -> None:
    await init_db()
    scheduler = setup_scheduler()
    scheduler.start()

    from app.web import create_app

    app = create_app()
    config = uvicorn.Config(app, host="0.0.0.0", port=settings.port, log_level="info")
    server = uvicorn.Server(config)

    tasks = [asyncio.create_task(server.serve())]

    if settings.bot_token and not settings.web_only:
        from app.bot.runner import run_bot

        tasks.append(asyncio.create_task(run_bot()))
        log.info("starting web panel on :%s and telegram bot", settings.port)
    else:
        log.warning("BOT_TOKEN is empty or WEB_ONLY=1 -> web panel only, on :%s", settings.port)

    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for task in done:
        exc = task.exception()
        if exc:
            log.error("task crashed: %r", exc)
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
