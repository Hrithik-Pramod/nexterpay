"""Bot entrypoint.

Long polling by design. It needs no public domain, no TLS certificate and no
inbound firewall rules, and at NexterPay's volumes the latency difference is
irrelevant.

One consequence, and it is not optional: exactly one instance may run. Two
processes polling the same token both receive every update, which would
duplicate every relayed message. If a second instance is ever needed, that is
the point at which this moves to webhooks behind a load balancer, and the
rate limiter in `app.services.throttle` moves to Redis.
"""

from __future__ import annotations

import asyncio
import logging
import socket
from urllib.parse import urlparse

from aiogram import Bot, Dispatcher, Router
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import Message

from app.bot import commands as cmd
from app.bot import deps
from app.bot.handlers import admin, bridge, broadcast, capture, client, outbound, staff
from app.bot.handlers import fx as fx_handlers
from app.bot.help import build as build_help
from app.bot.registry import resolve_chat, resolve_staff
from app.bot.roles import reference as role_reference
from app.bot.routing import build_strategy
from app.config import get_settings
from app.db.base import init_engine, session_scope
from app.domain.enums import ChatKind, StaffRole
from app.services import archive, heartbeat, tron, wallet_watch
from app.services.gateway import AiogramGateway
from app.services.throttle import ThrottledGateway

logger = logging.getLogger(__name__)


# How often closed work is swept into the archive.
#
# Fifteen minutes against a twenty-four hour delay. The exact minute a ticket
# moves does not matter to anybody, and a frequent sweep is cheap: it is one
# indexed query that almost always returns nothing.
SWEEP_INTERVAL_SECONDS = 15 * 60


async def _archive_sweeper(gateway) -> None:
    """Move closed work into the archive, on a timer.

    The first thing this platform does without somebody having sent a message,
    which is the whole reason it is wrapped this carefully. Housekeeping must
    never be why the bot stops answering people.

    So: every pass is inside its own try, a failure is logged and the loop
    carries on, and a ticket that failed is picked up again next time because
    `archived_at` is only written once the copy exists. The worst outcome of a
    bad pass is that nothing moved.

    Sleeps before its first pass. A restart is the worst possible moment to
    begin forwarding several hundred messages, and a job measured in hours
    loses nothing by waiting fifteen minutes.
    """
    while True:
        await asyncio.sleep(SWEEP_INTERVAL_SECONDS)

        # One job now. The scheduled rate check used to run here too.
        #
        # NexterPay deferred it to Phase 2 on 20 September - "remove for now,
        # as phase 2 item" - alongside the supplier and currency catalogue it
        # really belongs with. Asking every supplier the same question at nine
        # is only half the feature; the other half is knowing which currency
        # each of them deals in, and that catalogue does not exist yet.
        #
        # `app/services/ratecheck.py` is left in place and still tested. It is
        # simply not wired to anything: re-enabling is restoring the call, not
        # rebuilding the feature. `/npratecheck` is unaffected - it has its own
        # implementation in the FX handlers and never used this one.
        try:
            async with session_scope() as session:
                moved = await archive.sweep(session, gateway)
            if moved:
                logger.info("Archived %d closed request(s)", moved)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Archive sweep failed; it will run again")


# How often the watched wallet is checked for incoming USDT.
#
# Five minutes. A settlement is not urgent to the minute - the desk's own SLA
# is five days - but this is the one place the platform can tell somebody
# their money has arrived before a client does, and that is worth a cheap
# query. It is one HTTP GET against one address, and it does nothing at all
# until somebody has set a wallet with /npwallet.
WALLET_POLL_SECONDS = 5 * 60


async def _wallet_watcher(gateway) -> None:
    """Tell the Finance desk when money lands, on a timer.

    Wrapped exactly as the archive sweeper is, and for the same reason:
    housekeeping must never be why the bot stops answering people. Every pass
    is inside its own try, a failure is logged, and the loop carries on.

    A failed pass costs nothing, because the high-water mark only moves when
    payments were actually read and announced. The worst outcome is that a
    payment is announced a few minutes later than it might have been.
    """
    client = tron.TronGridClient()

    while True:
        await asyncio.sleep(WALLET_POLL_SECONDS)
        try:
            async with session_scope() as session:
                announced = await wallet_watch.poll(session, gateway, client)
            if announced:
                logger.info("Announced %d incoming payment(s)", announced)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Wallet poll failed; it will run again")


# What each role adds to the one below it. Written as what a person gains,
# not as a permission name, because this is read by someone who has just been
# refused something and wants to know why.
_ROLE_GRANTS = {
    StaffRole.OPERATOR:
        "claim, reply, note, set status and priority, file under a supplier, "
        "link requests, close",
    StaffRole.SENIOR_OPERATOR: "everything an Operator can, plus reassign and escalate",
    StaffRole.MANAGER:
        "everything a Senior Operator can, plus reopen a closed request and broadcast",
    # Two different things, and running them together is what made this
    # confusing in the group. Administration - registering a group, adding a
    # person - is not tied to a desk at all. Seniority is, and being an
    # administrator on Support does not make you a manager on Finance. The
    # bot refuses on exactly that basis, so the wording has to match, or
    # somebody reads "not limited to one department" and concludes the
    # refusal is a fault.
    StaffRole.ADMINISTRATOR:
        "everything a Manager can on this desk, plus registering groups and "
        "managing staff — and those two work in any group, not just this one",
}


def whoami_text(person) -> str:
    """What `/npwhoami` replies.

    Pulled out of the handler and given a test because of what the last line
    means. After the migration that split a person's single department into a
    set of desks, this command is how anyone checks their own record survived
    - and "registered, but not on any department" is the sentence that says it
    did not. A message that only appears when something has gone wrong is
    exactly the one that is never exercised until the day it matters.

    It also spells out what each role permits. Somebody runs this because
    something was refused and they want to know whether that was their role,
    their department, or a fault - and a role name on its own answers none of
    those.
    """
    desks = [
        f"{m.department.label} — {m.role.value.replace('_', ' ')}\n"
        f"    {_ROLE_GRANTS[m.role]}"
        for m in person.desks
    ]
    if not desks:
        return f"{person.display_name} — registered, but not on any department."
    return (
        f"{person.display_name}\n"
        + "\n".join(desks)
        + "\n\nSeniority is held per department, so it does not carry across."
    )


def whoami_response(chat, person) -> str:
    """What `/npwhoami` replies, given where it was sent and by whom.

    Separated from the handler so it can be tested by calling it. The first
    attempt at this guard was tested by reading the handler's source for the
    right words, and that test passed against a version with the condition
    disabled - the words were all still there. A test that inspects code
    rather than running it will accept anything that looks right.

    `chat is None` - an unregistered group - is treated as unsafe. We have no
    idea who is in it.
    """
    if chat is None or chat.kind is not ChatKind.OPERATIONS:
        return (
            "Not in here - this group may have people from outside NexterPay "
            "in it, and the answer names departments and seniority.\n\n"
            f"Send /{cmd.WHOAMI} in an Operations Group, or /{cmd.HELP} here "
            f"for what you can do in this group."
        )
    if person is None:
        return "You are not registered as NexterPay staff."
    return whoami_text(person)


def build_storage():
    """Keep half-finished requests alive across a restart.

    A client taps "Raise Request", gets distracted, and answers ten minutes
    later - by which time we may have redeployed. With in-memory state that
    reply lands with no state attached and is silently dropped: the client
    sees nothing, and the log shows nothing, because as far as the bot is
    concerned no request was ever started. Redis is already running for the
    rate limiter, so this costs nothing.

    Falls back to memory rather than refusing to start; a bot with forgetful
    state is worth more than a bot that is down.
    """
    settings = get_settings()

    # Probe the socket first. RedisStorage.from_url() only builds a client -
    # it does not connect, so wrapping it in try/except catches nothing. The
    # first connection attempt happens inside aiogram's FSM middleware, which
    # runs on EVERY update before any handler. An unreachable Redis therefore
    # does not degrade the bot, it stops it dead: polling continues, the logs
    # fill with ConnectionError, and not one message is answered.
    if not _reachable(settings.redis_url):
        logger.warning(
            "Redis at %s is unreachable - using in-memory FSM state. "
            "Half-finished requests will not survive a restart.",
            settings.redis_url,
        )
        return MemoryStorage()

    from aiogram.fsm.storage.redis import RedisStorage

    logger.info("FSM state in Redis (%s)", settings.redis_url)
    return RedisStorage.from_url(settings.redis_url)


def _reachable(url: str, timeout: float = 3.0) -> bool:
    parsed = urlparse(url)
    try:
        with socket.create_connection(
            (parsed.hostname or "localhost", parsed.port or 6379), timeout=timeout
        ):
            return True
    except OSError:
        return False


# Every name the bot answers to, lowercased, for the escape rule below.
# Derived from commands.ALL rather than listed again, so a command added next
# year escapes a flow without anybody remembering this file exists.
KNOWN_COMMANDS = frozenset(name.lower() for name in cmd.ALL)


async def a_command_always_wins(handler, event, data):
    """A slash command abandons whatever flow is open and runs.

    Found live on 25 October. Half way through `/npsettle`, which waits for a
    pasted block, typing `/npbook` produced:

        No settlement lines found. Each line should read like
        "CI 50250000/583" - country, amount, and the rate it was converted at.

    The command had been swallowed as settlement data, and the desk was left
    inside the flow with nothing saying so. `/npfx` typed in the same state
    worked perfectly - because its handler happens to sit above the state
    handler in fx.py, and `/npbook`'s sits below it.

    So the behaviour was not so much wrong as arbitrary: whether a command
    escaped an open flow depended on where somebody had put its function in a
    file. Nobody can learn that rule, and it fails mid-task on a desk that is
    busy.

    An outer middleware because this is one rule about every message. The
    alternative - the same guard pasted into each of the twenty-odd state
    handlers - is the exact shape this project has been bitten by again and
    again: correct in the ones somebody remembered.

    Both of the last two statements are load-bearing, which is not obvious.
    `StateFilter` does not read the storage; it reads `raw_state`, which
    aiogram's own FSM middleware snapshotted into `data` at update level
    before this one ran. Clearing the context alone leaves that snapshot
    stale, the filter still matches, and `/npbook` is still eaten - a fix
    that passes a unit test holding a real FSMContext and does nothing
    whatsoever against a live dispatcher. Caught by reading aiogram 3.30's
    filters/state.py instead of trusting the obvious, and the reason the test
    for this drives a Dispatcher rather than calling the function.

    Nothing is said about the abandonment. The command the person typed
    answers them, which is proof enough the flow is over; a line of apology
    before every deliberate change of mind is the chatter the quiet rules of
    7 October removed.
    """
    text = (getattr(event, "text", "") or "").strip()
    if text.startswith("/") and data.get("raw_state") is not None:
        word = text.split(maxsplit=1)[0][1:].split("@")[0].lower()
        if word in KNOWN_COMMANDS:
            state = data.get("state")
            if state is not None:
                await state.clear()
            data["raw_state"] = None
    return await handler(event, data)


def build_dispatcher() -> Dispatcher:
    dp = Dispatcher(storage=build_storage())
    dp.message.outer_middleware(a_command_always_wins)

    @dp.message(cmd.any_case(cmd.START, cmd.START_ALIAS))
    async def cmd_start(message: Message) -> None:
        async with session_scope() as session:
            chat = await resolve_chat(session, message.chat.id)
        if chat is None:
            await message.reply(
                "NexterPay Operations Bot is online, but this group is not "
                "registered. An administrator must register it first."
            )
            return
        await message.reply(
            f"NexterPay Operations Bot is online.\n"
            f"Group: {chat.kind.value} / {chat.department.value}"
        )

    @dp.message(cmd.any_case(cmd.HELP))
    async def cmd_help(message: Message) -> None:
        """What you can do, from where you are standing.

        Registered on the dispatcher rather than in a router, so it answers
        in a client group, an Operations Group and an unregistered one alike -
        the three places somebody is most likely to be lost.
        """
        async with session_scope() as session:
            chat = await resolve_chat(session, message.chat.id)
            role, is_administrator = None, False
            if message.from_user is not None:
                person = await resolve_staff(session, message.from_user.id)
                if person is not None:
                    is_administrator = person.is_administrator
                    if chat is not None:
                        role = person.role_in(chat.department)
            text = build_help(chat, role, is_administrator=is_administrator)

        await message.reply(text)

    @dp.message(cmd.any_case(cmd.ROLE))
    async def cmd_role(message: Message) -> None:
        """The permission ladder, for reference in the group.

        Operations Groups only, on the same reasoning as /npwhoami: it is a
        description of how NexterPay is organised internally, and a
        counterparty has no business reading it in their own room.
        """
        async with session_scope() as session:
            chat = await resolve_chat(session, message.chat.id)
            if chat is None or chat.kind is not ChatKind.OPERATIONS:
                await message.reply(
                    "Not in here - that one describes how NexterPay is "
                    "organised.\n\n"
                    f"Send /{cmd.ROLE} in an Operations Group, or /{cmd.HELP} "
                    f"here for what you can do in this group."
                )
                return
            person = (
                await resolve_staff(session, message.from_user.id)
                if message.from_user else None
            )
            text = role_reference(person, chat.department)

        await message.reply(text)

    @dp.message(cmd.any_case(cmd.WHOAMI))
    async def cmd_whoami(message: Message) -> None:
        """Your desks and your seniority - but not in front of a counterparty.

        This answered anywhere, including inside a client or supplier group,
        and NexterPay found it: on 4 September a member of staff ran it in the
        Pexi supplier group and the bot published his departments and his role
        on each into a room the supplier is sitting in.

        Nothing here is a secret, exactly. It is still internal structure -
        who covers which desk, and who outranks whom - and a supplier reading
        it learns something about how NexterPay is organised that nobody chose
        to tell them. The command is for the person, not the room, so outside
        an Operations Group it says where to go instead.
        """
        if message.from_user is None:
            return
        async with session_scope() as session:
            chat = await resolve_chat(session, message.chat.id)
            person = await resolve_staff(session, message.from_user.id)

        await message.reply(whoami_response(chat, person))

    # Order matters. Admin commands first, then staff (Operations Groups),
    # then client. The client router ends in a catch-all, so it goes last.
    dp.include_router(admin.router)
    # Before staff: composing a broadcast is answered as a reply, which in a
    # forum carries a thread id and would otherwise be eaten by the staff
    # topic catch-all - the same trap that hid the client-reply bug.
    dp.include_router(broadcast.router)
    dp.include_router(outbound.router)
    # Before staff, for the same reason as broadcast: the FX figures are
    # captured as replies, which in a forum carry a thread id and would
    # otherwise be swallowed by the staff topic catch-all. And before client,
    # because the Confirm buttons are tapped in a counterparty's own group -
    # the client router's catch-all must not see them first.
    # Before staff, like broadcast and outbound and for the same reason: the
    # command is sent inside a topic, and the staff topic catch-all would eat
    # it first.
    dp.include_router(bridge.router)
    dp.include_router(fx_handlers.router)
    dp.include_router(staff.router)
    # Before the client router so it sees a counterparty's message first,
    # and after everything that owns a command. It reads, tells the desk, and
    # raises SkipHandler on every path - so what follows runs exactly as it
    # did before it existed.
    dp.include_router(capture.router)
    dp.include_router(client.router)

    # Included last, so it only sees what every other handler declined.
    #
    # During UAT the hardest report to act on is "it did nothing". This turns
    # that into evidence: if a line appears here, Telegram delivered the
    # message and we chose to ignore it. If no line appears, Telegram never
    # delivered it at all - almost always privacy mode. Two very different
    # bugs that look identical from the group.
    trace = Router(name="trace")

    @trace.message()
    async def _unhandled(message: Message) -> None:
        # Deliberately does not log what the message said.
        #
        # This was invaluable while the bot could only see replies to itself.
        # Once it is an administrator in client groups it sees everything, and
        # logging content would put fragments of clients' private conversation
        # into the server logs - which NexterPay have not agreed to and neither
        # of us intended.
        #
        # A leading command is kept, because commands are not private and are
        # the thing worth diagnosing. Everything else is reduced to a length.
        body = (message.text or message.caption or "")
        command = body.split()[0] if body.startswith("/") else None
        logger.info(
            "unhandled message chat=%s (%s) user=%s thread=%s reply=%s command=%s chars=%d",
            message.chat.id,
            message.chat.type,
            message.from_user.id if message.from_user else None,
            message.message_thread_id,
            bool(message.reply_to_message),
            command,
            len(body),
        )

    dp.include_router(trace)
    return dp


async def main() -> None:
    settings = get_settings()
    logging.basicConfig(
        level=settings.log_level,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )

    if not settings.bot_token:
        raise SystemExit("BOT_TOKEN is not set - copy .env.example to .env and fill it in")

    init_engine(settings.database_url, echo=settings.debug_sql)

    strategy = build_strategy(settings.reply_routing_strategy)
    logger.info("Reply routing strategy: %s", strategy.name)

    bot = Bot(token=settings.bot_token)
    deps.set_gateway(ThrottledGateway(AiogramGateway(bot)))

    me = await bot.get_me()
    logger.info("Starting as @%s", me.username)

    dp = build_dispatcher()

    # Started alongside polling rather than inside it. aiogram has startup
    # hooks, but a task owned here is a task that can be cancelled here - and
    # on shutdown a half-finished archive should stop where it is rather than
    # be killed mid-forward.
    sweeper = asyncio.create_task(_archive_sweeper(deps.gateway()))
    watcher = asyncio.create_task(_wallet_watcher(deps.gateway()))

    # The only one of the three whose absence is itself a signal. If this task
    # dies, the heartbeat file goes stale and scripts/healthcheck.sh says so -
    # which is the correct outcome, because a bot that cannot prove it is
    # working should not be assumed to be working.
    pulse = asyncio.create_task(heartbeat.run(bot, session_scope))

    try:
        await dp.start_polling(bot)
    finally:
        sweeper.cancel()
        watcher.cancel()
        pulse.cancel()


if __name__ == "__main__":
    asyncio.run(main())
