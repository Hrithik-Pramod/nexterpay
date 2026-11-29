"""The reset script, checked for the things that cannot be undone.

NexterPay asked for a way to empty the platform at the end of testing: every
ticket wiped, the numbering back to the start, and — added on 20 September —
every topic gone from the Operations Groups and the archive too.

There is no test here that runs it. Deleting every topic in every group is not
something to exercise against a fake and call covered, and the parts worth
guarding are properties of the script's shape rather than of its output.

**The one that matters is the order.** The Bot API has no method that lists the
topics in a group — `deleteForumTopic` exists and nothing enumerates them. The
only record of which topics exist is `work_items.topic_id` and
`archive_topic_id`. So if the rows are deleted first, every topic in every
group becomes permanently unreachable: still sitting there, still full of
client conversations, with nothing left that knows their ids. Somebody would
have to clear them by hand, one at a time, for ever.

Topics, then rows. That is what the first test is for.
"""

from __future__ import annotations

import pathlib
import re

import pytest

SOURCE = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "reset_environment.py"


def _source() -> str:
    return SOURCE.read_text(encoding="utf-8")


def test_topics_are_deleted_before_the_rows() -> None:
    """The irreversible ordering, asserted on the source.

    If this ever fails, the script will run to completion, report success, and
    leave every topic on the platform orphaned.
    """
    source = _source()
    topics_at = source.index("await gateway.delete_topic(")
    rows_at = source.index("await session.execute(delete(model))")

    assert topics_at < rows_at, (
        "the database is being wiped before the topics are deleted. "
        "After the wipe nothing knows the thread ids, so every topic in every "
        "group is unreachable and has to be cleared by hand."
    )


def test_the_topic_list_is_read_before_anything_is_deleted() -> None:
    """Same reasoning, one step earlier: the ids have to be in memory before
    the first destructive call."""
    source = _source()
    read_at = source.index("topics = await _topics_to_delete(session)")
    first_delete = min(
        source.index("await gateway.delete_topic("),
        source.index("await session.execute(delete(model))"),
    )
    assert read_at < first_delete


def test_a_dry_run_is_the_default() -> None:
    """Running it with no arguments must change nothing. Somebody will run it
    with no arguments to see what it does — that is what people do with an
    unfamiliar script, and it is the right instinct."""
    source = _source()
    assert 'help=\'The phrase "ERASE <database name>"' in source
    assert "if not live:" in source
    assert "Nothing was changed." in source


def test_the_confirmation_names_the_database() -> None:
    """So that running it against production requires typing production's name.

    A --force flag would be one keystroke away from the wrong environment; a
    phrase that has to name the target is not.
    """
    source = _source()
    assert 'expected = f"ERASE {_database_name()}"' in source
    assert "confirm == expected" in source


def test_the_wipe_list_is_written_out_not_reflected() -> None:
    """A list built from the metadata grows silently when somebody adds a
    table, and silent growth is the last property you want in the thing that
    deletes everything."""
    source = _source()
    assert "WIPE_IN_ORDER = [" in source
    assert "metadata.sorted_tables" not in source
    assert "Base.metadata" not in source


def test_children_are_wiped_before_their_parents() -> None:
    """Otherwise the foreign keys refuse and the script dies halfway, which is
    the worst possible moment: topics already gone, rows still there."""
    source = _source()
    block = re.search(r"WIPE_IN_ORDER = \[(.*?)\]", source, re.S).group(1)
    order = [line.strip().rstrip(",") for line in block.strip().splitlines()]

    for child, parent in (
        ("Attachment", "Message"),
        ("Message", "WorkItem"),
        ("Event", "WorkItem"),
        ("WorkItemLink", "WorkItem"),
        ("BroadcastDelivery", "Broadcast"),
        ("FxOrder", "WorkItem"),
    ):
        assert order.index(child) < order.index(parent), (
            f"{child} must be deleted before {parent}"
        )


def test_what_survives_is_what_they_asked_to_survive() -> None:
    """NexterPay, 20 September: keep the groups, keep the staff and their
    levels. Counterparties only go when asked for explicitly."""
    source = _source()
    block = re.search(r"WIPE_IN_ORDER = \[(.*?)\]", source, re.S).group(1)

    for kept in ("Chat", "Staff", "StaffDepartment", "GroupLead"):
        assert kept not in block, f"{kept} must not be wiped"

    # Clients are removable, but only behind their own flag.
    assert "Client" not in block
    assert "if counterparties:" in source
    assert "delete(Client)" in source


def test_the_counters_go_back_to_the_start() -> None:
    """"Reset the clocks", in their words — the next request reads #1000
    again rather than carrying on from wherever testing finished."""
    source = _source()
    assert "COUNTER_START = 1000" in source
    for counter in ("ReferenceCounter", "FxReferenceCounter"):
        assert counter in source


def test_it_says_what_it_cannot_do() -> None:
    """The General topic cannot be deleted by anyone, and messages sitting in
    a client group are not topics and will not be touched. Both will be
    noticed afterwards by whoever expected a clean slate, so both are written
    down at the top rather than discovered."""
    source = _source()
    # Whitespace-normalised: these sentences are wrapped in the docstring, and
    # a test that breaks when somebody reflows a paragraph is a test that
    # teaches people to stop reflowing paragraphs.
    doc = " ".join(source[: source.index('"""', 3)].split())

    assert "General topic cannot be deleted by anybody" in doc
    assert "ordinary messages in an ordinary group, not topics" in doc


# --------------------------------------------------------------------------
# The gateway it uses, tested by building one
# --------------------------------------------------------------------------
#
# Everything above this line reads the source and matches patterns in it, and
# that is a weakness this suite has been bitten by three times: a guard that
# inspects text accepts anything that looks right. These two run the code.


def test_the_reset_paces_itself_against_telegram() -> None:
    """130 topic deletions, back to back, mostly into two chats.

    Telegram allows roughly twenty operations a minute per chat and answers
    429 beyond that. A 429 in the deletion loop is not a retry-later
    inconvenience: the loop logs it and carries on, and then the database is
    wiped, taking with it the only record of which thread ids existed. The
    topic stays in Telegram for ever with nothing able to address it - which
    this file's own module docstring calls the one thing that cannot be got
    wrong.

    The script used a bare AiogramGateway until 29 November. The dry run on
    the UAT box printed "Topics to delete: 130" the night before go-live, and
    that number is what made it obvious.
    """
    import importlib.util

    from app.services.throttle import ThrottledGateway

    spec = importlib.util.spec_from_file_location(
        "reset_environment",
        pathlib.Path(__file__).resolve().parents[1] / "scripts" / "reset_environment.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    class FakeSettings:
        bot_token = "123456:AAHtesttokentesttokentestt-oken1234567"

    gateway = module._gateway(FakeSettings())

    assert isinstance(gateway, ThrottledGateway), (
        "the reset deletes topics through an unthrottled gateway; a 429 "
        "orphans a topic permanently"
    )
    assert hasattr(gateway, "delete_topic"), (
        "the throttled wrapper does not cover delete_topic, so wrapping it "
        "changes nothing for the only call this script makes"
    )


def test_a_missing_token_stops_it_before_it_deletes_anything() -> None:
    """Refusing early matters here more than it usually does.

    Without a token the topics cannot be deleted, and a run that wiped the
    rows anyway would leave every topic unreachable - the same permanent
    orphaning, reached by a different route.
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "reset_environment",
        pathlib.Path(__file__).resolve().parents[1] / "scripts" / "reset_environment.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    class NoToken:
        bot_token = ""

    with pytest.raises(SystemExit):
        module._gateway(NoToken())


# --------------------------------------------------------------------------
# The wipe list cannot be allowed to go stale
# --------------------------------------------------------------------------

def _reset_module():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "reset_environment",
        pathlib.Path(__file__).resolve().parents[1] / "scripts" / "reset_environment.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# What a reset deliberately keeps. Every one of these is a decision somebody
# made and wrote down in the module docstring: the groups and their
# registration, staff and their levels, counterparties and their codes, the
# imported supplier account registry, the wallet and other settings, and the
# counters, which are reset rather than deleted.
KEPT_ON_PURPOSE = {
    "Chat",
    "Client",
    "Staff",
    "StaffDepartment",
    "GroupLead",
    "SupplierAccount",
    "Setting",
    "ReferenceCounter",
    "FxReferenceCounter",
    "SettlementReferenceCounter",
}


def test_every_table_is_either_wiped_or_deliberately_kept() -> None:
    """The failure that actually happened, in the form that prevents it.

    `WIPE_IN_ORDER` is written out by hand, and the comment above it explains
    why: a list reflected from the metadata quietly grows, and "quietly grows"
    is the last property you want in the thing that deletes everything. That
    reasoning is right and the cost of it is this - the list quietly goes
    *stale* instead.

    Settlements and their allocations were added six weeks after the list was
    written. On 29 November the reset deleted all 130 Telegram topics and then
    failed on a foreign key, which rolled the database back and left the
    topics gone: precisely the state the script is built to avoid.

    So the reflection lives here instead. The script stays explicit; adding a
    table forces a decision in one of these two lists, and the test says which
    table and what the decision is.
    """
    from app.db.models import Base

    module = _reset_module()
    wiped = {model.__name__ for model in module.WIPE_IN_ORDER}
    known = {mapper.class_.__name__ for mapper in Base.registry.mappers}

    unaccounted = known - wiped - KEPT_ON_PURPOSE
    assert not unaccounted, (
        f"{sorted(unaccounted)} is in the database and the reset neither "
        f"wipes it nor keeps it on purpose. Add it to WIPE_IN_ORDER in "
        f"scripts/reset_environment.py, or to KEPT_ON_PURPOSE here if a "
        f"reset should leave it alone."
    )

    vanished = KEPT_ON_PURPOSE - known
    assert not vanished, (
        f"{sorted(vanished)} no longer exists - this list is out of date and "
        f"is hiding whatever replaced it."
    )


def test_the_wipe_order_respects_every_foreign_key() -> None:
    """Children before parents, checked against the real schema.

    `delete(FxOrder)` fails while anything still points at an fx_order, and
    the ordering was being maintained by hand and by memory. This derives the
    constraint from the tables themselves, so a new relationship between two
    tables that are both already in the list is caught too - which hand
    ordering would not be.
    """
    from app.db.models import Base

    module = _reset_module()
    position = {
        model.__tablename__: index
        for index, model in enumerate(module.WIPE_IN_ORDER)
    }

    problems = []
    for table_name, table in Base.metadata.tables.items():
        if table_name not in position:
            continue
        for key in table.foreign_keys:
            parent = key.column.table.name
            if parent in position and position[parent] < position[table_name]:
                problems.append(
                    f"{table_name} points at {parent}, but {parent} is deleted first"
                )

    assert not problems, (
        "the wipe order violates a foreign key:\n  " + "\n  ".join(problems)
    )


def test_all_three_counters_go_back_to_the_start() -> None:
    """A cleared environment must not start at SET-1004.

    Only the request and FX counters were being reset. SET-1003 was issued on
    28 November, so the first settlement after a clean start would have been
    SET-1004 - a reference implying three earlier settlements that nobody can
    find, in the one part of this product that exists to make money
    traceable.
    """
    source = (
        pathlib.Path(__file__).resolve().parents[1] / "scripts" / "reset_environment.py"
    ).read_text()
    counters = re.search(r"for counter in \(([^)]*)\)", source)

    assert counters, "could not find the counter reset"
    for name in ("ReferenceCounter", "FxReferenceCounter", "SettlementReferenceCounter"):
        assert name in counters.group(1), f"{name} is not reset"
