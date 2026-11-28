"""Input that is wrong in a way nobody can see.

Every other adversarial test in this suite attacks something a reader would
notice: a command in the wrong room, a figure out by a thousand, HTML in a
name. This file is about the opposite - text that renders on screen exactly
like the text it is impersonating, so that no amount of care from the desk or
the client catches it.

Swept on 28 November, the day before go-live, because the two bugs found that
morning were both of this shape: two number parsers disagreeing about a comma,
and `parse_pair` reading the second word of `35 000 USDT` as a currency. Both
survived for weeks because the screen looked right.

The one that mattered:

    parse_currency_code("ІNR")   # Cyrillic І

`str.isalpha()` is true of Cyrillic and Greek, so this was accepted, and the
code it returns is not `INR`. The deal prices, orders and confirms perfectly -
the preview shows `ІNR`, the desk confirms because it looks right, the client
is told `ІNR`. Then at settlement `corridors` is keyed on ASCII `INR`, the
line `IN 3158750/89,50` does not match the deal it belongs to, and the deal
sits at Awaiting settlement after the money has moved, with nothing visibly
wrong with it anywhere. `/npbook` would also carry two currencies that render
identically as two separate buckets.

This arrives by paste, not by typing. A counterparty's WhatsApp message copied
into the order flow brings whatever characters it was written with.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.bot.handlers.fx import parse_pair
from app.domain import corridors, fx
from app.domain import settlement_text as text

# --------------------------------------------------------------------------
# Currency codes: the alphabet is part of the check
# --------------------------------------------------------------------------

LOOKALIKES = [
    pytest.param("ІNR", id="cyrillic-I"),
    pytest.param("IНR", id="cyrillic-N"),
    pytest.param("ΙNR", id="greek-Iota"),
    pytest.param("ＵＳＤ", id="fullwidth-USD"),
    pytest.param("USД", id="cyrillic-D"),
]


@pytest.mark.parametrize("typed", LOOKALIKES)
def test_a_currency_code_must_be_ascii_letters(typed) -> None:
    """The finding, stated as the rule that fixes it.

    Not "ІNR is refused" alone - the point is that three-letter-ness is not
    the whole of the check, and `isalpha()` alone has been the whole of it.
    """
    with pytest.raises(fx.FxError):
        fx.parse_currency_code(typed)


@pytest.mark.parametrize("typed", LOOKALIKES)
def test_a_lookalike_cannot_reach_the_order_flow_either(typed) -> None:
    """The door it would actually come through, which is a different one.

    Writing this test is what found that `parse_pair` does not call
    `parse_currency_code` at all, and had its own copy of the same weak check.
    It cannot call it: `parse_currency_code` enforces three letters, which is
    ISO 4217 and therefore excludes USDT, and USDT is one side of nearly every
    order this desk writes. So fixing the domain function alone would have
    left the order flow - the place a pasted counterparty message actually
    lands - exactly as it was, while the test suite went green.

    That is the fault this product keeps having: a thing fixed where it was
    noticed rather than everywhere it lives.
    """
    with pytest.raises(fx.FxError):
        parse_pair(f"35 000 {typed}")


def test_the_real_codes_still_pass() -> None:
    """A guard that refuses too much is a different outage, not a fix."""
    for good in ("INR", "inr", " ngn ", "XOF", "XAF", "EUR"):
        assert fx.parse_currency_code(good) == good.strip().upper()

    # The order flow's own rule, which is wider on purpose: USDT is four
    # letters and is one side of nearly every deal here.
    for good in ("USDT", "usdt", "INR", "EUR", "XOF"):
        assert parse_pair(f"35 000 {good}") == (Decimal("35000"), good.upper())


def test_a_lookalike_currency_has_no_corridor() -> None:
    """Why the lookalike is expensive rather than merely untidy.

    Stated as a test so the connection is recorded: the corridor table is
    ASCII, and nothing downstream of the order flow would ever match a deal
    booked on a Cyrillic code. This is the failure the refusal above prevents.
    """
    assert corridors.countries_for("ІNR") == ()
    assert corridors.countries_for("INR") == ("IN",)


# --------------------------------------------------------------------------
# Digits: an amount is written in ASCII
# --------------------------------------------------------------------------

@pytest.mark.parametrize("typed", [
    pytest.param("١٢٣", id="arabic-indic"),
    pytest.param("३٥", id="mixed-devanagari-and-arabic-indic"),
    pytest.param("３５０００", id="fullwidth"),
    pytest.param("৩৫", id="bengali"),
])
def test_an_amount_written_in_other_digits_is_refused(typed) -> None:
    """`Decimal` reads all of these. The desk cannot.

    `३٥` is Devanagari three beside Arabic-Indic five - a string no reader of
    either script can make sense of, which `Decimal` turns into 35 without
    comment. The preview does show the normalised figure, so this is not the
    silent-misreading class; it is refused because a zero-width space in the
    same position was already refused, and accepting one invisible intruder
    while refusing another is a rule nobody can hold in their head.
    """
    with pytest.raises(text.SettlementTextError):
        text.parse_figure(typed)
    with pytest.raises(fx.FxError):
        fx.parse_amount(typed)


@pytest.mark.parametrize("typed,expected", [
    pytest.param("35 000", "35000", id="nbsp"),
    pytest.param("35 000", "35000", id="narrow-nbsp"),
    pytest.param("3 158 750", "3158750", id="nbsp-grouped-like-their-blocks"),
    pytest.param("1 089,50", "1089.50", id="nbsp-with-a-european-decimal"),
])
def test_the_space_characters_a_paste_really_carries_still_work(typed, expected) -> None:
    """The limit of the rule above, and the reason it is drawn at digits.

    Non-breaking and narrow non-breaking spaces are how Word, Excel and
    several phone keyboards group thousands. They arrive in real pastes
    constantly and mean exactly what an ordinary space means here. Refusing
    them would make this guard a daily obstruction, which is how guards get
    removed.
    """
    assert text.parse_figure(typed) == Decimal(expected)
    assert fx.parse_amount(typed) == Decimal(expected)


@pytest.mark.parametrize("typed", [
    pytest.param("35​000", id="zero-width-space"),
    pytest.param("35‏000", id="rtl-mark"),
    pytest.param("‮05.98‬", id="rtl-override-reversing-the-figure"),
    pytest.param("−5", id="unicode-minus"),
    pytest.param("1⁄2", id="fraction-slash"),
    pytest.param("3⁵", id="superscript"),
    pytest.param("Ⅷ", id="roman-numeral"),
])
def test_invisible_and_decorative_characters_are_refused(typed) -> None:
    """Already true before the change; asserted so it stays true.

    The RTL override is the sharpest of these: `‮05.98‬` displays
    right-to-left, so a figure that reads 89.50 on screen is not 89.50 in the
    string. A rate is the one number on this desk where that is worth money.
    """
    with pytest.raises(fx.FxError):
        fx.parse_amount(typed)


def test_a_country_code_must_be_ascii_too() -> None:
    """The same question asked of the other code the desk types.

    Already safe, because `parse_country_code` checks membership of the
    corridor table rather than checking shape - a Cyrillic `ІN` is simply not
    in it. Worth a test because that safety is incidental to how the function
    is written, and someone relaxing it into a shape check later would be
    reintroducing the currency bug in the other half of the pair.
    """
    with pytest.raises(corridors.UnknownCountry):
        corridors.parse_country_code("ІN")
    assert corridors.parse_country_code("in") == "IN"
