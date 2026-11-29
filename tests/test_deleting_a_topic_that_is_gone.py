"""Deleting a topic that is already deleted must be a success.

The gateway has always said so in its docstring and has never done it. It
tested the error text for "TOPIC_DELETED" and "not found"; Telegram actually
answers

    Bad Request: TOPIC_ID_INVALID

so every already-deleted topic raised instead, for as long as the method has
existed. The strings had been guessed from how the API ought to read rather
than copied from what it returns, and nothing noticed because the path only
runs on a retry - and retries are exactly the case nobody exercises.

It surfaced on 29 November running the environment reset twice: the second
run reported all 130 topics as failures and told whoever ran it that they
would have to clear them by hand, when every one of them was already gone.
The quieter cost was in `archive.sweep`, which deletes a topic after copying a
ticket to the archive and only writes `archived_at` once that succeeds. A
topic somebody had removed by hand left its ticket retrying every fifteen
minutes, for ever.

These tests drive the method with a bot that raises what Telegram really
raises. The previous test for this behaviour did not exist; had it been
written against the strings in the code rather than against the wire, it
would have passed throughout.
"""

from __future__ import annotations

import pytest
from aiogram.exceptions import TelegramBadRequest

from app.services.gateway import AiogramGateway


class FakeBot:
    """Raises on delete_forum_topic, like Telegram does."""

    def __init__(self, message: str | None) -> None:
        self._message = message
        self.calls = 0

    async def delete_forum_topic(self, **kwargs) -> None:
        self.calls += 1
        if self._message is not None:
            raise TelegramBadRequest(method=_AnyMethod(), message=self._message)


class _AnyMethod:
    """aiogram wants the method object that failed; nothing here reads it."""

    def __repr__(self) -> str:
        return "deleteForumTopic"


@pytest.mark.asyncio
@pytest.mark.parametrize("message", [
    pytest.param("Bad Request: TOPIC_ID_INVALID", id="what-telegram-really-says"),
    pytest.param("Bad Request: TOPIC_DELETED", id="topic-deleted"),
    pytest.param("Bad Request: message thread not found", id="thread-not-found"),
])
async def test_a_topic_already_gone_is_not_an_error(message) -> None:
    """The first case is the one that was broken, and it is the only one
    Telegram has ever actually sent."""
    gateway = AiogramGateway(FakeBot(message))

    await gateway.delete_topic(-1001234567890, 42)


@pytest.mark.asyncio
async def test_a_real_failure_still_raises() -> None:
    """Tolerance must not become silence.

    `can_delete_messages` is a separate right from the one that lets the bot
    create topics, so a bot that has been opening tickets happily for weeks
    can still be refused here - and that must be heard, because the symptom
    is a topic that never disappears.
    """
    gateway = AiogramGateway(FakeBot("Bad Request: not enough rights"))

    with pytest.raises(TelegramBadRequest):
        await gateway.delete_topic(-1001234567890, 42)


@pytest.mark.asyncio
async def test_the_ordinary_case_still_deletes() -> None:
    bot = FakeBot(None)
    gateway = AiogramGateway(bot)

    await gateway.delete_topic(-1001234567890, 42)

    assert bot.calls == 1
