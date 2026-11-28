"""The same figure, typed twice, must mean the same thing twice.

NexterPay write numbers the European way. Their settlement blocks - the ones
this platform was built to read - look like this, and this is a real one:

    XOF: 20100000/585=34 358,974
    = 39 309,469 USDT

Space groups the thousands, comma is the decimal point.

Until 28 November there were two number parsers in this product and they
disagreed about what a comma was. `settlement_text.parse_figure` was written
against their real traffic and read `34 358,974` as thirty-four thousand.
`fx.parse_amount` stripped commas and spaces as though every number were
Anglo, and read the same string as **thirty-four million**.

So the same person, typing the same figure, got a different number depending
on which command they were in - `/npsettle` correct, `/npordercl` out by a
thousand. Silently, with no refusal, on a figure that goes to a client as a
commitment. It ran both ways: `1.000,50` became `1.00050` and `1,25` became
`125`.

Nothing caught it because each parser had tests, and each set of tests used
the format its author had in mind. No test had ever put one string through
both. That is the only thing this file does.

Found the day before go-live. The rules now live in one place; these tests
exist so they stay there.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.domain import fx
from app.domain import settlement_text as text

# Every one of these is how a person actually writes a number, in one
# convention or the other. None of them is an attack.
REAL = [
    # Straight from their settlement block of 4 October.
    "34 358,974",
    "39 309,469",
    "20100000",
    # European.
    "1.000,50",
    "1,25",
    "4 950,495",
    # Anglo.
    "1,000.50",
    "1,250,000.75",
    "250000",
    # Unambiguous either way.
    "0.5",
    "1 250 000",
    "585",
]


@pytest.mark.parametrize("typed", REAL)
def test_both_parsers_read_it_the_same_way(typed) -> None:
    """The property, stated directly.

    Not "parse_amount returns X" - that is the test each parser already had,
    and having both pass is exactly the state this bug lived in. What matters
    is that they agree.
    """
    assert fx.parse_amount(typed) == text.parse_figure(typed), (
        f"{typed!r} means one thing in the settlement parser and another in "
        f"the order flow. The desk types the same figure into both."
    )


def test_their_own_settlement_figure_is_not_read_as_millions() -> None:
    """The case that was actually wrong, named so it cannot come back.

    `34 358,974` is thirty-four thousand. Read as 34,358,974 it is a USDT
    figure a thousand times too large going to a client as an order.
    """
    assert fx.parse_amount("34 358,974") == Decimal("34358.974")


def test_a_european_decimal_is_not_read_as_thousands() -> None:
    assert fx.parse_amount("1.000,50") == Decimal("1000.50")
    assert fx.parse_amount("1,25") == Decimal("1.25")


def test_an_anglo_thousands_group_still_reads_as_thousands() -> None:
    """The change must not fix one convention by breaking the other.

    `1,250` is the genuinely ambiguous case - 1250 to an English reader,
    1.250 to a European one. Both parsers resolve it the same way, by the
    three-digit rule, and that rule was chosen against real traffic rather
    than invented here.
    """
    assert fx.parse_amount("1,250") == Decimal("1250")
    assert fx.parse_amount("1,250,000.75") == Decimal("1250000.75")


@pytest.mark.parametrize("typed", ["", "   ", "abc", "about 1.2m", "1.2m", "$500"])
def test_things_that_are_not_numbers_are_still_refused(typed) -> None:
    """Being generous about format must not become generous about meaning.

    "about 1.2m" is not a number and must never become one: the value is
    going to a counterparty as a commitment.
    """
    with pytest.raises(fx.FxError):
        fx.parse_amount(typed)


@pytest.mark.parametrize("typed", ["0", "-5", "-1,25"])
def test_an_amount_must_be_more_than_zero(typed) -> None:
    """The one rule the order flow keeps that the settlement parser does not.

    A settlement line of zero is a fact about a payment. An order for zero is
    a mistake, and it is the order flow's job to say so.
    """
    with pytest.raises(fx.FxError):
        fx.parse_amount(typed)


def test_a_rate_is_read_the_same_way_as_an_amount() -> None:
    """`parse_rate` differs only in what its refusal calls the thing.

    Worth asserting because a rate typed `89,50` is the single most likely
    European figure on this desk, and reading it as 8950 would quote a client
    a rate a hundred times out.
    """
    assert fx.parse_rate("89,50") == Decimal("89.50")
    assert fx.parse_rate("89.50") == Decimal("89.50")
    assert fx.parse_rate("1 089,50") == Decimal("1089.50")

    with pytest.raises(fx.FxError) as caught:
        fx.parse_rate("not a rate")
    assert "rate" in str(caught.value), (
        "the refusal should say a rate was wanted, not a number"
    )
