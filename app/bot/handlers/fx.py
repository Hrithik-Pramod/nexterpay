"""The FX commands, in the Operations Group.

`/npordercl` and `/npordersu` create the two halves of a deal. Two commands
rather than one with a picker, for the reason NexterPay gave on 12 September:
which side you are creating decides which figures you are about to type and
which group they are about to reach, so the intent belongs in the command.

Everything here runs on our side. Neither counterparty types anything - they
receive an order and tap Confirm. The client never learns the supplier's rate
and the supplier never learns the client's name, and both of those facts are
properties of `fx_relay`, not of care taken in this file.

The three decisions that a person can get wrong - is this a number, do the
figures agree, what will each side be shown - are pulled out as functions so
they can be tested. An FSM handler cannot be called from a test, and that gap
is where this project's last three bugs lived.
"""

from __future__ import annotations

import html
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    User,
)
from sqlalchemy import or_, select

from app.bot import commands as cmd
from app.bot.deps import (
    explain,
    gateway,
    prompt_for,
    refusal_reason,
    say,
    staff_context,
    work_item_for_thread,
)
from app.bot.registry import get_setting, set_setting
from app.db.base import session_scope, utcnow
from app.db.models import Chat, Client, FxOrder, Settlement, WorkItem
from app.domain import corridors, fx, settlement, settlement_text
from app.domain.enums import ChatKind, FxOrderStatus, FxSide, WorkItemStatus
from app.domain.work_items import Actor
from app.services import fx_relay, relay, wallet, wallet_watch
from app.services.relay import _e

logger = logging.getLogger(__name__)
router = Router(name="fx")


class FxCompose(StatesGroup):
    awaiting_amount = State()
    awaiting_rate = State()
    awaiting_receives = State()
    awaiting_name = State()


class FxQuote(StatesGroup):
    """Recording what the supplier quoted us, and what we are quoting the client.

    Two rates in one flow rather than two commands, because they are decided
    together: our price is the supplier's plus the margin, and a desk that has
    just been given one is thinking about the other. Splitting them would also
    leave a deal sitting with a supplier rate and no client rate, which is a
    state nobody can act on and everybody would have to explain.
    """

    awaiting_currency = State()
    awaiting_supplier_rate = State()
    awaiting_client_rate = State()


class FxHash(StatesGroup):
    awaiting_hash = State()


class FxReject(StatesGroup):
    awaiting_reason = State()


# --------------------------------------------------------------------------
# The decisions, where a test can reach them
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Figures:
    """What somebody typed, once it is known to be arithmetic."""

    pays: Decimal
    pays_currency: str
    rate: Decimal
    receives: Decimal
    receives_currency: str


def parse_pair(text: str) -> tuple[Decimal, str]:
    """`250000 EUR` - an amount and the currency it is in.

    Both together because an amount without a currency is not an amount. The
    figure is going to a counterparty as a commitment, and "250,000" on its own
    has been wrong at least once in the history of every payments business.
    """
    parts = (text or "").strip().split()
    if len(parts) < 2:
        raise fx.FxError(
            "Give me the amount and the currency, like “250000 EUR”."
        )

    # The currency is the last word; everything before it is the amount.
    #
    # This took `parts[0]` as the amount and `parts[1]` as the currency, which
    # assumes the figure is a single word. NexterPay's figures are not: they
    # group thousands with spaces, as their own settlement blocks do -
    # `= 39 309,469 USDT`. Typed here, `35 000 USDT` split into three, the
    # amount became 35, and the refusal read
    #
    #     “000” does not look like a currency.
    #
    # which names a token the person did not type as a currency and says
    # nothing about the real problem. Meanwhile `/npsettle` accepted the same
    # figure, because `parse_figure` has understood space groups since it was
    # written against their real messages.
    #
    # Reading from the right fixes it without loosening anything: `250000 EUR`
    # still parses, `35 000 USDT` now parses, and `35 000` on its own is still
    # refused for having no currency.
    #
    # Found on 28 November driving the INR corridor end to end, one step after
    # the number parser itself was unified.
    # `isascii()` alongside `isalpha()`, which is not belt and braces.
    # `str.isalpha()` is true of Cyrillic and Greek letters, so `ІNR` - with a
    # Cyrillic І - was accepted here and is indistinguishable from `INR` on
    # screen. The deal then prices, orders and confirms perfectly, the desk
    # approves a preview that looks exactly right, and the mismatch only
    # surfaces at settlement, where `corridors` is keyed on ASCII: the line
    # `IN 3158750/89,50` does not match the deal it belongs to, and the deal
    # sits at Awaiting settlement after the money has moved.
    #
    # It arrives by paste rather than by typing - a counterparty's message
    # copied in carries whatever characters it was written with.
    #
    # Checked here as well as in `fx.parse_currency_code`, because this is the
    # door the order flow actually uses: that function enforces three letters,
    # which is ISO 4217 and therefore not USDT, so the order flow does not and
    # cannot call it. Two checks because there are genuinely two rules, not
    # because one of them is a copy.
    currency = parts[-1].strip().upper()
    if not currency.isascii() or not currency.isalpha() or not 2 <= len(currency) <= 8:
        raise fx.FxError(f"“{parts[-1]}” does not look like a currency.")
    amount = fx.parse_amount(" ".join(parts[:-1]))
    return amount, currency


# Rates carry fees, rounding and spreads that a bare multiplication will not
# reproduce, so the check has to allow some daylight. Two per cent is wide
# enough for real pricing and nowhere near wide enough to hide a typo.
CONSISTENCY_TOLERANCE = Decimal("0.02")


def _agrees(actual: Decimal, expected: Decimal) -> bool:
    if expected == 0:
        return actual == 0
    return abs(actual - expected) / expected <= CONSISTENCY_TOLERANCE


def check_consistent(figures: Figures) -> str | None:
    """Do the three numbers agree with each other, either way round?

    Both orientations are accepted, and that is the whole point of this
    function's shape. A rate is quoted against one of the two currencies, and
    which side of the deal that currency sits on **swaps between the client
    and the supplier**: the client sends 250,000 EUR and receives 291,050 USDT
    at 1.1642, while the supplier sends 290,000 USDT and receives 250,000 EUR
    at 1.16. Multiply what each of them sends by their rate and the client's
    figures agree while the supplier's are out by a third.

    This was live for one evening testing only the client's orientation, so it
    warned on every correct supplier order - found by putting a real deal
    through rather than by any test, because the tests only ever fed it a
    client's figures. A warning that fires every time is worse than no warning
    at all: people learn to click past it, and the one that matters is the
    tenfold typo on the client's side.

    Accepting both is also the honest thing to do while the rate convention is
    still an open question with NexterPay. Committing this check to one
    orientation would be asserting an answer nobody has given yet, and a
    genuine typo misses both readings anyway.

    Returns a warning rather than raising. An operator who knows the deal is
    right must be able to carry on.
    """
    if figures.rate == 0:
        return None

    # The client's shape: what they send, at the rate, is what they receive.
    forward = figures.pays * figures.rate
    # The supplier's: what they receive, at the rate, is what they send.
    reverse = figures.receives * figures.rate

    if _agrees(figures.receives, forward) or _agrees(figures.pays, reverse):
        return None

    # Neither reading works, so this is arithmetic rather than convention.
    # Reported in the forward direction because that is the one somebody
    # typing a client order is holding in their head.
    return (
        f"Check these: {fx.format_money(figures.pays)} at "
        f"{fx.format_money(figures.rate)} comes to about "
        f"{fx.format_money(forward)}, not "
        f"{fx.format_money(figures.receives)}."
    )


def default_account_name(side: FxSide, client: Client, supplier: Client | None) -> str:
    """What goes on the order as the account.

    NexterPay, 12 September: "for Client it is simple its their business name,
    but for supplier, we have coding Nexterpay7 etc". Offered as a default and
    editable, because the supplier code differs per supplier and only the desk
    knows which one.
    """
    if side is FxSide.CLIENT:
        return client.name
    return "Nexterpay"


def confirm_keyboard(order_id: int, side: FxSide) -> InlineKeyboardMarkup:
    """What the counterparty taps.

    One button. A Reject would look symmetrical and be wrong: a counterparty
    who does not accept these figures has something to say about why, and that
    is a conversation rather than a button. Rejection is recorded by the desk,
    from what they actually said.
    """
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="✅ Confirm these figures",
            callback_data=f"fx:confirm:{order_id}:{side.value}",
        )
    ]])


def rate_decision_keyboard(order_id: int) -> InlineKeyboardMarkup:
    """What the client taps on a rate. NexterPay, 16 September.

    Two buttons here where an order has one, and the asymmetry is the point. An
    order is a set of figures we have already agreed in words, so there is
    nothing to say No to that is not a conversation. A rate is an offer, and
    turning an offer down is an ordinary answer that should not require typing.

    No is recorded as the client rejecting our rate — the return path that
    already exists — rather than as anything new.
    """
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="✅ Yes, proceed", callback_data=f"fx:rateyes:{order_id}"
        ),
        InlineKeyboardButton(
            text="✕ No", callback_data=f"fx:rateno:{order_id}"
        ),
    ]])


def receipt_keyboard(order_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="✅ Confirm receipt", callback_data=f"fx:receipt:{order_id}"
        )
    ]])


def preview_text(
    side: FxSide,
    target: str,
    figures: Figures,
    account: str,
    agreed_rate: Decimal | None = None,
) -> str:
    """What the desk sees before anything is sent.

    Shows the same figures the counterparty will see and says who they are
    going to. This screen exists to stop somebody sending a client's numbers to
    a supplier, so it names both.

    `agreed_rate` is the rate already on the deal for this side - what the
    client was quoted, or what the supplier quoted us. The order step asks for
    the rate again, and until 26 October it accepted a different one in
    silence.

    Found driving a deal end to end. FXACME-SPEX-1006 was quoted to the client
    at 600, the client was asked "Rate on XOF is 600. Would you like to
    proceed?" and tapped Yes. `/npordercl` then asked for the rate, 590 was
    typed, and the order read:

        Rate: 590
        They send: 35,000 USDT
        They receive: 20,650,000 XOF

    At the rate they agreed they would have received 21,000,000 - so the
    client was 350,000 XOF short, on an order they had already said yes to,
    and nothing on the screen or in the topic mentioned that the rate had
    moved. A typo in that field is indistinguishable from a decision.

    Warned rather than refused, like the negative-margin warning in
    `rate_preview_text`. There are honest reasons to type a different number -
    the quote was wrong, or the figures were agreed by phone - and the one
    thing the desk must not do is send it without noticing. Changing a rate a
    counterparty has already accepted has its own path, `/npamend`, which
    asks them again; the warning names it, because a desk that wanted the
    rate to move wants that and not this.
    """
    lines = []
    if agreed_rate is not None and agreed_rate != figures.rate:
        lines += [
            f"⚠️ {target} agreed {fx.format_money(agreed_rate)}, and this "
            f"order says {fx.format_money(figures.rate)}.",
            "",
            f"Sending it changes the rate without asking them. If the rate "
            f"really has moved, cancel and use /{cmd.AMEND} to reprice, which "
            f"puts the new rate to them.",
            "",
        ]
    return "\n".join(lines + [
        f"This will be sent to {target} as the {side.value} side:",
        "",
        f"Account: {account}",
        f"Rate: {fx.format_money(figures.rate)}",
        f"They send: {fx.format_money(figures.pays)} {figures.pays_currency}",
        f"They receive: {fx.format_money(figures.receives)} {figures.receives_currency}",
        "",
        "Nothing has been sent yet.",
    ])


def _send_keyboard(
    order_id: int, side: FxSide, target: str | None = None
) -> InlineKeyboardMarkup:
    """The send button, naming who it goes to.

    Filing Structure and Connected Tickets, section 4: "Every outbound message
    names its destination before it is sent. The confirmation reads 'Send to
    Acme Payments' or 'Send to Supplier Pexi', not simply 'Send'."

    This said "Send to the client" until 16 September, which is close and not
    the same thing. The preview above it always named the party; the button did
    not, and the button is the one you press. On a desk running two deals at
    once, "the client" is a description of a role and the name is a fact.

    Falls back to the side where no name is to hand, because a button that says
    less is better than one that says nothing.
    """
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=f"✉ Send to {target or f'the {side.value}'}"[:60],
            callback_data=f"fx:send:{order_id}:{side.value}",
        )],
        [InlineKeyboardButton(text="Cancel", callback_data=f"fx:cancel:{order_id}")],
    ])


# --------------------------------------------------------------------------
# The rate decisions
#
# Steps 3 and 4 of the route, which had no door at all until now. The order
# commands were built first and each of them refuses a deal that has not been
# quoted, so the flow ended one step after it began: the state machine was
# right and there was no way to satisfy it. Pulled out here for the same reason
# as everything else in this section - a test can call a function and cannot
# call an FSM handler.
# --------------------------------------------------------------------------

# Where a rate can still be entered. Not simply "not closed": once a client has
# confirmed figures, the price is fixed, and re-quoting from there would change
# a deal somebody has already agreed to.
QUOTABLE = (
    FxOrderStatus.RATE_REQUESTED,
    FxOrderStatus.RATE_QUOTED,
    FxOrderStatus.RATE_REJECTED,
)

# A margin wider than this is reported to the desk before anything is saved.
# Not refused - NexterPay set the prices, not this bot - but 1.1642 typed as
# 11.642 is a tenfold error that looks exactly like a good day until somebody
# sends it to a client, and a decimal point is the easiest key on the board to
# miss.
MARGIN_WARNING = Decimal("0.10")


def check_margin(supplier_rate: Decimal | None, client_rate: Decimal) -> str | None:
    """Does the pair of rates look like a price, or like a typo?

    Returns a warning, never an exception. `fx.quote_client` already refuses a
    client rate below the supplier's, which is the case that loses money; this
    catches the opposite mistake, which loses a client.
    """
    if supplier_rate is None or supplier_rate <= 0:
        return None
    if client_rate < supplier_rate:
        return (
            f"That is below the supplier's {fx.format_money(supplier_rate)}, so "
            f"the deal would lose money."
        )
    spread = (client_rate - supplier_rate) / supplier_rate
    if spread > MARGIN_WARNING:
        percent = (spread * 100).quantize(Decimal("0.1"))
        return (
            f"That is {percent}% over the supplier's "
            f"{fx.format_money(supplier_rate)}. Check the decimal point."
        )
    return None


def quote_preview(
    reference: str,
    supplier_name: str,
    supplier_rate: Decimal | None,
    client_rate: Decimal,
    currency_code: str | None = None,
) -> str:
    """What the desk reads before the two rates are saved.

    Shows both, and the margin between them, which is the one number on this
    platform that must never leave the Operations Group. It is safe here
    because this message is composed for a staff topic and is never passed to
    `fx_relay` - the three functions that write to a counterparty all compose
    through `fx.view_for`, and none of them can reach this text.
    """
    where = f" ({currency_code} per 1 USDT)" if currency_code else ""
    lines = [f"{reference} — rates, not yet saved{where}", ""]
    if supplier_rate is None:
        # Revising our own price on a deal already quoted. The supplier's rate
        # is on the deal but was not entered in this flow, and showing a figure
        # this screen did not collect would invite somebody to correct it here.
        lines.append(f"We quote the client: {fx.format_money(client_rate)}")
    else:
        lines += [
            f"{supplier_name} quoted us: {fx.format_money(supplier_rate)}",
            f"We quote the client:   {fx.format_money(client_rate)}",
            f"Margin:                {fx.format_money(client_rate - supplier_rate)}",
        ]
    lines += [
        "",
        "Saving this records the rate and moves the deal to Rate Quoted.",
        "Nothing is sent to either party.",
    ]
    return "\n".join(lines)


def rejectable_sides(order: FxOrder) -> list[FxSide]:
    """Which rejection is available on a deal, given where it is.

    Both exist - NexterPay described them as separate return paths on
    12 September - but never at the same moment. A supplier's rate can be
    turned down while we are still shopping for a price; ours can be turned
    down only once the client has been given it. Offering both always would
    mean offering one that the domain will refuse, which is a button that
    exists to produce an error message.
    """
    sides: list[FxSide] = []
    if (
        order.status in (FxOrderStatus.RATE_REQUESTED, FxOrderStatus.RATE_REJECTED)
        and order.supplier_rate is not None
    ):
        sides.append(FxSide.SUPPLIER)
    if order.status in (
        FxOrderStatus.RATE_QUOTED,
        FxOrderStatus.AWAITING_CLIENT_CONFIRMATION,
    ):
        sides.append(FxSide.CLIENT)
    return sides


def reject_prompt(side: FxSide) -> str:
    """Two different questions, because they lead to two different next moves.

    A supplier's price being no good is our judgement and the reason is ours.
    A client turning our price down is their words, and "too high" and "we have
    a better price elsewhere" are not the same conversation afterwards - which
    is why `fx.reject_client_rate` keeps the reason verbatim.
    """
    if side is FxSide.SUPPLIER:
        return (
            "Why is that rate no good? This is recorded against the deal. The "
            "supplier is told only that we cannot work with it — never the "
            "reason, and never the rate we went with instead."
        )
    return (
        "What did the client say? Their own words are worth more than a "
        "summary here — “too high” and “we have a better price elsewhere” "
        "lead to different conversations."
    )


# --------------------------------------------------------------------------
# Picking the deal
# --------------------------------------------------------------------------

async def _open_deals(
    session, *, allowed: tuple[FxOrderStatus, ...] | None = None
) -> list[FxOrder]:
    """Every live deal, or only those a particular step can act on.

    Filtering in the query rather than listing everything and refusing later.
    A picker that offers a deal and then says no is how somebody learns the
    state machine by trial and error in front of a client.
    """
    query = select(FxOrder).where(FxOrder.status != FxOrderStatus.CLOSED)
    if allowed is not None:
        query = query.where(FxOrder.status.in_(allowed))
    result = await session.execute(query.order_by(FxOrder.reference))
    return list(result.scalars().all())


def _deal_keyboard(orders: list[FxOrder], side: FxSide) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(
            text=f"{o.display_reference} · {o.status.label}"[:60],
            callback_data=f"fx:pick:{o.id}:{side.value}",
        )]
        for o in orders
    ]
    rows.append([InlineKeyboardButton(text="Cancel", callback_data="fx:cancel:0")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(cmd.any_case(cmd.ORDER_CLIENT))
async def order_client(message: Message, state: FSMContext) -> None:
    """`/npordercl` - create the client's half of a deal."""
    await _start(message, state, FxSide.CLIENT)


@router.message(cmd.any_case(cmd.ORDER_SUPPLIER))
async def order_supplier(message: Message, state: FSMContext) -> None:
    """`/npordersu` - create the supplier's half."""
    await _start(message, state, FxSide.SUPPLIER)


# Which deals each order step can actually act on.
#
# Taken from the `_require_state` calls in `fx.create_client_order` and
# `fx.create_supplier_order`, so the list the desk is offered and the rule
# that refuses them cannot disagree.
#
# Found live on 25 October. `/npordercl` offered every open deal, including
# one still at Rate requested. The desk then answered four questions, read a
# preview headed "This will be sent to Acme Payments", tapped Send - and only
# then was told the deal was in the wrong state. `_open_deals` has taken an
# `allowed` filter since it was written, with a comment saying exactly why:
# "A picker that offers a deal and then says no is how somebody learns the
# state machine by trial and error in front of a client." The order steps
# were the two that never passed it.
ORDERABLE: dict[FxSide, tuple[FxOrderStatus, ...]] = {
    FxSide.CLIENT: (
        FxOrderStatus.RATE_QUOTED,
        FxOrderStatus.AWAITING_CLIENT_CONFIRMATION,
    ),
    FxSide.SUPPLIER: (FxOrderStatus.AWAITING_SUPPLIER_ACCEPTANCE,),
}


async def _start(message: Message, state: FSMContext, side: FxSide) -> None:
    user = message.from_user
    async with session_scope() as session:
        ctx = await staff_context(session, message.chat.id, user.id if user else None)
        if ctx is None:
            await message.reply(
                await refusal_reason(
                    user.id if user else None, session, message.chat.id
                )
            )
            return
        deals = await _open_deals(session, allowed=ORDERABLE[side])
        markup = _deal_keyboard(deals, side) if deals else None

    if not deals:
        # Now that the list is filtered, "no open FX deals" would often be
        # untrue - there may be plenty, just none at this step. Saying the
        # wrong true-sounding thing is how somebody goes looking for a deal
        # that is sitting in front of them.
        waiting = (
            "quoted and waiting for the client's amount"
            if side is FxSide.CLIENT
            else "confirmed by the client and waiting to go to the supplier"
        )
        await message.reply(
            f"No deal is {waiting}, so there is no {side.value} order to "
            f"build yet.\n\nRun /{cmd.BOOK} to see where everything is."
        )
        return

    await state.clear()
    await message.reply(
        f"Which deal is this {side.value} order for?", reply_markup=markup
    )


@router.callback_query(F.data.startswith("fx:pick:"))
async def pick_deal(query: CallbackQuery, state: FSMContext) -> None:
    _, _, order_id, side_value = (query.data or "").split(":")
    side = FxSide(side_value)

    async with session_scope() as session:
        ctx = await staff_context(
            session, query.message.chat.id,
            query.from_user.id if query.from_user else None,
        )
        if ctx is None:
            await query.answer("You are not registered as staff.", show_alert=True)
            return
        order = await session.get(FxOrder, int(order_id))
        if order is None:
            await query.answer("That deal no longer exists.", show_alert=True)
            return
        reference = order.display_reference

    await state.set_state(FxCompose.awaiting_amount)
    await state.update_data(order_id=int(order_id), side=side.value)
    text, markup, mode = prompt_for(
        query.from_user,
        f"{reference} — what does the {side.value} send? Amount and currency, "
        f"like “250000 EUR”.",
        placeholder="Amount and currency",
    )
    await query.message.answer(text, reply_markup=markup, parse_mode=mode)
    await query.answer()


# --------------------------------------------------------------------------
# The three figures, one at a time
# --------------------------------------------------------------------------

@router.message(FxCompose.awaiting_amount)
async def capture_amount(message: Message, state: FSMContext) -> None:
    try:
        amount, currency = parse_pair(message.text or "")
    except fx.FxError as exc:
        await message.reply(str(exc))
        return

    await state.update_data(pays=str(amount), pays_currency=currency)
    await state.set_state(FxCompose.awaiting_rate)
    text, markup, mode = prompt_for(
        message.from_user, "And the rate?", placeholder="Rate",
    )
    await message.answer(text, reply_markup=markup, parse_mode=mode)


@router.message(FxCompose.awaiting_rate)
async def capture_rate(message: Message, state: FSMContext) -> None:
    try:
        rate = fx.parse_rate(message.text or "")
    except fx.FxError as exc:
        await message.reply(str(exc))
        return

    await state.update_data(rate=str(rate))
    await state.set_state(FxCompose.awaiting_receives)
    text, markup, mode = prompt_for(
        message.from_user,
        "And what do they receive? Amount and currency.",
        placeholder="Amount and currency",
    )
    await message.answer(text, reply_markup=markup, parse_mode=mode)


@router.message(FxCompose.awaiting_receives)
async def capture_receives(message: Message, state: FSMContext) -> None:
    try:
        amount, currency = parse_pair(message.text or "")
    except fx.FxError as exc:
        await message.reply(str(exc))
        return

    data = await state.get_data()
    figures = Figures(
        pays=Decimal(data["pays"]),
        pays_currency=data["pays_currency"],
        rate=Decimal(data["rate"]),
        receives=amount,
        receives_currency=currency,
    )
    warning = check_consistent(figures)

    await state.update_data(receives=str(amount), receives_currency=currency)
    await state.set_state(FxCompose.awaiting_name)

    side = FxSide(data["side"])
    async with session_scope() as session:
        order = await session.get(FxOrder, data["order_id"])
        client = await session.get(Client, order.client_id) if order else None
        supplier = (
            await session.get(Client, order.supplier_id)
            if order and order.supplier_id else None
        )
        suggested = default_account_name(side, client, supplier) if client else "—"

    if warning:
        # Said before the name is asked for, so it is read rather than skipped
        # past on the way to the send button.
        await message.answer(f"⚠ {warning}\n\nCarry on if that is right.")

    text, markup, mode = prompt_for(
        message.from_user,
        f"And the name on the order? Suggested: {suggested}",
        placeholder=suggested,
    )
    await message.answer(text, reply_markup=markup, parse_mode=mode)


@router.message(FxCompose.awaiting_name)
async def capture_name(message: Message, state: FSMContext) -> None:
    account = (message.text or "").strip()
    if not account:
        await message.reply("The order needs a name. It is what they will see.")
        return

    data = await state.get_data()
    side = FxSide(data["side"])
    figures = Figures(
        pays=Decimal(data["pays"]),
        pays_currency=data["pays_currency"],
        rate=Decimal(data["rate"]),
        receives=Decimal(data["receives"]),
        receives_currency=data["receives_currency"],
    )

    async with session_scope() as session:
        order = await session.get(FxOrder, data["order_id"])
        if order is None:
            await state.clear()
            await message.reply("That deal no longer exists.")
            return
        target = await _target_name(session, order, side)
        # This side's own column, through the one function that reads a side -
        # `order.client_rate` here would be the leak this module is built to
        # prevent, on the supplier path.
        agreed_rate = fx.view_for(order, side).rate

    await state.update_data(account=account)
    await message.answer(
        preview_text(side, target, figures, account, agreed_rate=agreed_rate),
        reply_markup=_send_keyboard(data["order_id"], side, target),
    )


async def _target_name(session, order: FxOrder, side: FxSide) -> str:
    counterparty_id = order.client_id if side is FxSide.CLIENT else order.supplier_id
    if counterparty_id is None:
        return "nobody yet"
    counterparty = await session.get(Client, counterparty_id)
    return counterparty.name if counterparty else "unknown"


# --------------------------------------------------------------------------
# Sending, and the counterparty confirming
# --------------------------------------------------------------------------

@router.callback_query(F.data.startswith("fx:send:"))
async def send_order(query: CallbackQuery, state: FSMContext) -> None:
    _, _, order_id, side_value = (query.data or "").split(":")
    side = FxSide(side_value)
    data = await state.get_data()
    await query.answer()

    if data.get("order_id") != int(order_id) or "account" not in data:
        await state.clear()
        await query.message.answer("That draft has already been sent, or it expired.")
        return

    # Claimed before the work, not after. This handler creates an order *and*
    # puts it in front of a counterparty, so a second tap getting through
    # costs more than a duplicate message - it is a second commitment with
    # figures on it.
    #
    # The draft check above is what makes the claim effective: once the state
    # is cleared, a second tap finds no `account` and is turned away by it
    # rather than racing this one to the gateway.
    await state.clear()
    await _clear_buttons(query)

    async with session_scope() as session:
        ctx = await staff_context(
            session, query.message.chat.id,
            query.from_user.id if query.from_user else None,
        )
        if ctx is None:
            return
        _, actor = ctx
        order = await session.get(FxOrder, int(order_id))
        if order is None:
            await state.clear()
            await query.message.answer("That deal no longer exists.")
            return

        create = (
            fx.create_client_order if side is FxSide.CLIENT else fx.create_supplier_order
        )
        # Read before anything moves, so the refusal below can say truthfully
        # where the deal has been put back to.
        was, status_before = order.display_reference, order.status.label
        try:
            await create(
                session, order,
                account_name=data["account"],
                rate=Decimal(data["rate"]),
                pays=Decimal(data["pays"]),
                pays_currency=data["pays_currency"],
                receives=Decimal(data["receives"]),
                receives_currency=data["receives_currency"],
                actor=actor,
            )
            withdrew = await fx_relay.send_order(
                session, gateway(), order, side, actor=actor,
                keyboard=confirm_keyboard(order.id, side),
            )
        except Exception as exc:
            # Put the deal back. The move to "Awaiting their confirmation"
            # means *we have asked them*, and if the message never arrived we
            # have not.
            #
            # Found on 25 October, failing the send on purpose. The handler
            # caught the error and returned, which left the session to commit
            # on the way out of `session_scope` - so the deal advanced, the
            # counterparty had nothing in front of them, and `/npbook` listed
            # it under "waiting on clients". The desk would have chased
            # somebody who was never asked, from a book that looked right.
            await session.rollback()
            logger.exception("FX order send failed for %s", order_id)
            # Says what is true and nothing more. An earlier version added
            # "try again when that group is reachable", which guessed at the
            # cause: the same path is taken when the deal was simply in the
            # wrong state, and the desk was sent looking for a Telegram
            # problem that did not exist. `explain(exc)` above already says
            # why; this half only says what it left behind.
            await query.message.answer(
                f"{explain(exc)}\n\nNothing has changed — {was} is still "
                f"{status_before}."
            )
            return
        reference = order.display_reference

    # Nothing on success. The desk pressed Send; telling them it sent is the
    # dialogue Jason asked us to remove on 7 October. A failure still speaks -
    # see the except above - so silence here means it went.
    #
    # An order that replaced one we could not take down is not success. Two
    # live Confirm buttons showing different figures is the state that let a
    # client agree to a number nobody had shown them, so it is said out loud.
    if not withdrew:
        await query.message.answer(
            f"⚠️ {reference} has gone, but I could not take the previous "
            f"order message down. Check the {side.value}'s group — the old "
            f"figures may still be showing with a live button."
        )


@router.callback_query(F.data.startswith("fx:confirm:"))
async def counterparty_confirms(query: CallbackQuery) -> None:
    """Tapped in the counterparty's own group, by the counterparty.

    No staff check: the whole point is that this is them, not us. What is
    checked is that the button was tapped in the group the order was sent to -
    a callback carries whatever id it was built with, and one confirmed from
    the wrong room is not a confirmation.

    Every branch answers. A counterparty who taps Confirm and gets silence
    concludes the deal is agreed, which on an FX order is the most expensive
    wrong conclusion available - so there is no path through this that says
    nothing, including the ones that should never be reached.

    Answered after the lookup rather than before it, unlike the staff buttons.
    Those do real work and needed the spinner stopped first; this is two
    lookups by primary key, and answering at the end means the toast can carry
    the actual outcome rather than a blank acknowledgement.
    """
    _, _, order_id, side_value = (query.data or "").split(":")
    side = FxSide(side_value)

    async with session_scope() as session:
        order = await session.get(FxOrder, int(order_id))
        if order is None:
            await query.answer(
                "That order no longer exists. Please speak to us before "
                "acting on it.",
                show_alert=True,
            )
            return
        expected = await _group_for_side(session, order, side)
        if expected is None or query.message.chat.id != expected:
            logger.info(
                "FX confirm from the wrong chat: order=%s chat=%s",
                order_id, query.message.chat.id,
            )
            await query.answer(
                "This order can only be confirmed in the group it was sent to.",
                show_alert=True,
            )
            return

        who = query.from_user.full_name if query.from_user else "Counterparty"
        actor = Actor(name=who, telegram_user_id=
                      query.from_user.id if query.from_user else None)
        try:
            if side is FxSide.CLIENT:
                await fx.client_confirms(session, order, actor=actor)
            else:
                await fx.supplier_accepts(session, order, actor=actor)
        except fx.FxError:
            # Already confirmed, most likely. Saying so is kinder than silence
            # and safer than confirming twice.
            await query.answer("That has already been confirmed, thank you.")
            await _clear_buttons(query)
            return

        # The desk hears it here too. Same omission the rate buttons had:
        # everything this platform sent outward announced itself into the
        # topic and nothing that came back did.
        await fx_relay.announce_counterparty_reply(
            session, gateway(), order, side,
            f"{who} confirmed the order on the {side.value} side.",
        )

    await query.answer("Confirmed.")
    await _clear_buttons(query)
    await query.message.answer("Thank you — confirmed.")


@router.callback_query(F.data.startswith("fx:receipt:"))
async def client_confirms_receipt(query: CallbackQuery) -> None:
    """The client saying the funds have arrived, which is what closes a deal.

    Speaks in every branch, for the same reason as confirming an order: a
    client who taps and hears nothing assumes we have been told, and stops
    chasing something that is still open on our side.
    """
    order_id = int((query.data or "").split(":")[2])

    async with session_scope() as session:
        order = await session.get(FxOrder, order_id)
        if order is None:
            await query.answer(
                "That order no longer exists. Please speak to us.", show_alert=True
            )
            return
        expected = await _group_for_side(session, order, FxSide.CLIENT)
        if expected is None or query.message.chat.id != expected:
            logger.info(
                "FX receipt from the wrong chat: order=%s chat=%s",
                order_id, query.message.chat.id,
            )
            await query.answer(
                "This can only be confirmed in the group it was sent to.",
                show_alert=True,
            )
            return

        who = query.from_user.full_name if query.from_user else "Client"
        actor = Actor(name=who, telegram_user_id=
                      query.from_user.id if query.from_user else None)
        try:
            await fx.client_confirms_receipt(session, order, actor=actor)
        except fx.FxError:
            await query.answer(
                "That has already been confirmed, thank you.", show_alert=True
            )
            await _clear_buttons(query)
            return

        await fx_relay.announce_counterparty_reply(
            session, gateway(), order, FxSide.CLIENT,
            f"{who} confirmed receipt. The deal is closed.",
        )

    await query.answer("Confirmed.")
    await _clear_buttons(query)
    await query.message.answer("Thank you — this order is now closed.")


@router.callback_query(F.data.startswith("fx:cancel:"))
async def cancel(query: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await query.answer()
    await query.message.answer("Cancelled. Nothing was sent.")


async def _group_for_side(session, order: FxOrder, side: FxSide) -> int | None:
    work_item_id = (
        order.client_work_item_id if side is FxSide.CLIENT
        else order.supplier_work_item_id
    )
    if work_item_id is None:
        return None
    item = await session.get(WorkItem, work_item_id)
    if item is None:
        return None
    chat = await session.get(Chat, item.source_chat_id)
    return chat.telegram_chat_id if chat else None


# --------------------------------------------------------------------------
# `/npquote` - steps 3 and 4
# --------------------------------------------------------------------------

def _pick_keyboard(orders: list[FxOrder], verb: str) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(
            text=f"{o.display_reference} · {o.status.label}"[:60],
            callback_data=f"fx:{verb}:{o.id}",
        )]
        for o in orders
    ]
    rows.append([InlineKeyboardButton(text="Cancel", callback_data="fx:cancel:0")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _action_keyboard(label: str, data: str) -> InlineKeyboardMarkup:
    """One thing to do, and a way out of doing it.

    A function rather than four copies of the same two rows, and not for
    tidiness: a keyboard built inline inside a handler is invisible to the test
    that checks every button reaches a handler, because that test can only
    inspect keyboards it can construct. Two of this project's bugs were dead
    or missing buttons, and both were in code no test could call.
    """
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=data)],
        [InlineKeyboardButton(text="Cancel", callback_data="fx:cancel:0")],
    ])


def _supplier_keyboard(order_id: int, requests) -> InlineKeyboardMarkup:
    """Which supplier request this deal is priced against.

    `requests` is a list of (work item, supplier) as `_supplier_requests`
    returns it. The subject is on the button because a supplier with three open
    requests is ordinary, and the reference alone does not say which of them
    asked for a price.
    """
    rows = [
        [InlineKeyboardButton(
            text=f"{item.display_reference} · {client.name} · {item.subject}"[:60],
            callback_data=f"fx:qsup:{order_id}:{item.id}",
        )]
        for item, client in requests
    ]
    rows.append([InlineKeyboardButton(text="Cancel", callback_data="fx:cancel:0")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _side_keyboard(order_id: int, sides: list[FxSide]) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(
            text=(
                "The supplier's rate is no good" if side is FxSide.SUPPLIER
                else "The client turned our rate down"
            ),
            callback_data=f"fx:rside:{order_id}:{side.value}",
        )]
        for side in sides
    ]
    rows.append([InlineKeyboardButton(text="Cancel", callback_data="fx:cancel:0")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _supplier_requests(session, department) -> list[tuple[WorkItem, Client]]:
    """Open requests sitting in supplier groups for this department.

    This is how a deal learns which supplier it belongs to, and it is
    deliberately not a list of suppliers. The supplier half of an FX deal is
    conducted on a real request in their group - the one raised with
    `/npnewsu` asking for a price - and pointing the deal at that request is
    what later lets the order reach them at all: `fx_relay` resolves the
    group through the work item, so a deal with no supplier request has
    nowhere to send anything.

    Scoped to the department for the same reason `/npnewsu` is: a Finance desk
    has no business pricing a deal against a Support supplier's request.
    """
    query = (
        select(WorkItem, Client)
        .join(Chat, WorkItem.source_chat_id == Chat.id)
        .join(Client, WorkItem.client_id == Client.id)
        .where(
            Chat.is_supplier.is_(True),
            Chat.is_active.is_(True),
            WorkItem.department == department,
            WorkItem.status.notin_(
                [WorkItemStatus.COMPLETED, WorkItemStatus.CLOSED]
            ),
        )
        .order_by(WorkItem.reference.desc())
        .limit(30)
    )
    result = await session.execute(query)
    return [(item, client) for item, client in result.all()]


@router.message(cmd.any_case(cmd.QUOTE))
async def quote(message: Message, state: FSMContext) -> None:
    """`/npquote` - what the supplier quoted us, and what we quote the client.

    The step that was missing. Both order commands refuse a deal that has not
    been quoted, and nothing could quote one, so every deal stopped at Rate
    Requested with a correct refusal and no way past it.
    """
    user = message.from_user
    async with session_scope() as session:
        ctx = await staff_context(session, message.chat.id, user.id if user else None)
        if ctx is None:
            await message.reply(
                await refusal_reason(
                    user.id if user else None, session, message.chat.id
                )
            )
            return
        ops_chat, _ = ctx
        # Standing in the deal's own topic? Then there is nothing to ask.
        #
        # NexterPay, 28 September. The picker was shown wherever the command
        # was typed, including inside the one topic that already answers the
        # question. Skipping it is the whole change - everything after the
        # deal is identified runs through `_begin_quote` either way, so the
        # shortcut cannot drift into a second version of the flow.
        here = await _deal_in_this_topic(
            session, ops_chat, message.message_thread_id
        )
        department = ops_chat.department
        deals = await _open_deals(session, allowed=QUOTABLE)
        markup = _pick_keyboard(deals, "qdeal") if deals else None

    await state.clear()

    if here is not None:
        await _begin_quote(here, department, state, user, message.reply)
        return

    if not deals:
        await message.reply(
            "No deal is waiting on a rate. A deal starts from the client's "
            "request — open it in this group and use More → Start FX deal."
        )
        return

    await message.reply("Which deal are you pricing?", reply_markup=markup)


async def _deal_in_this_topic(session, chat, thread_id) -> int | None:
    """The deal this topic is about, when there is exactly one.

    NexterPay, 28 September: running /npquote inside a deal's own topic still
    asked which deal, "when it could just know".

    Exactly one, deliberately. A topic with two quotable deals against it is
    unusual and the picker is the honest answer there - guessing which of two
    prices somebody meant to set is not a guess worth making silently.
    """
    item = await work_item_for_thread(session, chat, thread_id)
    if item is None:
        return None

    result = await session.execute(
        select(FxOrder).where(
            FxOrder.status.in_(QUOTABLE),
            or_(
                FxOrder.client_work_item_id == item.id,
                FxOrder.supplier_work_item_id == item.id,
            ),
        )
    )
    found = list(result.scalars().all())
    return found[0].id if len(found) == 1 else None


async def _begin_quote(order_id: int, department, state, user, answer) -> None:
    """Everything after a deal has been chosen, however it was chosen.

    Shared by the picker and by the shortcut that skips it, so the two cannot
    drift. The only difference between them is how the deal is identified;
    everything that follows - the fork below, the wording, the state - has to
    be the same or the shortcut becomes a second, quietly different flow.

    A deal that has never been priced needs a supplier before it needs a rate,
    because the supplier's request is where the order will eventually be sent.
    A deal already at Rate Quoted has one, and the domain will not accept a
    second supplier rate at that point - so this is a revision of our own
    price and asking for theirs again would be asking for something unusable.
    """
    async with session_scope() as session:
        order = await session.get(FxOrder, order_id)
        if order is None:
            await answer("That deal no longer exists.")
            return
        reference = order.display_reference
        already_quoted = order.status is FxOrderStatus.RATE_QUOTED
        supplier_rate = order.supplier_rate
        requests = [] if already_quoted else await _supplier_requests(
            session, department
        )
        markup = _supplier_keyboard(order_id, requests) if requests else None

    if already_quoted:
        # Our price only. Said plainly rather than silently skipping a step,
        # because a desk that expected to be asked for the supplier's rate
        # should know why it was not.
        await state.set_state(FxQuote.awaiting_client_rate)
        await state.update_data(
            order_id=order_id,
            supplier_work_item_id=None,
            supplier_rate=str(supplier_rate) if supplier_rate is not None else None,
        )
        text, prompt_markup, mode = prompt_for(
            user,
            f"{reference} already has the supplier's rate recorded "
            f"({fx.format_money(supplier_rate)}), so this changes our price to "
            f"the client only. What are we quoting?",
            placeholder="Our rate",
        )
        await answer(text, reply_markup=prompt_markup, parse_mode=mode)
        return

    if markup is None:
        await answer(
            f"{reference} has no supplier request to price against. Raise one "
            f"with /{cmd.NEW_SUPPLIER} first — that is the message asking them "
            f"for a rate, and the deal is priced against it."
        )
        return

    await state.clear()
    await answer(
        f"{reference} — which supplier request is this price against?",
        reply_markup=markup,
    )


@router.callback_query(F.data.startswith("fx:qdeal:"))
async def quote_pick_deal(query: CallbackQuery, state: FSMContext) -> None:
    """The deal was chosen from the picker."""
    order_id = int((query.data or "").split(":")[2])

    async with session_scope() as session:
        ctx = await staff_context(
            session, query.message.chat.id,
            query.from_user.id if query.from_user else None,
        )
        if ctx is None:
            await query.answer("You are not registered as staff.", show_alert=True)
            return
        ops_chat, _ = ctx
        department = ops_chat.department

    await query.answer()
    await _begin_quote(
        order_id, department, state, query.from_user, query.message.answer
    )


@router.callback_query(F.data.startswith("fx:qsup:"))
async def quote_pick_supplier(query: CallbackQuery, state: FSMContext) -> None:
    _, _, order_id, work_item_id = (query.data or "").split(":")

    async with session_scope() as session:
        ctx = await staff_context(
            session, query.message.chat.id,
            query.from_user.id if query.from_user else None,
        )
        if ctx is None:
            await query.answer("You are not registered as staff.", show_alert=True)
            return
        ops_chat, _ = ctx
        # Re-resolved against the department rather than trusted. A callback
        # carries whatever id it was built with, and this one decides which
        # group an order will later be sent to.
        allowed = await _supplier_requests(session, ops_chat.department)
        chosen = next(
            ((i, c) for i, c in allowed if i.id == int(work_item_id)), None
        )
        if chosen is None:
            await query.answer(
                "That request is not one this department can price against.",
                show_alert=True,
            )
            return
        item, supplier = chosen
        supplier_name = supplier.name

    await state.set_state(FxQuote.awaiting_currency)
    await state.update_data(
        order_id=int(order_id),
        supplier_work_item_id=item.id,
        supplier_name=supplier_name,
    )
    text, markup, mode = prompt_for(
        query.from_user,
        f"Which currency is {supplier_name} quoting in? Three letters — INR, "
        f"NGN, PHP.",
        placeholder="Currency code",
    )
    await query.message.answer(text, reply_markup=markup, parse_mode=mode)
    await query.answer()


@router.message(FxQuote.awaiting_currency)
async def capture_currency(message: Message, state: FSMContext) -> None:
    """Asked before either rate, because it is what makes them mean something.

    NexterPay, 16 September: every supplier quotes in their own local currency,
    all of them as Local Currency per 1 USDT. A rate entered without it is a
    bare number, and the message the client is shown - "rate on INR is 89.50" -
    cannot be written at all.
    """
    try:
        code = fx.parse_currency_code(message.text or "")
    except fx.FxError as exc:
        await message.reply(str(exc))
        return

    data = await state.get_data()
    await state.update_data(currency_code=code)
    await state.set_state(FxQuote.awaiting_supplier_rate)
    text, markup, mode = prompt_for(
        message.from_user,
        f"What rate did {data.get('supplier_name', 'the supplier')} quote us? "
        f"{code} per 1 USDT.",
        placeholder="Their rate",
    )
    await message.answer(text, reply_markup=markup, parse_mode=mode)


@router.message(FxQuote.awaiting_supplier_rate)
async def capture_supplier_rate(message: Message, state: FSMContext) -> None:
    try:
        rate = fx.parse_rate(message.text or "")
    except fx.FxError as exc:
        await message.reply(str(exc))
        return

    await state.update_data(supplier_rate=str(rate))
    await state.set_state(FxQuote.awaiting_client_rate)
    text, markup, mode = prompt_for(
        message.from_user,
        "And what are we quoting the client?",
        placeholder="Our rate",
    )
    await message.answer(text, reply_markup=markup, parse_mode=mode)


@router.message(FxQuote.awaiting_client_rate)
async def capture_client_rate(message: Message, state: FSMContext) -> None:
    try:
        client_rate = fx.parse_rate(message.text or "")
    except fx.FxError as exc:
        await message.reply(str(exc))
        return

    data = await state.get_data()
    raw = data.get("supplier_rate")
    supplier_rate = Decimal(raw) if raw is not None else None
    warning = check_margin(supplier_rate, client_rate)

    await state.update_data(client_rate=str(client_rate))

    async with session_scope() as session:
        order = await session.get(FxOrder, data["order_id"])
        if order is None:
            await state.clear()
            await message.reply("That deal no longer exists.")
            return
        reference = order.display_reference

    if warning:
        await message.answer(f"⚠ {warning}")

    await message.answer(
        quote_preview(
            reference,
            data.get("supplier_name") or "The supplier",
            supplier_rate if data.get("supplier_work_item_id") else None,
            client_rate,
            data.get("currency_code"),
        ),
        reply_markup=_action_keyboard(
            "✅ Save these rates", f"fx:qsave:{data['order_id']}"
        ),
    )


@router.callback_query(F.data.startswith("fx:qsave:"))
async def quote_save(query: CallbackQuery, state: FSMContext) -> None:
    """Both rates, in one transaction.

    In that order, and together. The supplier's rate has to be on the deal
    before ours is checked against it, and `fx.quote_client` refuses a price
    below cost - a check worth nothing if the two were saved separately and
    somebody stopped halfway.
    """
    order_id = int((query.data or "").split(":")[2])
    data = await state.get_data()
    await query.answer()

    if data.get("order_id") != order_id or "client_rate" not in data:
        await state.clear()
        await query.message.answer("That draft has already been saved, or it expired.")
        return

    async with session_scope() as session:
        ctx = await staff_context(
            session, query.message.chat.id,
            query.from_user.id if query.from_user else None,
        )
        if ctx is None:
            await query.message.answer("You are not registered as staff.")
            return
        _, actor = ctx
        order = await session.get(FxOrder, order_id)
        if order is None:
            await state.clear()
            await query.message.answer("That deal no longer exists.")
            return

        try:
            work_item_id = data.get("supplier_work_item_id")
            if work_item_id is not None:
                supplier_item = await session.get(WorkItem, work_item_id)
                supplier = await session.get(Client, supplier_item.client_id)
                await fx.record_supplier_quote(
                    session, order,
                    supplier=supplier,
                    supplier_work_item=supplier_item,
                    rate=Decimal(data["supplier_rate"]),
                    actor=actor,
                )
            await fx.quote_client(
                session, order, rate=Decimal(data["client_rate"]), actor=actor,
                currency_code=data.get("currency_code"),
            )
            reference, status = order.display_reference, order.status
        except Exception as exc:
            logger.exception("FX quote failed for %s", order_id)
            await query.message.answer(explain(exc))
            return

    await state.clear()
    await query.message.answer(
        f"{reference} is now {status.label}.",
        reply_markup=_action_keyboard(
            "✉ Send the rate to the client", f"fx:tellrate:{order_id}"
        ),
    )


@router.callback_query(F.data.startswith("fx:tellrate:"))
async def tell_client_the_rate(query: CallbackQuery) -> None:
    """Send the client the rate, with Yes and No.

    NexterPay, 16 September: "if we have the rates, we should have option to
    send the client a message". Option is the operative word — it is offered
    after the rates are saved, not done automatically, because there are deals
    where the desk would rather pick up the phone.

    The message is composed by `fx_relay` from the client's columns, so the
    supplier's rate cannot reach it even if somebody wanted it to.
    """
    order_id = int((query.data or "").split(":")[2])
    await query.answer()

    # Claimed before the work, not after. The button is the only thing
    # standing between one tap and two identical prices in a client's group,
    # so it is taken away first and the sending happens afterwards - the same
    # order the outbound and reply drafts were put into on 29 September.
    await _clear_buttons(query)

    async with session_scope() as session:
        ctx = await staff_context(
            session, query.message.chat.id,
            query.from_user.id if query.from_user else None,
        )
        if ctx is None:
            await query.message.answer("You are not registered as staff.")
            return
        _, actor = ctx
        order = await session.get(FxOrder, order_id)
        if order is None:
            await query.message.answer("That deal no longer exists.")
            return
        if await fx_relay.rate_quote_already_sent(session, order):
            await query.message.answer(
                f"{order.display_reference} — that rate has already gone to "
                f"the client, so nothing was sent again. Price it afresh with "
                f"{cmd.QUOTE} if the rate has moved."
            )
            return
        try:
            await fx_relay.send_rate_quote(
                session, gateway(), order, actor=actor,
                keyboard=rate_decision_keyboard(order.id),
            )
        except Exception as exc:
            logger.exception("FX rate quote send failed for %s", order_id)
            await query.message.answer(explain(exc))
            return

    # Nothing. See send_order.


async def _clear_buttons(query: CallbackQuery) -> None:
    """Take the buttons off a message a counterparty has just answered.

    NexterPay's tester tapped "Yes, proceed" twice, a minute apart, and was
    thanked twice - the buttons were still sitting there, so tapping again was
    the obvious thing to do. The domain refuses the second answer now; this is
    the half that stops it being offered.

    Best effort. A message whose buttons could not be removed is untidy, and
    failing the answer over it would be worse - the client has already said
    yes and the desk has already been told.
    """
    try:
        await query.message.edit_reply_markup(reply_markup=None)
    except Exception:
        logger.debug("Could not clear the buttons", exc_info=True)


@router.callback_query(F.data.startswith("fx:rateyes:"))
async def client_accepts_the_rate(query: CallbackQuery) -> None:
    """The client saying yes to a price, in their own group.

    No staff check, and the same room check as every other counterparty button:
    a callback carries whatever id it was built with, and one tapped from the
    wrong group is not an answer.

    Answers on every path. A client who taps Yes and hears nothing assumes the
    deal is running.
    """
    order_id = int((query.data or "").split(":")[2])

    async with session_scope() as session:
        order = await session.get(FxOrder, order_id)
        if order is None:
            await query.answer(
                "That quote no longer exists. Please speak to us before acting "
                "on it.",
                show_alert=True,
            )
            return
        expected = await _group_for_side(session, order, FxSide.CLIENT)
        if expected is None or query.message.chat.id != expected:
            logger.info(
                "FX rate reply from the wrong chat: order=%s chat=%s",
                order_id, query.message.chat.id,
            )
            await query.answer(
                "This can only be answered in the group it was sent to.",
                show_alert=True,
            )
            return

        who = query.from_user.full_name if query.from_user else "Client"
        actor = Actor(
            name=who,
            telegram_user_id=query.from_user.id if query.from_user else None,
        )
        try:
            await fx.client_accepts_rate(session, order, actor=actor)
        except fx.FxError:
            await query.answer("That has already been answered, thank you.")
            await _clear_buttons(query)
            return

        # The desk hears about it. NexterPay, 29 September: "I didn't receive
        # any sort of confirmation that client accepted the rate or so."
        await fx_relay.announce_counterparty_reply(
            session, gateway(), order, FxSide.CLIENT,
            f"{who} accepted the rate of "
            f"{fx.format_money(order.client_rate)}"
            f"{f' {order.currency_code}' if order.currency_code else ''}. "
            f"Build the order with /{cmd.ORDER_CLIENT} once you have the "
            f"amount.",
        )

    await query.answer("Thank you.")
    await _clear_buttons(query)
    # Not "we will send the order through shortly".
    #
    # NexterPay, 29 September: "It's stating up here we will send your order
    # shortly, but we do not have a value they wish to trade." They are right,
    # and it was a promise the platform could not keep - accepting a rate is
    # agreeing a price, and there is no order to send until somebody says how
    # much. Asking for the amount is the step that was missing from the
    # sentence as well as from the conversation.
    await query.message.answer(
        "Thank you — that rate is agreed.\n\n"
        "How much would you like to trade at this rate? Reply here and we "
        "will send the order through for you to confirm."
    )


@router.callback_query(F.data.startswith("fx:rateno:"))
async def client_declines_the_rate(query: CallbackQuery) -> None:
    """No, recorded as the client rejecting our rate.

    Not a new state. This is the return path NexterPay described on
    12 September, reached by a button instead of the desk typing what the
    client said — so the deal goes back to unpriced and we go back to the
    supplier, exactly as it does when somebody records it by hand.
    """
    order_id = int((query.data or "").split(":")[2])

    async with session_scope() as session:
        order = await session.get(FxOrder, order_id)
        if order is None:
            await query.answer(
                "That quote no longer exists. Please speak to us.",
                show_alert=True,
            )
            return
        expected = await _group_for_side(session, order, FxSide.CLIENT)
        if expected is None or query.message.chat.id != expected:
            await query.answer(
                "This can only be answered in the group it was sent to.",
                show_alert=True,
            )
            return

        who = query.from_user.full_name if query.from_user else "Client"
        actor = Actor(
            name=who,
            telegram_user_id=query.from_user.id if query.from_user else None,
        )
        try:
            await fx.reject_client_rate(
                session, order, reason="declined the quoted rate", actor=actor
            )
        except fx.FxError:
            await query.answer("That has already been answered, thank you.")
            await _clear_buttons(query)
            return

        # Same omission as Yes had. A declined rate is the one the desk most
        # needs to hear about, because it is the one with work attached: back
        # to the supplier for another price.
        await fx_relay.announce_counterparty_reply(
            session, gateway(), order, FxSide.CLIENT,
            f"{who} declined the rate. The deal is unpriced again — go back "
            f"to the supplier, then record the new price with /{cmd.QUOTE}.",
        )

    await query.answer("Understood.")
    await _clear_buttons(query)
    await query.message.answer(
        "Understood — we will come back to you with another rate."
    )


# --------------------------------------------------------------------------
# `/nphash` - step 10
# --------------------------------------------------------------------------

@router.message(cmd.any_case(cmd.HASH))
async def settle(message: Message, state: FSMContext) -> None:
    """`/nphash` - the supplier has sent the money, and here is the proof."""
    user = message.from_user
    async with session_scope() as session:
        ctx = await staff_context(session, message.chat.id, user.id if user else None)
        if ctx is None:
            await message.reply(
                await refusal_reason(
                    user.id if user else None, session, message.chat.id
                )
            )
            return
        deals = await _open_deals(session, allowed=(FxOrderStatus.AWAITING_SETTLEMENT,))
        markup = _pick_keyboard(deals, "hdeal") if deals else None

    if not deals:
        await message.reply(
            "No deal is waiting on settlement. A deal reaches that point once "
            "the supplier has accepted their order."
        )
        return

    await state.clear()
    await message.reply("Which deal has settled?", reply_markup=markup)


@router.callback_query(F.data.startswith("fx:hdeal:"))
async def settle_pick_deal(query: CallbackQuery, state: FSMContext) -> None:
    order_id = int((query.data or "").split(":")[2])

    async with session_scope() as session:
        ctx = await staff_context(
            session, query.message.chat.id,
            query.from_user.id if query.from_user else None,
        )
        if ctx is None:
            await query.answer("You are not registered as staff.", show_alert=True)
            return
        order = await session.get(FxOrder, order_id)
        if order is None:
            await query.answer("That deal no longer exists.", show_alert=True)
            return
        reference = order.display_reference

    await state.set_state(FxHash.awaiting_hash)
    await state.update_data(order_id=order_id)
    text, markup, mode = prompt_for(
        query.from_user,
        f"{reference} — paste the transaction hash. It goes to the client as "
        f"proof, so paste it rather than typing it.",
        placeholder="Transaction hash",
    )
    await query.message.answer(text, reply_markup=markup, parse_mode=mode)
    await query.answer()


@router.message(FxHash.awaiting_hash)
async def capture_hash(message: Message, state: FSMContext) -> None:
    """Checked here with the same function the domain uses to check it.

    Not a second implementation of "does this look like a hash". The point of
    checking early is to catch a truncated paste while the person still has the
    real one on their clipboard, and a check that disagreed with the one at the
    end would be worse than no check at all.
    """
    try:
        tx_hash = fx.check_hash(message.text or "")
    except fx.FxError as exc:
        await message.reply(str(exc))
        return

    data = await state.get_data()
    async with session_scope() as session:
        order = await session.get(FxOrder, data["order_id"])
        if order is None:
            await state.clear()
            await message.reply("That deal no longer exists.")
            return
        reference, chain = order.display_reference, order.chain

    await state.update_data(tx_hash=tx_hash)
    link = fx.explorer_link(chain, tx_hash)
    lines = [
        f"{reference} — settlement, not yet sent",
        "",
        tx_hash,
    ]
    if link:
        lines.append(link)
    lines += [
        "",
        "Sending this passes it to the client with the amount they receive, "
        "and asks them to confirm the funds have arrived. The supplier's side "
        "of the deal is not mentioned.",
    ]

    await message.answer(
        "\n".join(lines),
        reply_markup=_action_keyboard(
            "✉ Send to the client", f"fx:hsend:{data['order_id']}"
        ),
    )


@router.callback_query(F.data.startswith("fx:hsend:"))
async def settle_send(query: CallbackQuery, state: FSMContext) -> None:
    order_id = int((query.data or "").split(":")[2])
    data = await state.get_data()
    await query.answer()

    if data.get("order_id") != order_id or "tx_hash" not in data:
        await state.clear()
        await query.message.answer("That draft has already been sent, or it expired.")
        return

    # Claimed before the work. A second settlement notice tells a client their
    # money has been sent twice, which is the one duplicate on this platform
    # that a client might act on.
    await state.clear()
    await _clear_buttons(query)

    async with session_scope() as session:
        ctx = await staff_context(
            session, query.message.chat.id,
            query.from_user.id if query.from_user else None,
        )
        if ctx is None:
            await query.message.answer("You are not registered as staff.")
            return
        _, actor = ctx
        order = await session.get(FxOrder, order_id)
        if order is None:
            await state.clear()
            await query.message.answer("That deal no longer exists.")
            return

        was, status_before = order.display_reference, order.status.label
        try:
            await fx.record_hash(session, order, tx_hash=data["tx_hash"], actor=actor)
            await fx_relay.send_settlement(
                session, gateway(), order, actor=actor,
                keyboard=receipt_keyboard(order.id),
            )
        except Exception as exc:
            # Same reasoning as send_order. "Awaiting receipt" means the
            # client has been given the hash and asked to confirm; if the
            # message did not arrive, they have not been.
            await session.rollback()
            logger.exception("FX settlement send failed for %s", order_id)
            await query.message.answer(
                f"{explain(exc)}\n\nNothing has changed — {was} is still "
                f"{status_before}. The hash has not been recorded."
            )
            return

    # Nothing. See send_order.


# --------------------------------------------------------------------------
# `/npreject` - the two return paths
# --------------------------------------------------------------------------

@router.message(cmd.any_case(cmd.REJECT))
async def reject(message: Message, state: FSMContext) -> None:
    """`/npreject` - a rate turned down, by us or by the client.

    One command for both, unlike the order commands, and for the opposite
    reason: which side is being rejected is decided by where the deal already
    is rather than by what the desk intends, so asking would be asking a
    question the bot can already answer.
    """
    user = message.from_user
    async with session_scope() as session:
        ctx = await staff_context(session, message.chat.id, user.id if user else None)
        if ctx is None:
            await message.reply(
                await refusal_reason(
                    user.id if user else None, session, message.chat.id
                )
            )
            return
        deals = [d for d in await _open_deals(session) if rejectable_sides(d)]
        markup = _pick_keyboard(deals, "rdeal") if deals else None

    if not deals:
        await message.reply(
            "No deal has a rate that can be turned down. There has to be a "
            "price on the table first."
        )
        return

    await state.clear()
    await message.reply("Which deal?", reply_markup=markup)


@router.callback_query(F.data.startswith("fx:rdeal:"))
async def reject_pick_deal(query: CallbackQuery, state: FSMContext) -> None:
    order_id = int((query.data or "").split(":")[2])

    async with session_scope() as session:
        ctx = await staff_context(
            session, query.message.chat.id,
            query.from_user.id if query.from_user else None,
        )
        if ctx is None:
            await query.answer("You are not registered as staff.", show_alert=True)
            return
        order = await session.get(FxOrder, order_id)
        if order is None:
            await query.answer("That deal no longer exists.", show_alert=True)
            return
        sides = rejectable_sides(order)
        reference = order.display_reference

    await query.answer()

    if not sides:
        await query.message.answer(
            f"{reference} has moved on and no longer has a rate to turn down."
        )
        return

    if len(sides) == 1:
        await _ask_reason(query, state, order_id, sides[0])
        return

    await query.message.answer(
        f"{reference} — which way round?",
        reply_markup=_side_keyboard(order_id, sides),
    )


@router.callback_query(F.data.startswith("fx:rside:"))
async def reject_pick_side(query: CallbackQuery, state: FSMContext) -> None:
    _, _, order_id, side_value = (query.data or "").split(":")
    await query.answer()
    await _ask_reason(query, state, int(order_id), FxSide(side_value))


async def _ask_reason(
    query: CallbackQuery, state: FSMContext, order_id: int, side: FxSide
) -> None:
    await state.set_state(FxReject.awaiting_reason)
    await state.update_data(order_id=order_id, side=side.value)
    text, markup, mode = prompt_for(
        query.from_user, reject_prompt(side), placeholder="The reason",
    )
    await query.message.answer(text, reply_markup=markup, parse_mode=mode)


@router.message(FxReject.awaiting_reason)
async def capture_reason(message: Message, state: FSMContext) -> None:
    reason = (message.text or "").strip()
    if not reason:
        await message.reply("Give me a reason — it is what the history will show.")
        return

    data = await state.get_data()
    side = FxSide(data["side"])
    await state.update_data(reason=reason)

    async with session_scope() as session:
        order = await session.get(FxOrder, data["order_id"])
        if order is None:
            await state.clear()
            await message.reply("That deal no longer exists.")
            return
        reference = order.display_reference

    if side is FxSide.SUPPLIER:
        consequence = (
            "The supplier is told we cannot work with that rate, and nothing "
            "else — not the reason, and not the rate we go with instead. The "
            "deal stays open for another price."
        )
    else:
        consequence = (
            "Recorded against the deal, and the deal goes back to being "
            "unpriced. Nothing is sent to anybody."
        )

    await message.answer(
        f"{reference} — not yet recorded\n\n{reason}\n\n{consequence}",
        reply_markup=_action_keyboard(
            "✅ Record it", f"fx:rsave:{data['order_id']}:{side.value}"
        ),
    )


@router.callback_query(F.data.startswith("fx:rsave:"))
async def reject_save(query: CallbackQuery, state: FSMContext) -> None:
    _, _, order_id, side_value = (query.data or "").split(":")
    side = FxSide(side_value)
    data = await state.get_data()
    await query.answer()

    if data.get("order_id") != int(order_id) or "reason" not in data:
        await state.clear()
        await query.message.answer("That draft has already been recorded, or it expired.")
        return

    # Claimed before the work. Only the supplier side writes outward, but both
    # sides move the deal, and a second rejection recorded against a deal that
    # has already gone back for a new price is a confusing thing to find in
    # the history.
    await state.clear()
    await _clear_buttons(query)

    async with session_scope() as session:
        ctx = await staff_context(
            session, query.message.chat.id,
            query.from_user.id if query.from_user else None,
        )
        if ctx is None:
            await query.message.answer("You are not registered as staff.")
            return
        _, actor = ctx
        order = await session.get(FxOrder, int(order_id))
        if order is None:
            await state.clear()
            await query.message.answer("That deal no longer exists.")
            return

        try:
            if side is FxSide.SUPPLIER:
                await fx.reject_supplier_rate(
                    session, order, reason=data["reason"], actor=actor
                )
                await fx_relay.notify_rejected(
                    session, gateway(), order, actor=actor, reason=data["reason"]
                )
                outcome = "Told the supplier, and the deal is open for another price."
            else:
                await fx.reject_client_rate(
                    session, order, reason=data["reason"], actor=actor
                )
                outcome = (
                    f"Recorded. {order.display_reference} is now "
                    f"{order.status.label} — go back to the supplier, then "
                    f"/{cmd.QUOTE} again."
                )
        except Exception as exc:
            logger.exception("FX rejection failed for %s", order_id)
            await query.message.answer(explain(exc))
            return

    await query.message.answer(outcome)


# --------------------------------------------------------------------------
# `/npratecheck` - asking every supplier at once
# --------------------------------------------------------------------------

# What every supplier is asked. One wording for all of them, on purpose: the
# replies are read side by side, and five differently-phrased questions produce
# five differently-shaped answers.
#
# It asks how long the rate holds because a rate with no expiry is a rate
# somebody will still be quoting from at four o'clock.
RATE_CHECK_SUBJECT = "Rate check"
RATE_CHECK_BODY = (
    "Could you send your current rate — local currency per 1 USDT — and how "
    "long it holds?"
)


async def _supplier_groups(session, department) -> list[Chat]:
    """Every live supplier group on this desk."""
    result = await session.execute(
        select(Chat).where(
            Chat.is_active.is_(True),
            Chat.kind == ChatKind.CLIENT,
            Chat.is_supplier.is_(True),
            Chat.department == department,
        ).order_by(Chat.title)
    )
    chats = list(result.scalars().all())
    for chat in chats:
        await session.refresh(chat, ["client"])
    return chats


@router.message(cmd.any_case(cmd.RATE_CHECK))
async def rate_check(message: Message, state: FSMContext) -> None:
    """`/npratecheck` - ask every supplier on this desk for today's rate.

    NexterPay, 16 September: "In Operations, we need to be able to initiate
    rate checks, or automate this at a set time".

    This is the initiating half. Each supplier gets an ordinary request in
    their own group, which is deliberate rather than lazy: their answer then
    arrives on a ticket that can be claimed, chased and quoted from, instead of
    as a loose message somebody has to notice. The reply is still read by a
    person and entered with /npquote - the bot cannot parse a rate out of
    "around 89.5 today mate" and should not pretend to.

    Nothing is sent until the list has been looked at, because this is the one
    command that writes into every supplier group at once.
    """
    user = message.from_user
    async with session_scope() as session:
        ctx = await staff_context(session, message.chat.id, user.id if user else None)
        if ctx is None:
            await message.reply(
                await refusal_reason(
                    user.id if user else None, session, message.chat.id
                )
            )
            return
        ops_chat, _ = ctx
        groups = await _supplier_groups(session, ops_chat.department)
        names = [
            f"  {(c.client.code if c.client else '????')} · "
            f"{c.title or c.telegram_chat_id}"
            for c in groups
        ]
        ids = [c.telegram_chat_id for c in groups]
        department = ops_chat.department.label

    if not groups:
        await message.reply(
            f"No supplier groups are registered for {department}, so there is "
            f"nobody to ask."
        )
        return

    await state.clear()
    await state.update_data(rate_check_ids=ids)
    await message.reply(
        "\n".join([
            f"This opens a request in {len(groups)} supplier "
            f"{'group' if len(groups) == 1 else 'groups'} on {department}:",
            "",
            *names,
            "",
            "Each will be asked:",
            "",
            f"— — —\n{RATE_CHECK_BODY}\n— — —",
            "",
            "Nothing has been sent yet.",
        ]),
        reply_markup=_action_keyboard("✉ Ask them all", "fx:rcsend:0"),
    )


@router.callback_query(F.data.startswith("fx:rcsend:"))
async def rate_check_send(query: CallbackQuery, state: FSMContext) -> None:
    """Open the request in each group, one at a time.

    A failure on one supplier does not stop the others. If a group's
    permissions are wrong, the desk would rather have four rates and a named
    problem than no rates and one error.
    """
    data = await state.get_data()
    ids = data.get("rate_check_ids") or []
    await query.answer()

    if not ids:
        await state.clear()
        await query.message.answer("That list has expired. Run the command again.")
        return

    # Claimed before the work. This is the widest door in the platform - one
    # tap writes to every supplier group on the desk - so a second tap asks
    # all of them twice, and they answer twice, and the desk has to work out
    # which rate belongs to which request.
    #
    # `ids` is already read, so clearing the state here costs nothing and the
    # expired-list branch above turns a second tap away.
    await state.clear()
    await _clear_buttons(query)

    opened, failed = [], []
    async with session_scope() as session:
        ctx = await staff_context(
            session, query.message.chat.id,
            query.from_user.id if query.from_user else None,
        )
        if ctx is None:
            await query.message.answer("You are not registered as staff.")
            return
        ops_chat, actor = ctx
        groups = {
            c.telegram_chat_id: c
            for c in await _supplier_groups(session, ops_chat.department)
        }

        for chat_id in ids:
            # Re-resolved rather than trusted. A callback carries whatever ids
            # it was built with, and these decide which groups get written to.
            chat = groups.get(chat_id)
            if chat is None:
                continue
            try:
                item = await relay.open_outbound(
                    session, gateway(),
                    counterparty_chat=chat,
                    subject=RATE_CHECK_SUBJECT,
                    body=RATE_CHECK_BODY,
                    actor=actor,
                )
                opened.append(item.display_reference)
            except Exception:
                logger.exception("Rate check failed for chat %s", chat_id)
                failed.append(chat.title or str(chat_id))

    lines = [f"Asked {len(opened)} supplier{'' if len(opened) == 1 else 's'}."]
    if opened:
        lines += ["", "  " + ", ".join(opened)]
    if failed:
        lines += ["", "Could not reach: " + ", ".join(failed)]
    lines += [
        "",
        f"Their replies arrive on those requests. Record what they quote with "
        f"/{cmd.QUOTE}.",
    ]
    await query.message.answer("\n".join(lines))


# --------------------------------------------------------------------------
# Looking at the book
# --------------------------------------------------------------------------

@router.message(cmd.any_case(cmd.FX_DEALS))
async def list_deals(message: Message) -> None:
    """`/npfx` - every open deal and whose move it is.

    The Operations Group only. The desk summary carries both rates, which is
    the margin, so this is refused anywhere else rather than trimmed.
    """
    user = message.from_user
    async with session_scope() as session:
        ctx = await staff_context(session, message.chat.id, user.id if user else None)
        if ctx is None:
            await message.reply(
                await refusal_reason(
                    user.id if user else None, session, message.chat.id
                )
            )
            return
        deals = await _open_deals(session)
        lines = [
            f"{o.display_reference} · {o.status.label} · waiting on "
            f"{o.status.waiting_on}"
            for o in deals
        ]

    if not lines:
        await message.reply("No open FX deals.")
        return
    await message.reply("Open FX deals:\n\n" + "\n".join(lines))


# --------------------------------------------------------------------------
# `/npwallet` - the address incoming settlements are watched at
# --------------------------------------------------------------------------

@router.message(cmd.any_case(cmd.WALLET))
async def wallet_address(message: Message) -> None:
    """`/npwallet` to see it, `/npwallet <address>` to change it.

    A command rather than a deployment setting because Jason asked for it to
    be changeable, and the person who needs to change a wallet address is on
    the finance desk rather than at a shell.

    Changing it is announced in the group rather than acknowledged quietly.
    An address nobody is paying into produces silence from the watcher, and
    silence is indistinguishable from nothing having arrived - so the one
    moment to make this visible is when somebody changes it.
    """
    user = message.from_user
    argument = (message.text or "").split(maxsplit=1)
    wanted = argument[1].strip() if len(argument) > 1 else ""

    async with session_scope() as session:
        ctx = await staff_context(session, message.chat.id, user.id if user else None)
        if ctx is None:
            await message.reply(
                await refusal_reason(
                    user.id if user else None, session, message.chat.id
                )
            )
            return
        _, actor = ctx
        current = await get_setting(session, wallet.WALLET_SETTING)

        if not wanted:
            if not current:
                await message.reply(
                    "No wallet is being watched. Set one with "
                    f"/{cmd.WALLET} &lt;address&gt; and incoming settlements "
                    f"will be matched against open deals automatically.",
                    parse_mode="HTML",
                )
                return
            await message.reply(
                f"Watching <code>{_e(current)}</code> for incoming USDT.\n\n"
                f"<i>Read only — the platform watches this address and never "
                f"holds a key or moves funds.</i>",
                parse_mode="HTML",
            )
            return

        try:
            address = wallet.parse_address(wanted)
        except wallet.WalletError as exc:
            await message.reply(str(exc))
            return

        if address == current:
            await message.reply("That is already the address being watched.")
            return

        await set_setting(
            session, wallet.WALLET_SETTING, address, by=actor.name
        )
        # A new address starts its own baseline. Keeping the old one's would
        # skip anything that arrived here before the change.
        await wallet_watch.reset_baseline(session)
        was = f"\n\nPreviously <code>{_e(current)}</code>." if current else ""

    await message.reply(
        f"Now watching <code>{_e(address)}</code> for incoming USDT, "
        f"changed by {_e(actor.name)}.{was}",
        parse_mode="HTML",
    )


# --------------------------------------------------------------------------
# `/npamend` - the amount changed after both sides agreed it
#
# NexterPay, through Jason on 3 October: "if the supplier does not have
# enough, the order amount may change."
#
# Reachable from Telegram rather than only from the domain, because a step
# nobody can reach is the fault this project has already shipped once - see
# test_every_step_of_the_route_has_a_telegram_entry_point, which refused to
# let this one go out wired to nothing.
# --------------------------------------------------------------------------

class FxAmend(StatesGroup):
    awaiting_amount = State()
    awaiting_receives = State()
    awaiting_supplier_rate = State()
    awaiting_client_rate = State()
    awaiting_reason = State()


def _amend_kind_keyboard(order_id: int) -> InlineKeyboardMarkup:
    """The two changes, and they are not variations of each other.

    One the desk decides and the client is told; the other goes back to the
    client to agree. Asking which at the start is what keeps them apart - a
    single "amend" flow would have to guess, and guessing wrong means either
    asking a client about something NexterPay decide, or deciding on their
    behalf about a price.
    """
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="Amount — the supplier is short",
            callback_data=f"fx:amkind:{order_id}:amount",
        )],
        [InlineKeyboardButton(
            text="Rate — the price has moved",
            callback_data=f"fx:amkind:{order_id}:rate",
        )],
        [InlineKeyboardButton(text="Cancel", callback_data="fx:cancel:0")],
    ])


@router.message(cmd.any_case(cmd.AMEND))
async def amend(message: Message, state: FSMContext) -> None:
    """`/npamend` - the figures changed after both sides agreed them."""
    user = message.from_user
    async with session_scope() as session:
        ctx = await staff_context(session, message.chat.id, user.id if user else None)
        if ctx is None:
            await message.reply(
                await refusal_reason(
                    user.id if user else None, session, message.chat.id
                )
            )
            return
        deals = await _open_deals(session, allowed=fx.AMENDABLE)
        markup = _pick_keyboard(deals, "adeal") if deals else None

    if not deals:
        await message.reply(
            "No deal is at a point where its figures can change. That starts "
            "once the order has gone to the client and ends when the money "
            "has moved."
        )
        return

    await state.clear()
    await message.reply("Which deal is changing?", reply_markup=markup)


@router.callback_query(F.data.startswith("fx:adeal:"))
async def amend_pick_deal(query: CallbackQuery, state: FSMContext) -> None:
    order_id = int((query.data or "").split(":")[2])
    await query.answer()
    await _clear_buttons(query)

    async with session_scope() as session:
        order = await session.get(FxOrder, order_id)
        if order is None:
            await state.clear()
            await query.message.answer("That deal no longer exists.")
            return
        reference = order.display_reference

    await state.update_data(amend_order_id=order_id)
    await query.message.answer(
        f"{reference} — what has changed?",
        reply_markup=_amend_kind_keyboard(order_id),
    )


@router.callback_query(F.data.startswith("fx:amkind:"))
async def amend_pick_kind(query: CallbackQuery, state: FSMContext) -> None:
    _, _, order_id, kind = (query.data or "").split(":")
    await query.answer()
    await _clear_buttons(query)

    async with session_scope() as session:
        order = await session.get(FxOrder, int(order_id))
        if order is None:
            await state.clear()
            await query.message.answer("That deal no longer exists.")
            return
        reference = order.display_reference
        was_pays = fx.format_money(order.client_pays)
        pays_currency = order.client_pays_currency or ""
        was_rate = fx.format_money(order.client_rate)
        currency = order.currency_code or ""

    await state.update_data(amend_order_id=int(order_id), amend_kind=kind)

    if kind == "rate":
        await state.set_state(FxAmend.awaiting_supplier_rate)
        await query.message.answer(
            f"{reference} — we were quoting the client {was_rate} "
            f"{currency}.\n\nWhat rate is the supplier giving us now?"
        )
        return

    await state.set_state(FxAmend.awaiting_amount)
    await query.message.answer(
        f"{reference} — the client was sending {was_pays} {pays_currency}. "
        f"What is the new amount?"
    )


@router.message(FxAmend.awaiting_amount)
async def amend_capture_amount(message: Message, state: FSMContext) -> None:
    try:
        amount = fx.parse_amount(message.text or "")
    except fx.FxError as exc:
        await message.reply(explain(exc))
        return
    await state.update_data(amend_pays=str(amount))
    await state.set_state(FxAmend.awaiting_receives)
    await message.reply("And what do they receive now? Amount only.")


@router.message(FxAmend.awaiting_receives)
async def amend_capture_receives(message: Message, state: FSMContext) -> None:
    try:
        receives = fx.parse_amount(message.text or "")
    except fx.FxError as exc:
        await message.reply(explain(exc))
        return
    await state.update_data(amend_receives=str(receives))
    await state.set_state(FxAmend.awaiting_reason)
    await message.reply(
        "Why is it changing? One line — \u201cthe supplier was short\u201d reads very "
        "differently from \u201cwe typed it wrong\u201d in three months."
    )


@router.message(FxAmend.awaiting_supplier_rate)
async def amend_capture_supplier_rate(message: Message, state: FSMContext) -> None:
    try:
        rate = fx.parse_rate(message.text or "")
    except fx.FxError as exc:
        await message.reply(explain(exc))
        return
    await state.update_data(amend_supplier_rate=str(rate))
    await state.set_state(FxAmend.awaiting_client_rate)
    await message.reply("And what are we quoting the client now?")


@router.message(FxAmend.awaiting_client_rate)
async def amend_capture_client_rate(message: Message, state: FSMContext) -> None:
    try:
        rate = fx.parse_rate(message.text or "")
    except fx.FxError as exc:
        await message.reply(explain(exc))
        return
    await state.update_data(amend_client_rate=str(rate))
    await state.set_state(FxAmend.awaiting_reason)
    await message.reply(
        "Why has the price moved? The client is going to be asked to agree a "
        "different rate and will want to know why."
    )


@router.message(FxAmend.awaiting_reason)
async def amend_capture_reason(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    reason = (message.text or "").strip()
    user = message.from_user

    # Claimed before the work. Amending twice would record two changes and
    # leave a client agreeing to a figure that had already moved again.
    await state.clear()

    async with session_scope() as session:
        ctx = await staff_context(session, message.chat.id, user.id if user else None)
        if ctx is None:
            await message.reply("You are not registered as staff.")
            return
        _, actor = ctx
        order = await session.get(FxOrder, data.get("amend_order_id"))
        if order is None:
            await message.reply("That deal no longer exists.")
            return

        try:
            if data.get("amend_kind") == "rate":
                await fx.reprice(
                    session, order,
                    supplier_rate=Decimal(data["amend_supplier_rate"]),
                    client_rate=Decimal(data["amend_client_rate"]),
                    reason=reason, actor=actor,
                )
                outcome = (
                    f"{order.display_reference} repriced. It is back to "
                    f"Rate quoted, so send the client the new rate with "
                    f"/{cmd.QUOTE} — they agree it or they do not."
                )
            else:
                await fx.amend_amount(
                    session, order,
                    client_pays=Decimal(data["amend_pays"]),
                    client_receives=Decimal(data["amend_receives"]),
                    reason=reason, actor=actor,
                )
                outcome = (
                    f"{order.display_reference} amended, and it stays at "
                    f"{order.status.label}. The client has not been asked — "
                    f"tell them with /{cmd.REPLY} in their topic."
                )

            # Whichever it was, the figures the counterparties are looking at
            # are no longer the deal. An order left standing with its Confirm
            # button is an invitation to agree to a number that no longer
            # exists - found live on 4 October, when exactly that happened.
            withdrawn = True
            for side in (FxSide.CLIENT, FxSide.SUPPLIER):
                withdrawn = await fx_relay.withdraw_order(
                    session, gateway(), order, side
                ) and withdrawn
            if not withdrawn:
                outcome += (
                    "\n\n⚠️ I could not take the old order message down. "
                    "Check their group — the previous figures may still be "
                    "showing with a live button."
                )
        except Exception as exc:
            logger.exception("Amendment failed")
            await message.reply(explain(exc))
            return

    await message.reply(outcome)


# --------------------------------------------------------------------------
# `/npsettle` - one payment, pasted as it arrived
#
# NexterPay already send and receive settlements as a block of text. Asking
# them to retype it into a wizard would be slower than what they do now, and
# the thing they complained about was being made to work differently. So the
# block is pasted and read.
#
# Nothing is saved until the desk has seen what the platform made of it. The
# preview is the point of the flow, not a politeness: this attaches payments
# to clients' deals, and a line matched to the wrong one tells a client their
# money has arrived when it has not.
# --------------------------------------------------------------------------

class FxSettle(StatesGroup):
    awaiting_block = State()
    # Asked only when nothing else knows where a line paid out. See
    # `_ask_for_a_missing_country`: this exists because the refusal used to
    # come after the desk had already confirmed, phrased as a question nobody
    # could answer.
    awaiting_country = State()


def settlement_preview(
    matches: list[settlement.Match], stated_total: Decimal | None, tx_hash: str | None
) -> str:
    """What the platform understood, before anything is written down."""
    lines = ["<b>Settlement — nothing saved yet</b>", ""]

    for match in matches:
        if match.matched:
            lines.append(
                f"✅ <b>{_e(match.order.display_reference)}</b> · "
                f"{_e(match.parsed.label)} {fx.format_money(match.parsed.local_amount)}"
                f" / {fx.format_money(match.parsed.rate)} = "
                f"{fx.format_money(match.parsed.computed_usdt)} USDT"
            )
        else:
            lines.append(
                f"⚠️ <b>Line {match.line_number}</b> · "
                f"{_e(match.parsed.label)} "
                f"{fx.format_money(match.parsed.local_amount)} — "
                f"{_e(match.problem or 'could not be matched')}"
            )

    good = [m for m in matches if m.matched]
    expected = settlement.expected_total(settlement.lines_from(matches))
    lines += ["", f"<b>Deals covered:</b> {len(good)} of {len(matches)}"]
    lines.append(f"<b>They come to:</b> {fx.format_money(expected)} USDT")

    if stated_total is not None:
        lines.append(f"<b>Payment says:</b> {fx.format_money(stated_total)} USDT")
        difference = stated_total - expected
        if settlement.is_material(difference):
            # Two phrasings rather than one word slotted into a fixed
            # sentence: "over" and "short" do not take the same preposition,
            # and the single-word version read "over of what these deals come
            # to" every time a payment was too large.
            direction = (
                "short of" if difference < 0 else "more than"
            )
            lines += [
                "",
                f"🔴 <b>The payment is {fx.format_money(abs(difference))} USDT "
                f"{direction} what these deals come to.</b> Worth checking "
                f"before this is recorded.",
            ]

    if tx_hash:
        lines += ["", f"<code>{_e(tx_hash)}</code>"]
    else:
        lines += ["", "<i>No transaction hash in that block.</i>"]

    return "\n".join(lines)


@router.message(cmd.any_case(cmd.SETTLE))
async def settle_block(message: Message, state: FSMContext) -> None:
    """`/npsettle` - paste the settlement the supplier sent."""
    user = message.from_user
    async with session_scope() as session:
        ctx = await staff_context(session, message.chat.id, user.id if user else None)
        if ctx is None:
            await message.reply(
                await refusal_reason(
                    user.id if user else None, session, message.chat.id
                )
            )
            return
        waiting = await _open_deals(
            session, allowed=(FxOrderStatus.AWAITING_SETTLEMENT,)
        )

    if not waiting:
        await message.reply(
            "No deal is waiting on settlement, so there is nothing for a "
            "payment to cover yet."
        )
        return

    await state.clear()
    await state.set_state(FxSettle.awaiting_block)
    await message.reply(
        "Paste the settlement, exactly as it came in — the lines, the total "
        "and the hash.\n\n"
        "Something like:\n"
        "<code>XOF: 20100000/585=34 358,974\n"
        "XAF: 3000000/606=4 950,495\n"
        "= 39 309,469 USDT\n"
        "51c86654…</code>",
        parse_mode="HTML",
    )


@router.message(FxSettle.awaiting_block)
async def settle_capture_block(message: Message, state: FSMContext) -> None:
    await settle_capture_block_from(
        message, state, message.text or message.caption or ""
    )


async def settle_capture_block_from(
    message: Message,
    state: FSMContext,
    pasted: str,
    actor: User | None = None,
) -> None:
    """The settlement flow, given a block from wherever it came.

    Split out so the capture layer can hand over a block the supplier posted
    without a second implementation of any of this. The preview, the matching,
    the discrepancy check and the refusal to choose between two deals are the
    value of this flow; a capture path with its own copy would be a quieter
    way to record a payment, which is the shape of every expensive fault on
    this project.

    `actor` exists because `message` is not always the person's message. When
    the capture layer hands a block over, the message in hand is the **bot's
    own** observation post, and `message.from_user` is therefore the bot -
    which is not staff, so the whole flow refused with "You are not registered
    as staff." Found live on 5 October, the first time anybody tapped Record.

    The lesson is narrow and worth keeping: a message carries two separate
    things - where to reply, and who is asking - and a callback splits them.
    Callers that have a real person pass them in; `message.from_user` is only
    the fallback for the paths where the message genuinely is the person's.
    """
    user = actor or message.from_user

    async with session_scope() as session:
        ctx = await staff_context(session, message.chat.id, user.id if user else None)
        if ctx is None:
            await state.clear()
            await message.reply("You are not registered as staff.")
            return

        try:
            parsed = settlement_text.parse(pasted)
        except settlement_text.SettlementTextError as exc:
            # A block with no lines but a hash in it is not a mistake. The
            # supplier sends the figures and the proof as two messages - it
            # happened that way in their own chat on 1 September - so a desk
            # keeping up with the conversation records one and then the other
            # arrives. Found while testing on 4 October, when exactly this
            # happened by accident.
            loose_hash = settlement_text.find_hash(pasted)
            if loose_hash:
                waiting = await settlement.awaiting_hash(session)
                if not waiting:
                    await state.clear()
                    await message.reply(
                        "That looks like a transaction hash, but every "
                        "settlement already has one. If this is a new "
                        "payment, paste its lines too."
                    )
                    return
                await state.update_data(loose_hash=loose_hash)
                await message.reply(
                    "That is a hash on its own. Which settlement is it for?",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                        *[
                            [InlineKeyboardButton(
                                text=(
                                    f"{record.display_reference} · "
                                    f"{fx.format_money(record.amount_usdt)} USDT"
                                )[:60],
                                callback_data=f"fx:sethash:{record.id}",
                            )]
                            for record in waiting[:8]
                        ],
                        [InlineKeyboardButton(
                            text="Cancel", callback_data="fx:cancel:0"
                        )],
                    ]),
                )
                return
            await message.reply(explain(exc))
            return

        matches = await settlement.match_lines(session, parsed.lines)
        preview = settlement_preview(matches, parsed.stated_total, parsed.tx_hash)

    if not any(match.matched for match in matches):
        await state.clear()
        await say(
            message.reply,
            preview + "\n\n<i>Nothing here matched an open deal, so there is "
            "nothing to record.</i>",
            parse_mode="HTML",
        )
        return

    good = [m for m in matches if m.matched]
    await state.update_data(
        settle_order_ids=[m.order.id for m in good],
        settle_countries=[_country_for_line(m) for m in good],
        settle_references=[m.order.display_reference for m in good],
        settle_amounts=[str(m.parsed.local_amount) for m in good],
        settle_rates=[str(m.parsed.rate) for m in good],
        settle_hash=parsed.tx_hash,
        settle_total=str(parsed.stated_total) if parsed.stated_total else None,
        settle_account=next(
            (m.parsed.account for m in good if m.parsed.account), None
        ),
        settle_preview=preview,
    )

    # A payout has to land somewhere, and `settlement.record` refuses without
    # it. That refusal used to arrive *after* the desk had tapped Record, as
    # "Which country? Two letters, like CI or NG." - which reads like a
    # question, had no state behind it to catch the answer, and left the
    # settlement unrecorded with no way forward. Seen live on 5 October:
    # typing SN did nothing at all.
    #
    # So the question is asked here, where it is a real question, and only
    # when it genuinely cannot be answered from what we already hold.
    if await _ask_for_a_missing_country(message, state):
        return

    await say(
        message.reply, preview,
        parse_mode="HTML",
        reply_markup=_action_keyboard("✅ Record this settlement", "fx:setsave"),
    )


def _country_for_line(match) -> str:
    """Where this line paid out, from whatever already knows.

    Three sources, in the order they deserve trust: the line itself, because
    their blocks label by country ("CI - 50250000/583"); then the deal, which
    was told when the order was built; then the currency, but only when it
    names exactly one country. XOF names eight, so for XOF this gives nothing
    and the desk is asked - which is the correct outcome, not a gap.
    """
    return (
        match.parsed.country_code
        or match.order.country_code
        or corridors.sole_country(match.order.currency_code or "")
        or ""
    )


async def _ask_for_a_missing_country(message: Message, state: FSMContext) -> bool:
    """Ask about the first line with nowhere to land. True if we asked.

    One at a time and named by its deal reference, because a block covering
    four countries is their ordinary case and "which country?" would be an
    impossible question across four lines at once.
    """
    data = await state.get_data()
    countries = list(data.get("settle_countries") or [])
    references = list(data.get("settle_references") or [])

    for index, country in enumerate(countries):
        if country:
            continue
        reference = references[index] if index < len(references) else "this deal"
        await state.set_state(FxSettle.awaiting_country)
        await state.update_data(settle_country_index=index)
        await message.reply(
            f"Which country did {reference} pay into? Two letters — "
            f"SN, CI, CM, NG."
        )
        return True
    return False


@router.message(FxSettle.awaiting_country)
async def settle_capture_country(message: Message, state: FSMContext) -> None:
    """The answer to the question above, and then the next one or the preview."""
    try:
        country = corridors.parse_country_code(message.text or "")
    except corridors.UnknownCountry as exc:
        # Stays in the state deliberately: they are mid-answer, and dropping
        # the whole settlement because somebody typed "Senegal" would make
        # them paste the block again.
        await message.reply(explain(exc))
        return

    data = await state.get_data()
    countries = list(data.get("settle_countries") or [])
    index = data.get("settle_country_index")
    if index is None or index >= len(countries):
        await state.clear()
        await message.reply(
            "That settlement has expired. Paste the block again."
        )
        return

    countries[index] = country
    await state.update_data(settle_countries=countries)

    if await _ask_for_a_missing_country(message, state):
        return

    await state.set_state(FxSettle.awaiting_block)
    await say(
        message.reply, data.get("settle_preview") or "Ready to record.",
        parse_mode="HTML",
        reply_markup=_action_keyboard("✅ Record this settlement", "fx:setsave"),
    )


@router.callback_query(F.data.startswith("fx:sethash:"))
async def settle_attach_hash(query: CallbackQuery, state: FSMContext) -> None:
    """Put a late-arriving hash against a settlement already recorded."""
    settlement_id = int((query.data or "").split(":")[2])
    data = await state.get_data()
    await query.answer()

    loose_hash = data.get("loose_hash")
    if not loose_hash:
        await state.clear()
        await query.message.answer("That hash has already been used, or it expired.")
        return

    await state.clear()
    await _clear_buttons(query)

    async with session_scope() as session:
        ctx = await staff_context(
            session, query.message.chat.id,
            query.from_user.id if query.from_user else None,
        )
        if ctx is None:
            await query.message.answer("You are not registered as staff.")
            return
        _, actor = ctx
        record = await session.get(Settlement, settlement_id)
        if record is None:
            await query.message.answer("That settlement no longer exists.")
            return
        try:
            await settlement.attach_hash(
                session, record, tx_hash=loose_hash, actor=actor
            )
            reference = record.display_reference
            covered = len(await settlement.allocations_of(session, record))
        except Exception as exc:
            logger.exception("Attaching a hash failed")
            await query.message.answer(explain(exc))
            return

    await query.message.answer(
        f"Hash recorded against {reference} and the {covered} deal"
        f"{'' if covered == 1 else 's'} it covers."
    )


@router.callback_query(F.data == "fx:setsave")
async def settle_save(query: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    await query.answer()

    order_ids = data.get("settle_order_ids") or []
    if not order_ids:
        await state.clear()
        await query.message.answer("That settlement has already been recorded, or it expired.")
        return

    # Claimed before the work, like every other door that writes outward.
    await state.clear()
    await _clear_buttons(query)

    async with session_scope() as session:
        ctx = await staff_context(
            session, query.message.chat.id,
            query.from_user.id if query.from_user else None,
        )
        if ctx is None:
            await query.message.answer("You are not registered as staff.")
            return
        _, actor = ctx

        lines = []
        for order_id, country, amount, rate in zip(
            order_ids,
            data.get("settle_countries") or [],
            data.get("settle_amounts") or [],
            data.get("settle_rates") or [],
            strict=False,
        ):
            order = await session.get(FxOrder, order_id)
            if order is None:
                await query.message.answer(
                    "One of those deals no longer exists. Nothing was recorded."
                )
                return
            lines.append(
                settlement.Line(
                    order=order,
                    country_code=country or order.country_code or "",
                    local_amount=Decimal(amount),
                    rate=Decimal(rate),
                )
            )

        total = data.get("settle_total")
        try:
            record = await settlement.record(
                session,
                lines=lines,
                tx_hash=data.get("settle_hash"),
                amount_usdt=Decimal(total) if total else None,
                actor=actor,
                nexterpay_account=data.get("settle_account"),
            )
        except Exception as exc:
            logger.exception("Settlement failed")
            await query.message.answer(explain(exc))
            return

        reference = record.display_reference
        covered = [line.order.display_reference for line in lines]

        # Tell each client their money has gone, with the button that closes
        # the deal.
        #
        # `/nphash` has always done this for a single deal. `/npsettle` - the
        # multi-deal path NexterPay asked for on 3 October, and the one their
        # real traffic actually uses - recorded the payment, moved every order
        # to Awaiting receipt, and told nobody. The desk's book then said
        # "waiting on the client" for a confirmation the client had never been
        # asked for. Found on 6 October, recording the first settlement to get
        # this far.
        #
        # The same `send_settlement` the single-deal path uses, deliberately:
        # a second way of telling a client their money has moved is a second
        # thing to keep true.
        told: list[str] = []
        failed: list[str] = []
        for line in lines:
            try:
                await fx_relay.send_settlement(
                    session, gateway(), line.order, actor=actor,
                    keyboard=receipt_keyboard(line.order.id),
                )
                told.append(line.order.display_reference)
            except Exception:
                # One client's group being unreachable must not cost the
                # others their notice, and must not read as success.
                logger.exception(
                    "Settlement notice failed for %s", line.order.display_reference
                )
                failed.append(line.order.display_reference)

    # The record itself, which is new and is not something the desk typed:
    # a settlement reference that did not exist a moment ago, and the deals
    # it closed out. That survives the quiet rules.
    await query.message.answer(
        f"{reference} recorded against {len(covered)} deal"
        f"{'' if len(covered) == 1 else 's'}: {', '.join(covered)}."
    )

    # The clients we could not reach get their own message rather than a line
    # tacked onto the one above. A warning that shares a message with good
    # news is read as good news, and this is the case where silence would
    # otherwise mean "told" - the one thing the quiet rules cannot allow.
    if failed:
        await query.message.answer(
            f"⚠️ Could not reach the group for {', '.join(failed)}. "
            f"The payment is recorded — they have not been told."
        )


# --------------------------------------------------------------------------
# The outstanding book
# --------------------------------------------------------------------------

# Whose move it is, in the order the desk should read them. Our own move
# first: those are the deals nobody else is going to progress, and a chase
# list that opens with somebody else's homework buries them.
_BOOK_ORDER = ("NexterPay", "Supplier", "Client")

_BOOK_HEADINGS = {
    "NexterPay": "Ours to move",
    "Supplier": "Waiting on suppliers",
    "Client": "Waiting on clients",
}

MARK_STALE = "⏳"
MARK_OVERDUE = "🔴"


def age_text(age: timedelta) -> str:
    """How long, in the shortest honest form.

    Days once there is a day, hours before that, "just now" under the hour.
    Nobody chasing a settlement needs it to the minute, and a column of
    "1 day, 4:17:09" is a column nobody reads.
    """
    days = age.days
    if days >= 1:
        return f"{days}d"
    hours = age.seconds // 3600
    return f"{hours}h" if hours >= 1 else "new"


def book_line(entry: fx.BookEntry, now: datetime) -> str:
    """One deal, as the desk reads it.

    Carries the internal reference, which holds both codes - this is the
    Operations Group and the whole point is to see both sides at once. It
    carries no rate, on either side. The book is about time, and a line with a
    rate on it is one forward of a message that should not have one.
    """
    order = entry.order
    marker = ""
    if entry.is_overdue(now):
        marker = f"{MARK_OVERDUE} "
    elif entry.is_stale(now):
        marker = f"{MARK_STALE} "

    # The counterparty we are actually waiting on, so the line names who to
    # chase rather than making the reader decode the reference.
    if entry.waiting_on == "Supplier":
        who = order.supplier_code
    else:
        who = order.client_code

    parts = [
        f"<b>{html.escape(order.display_reference)}</b>",
        html.escape(order.status.label),
        age_text(entry.age(now)),
    ]
    if who:
        parts.append(html.escape(who))
    # Says what the next move is, because "Rate requested" with nobody asked
    # reads like we are owed an answer rather than like we owe a question.
    if entry.needs_a_supplier:
        parts.append("no supplier asked")
    return marker + " · ".join(parts)


def book_text(entries: list[fx.BookEntry], now: datetime) -> str:
    """The whole book, grouped by whose move it is.

    Internal only, and the margin is the reason. A deal's internal reference
    carries both the client's code and the supplier's, which is exactly what
    `client_reference` and `supplier_reference` exist to keep apart. This
    function composes the two together on purpose, so it must never be handed
    to anything that writes to a counterparty - see the structural test in
    tests/test_fx_book.py, which is what holds that rather than this comment.
    """
    if not entries:
        return "Nothing outstanding. Every deal is closed."

    overdue = sum(1 for entry in entries if entry.is_overdue(now))
    header = f"<b>Outstanding book</b> — {len(entries)} open"
    if overdue:
        header += f", {overdue} overdue"

    blocks = [header]
    for waiting_on in _BOOK_ORDER:
        group = [entry for entry in entries if entry.waiting_on == waiting_on]
        if not group:
            continue
        lines = "\n".join(book_line(entry, now) for entry in group)
        blocks.append(f"<b>{_BOOK_HEADINGS[waiting_on]}</b>\n{lines}")

    return "\n\n".join(blocks)


@router.message(cmd.any_case(cmd.BOOK))
async def outstanding_book(message: Message) -> None:
    """`/npbook` - what to do next, oldest first.

    The Operations Group only, and refused rather than trimmed anywhere else.
    Same rule as `/npfx` and for the same reason: the lines carry internal
    references holding both counterparties' codes.
    """
    user = message.from_user
    async with session_scope() as session:
        ctx = await staff_context(session, message.chat.id, user.id if user else None)
        if ctx is None:
            await message.reply(
                await refusal_reason(
                    user.id if user else None, session, message.chat.id
                )
            )
            return
        entries = await fx.outstanding_book(session)
        text = book_text(entries, utcnow())

    # Split rather than truncated: the book is what the desk chases from,
    # and a cut end hides exactly the deals nobody then knows to look for.
    await say(message.reply, text, parse_mode="HTML")


async def start_deal(session, item: WorkItem, actor: Actor) -> FxOrder:
    """Open a deal against a client request. Used by the More menu.

    Kept here rather than in the button handler so it can be called from a
    test, which is the whole reason the last three bugs in this project were
    invisible to 500 passing tests.
    """
    chat = await session.get(Chat, item.source_chat_id)
    if chat is None or chat.kind is not ChatKind.CLIENT or chat.is_supplier:
        raise fx.FxError(
            "An FX deal starts from a client's request. Open it in the "
            "client's topic rather than the supplier's."
        )
    client = await session.get(Client, item.client_id)
    return await fx.open_order(
        session, client=client, client_work_item=item, actor=actor
    )


__all__ = [
    "QUOTABLE",
    "Figures",
    "age_text",
    "book_line",
    "book_text",
    "check_consistent",
    "check_margin",
    "confirm_keyboard",
    "default_account_name",
    "parse_pair",
    "preview_text",
    "quote_preview",
    "receipt_keyboard",
    "reject_prompt",
    "rejectable_sides",
    "router",
    "start_deal",
]
