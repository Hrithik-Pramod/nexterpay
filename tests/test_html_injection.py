"""What happens when somebody types an angle bracket.

Most of what this platform sends goes out with `parse_mode="HTML"`, and most
of it is built around words a person typed - a client's message, a desk
member's reply, a Telegram display name somebody chose themselves. Telegram
parses that HTML, and it is strict: a message containing an unbalanced `<`
is **rejected outright**, not rendered oddly. The send raises, and the person
who typed it sees nothing arrive.

So the failure is not cosmetic and it is not a security curiosity. It is a
client writing

    is the rate < 600 today?

and their message silently failing to reach the desk, or a reply silently
failing to reach them. Nobody is told. It looks exactly like the platform
being quiet, which is a thing it is designed to be.

A display name is the nastier case, because it is chosen rather than typed in
passing and it rides along on every message that mentions the person. One
staff member calling themselves `<b>` would break every mention of them until
somebody worked out why.

These tests feed the real composing functions real payloads and check what
comes back. They do not inspect the source: `_e()` being called somewhere in
a function says nothing about whether it was called on the part that matters.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.services import relay

# Angle brackets, an ampersand, a tag Telegram knows and one it does not.
NASTY = '<b>bold</b> & <a href="x">link</a> <script>alert(1)</script> 5 < 6'


def _escaped(rendered: str, payload: str = NASTY) -> None:
    """Nothing from the payload survives as live markup."""
    assert "<script" not in rendered, (
        f"a tag the person typed reached the message intact:\n{rendered}"
    )
    assert "<a href=\"x\"" not in rendered, (
        f"a link the person typed reached the message intact:\n{rendered}"
    )
    assert "&lt;" in rendered, (
        f"nothing was escaped at all, so this text was never passed through "
        f"_e() on the way out:\n{rendered}"
    )
    # The one that actually bites in practice: a lone `<` in ordinary prose.
    assert "5 &lt; 6" in rendered, (
        f"'5 < 6' was sent unescaped. Telegram rejects the whole message, so "
        f"it never arrives and nobody is told:\n{rendered}"
    )


def test_a_reply_to_a_client_escapes_what_the_desk_typed() -> None:
    _escaped(relay.staff_reply_text("ACME-1042", NASTY, sender="Peter"))


def test_a_reply_escapes_the_senders_name_too() -> None:
    """A display name is chosen, not typed in passing, and rides every
    message that names the person."""
    rendered = relay.staff_reply_text(
        "ACME-1042", "the rate is fine", sender="<b>Peter"
    )
    assert "<b>Peter" not in rendered, rendered
    assert "&lt;b&gt;Peter" in rendered, rendered


def test_an_outbound_opening_escapes_the_body() -> None:
    item = SimpleNamespace(
        client_reference="ACME-1042",
        display_reference="ACME-1042",
        subject="a question",
        raised_by_us=True,
    )
    _escaped(relay.outbound_opening_text(item, NASTY))


def test_an_outbound_opening_escapes_the_subject() -> None:
    item = SimpleNamespace(
        client_reference="ACME-1042",
        display_reference="ACME-1042",
        subject=NASTY,
        raised_by_us=True,
    )
    _escaped(relay.outbound_opening_text(item, "please quote"))


def test_a_mention_escapes_the_display_name() -> None:
    """Inside an `<a>` tag, which is the worst place for a raw bracket."""
    rendered = relay.mention_for(
        SimpleNamespace(display_name='<b>x</b>" onclick="', telegram_user_id=42)
    )
    assert rendered.startswith('<a href="tg://user?id=42">')
    assert "<b>" not in rendered, rendered
    assert "&lt;b&gt;" in rendered, rendered


def test_a_mention_with_no_telegram_id_still_escapes() -> None:
    """The fallback path renders a bare name into the same HTML message."""
    rendered = relay.mention_for(
        SimpleNamespace(display_name="<script>x</script>", telegram_user_id=None)
    )
    assert "<script" not in rendered, rendered
    assert "&lt;script&gt;" in rendered, rendered


@pytest.mark.parametrize("subject", [
    "is the rate < 600 today?",
    "P&L for the week",
    "<",
    "&",
    "a > b > c",
])
def test_ordinary_punctuation_survives_as_text(subject) -> None:
    """These are not attacks. They are how people write.

    Every one of them would have had Telegram reject the message if it went
    out raw, and the `<` case is the one a trading desk types without
    thinking.
    """
    item = SimpleNamespace(
        client_reference="ACME-1042",
        display_reference="ACME-1042",
        subject=subject,
        raised_by_us=True,
    )
    rendered = relay.outbound_opening_text(item, "body")
    for raw, entity in (("<", "&lt;"), (">", "&gt;"), ("&", "&amp;")):
        if raw in subject:
            assert entity in rendered, (
                f"{raw!r} from the subject was not escaped: {rendered!r}"
            )


def test_the_subject_is_stripped_and_escaped_in_that_order() -> None:
    """Both, not one.

    `outward_subject_text` removes our shorthand and `_e` escapes what is
    left. A subject of `#BBS <b>urgent` has to lose the code *and* the
    bracket; doing one and forgetting the other is how a fix for one of them
    quietly undoes the other.
    """
    item = SimpleNamespace(
        client_reference="ACME-1042",
        display_reference="ACME-1042",
        subject="#BBS <b>urgent",
        raised_by_us=True,
    )
    rendered = relay.outbound_opening_text(item, "body")
    assert "#BBS" not in rendered, rendered
    assert "<b>urgent" not in rendered, rendered
    assert "&lt;b&gt;urgent" in rendered, rendered
