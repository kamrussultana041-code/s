import os
import time
from aiohttp import web

START_TIME = time.time()
BOT_READY = False


def set_bot_ready(status: bool) -> None:
    global BOT_READY
    BOT_READY = status


def get_uptime_text() -> str:
    elapsed = int(time.time() - START_TIME)
    days, rem = divmod(elapsed, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, seconds = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours or parts:
        parts.append(f"{hours}h")
    if minutes or parts:
        parts.append(f"{minutes}m")
    parts.append(f"{seconds}s")
    return " ".join(parts)


async def handle_root(request: web.Request) -> web.Response:
    state = "ONLINE" if BOT_READY else "CONNECTING"
    return web.Response(
        text=f"Fort Redfield Moderation Bot is {state} | Uptime: {get_uptime_text()}",
        status=200,
    )


async def handle_health(request: web.Request) -> web.Response:
    return web.json_response(
        {
            "status": "ok",
            "discord_connected": BOT_READY,
            "uptime": get_uptime_text(),
        },
        status=200,
    )


async def start_keep_alive() -> web.AppRunner:
    app = web.Application()
    app.router.add_get("/", handle_root)
    app.router.add_get("/health", handle_health)

    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", 10000))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    print(f"[KeepAlive] Web server listening on 0.0.0.0:{port}")
    return runner
