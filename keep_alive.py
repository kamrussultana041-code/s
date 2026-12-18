import os
import time
from aiohttp import web

START_TIME = time.time()


def get_uptime_text() -> str:
    elapsed = int(time.time() - START_TIME)
    days, rem = divmod(elapsed, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, seconds = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours}h {minutes}m {seconds}s"
    return f"{hours}h {minutes}m {seconds}s"


async def handle_ping(request: web.Request) -> web.Response:
    return web.Response(
        text=f"Fort Redfield Moderation Bot is ONLINE | Uptime: {get_uptime_text()}",
        status=200,
    )


async def start_keep_alive() -> web.AppRunner:
    app = web.Application()
    # allow_head=True ensures UptimeRobot HEAD pings return 200 OK
    app.router.add_get("/", handle_ping, allow_head=True)
    app.router.add_get("/health", handle_ping, allow_head=True)

    runner = web.AppRunner(app)
    await runner.setup()

    # Render injects its required port through the PORT environment variable
    port = int(os.environ.get("PORT", 8080))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    print(f"[KeepAlive] Listening on 0.0.0.0:{port}")
    return runner
