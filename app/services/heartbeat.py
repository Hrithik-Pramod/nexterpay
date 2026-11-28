"""Proof that the bot is working, written somewhere it can be read if it is not.

The gap this closes: if the bot stops at three in the morning, nothing says
so. Polling simply ceases. Clients send messages into their groups and get
silence, which is indistinguishable from a quiet night, and the first anybody
knows is a client asking why nobody answered. Every other failure in this
product has been made to speak; this one could not be, because the thing that
would have spoken is the thing that stopped.

So the check has to live outside the process it is checking, and it needs
something from inside to look at. That is this file: a timestamp the bot
rewrites on a timer, in a file bind-mounted to the host, where
`scripts/healthcheck.sh` - running from the host's cron, in no container -
reads its age.

**What a fresh timestamp actually proves**, which is the part worth being
exact about, because a health check that silently covers less than it claims
is worse than none:

  * the process is alive,
  * its event loop is turning - a deadlocked loop stops writing,
  * Telegram answers us and the token is still valid, because each beat makes
    a real `getMe` call,
  * the database is reachable and answering, because each beat runs a query.

What it does not prove is that `start_polling` is still consuming updates. A
loop that is turning but no longer polling would keep this file fresh. That
is not reachable through any failure seen so far - aiogram's polling loop
raising would end the process, which this catches as the file going stale -
but it is the honest edge, and it is written down rather than implied.

The beat deliberately does the work *before* writing. A version that wrote
first and checked afterwards would report health during a database outage,
which is the whole failure it exists to find.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

# Where the bot writes it, inside the container. Bind-mounted to ./var on the
# host by docker-compose, which is how the host's cron can see it at all.
HEARTBEAT_PATH = Path(os.environ.get("HEARTBEAT_PATH", "/app/var/heartbeat"))

# Once a minute. The cost is one getMe and one `select 1`; the benefit is that
# the staleness threshold in the watcher can be tight enough to be useful
# without being so tight that an ordinary hiccup pages somebody.
INTERVAL_SECONDS = 60


def write(path: Path, when: datetime) -> None:
    """Record that everything was working at `when`.

    Written to a temporary name and renamed, because `os.replace` is atomic:
    a reader can see the old file or the new one and never a half-written one.
    The cost is nothing and the alternative is a watcher that occasionally
    reads an empty file and has to decide what that means.

    The content is for a human reading `cat var/heartbeat` and wondering what
    this is. Only the modification time is ever used by anything.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".writing")
    temporary.write_text(
        f"{when.isoformat()}\n"
        f"\n"
        f"Written by the bot once a minute, after proving Telegram and the\n"
        f"database both answer. scripts/healthcheck.sh reads how old it is.\n"
    )
    os.replace(temporary, path)


async def beat(
    *,
    ping_telegram: Callable[[], Awaitable[object]],
    ping_database: Callable[[], Awaitable[object]],
    path: Path = HEARTBEAT_PATH,
    now: Callable[[], datetime] | None = None,
) -> None:
    """One beat: prove it, then say so.

    The two pings are passed in rather than imported so this can be tested by
    running it, including the case that matters - a ping that raises must
    leave the file alone. Testing this by reading the source for the right
    order would accept any arrangement that looked right, which is a mistake
    this project has already made twice in guards.
    """
    await ping_telegram()
    await ping_database()
    write(path, (now or _utcnow)())


def _utcnow() -> datetime:
    return datetime.now(UTC)


async def run(bot, session_scope, *, path: Path = HEARTBEAT_PATH) -> None:
    """The timer. Wrapped like the other background tasks in `main`.

    A failed beat is logged and the loop carries on, for the same reason the
    archive sweeper does it: housekeeping must never be why the bot stops
    answering people. The consequence of carrying on is exactly the intended
    one - the file goes stale, and the watcher outside says so.

    Beats once immediately rather than sleeping first, unlike the archive
    sweeper. A restart is precisely when somebody wants to know the bot came
    back, and a minute of apparent silence after every deploy would train
    whoever is watching to ignore the alert.
    """
    from sqlalchemy import text as sql_text

    async def ping_database() -> None:
        async with session_scope() as session:
            await session.execute(sql_text("select 1"))

    while True:
        try:
            await beat(
                ping_telegram=bot.get_me,
                ping_database=ping_database,
                path=path,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            # Deliberately not `logger.exception` every minute: a database
            # outage would write a stack trace sixty times an hour into the
            # log somebody is trying to read. The first line says what
            # happened; the watcher is what makes it heard.
            logger.warning("Heartbeat failed - the health check will notice", exc_info=True)

        await asyncio.sleep(INTERVAL_SECONDS)


__all__ = ["HEARTBEAT_PATH", "INTERVAL_SECONDS", "beat", "run", "write"]
