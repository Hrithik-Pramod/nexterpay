"""Who may do what, checked as a grid rather than a command at a time.

Two separate properties, and they fail in opposite directions.

**Staff commands must be gated.** Every `/np` command either checks the
person is staff on this desk, or that they are an administrator, or that this
is a client group and they are the client. A command that reaches its work
without passing one of those is open to anybody who can type in a group the
bot is in.

**Counterparty buttons must not be.** The client tapping "Yes, proceed" is
the client; demanding a staff role there would make the button useless. What
those must check instead is the *room*: a callback carries whatever id it was
built with, and one confirmed from the wrong group is not a confirmation.

The second is the one with no natural reminder. A new staff command that
forgets its gate tends to be noticed, because the person writing it is
thinking about permissions. A new counterparty button is written while
thinking about the counterparty, and the room check is a line that is easy
not to write - there is nothing to see when it is missing, because the
button works.

Derived rather than listed. Broadcast hid two faults for weeks behind a role
the desk rarely uses, so "nobody could reach it" is not a reason to leave a
path unchecked - it is the reason to check it here.
"""

from __future__ import annotations

import ast
import pathlib

import pytest

HANDLERS = pathlib.Path("app/bot/handlers")

# Any one of these means the handler has established who is asking.
GATES = (
    "_admin_or_refuse",
    "staff_context",
    "client_context",
    "_may_manage_leads",
    "_resolve",
    "require(",
)

# Callbacks a counterparty taps in their own group. They carry the deal id,
# so the handler must confirm the tap came from the group that deal was sent
# to before acting on it.
COUNTERPARTY_CALLBACKS = (
    "fx:confirm:",
    "fx:receipt:",
    "fx:rateyes:",
    "fx:rateno:",
)


def _functions() -> dict[str, tuple[str, ast.AST]]:
    found = {}
    for path in sorted(HANDLERS.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for fn in ast.walk(tree):
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                found[fn.name] = (path.name, fn)
    return found


FUNCTIONS = _functions()


def _reaches_a_gate(name: str, seen: set[str] | None = None, depth: int = 0) -> bool:
    """Does this handler, or something it calls, establish who is asking?

    Followed through calls because most handlers are two lines that hand off
    to a shared `_start`. A check that only read the handler body would report
    ten commands as ungated, all of them wrong - which is how a guard loses
    the reader's trust and then gets deleted.
    """
    seen = seen or set()
    if name in seen or depth > 3 or name not in FUNCTIONS:
        return False
    seen.add(name)
    _, fn = FUNCTIONS[name]
    body = ast.unparse(fn)
    if any(gate in body for gate in GATES):
        return True
    return any(
        _reaches_a_gate(
            getattr(node.func, "id", None) or getattr(node.func, "attr", "") or "",
            seen,
            depth + 1,
        )
        for node in ast.walk(fn)
        if isinstance(node, ast.Call)
    )


def _command_handlers() -> list[tuple[str, ast.AST]]:
    out = []
    for path in sorted(HANDLERS.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.AsyncFunctionDef):
                continue
            decorators = " ".join(ast.unparse(d) for d in fn.decorator_list)
            if "router.message" in decorators and "any_case" in decorators:
                out.append((f"{path.name}::{fn.name}", fn))
    return out


def _counterparty_handlers() -> list[tuple[str, ast.AST]]:
    out = []
    for path in sorted(HANDLERS.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.AsyncFunctionDef):
                continue
            decorators = " ".join(ast.unparse(d) for d in fn.decorator_list)
            if any(c in decorators for c in COUNTERPARTY_CALLBACKS):
                out.append((f"{path.name}::{fn.name}", fn))
    return out


def test_there_are_commands_and_buttons_to_check() -> None:
    """A loop over nothing passes silently."""
    assert len(_command_handlers()) >= 30, "command handlers have moved"
    assert len(_counterparty_handlers()) >= 3, (
        "counterparty buttons have moved or been renamed, and the room check "
        "below is now guarding nothing"
    )


@pytest.mark.parametrize("case", _command_handlers(), ids=lambda c: c[0])
def test_every_command_establishes_who_is_asking(case) -> None:
    name, fn = case
    assert _reaches_a_gate(fn.name), (
        f"{name} does its work without checking who sent it. Every /np "
        f"command must pass through staff_context, client_context, "
        f"_admin_or_refuse or an explicit role requirement first."
    )


@pytest.mark.parametrize("case", _counterparty_handlers(), ids=lambda c: c[0])
def test_every_counterparty_button_checks_the_room(case) -> None:
    """The deal id in a callback is not proof of anything.

    Without this, a button for one group acted on from another is accepted,
    and the platform records a counterparty agreeing to something they never
    saw.
    """
    name, fn = case

    # The chat id has to appear in a *comparison*, not merely somewhere in
    # the function.
    #
    # The first version of this test asserted the string was present. Blanking
    # the real check to `if False:` left the id in the logging line two rows
    # below, and the test went on passing - a guard reporting green over a
    # handler that would accept a confirmation from any group at all. Caught
    # by mutating the handler and watching, which is the only way to know.
    compared = []
    for node in ast.walk(fn):
        if not isinstance(node, ast.Compare):
            continue
        written = ast.unparse(node)
        if "chat.id" in written:
            compared.append(written)

    assert compared, (
        f"{name} acts on a counterparty callback without comparing the chat "
        f"it arrived from against the group the deal was sent to. A callback "
        f"carries whatever id it was built with; one confirmed from the "
        f"wrong room is not a confirmation."
    )
    assert any("expected" in c or "group" in c for c in compared), (
        f"{name} compares the chat id against something, but not against the "
        f"deal's own group: {compared}"
    )


def test_counterparty_buttons_require_no_staff_role() -> None:
    """The mirror property, and the reason the room check has to carry the
    weight. These are the counterparty acting as themselves - a staff check
    here would refuse the only people who are supposed to tap them.
    """
    for name, fn in _counterparty_handlers():
        body = ast.unparse(fn)
        assert "staff_context" not in body, (
            f"{name} demands a staff role, but it is the button the client or "
            f"supplier taps in their own group"
        )
