"""Everything this application does to Telegram goes through here.

One boundary, for two reasons. The relay can be tested exhaustively against
`FakeGateway` without a token or a network, and the rate limiter in
`app.services.throttle` has a single place to wrap.

No module outside `app/services` and `app/bot` should import aiogram.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from aiogram.exceptions import TelegramBadRequest

# Telegram assigns a topic colour at random when none is given, so the dots
# beside each topic in the list mean nothing at all. Fixing them to one
# colour leaves the traffic light in the title as the only thing in that
# list carrying information. The colour must come from Telegram's own
# palette; this is its light blue.
NEUTRAL_TOPIC_COLOUR = 0x6FB9F0



logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SentMessage:
    """What we need back after sending: the id, so a client reply that points
    at this message can be resolved to its work item."""

    chat_id: int
    message_id: int


@runtime_checkable
class TelegramGateway(Protocol):
    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        thread_id: int | None = None,
        reply_to_message_id: int | None = None,
        reply_markup: Any | None = None,
        # Off by default on purpose. Most of what this bot sends is text a
        # client or staff member typed, and a stray "<" in it would either be
        # swallowed as markup or rejected outright by Telegram. Only callers
        # that build their own markup - and escape everything they interpolate
        # - should turn this on.
        parse_mode: str | None = None,
    ) -> SentMessage: ...

    async def send_file(
        self,
        chat_id: int,
        file_id: str,
        kind: str,
        *,
        thread_id: int | None = None,
        caption: str | None = None,
    ) -> SentMessage:
        """Relay a file by `file_id`.

        Deliberately never downloads. The Bot API caps downloads at 20 MB but
        places no such limit on re-sending a file we already have an id for, so
        attachments of any size pass through.
        """
        ...

    async def edit_message_text(
        self, chat_id: int, message_id: int, text: str, *,
        reply_markup: Any | None = None, parse_mode: str | None = None,
    ) -> None: ...

    async def create_topic(self, chat_id: int, name: str) -> int: ...

    async def close_topic(self, chat_id: int, thread_id: int) -> None: ...

    async def hide_general_topic(self, chat_id: int) -> None: ...

    async def rename_topic(self, chat_id: int, thread_id: int, name: str) -> None: ...

    async def reopen_topic(self, chat_id: int, thread_id: int) -> None: ...

    async def delete_topic(self, chat_id: int, thread_id: int) -> None: ...

    async def forward_message(
        self, chat_id: int, from_chat_id: int, message_id: int,
        *, thread_id: int | None = None,
    ) -> None: ...

    async def delete_message(self, chat_id: int, message_id: int) -> None: ...

    async def edit_reply_markup(
        self, chat_id: int, message_id: int, reply_markup: Any | None
    ) -> None: ...


# What Telegram says when the topic you are deleting is not there.
#
# Observed, not guessed. `TOPIC_ID_INVALID` is the one it actually returns and
# is the one that was missing; the others are kept because this is cheap and
# because the Bot API's error strings are not a documented, stable contract -
# being generous about "it is already gone" costs nothing, since the worst
# case is that a delete which failed for an unrelated reason is treated as
# done, and the topic is still there to be found.
#
# Matched case-insensitively against the whole message for the same reason.
_ALREADY_GONE = (
    "topic_id_invalid",
    "topic_deleted",
    "message thread not found",
    "not found",
)


def _means_already_gone(exc: Exception) -> bool:
    text = str(exc).lower()
    return any(marker in text for marker in _ALREADY_GONE)


class AiogramGateway:
    """Production implementation."""

    def __init__(self, bot) -> None:  # aiogram.Bot
        self._bot = bot

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        thread_id: int | None = None,
        reply_to_message_id: int | None = None,
        reply_markup: Any | None = None,
        parse_mode: str | None = None,
    ) -> SentMessage:
        msg = await self._bot.send_message(
            chat_id=chat_id,
            text=text,
            message_thread_id=thread_id,
            reply_to_message_id=reply_to_message_id,
            reply_markup=reply_markup,
            parse_mode=parse_mode,
        )
        return SentMessage(chat_id=chat_id, message_id=msg.message_id)

    async def send_file(
        self,
        chat_id: int,
        file_id: str,
        kind: str,
        *,
        thread_id: int | None = None,
        caption: str | None = None,
    ) -> SentMessage:
        senders = {
            "photo": self._bot.send_photo,
            "document": self._bot.send_document,
            "video": self._bot.send_video,
            "audio": self._bot.send_audio,
            "voice": self._bot.send_voice,
            "animation": self._bot.send_animation,
        }
        send = senders.get(kind, self._bot.send_document)
        param = kind if kind in senders else "document"
        msg = await send(
            chat_id=chat_id,
            **{param: file_id},
            message_thread_id=thread_id,
            caption=caption,
        )
        return SentMessage(chat_id=chat_id, message_id=msg.message_id)

    async def edit_message_text(
        self, chat_id: int, message_id: int, text: str, *,
        reply_markup: Any | None = None, parse_mode: str | None = None,
    ) -> None:
        await self._bot.edit_message_text(
            chat_id=chat_id, message_id=message_id, text=text,
            reply_markup=reply_markup, parse_mode=parse_mode,
        )

    async def create_topic(self, chat_id: int, name: str) -> int:
        topic = await self._bot.create_forum_topic(
            chat_id=chat_id, name=name[:128], icon_color=NEUTRAL_TOPIC_COLOUR
        )
        return topic.message_thread_id

    async def rename_topic(self, chat_id: int, thread_id: int, name: str) -> None:
        try:
            await self._bot.edit_forum_topic(
                chat_id=chat_id, message_thread_id=thread_id, name=name[:128]
            )
        except TelegramBadRequest as exc:
            # The name is already what we are setting it to. Not a failure.
            if "TOPIC_NOT_MODIFIED" not in str(exc):
                raise
            logger.info("Topic %s in %s already had that name", thread_id, chat_id)

    async def delete_message(self, chat_id: int, message_id: int) -> None:
        # Telegram refuses beyond 48 hours. The caller decides what to say
        # about that, so the error is not swallowed here.
        await self._bot.delete_message(chat_id=chat_id, message_id=message_id)

    async def reopen_topic(self, chat_id: int, thread_id: int) -> None:
        try:
            await self._bot.reopen_forum_topic(
                chat_id=chat_id, message_thread_id=thread_id
            )
        except TelegramBadRequest as exc:
            if "TOPIC_NOT_MODIFIED" not in str(exc):
                raise
            logger.info("Topic %s in %s was already open", thread_id, chat_id)

    async def hide_general_topic(self, chat_id: int) -> None:
        """Take the 'General' tab out of a forum's topic list.

        NexterPay, 20 September, on the archive groups: "does it still need a
        general tab?" It does not - nothing is ever posted there and it sits
        at the front of a list whose whole purpose is closed work.

        Telegram creates General in every forum and it cannot be deleted, only
        hidden. Needs can_manage_topics, which the bot already has in an
        archive group because creating topics needs it too.
        """
        try:
            await self._bot.hide_general_forum_topic(chat_id=chat_id)
        except TelegramBadRequest as exc:
            # Already hidden is the desired state, not a failure.
            logger.info("Could not hide General in %s: %s", chat_id, exc)

    async def close_topic(self, chat_id: int, thread_id: int) -> None:
        try:
            await self._bot.close_forum_topic(chat_id=chat_id, message_thread_id=thread_id)
        except TelegramBadRequest as exc:
            # A topic somebody already closed by hand in Telegram is not an
            # error - the desired state is the current state. Anything else
            # still raises.
            if "TOPIC_NOT_MODIFIED" not in str(exc):
                raise
            logger.info("Topic %s in %s was already closed", thread_id, chat_id)

    async def delete_topic(self, chat_id: int, thread_id: int) -> None:
        """Remove a topic and everything in it.

        Needs `can_delete_messages`, which is a separate right from the one
        that lets the bot create topics - so a bot that has been happily
        opening tickets for weeks can still fail here, and the first anyone
        would know is a topic that never disappears.

        A topic already gone is not an error. The sweep that calls this runs on
        a timer and a timer that failed halfway will run again, so arriving to
        find the work already done is the ordinary case, not a fault.

        That tolerance did not work until 29 November. It tested for
        "TOPIC_DELETED" and "not found", which are not what Telegram says -
        the real answer is

            Bad Request: TOPIC_ID_INVALID

        so every already-deleted topic raised, for as long as this has
        existed. The strings had been guessed from how the API ought to read
        rather than taken from what it returns, and nothing noticed because
        the path only runs on a retry.

        It is not cosmetic. `archive.sweep` deletes a topic after copying a
        ticket into the archive, and only writes `archived_at` once that
        succeeds - so a topic somebody had already removed by hand left its
        ticket failing every fifteen minutes, for ever. The reset script is
        where it surfaced: a second run reported all 130 topics as failures
        and told whoever ran it to go and clear them by hand, when every one
        of them was already gone.
        """
        try:
            await self._bot.delete_forum_topic(
                chat_id=chat_id, message_thread_id=thread_id
            )
        except TelegramBadRequest as exc:
            if not _means_already_gone(exc):
                raise
            logger.info("Topic %s in %s was already gone", thread_id, chat_id)

    async def forward_message(
        self, chat_id: int, from_chat_id: int, message_id: int,
        *, thread_id: int | None = None,
    ) -> None:
        """Move a message into the archive, keeping who said it.

        Forwarded rather than copied, which NexterPay chose on 12 September.
        A copy is the bot saying somebody else's words; a forward carries the
        original author and timestamp, which is the whole point of keeping the
        thing. An archive that attributes every message to the bot answers
        "what was said" and not "who said it", and the second question is the
        one that gets asked six weeks later.

        A message the author has since deleted cannot be forwarded. That is
        logged and skipped rather than raised - one missing line is worth far
        less than the rest of the ticket.
        """
        try:
            await self._bot.forward_message(
                chat_id=chat_id,
                from_chat_id=from_chat_id,
                message_id=message_id,
                message_thread_id=thread_id,
            )
        except TelegramBadRequest as exc:
            logger.info(
                "Could not forward message %s from %s: %s",
                message_id, from_chat_id, exc,
            )

    async def edit_reply_markup(
        self, chat_id: int, message_id: int, reply_markup: Any | None
    ) -> None:
        await self._bot.edit_message_reply_markup(
            chat_id=chat_id, message_id=message_id, reply_markup=reply_markup
        )


@dataclass
class Call:
    method: str
    chat_id: int
    payload: dict


def _button_data(reply_markup: Any | None) -> list[tuple[str, str | None]]:
    """(label, callback_data) for every button, flattened.

    Used only by the fake. Written defensively because it is handed whatever
    a caller passed, including None and ForceReply, and a test double that
    raises while recording is worse than one that records nothing.
    """
    rows = getattr(reply_markup, "inline_keyboard", None)
    if not rows:
        return []
    return [
        (b.text, getattr(b, "callback_data", None)) for row in rows for b in row
    ]


class FakeGateway:
    """Test double. Records everything; invents plausible message ids.

    `messages_to(chat_id)` is what the leak tests assert on - if an internal
    note ever reaches a client chat, it shows up there.
    """

    def __init__(self) -> None:
        self.calls: list[Call] = []
        self.topics: dict[int, list[int]] = {}
        self.topic_names: dict[tuple[int, int], str] = {}
        self.reopened_topics: list[tuple[int, int]] = []
        self.deleted: list[tuple[int, int]] = []
        self.closed_topics: list[tuple[int, int]] = []
        self.hidden_general: list[int] = []
        self.deleted_topics: list[tuple[int, int]] = []
        # (to chat, from chat, message id, thread). The archive tests assert on
        # this: a forwarded message keeps its author, and a copied one does not,
        # so which of the two happened is the whole question.
        self.forwarded: list[tuple[int, int, int, int | None]] = []
        self.edits: dict[int, list[str]] = {}
        # What buttons each message currently carries. Kept as state rather
        # than only as a call log, because the question a test needs to ask is
        # "what is on this message now" - and the answer changes when
        # something else edits it.
        self.markups: dict[int, list[tuple[str, str | None]]] = {}
        self._next_message_id = 1000
        self._next_topic_id = 500
        self.fail_next: Exception | None = None

    def _id(self) -> int:
        self._next_message_id += 1
        return self._next_message_id

    def _maybe_fail(self) -> None:
        if self.fail_next is not None:
            exc, self.fail_next = self.fail_next, None
            raise exc

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        thread_id: int | None = None,
        reply_to_message_id: int | None = None,
        reply_markup: Any | None = None,
        parse_mode: str | None = None,
    ) -> SentMessage:
        self._maybe_fail()
        message_id = self._id()
        self.markups[message_id] = _button_data(reply_markup)
        self.calls.append(
            Call("send_message", chat_id, {
                "text": text,
                "thread_id": thread_id,
                "reply_to_message_id": reply_to_message_id,
                "has_markup": reply_markup is not None,
                "parse_mode": parse_mode,
                "message_id": message_id,
            })
        )
        return SentMessage(chat_id=chat_id, message_id=message_id)

    async def send_file(
        self,
        chat_id: int,
        file_id: str,
        kind: str,
        *,
        thread_id: int | None = None,
        caption: str | None = None,
    ) -> SentMessage:
        self._maybe_fail()
        self.calls.append(
            Call("send_file", chat_id, {
                "file_id": file_id, "kind": kind,
                "thread_id": thread_id, "caption": caption,
            })
        )
        return SentMessage(chat_id=chat_id, message_id=self._id())

    async def edit_message_text(
        self, chat_id: int, message_id: int, text: str, *,
        reply_markup: Any | None = None, parse_mode: str | None = None,
    ) -> None:
        self._maybe_fail()
        self.edits.setdefault(message_id, []).append(text)
        # Editing the text of a message REPLACES its reply markup, so calling
        # this without one takes any buttons off. That is Telegram's actual
        # behaviour and the fake has to have it, because the bug it hides is
        # not hypothetical: on 5 September open_internal attached a keyboard
        # to a header and then called refresh_header three lines later, which
        # stripped it. Every test passed. NexterPay found it in ten minutes by
        # looking at the screen.
        self.markups[message_id] = _button_data(reply_markup)
        # `parse_mode` is recorded for the same reason the markup is: a test
        # can only check what the fake remembers. It was left out, and on
        # 20 September that cost an afternoon - an invariant asserting "if a
        # message carries tags it was sent as HTML" read None for every edit
        # and reported perfectly correct code as broken.
        #
        # A fake that forgets an argument does not make tests pass when they
        # should fail; it makes them fail when they should pass, and sends
        # somebody looking for a bug that is not there.
        self.calls.append(
            Call("edit_message_text", chat_id, {
                "message_id": message_id,
                "text": text,
                "parse_mode": parse_mode,
            })
        )

    async def create_topic(self, chat_id: int, name: str) -> int:
        self._maybe_fail()
        self._next_topic_id += 1
        self.topics.setdefault(chat_id, []).append(self._next_topic_id)
        # Recorded in topic_names as well as in calls. Creating a topic names
        # it, exactly as renaming does, and a fake that only remembers the
        # second one is less faithful than the thing it stands in for - so a
        # test asking "what is this topic called" got nothing back for any
        # topic that had never been renamed.
        self.topic_names[(chat_id, self._next_topic_id)] = name
        self.calls.append(Call("create_topic", chat_id, {"name": name}))
        return self._next_topic_id

    async def rename_topic(self, chat_id: int, thread_id: int, name: str) -> None:
        self._maybe_fail()
        self.topic_names[(chat_id, thread_id)] = name
        self.calls.append(
            Call("rename_topic", chat_id, {"thread_id": thread_id, "name": name})
        )

    async def delete_message(self, chat_id: int, message_id: int) -> None:
        self._maybe_fail()
        self.deleted.append((chat_id, message_id))
        self.calls.append(Call("delete_message", chat_id, {"message_id": message_id}))

    async def reopen_topic(self, chat_id: int, thread_id: int) -> None:
        self._maybe_fail()
        self.reopened_topics.append((chat_id, thread_id))
        self.calls.append(Call("reopen_topic", chat_id, {"thread_id": thread_id}))

    async def hide_general_topic(self, chat_id: int) -> None:
        self._maybe_fail()
        self.hidden_general.append(chat_id)
        self.calls.append(Call("hide_general_topic", chat_id, {}))

    async def close_topic(self, chat_id: int, thread_id: int) -> None:
        self._maybe_fail()
        self.closed_topics.append((chat_id, thread_id))
        self.calls.append(Call("close_topic", chat_id, {"thread_id": thread_id}))

    async def delete_topic(self, chat_id: int, thread_id: int) -> None:
        self._maybe_fail()
        self.deleted_topics.append((chat_id, thread_id))
        self.calls.append(Call("delete_topic", chat_id, {"thread_id": thread_id}))

    async def forward_message(
        self, chat_id: int, from_chat_id: int, message_id: int,
        *, thread_id: int | None = None,
    ) -> None:
        self._maybe_fail()
        self.forwarded.append((chat_id, from_chat_id, message_id, thread_id))
        self.calls.append(
            Call("forward_message", chat_id, {
                "from_chat_id": from_chat_id,
                "message_id": message_id,
                "thread_id": thread_id,
            })
        )

    async def edit_reply_markup(
        self, chat_id: int, message_id: int, reply_markup: Any | None
    ) -> None:
        # The callback data is recorded, not just the fact of a keyboard.
        #
        # Without it a test can only ask "were buttons attached?", and the
        # answer was yes while every one of them pointed at work item zero and
        # did nothing. What a button *says* it will do is the only thing worth
        # asserting about a button.
        self.markups[message_id] = _button_data(reply_markup)
        self.calls.append(
            Call("edit_reply_markup", chat_id, {
                "message_id": message_id,
                "buttons": _button_data(reply_markup),
            })
        )

    # -- assertions helpers -------------------------------------------------

    def messages_to(self, chat_id: int) -> list[str]:
        return [
            c.payload.get("text", "")
            for c in self.calls
            if c.chat_id == chat_id and c.method == "send_message"
        ]

    def files_to(self, chat_id: int) -> list[str]:
        return [
            c.payload["file_id"]
            for c in self.calls
            if c.chat_id == chat_id and c.method == "send_file"
        ]

    def all_text_to(self, chat_id: int) -> str:
        return "\n".join(self.messages_to(chat_id))

    def buttons_on(self, message_id: int) -> list[tuple[str, str | None]]:
        """What this message carries right now, after every edit.

        The only honest way to ask the question. A test that looked at the
        call log would find the moment the buttons were attached and conclude
        they are there, which is exactly the mistake that shipped.
        """
        return self.markups.get(message_id, [])

    def live_buttons_to(self, chat_id: int) -> list[tuple[str, str | None]]:
        """Every button currently on any message in this chat."""
        ids = [
            c.payload["message_id"]
            for c in self.calls
            if c.chat_id == chat_id and c.method == "send_message"
        ]
        return [b for i in ids for b in self.markups.get(i, [])]

    def current_text(self, message_id: int) -> str | None:
        """Latest version of a message, after any edits."""
        edits = self.edits.get(message_id)
        if edits:
            return edits[-1]
        for call in self.calls:
            if call.method == "send_message" and call.payload.get("_id") == message_id:
                return call.payload["text"]
        return None
