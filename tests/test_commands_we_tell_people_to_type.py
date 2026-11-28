"""Every command named in a message or a document must exist.

NexterPay asked for the underscores to go on 3 September, having lived with
`/np_raise` for a week. The commands were renamed that day. Three messages
and four documents were not, and nobody noticed for three months, because a
command that does not exist produces no error - Telegram simply does not
deliver it, and the bot says nothing.

So the desk reads

    No counterparties have codes yet - set one with /np_setcode

types exactly that, gets silence, and has no way to tell the difference
between a command that does not exist, a bot that is down, a permission they
lack, and a bug. That is the failure this platform has a whole test file
about, arriving through the documentation instead of the code.

Found on 28 November, the day before go-live, reading DEPLOY.md to write the
production runbook. The deployment guide told whoever stood up the server to
send `/np_register_ops`, `/np_register_client` and `/np_adduser` - the first
three commands anybody would type on a new box, none of which exist.

This checks both: strings the platform sends, and the documents people follow.
"""

from __future__ import annotations

import ast
import pathlib
import re

import pytest

from app.bot import commands as cmd

ROOT = pathlib.Path(__file__).resolve().parents[1]

# Anything that looks like one of our commands.
LOOKS_LIKE_OURS = re.compile(r"/(np[A-Za-z_]*)")

KNOWN = {name.lower() for name in cmd.ALL}

# Placeholders in help text and prompts - `/npadduser <role>` is a shape, not
# a command, and `/np` on its own is the front door.
PLACEHOLDERS = {"np"}


def _named_in(text: str) -> set[str]:
    return {
        m.group(1).lower()
        for m in LOOKS_LIKE_OURS.finditer(text)
    } - PLACEHOLDERS


def _sources() -> list[pathlib.Path]:
    return sorted(
        [*(ROOT / "app").rglob("*.py"), *(ROOT / "scripts").glob("*.py")]
    )


def _documents() -> list[pathlib.Path]:
    return sorted(
        [*(ROOT / "docs").glob("*.md"), ROOT / "README.md"]
    )


def test_there_is_something_to_check() -> None:
    assert _sources() and _documents()
    assert "npsetcode" in KNOWN, "the command list itself has moved"


@pytest.mark.parametrize(
    "path", _sources(), ids=lambda p: str(p.relative_to(ROOT))
)
def test_no_message_names_a_command_that_does_not_exist(path) -> None:
    """Strings the platform sends, not docstrings.

    A docstring saying `/np_assign` is stale and harmless - nobody reads it
    but us. A string handed to `message.reply` is an instruction, and a
    person will type it exactly as written.
    """
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source)

    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module)
        ):
            text = ast.get_docstring(node, clean=False)
            if text:
                docstrings.add(text)

    unknown: dict[int, set[str]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        if node.value in docstrings:
            continue
        missing = _named_in(node.value) - KNOWN
        if missing:
            unknown.setdefault(node.lineno, set()).update(missing)

    assert not unknown, (
        f"{path.relative_to(ROOT)} tells somebody to type a command that does "
        f"not exist: { {k: sorted(v) for k, v in unknown.items()} }. They will "
        f"type it, get silence, and have no way to tell that from the bot "
        f"being down."
    )


@pytest.mark.parametrize(
    "path", _documents(), ids=lambda p: str(p.relative_to(ROOT))
)
def test_no_document_names_a_command_that_does_not_exist(path) -> None:
    """The deployment guide is read once, by somebody under time pressure,
    on a server that does not work yet. It is the worst place for a command
    that silently does nothing."""
    missing = _named_in(path.read_text(encoding="utf-8")) - KNOWN
    assert not missing, (
        f"{path.relative_to(ROOT)} documents commands that do not exist: "
        f"{sorted(missing)}"
    )
