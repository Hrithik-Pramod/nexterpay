"""The one failure that could not announce itself.

Everything else in this product that can go wrong has been made to speak: a
failed send says so, a refused command says why, a settlement that does not
match says what it does not match. The bot stopping was the exception, and it
could not be otherwise, because the thing that would have spoken is the thing
that stopped. Clients would send messages into their groups and get silence,
which looks exactly like a quiet night, and the first anybody would know is a
client asking why nobody answered.

So there are two halves and they are tested differently:

  * `app/services/heartbeat.py` runs inside the bot and writes proof.
  * `scripts/healthcheck.sh` runs on the host under cron, reads how old that
    proof is, and sends the alert with curl.

The script is **executed** here, not read. Every other shell script in this
project is checked structurally because they need Docker and Postgres; this
one needs neither if you give it a directory and `--dry-run`, so there is no
excuse for inspecting its source and hoping. The guards in this suite that
were weaker than their own failure messages were all guards that read source
text instead of running something.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import unquote_plus

import pytest

from app.services import heartbeat

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "healthcheck.sh"


# --------------------------------------------------------------------------
# The bot's half: prove it, then say so - in that order
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_beat_records_the_time(tmp_path) -> None:
    path = tmp_path / "heartbeat"
    when = datetime(2026, 11, 28, 19, 30, tzinfo=UTC)

    async def fine() -> None:
        return None

    await heartbeat.beat(
        ping_telegram=fine, ping_database=fine, path=path, now=lambda: when
    )

    assert path.exists()
    assert "2026-11-28T19:30" in path.read_text()


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", ["telegram", "database"])
async def test_a_beat_writes_nothing_when_something_is_wrong(tmp_path, broken) -> None:
    """The property the whole design rests on.

    A heartbeat written before the checks, or written regardless of them,
    would report health during a database outage - the exact failure it is
    there to find. Asserted by running it rather than by reading the function
    in the order the lines happen to appear.
    """
    path = tmp_path / "heartbeat"

    async def fine() -> None:
        return None

    async def fails() -> None:
        raise RuntimeError("down")

    with pytest.raises(RuntimeError):
        await heartbeat.beat(
            ping_telegram=fails if broken == "telegram" else fine,
            ping_database=fails if broken == "database" else fine,
            path=path,
        )

    assert not path.exists(), (
        "a beat wrote proof of health after a check failed - the health "
        "check outside would read this as a working bot"
    )


@pytest.mark.asyncio
async def test_a_stale_beat_is_replaced_not_appended(tmp_path) -> None:
    """Age is read from the modification time, so the file must be rewritten
    rather than grown, and must never be left half-written for a reader."""
    path = tmp_path / "heartbeat"

    async def fine() -> None:
        return None

    await heartbeat.beat(ping_telegram=fine, ping_database=fine, path=path)
    first = path.read_text()
    time.sleep(0.01)
    await heartbeat.beat(ping_telegram=fine, ping_database=fine, path=path)

    assert path.read_text() != first
    assert len(path.read_text()) < 500
    assert not list(path.parent.glob("*.writing")), "left a temporary file behind"


def test_the_bot_actually_starts_this(tmp_path) -> None:
    """Wired, not merely written.

    A heartbeat module nobody calls is a file that makes the health check
    report a permanently dead bot, which is how a good alert gets switched
    off in its first week.
    """
    source = (Path(__file__).resolve().parents[1] / "app" / "bot" / "main.py").read_text()
    assert "heartbeat.run" in source, "main.py does not start the heartbeat task"


# --------------------------------------------------------------------------
# The host's half: run the script
# --------------------------------------------------------------------------

def run(tmp_path, *args, age_seconds=None, env=None):
    """Run the script against a scratch directory, with a heartbeat of a
    chosen age - or none at all."""
    var = tmp_path / "var"
    var.mkdir(exist_ok=True)
    if age_seconds is not None:
        beat = var / "heartbeat"
        beat.write_text("test\n")
        stamp = time.time() - age_seconds
        os.utime(beat, (stamp, stamp))

    environment = {
        **os.environ,
        "PROJECT_DIR": str(tmp_path),
        "VAR_DIR": str(var),
        "BOT_TOKEN": "test-token",
        "HEALTHCHECK_CHAT_ID": "-1001234567890",
        **(env or {}),
    }
    # A value of None means "not set at all", which is a different thing from
    # empty under `set -u` and is what cron and the real server actually give
    # it. Needed because passing the whole of os.environ means nothing is
    # ever absent, which is how the unbound-variable crash got through.
    environment = {k: v for k, v in environment.items() if v is not None}
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        capture_output=True, text=True, env=environment, cwd=str(tmp_path),
    )


def test_a_missing_heartbeat_is_down_not_fine(tmp_path) -> None:
    """The mistake this file exists to prevent, rebuilt one level up.

    A watcher that treats "no heartbeat yet" as healthy reports green for a
    bot that has never started - which is precisely the silence it was built
    to break, moved from the bot into the thing watching the bot.
    """
    result = run(tmp_path, "--dry-run")

    assert result.returncode == 1
    assert "WOULD SEND" in result.stdout
    assert "never written a heartbeat" in result.stdout


def test_a_fresh_heartbeat_says_nothing(tmp_path) -> None:
    """Quiet when there is nothing to say - the rule from 7 October.

    An alert that also fires when things are fine is an alert that gets
    muted, and a muted alert is worth less than none because it is believed
    to be working.
    """
    result = run(tmp_path, "--dry-run", age_seconds=30)

    assert result.returncode == 0
    assert "WOULD SEND" not in result.stdout


def test_a_stale_heartbeat_raises_the_alarm(tmp_path) -> None:
    result = run(tmp_path, "--dry-run", age_seconds=1200)

    assert result.returncode == 1
    assert "WOULD SEND" in result.stdout
    assert "stopped responding" in result.stdout
    assert "20 minutes" in result.stdout, "the alert should say how long"


def test_it_alerts_once_and_then_stops_repeating(tmp_path) -> None:
    """A message every five minutes until morning is a muted group.

    The state file is what makes this work, so it is tested by running the
    script twice against the same directory - the way cron will.
    """
    first = run(tmp_path, "--dry-run", age_seconds=1200)
    second = run(tmp_path, "--dry-run", age_seconds=1500)

    assert "WOULD SEND" in first.stdout
    assert "WOULD SEND" not in second.stdout
    assert "already alerted" in second.stdout


def test_it_repeats_eventually(tmp_path) -> None:
    """Once and never again is the opposite mistake: an outage that began at
    three in the morning should still be saying so at nine."""
    run(tmp_path, "--dry-run", age_seconds=1200)
    again = run(tmp_path, "--dry-run", age_seconds=1500, env={"REMIND_SECONDS": "0"})

    assert "WOULD SEND" in again.stdout
    assert "ALERT REPEATED" in again.stdout


def test_it_says_when_the_bot_comes_back(tmp_path) -> None:
    """Recovery is news too, and it is the half that is usually forgotten.

    Somebody who was told at 03:10 that the bot was down needs to be told it
    came back without going to look.
    """
    run(tmp_path, "--dry-run", age_seconds=1200)
    recovered = run(tmp_path, "--dry-run", age_seconds=10)

    assert recovered.returncode == 0
    assert "WOULD SEND" in recovered.stdout
    assert "responding again" in recovered.stdout


def test_recovery_reports_the_outage_not_the_delay_in_noticing(tmp_path) -> None:
    """How long it was down, not how long since we mentioned it.

    These are different instants, separated by up to a cron interval and by
    much more when somebody runs the check by hand. Seen live on 28 November:
    a bot that had been down for seven minutes recovered with "after 1
    minute(s)", because the outage was timed from the alert rather than from
    the last heartbeat.

    Somebody reading that line the next morning is working out how much
    traffic was lost. The heartbeat already knows the answer.
    """
    run(tmp_path, "--dry-run", age_seconds=1800)     # noticed 30 minutes in
    recovered = run(tmp_path, "--dry-run", age_seconds=5)

    assert "responding again" in recovered.stdout
    assert "30 minutes" in recovered.stdout, (
        f"the outage was reported as something other than its real length:\n"
        f"{recovered.stdout}"
    )


def test_one_minute_is_not_written_as_1_minute_s(tmp_path) -> None:
    """Small, but this is a message a client-facing desk reads under
    pressure, and "1 minute(s)" reads like a machine shrugging."""
    run(tmp_path, "--dry-run", age_seconds=90)
    # 90s is already stale at the default 300s threshold? No - force it.
    run(tmp_path, "--dry-run", age_seconds=360, env={"STALE_SECONDS": "60"})
    recovered = run(tmp_path, "--dry-run", age_seconds=5, env={"STALE_SECONDS": "60"})

    assert "minute(s)" not in recovered.stdout


def test_recovery_is_announced_once(tmp_path) -> None:
    run(tmp_path, "--dry-run", age_seconds=1200)
    run(tmp_path, "--dry-run", age_seconds=10)
    third = run(tmp_path, "--dry-run", age_seconds=10)

    assert "WOULD SEND" not in third.stdout


def test_status_is_readable_by_a_person(tmp_path) -> None:
    healthy = run(tmp_path, "--status", age_seconds=20)
    assert healthy.returncode == 0
    assert "healthy" in healthy.stdout

    unhealthy = run(tmp_path, "--status", age_seconds=9999)
    assert "NOT HEALTHY" in unhealthy.stdout


def test_the_curl_sends_to_the_chat_the_script_resolved(tmp_path) -> None:
    """A backstop for the two tests below, which need curl and are skipped
    where there is none - python:3.12-slim, which is where this suite runs
    on the server, has no curl.

    Reading source text is exactly what the three weak guards in this suite
    did, so this is a backstop and not the test: `test_a_curl_is_missing_is_
    not_a_silent_failure` covers the missing-curl case by running it, and
    the executed send test below covers the rest wherever curl exists. What
    this adds is that the specific regression which reached the server -
    naming `$HEALTHCHECK_CHAT_ID` rather than the resolved `$chat` - cannot
    come back unnoticed on a machine with no curl.
    """
    body = (Path(__file__).resolve().parents[1] / "scripts" / "healthcheck.sh").read_text()
    sending = [line for line in body.splitlines() if "chat_id=" in line and "curl" not in line]
    sending = [line for line in sending if not line.lstrip().startswith("#")]

    assert sending, "could not find the line that sets chat_id"
    for line in sending:
        assert "${chat}" in line, (
            f"the alert's chat_id does not come from the resolved chat:\n  {line.strip()}"
        )


def test_curl_missing_is_not_a_silent_failure(tmp_path) -> None:
    """A host without curl must say so, not fail at the moment of use.

    Found when the server's own test run - inside python:3.12-slim - could
    not execute the send path at all. The script would have behaved the same
    way on any host without curl: an alert recorded as sent, and nothing
    delivered.
    """
    fake_path = tmp_path / "bin"
    fake_path.mkdir()
    for needed in ("bash", "date", "stat", "mkdir", "cat", "tr", "printf"):
        source = shutil.which(needed)
        if source:
            (fake_path / needed).symlink_to(source)

    var = tmp_path / "var"
    var.mkdir(exist_ok=True)
    beat = var / "heartbeat"
    beat.write_text("test\n")
    stamp = time.time() - 1200
    os.utime(beat, (stamp, stamp))

    result = subprocess.run(
        ["bash", str(SCRIPT)],
        capture_output=True, text=True, cwd=str(tmp_path),
        env={
            "PATH": str(fake_path),
            "PROJECT_DIR": str(tmp_path),
            "VAR_DIR": str(var),
            "BOT_TOKEN": "test-token",
            "HEALTHCHECK_CHAT_ID": "-1001234567890",
        },
    )

    assert result.returncode != 0
    assert "curl is not installed" in result.stderr, result.stderr
    state = var / "healthcheck.state"
    assert not state.exists() or "STATE=down" not in state.read_text(), (
        "recorded the alert as sent when it could not be sent at all"
    )


@pytest.mark.skipif(shutil.which("curl") is None, reason="no curl on this host")
def test_the_alert_is_really_sent_to_the_chat_we_found(tmp_path) -> None:
    """The send path, executed rather than described.

    Every test above this one either passes --dry-run, which returns before
    the curl, or stops at the refusal before it. So the line that actually
    sends the alert had never been run by anything - and when the server ran
    it for the first time, with the bot deliberately stopped, it named
    `$HEALTHCHECK_CHAT_ID` instead of the chat id the lookup had just found.
    Unset on that machine, so `set -u` aborted the script: no alert, and no
    state file either.

    This stands a real HTTP server in front of it and reads what arrives.

    `HEALTHCHECK_CHAT_ID` is deliberately **not set** and the chat id comes
    from the cache instead, so the two possible sources hold different
    values. Without that the test passes against the broken version, because
    `$HEALTHCHECK_CHAT_ID` and `$chat` happen to be equal - which is exactly
    what the first version of this test did, and it is the same fault as the
    three guards in this suite that were weaker than their own failure
    messages.
    """
    received: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - http.server's name
            length = int(self.headers.get("Content-Length", 0))
            received.append(self.rfile.read(length).decode())
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

        def log_message(self, *args) -> None:
            pass

    (tmp_path / "var").mkdir(exist_ok=True)
    (tmp_path / "var" / "healthcheck.chat").write_text("-100777111")

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        result = run(
            tmp_path, age_seconds=1200,
            env={
                "TELEGRAM_API_BASE": f"http://127.0.0.1:{server.server_port}",
                "HEALTHCHECK_CHAT_ID": None,
            },
        )
    finally:
        server.shutdown()

    assert "unbound variable" not in result.stderr, result.stderr
    assert received, f"nothing was sent:\n{result.stdout}\n{result.stderr}"

    body = unquote_plus(received[0])
    assert "chat_id=-100777111" in body, (
        f"the alert went to the wrong chat, or to none:\n{body}"
    )
    assert "stopped responding" in body


@pytest.mark.skipif(shutil.which("curl") is None, reason="no curl on this host")
def test_an_alert_that_did_not_arrive_is_tried_again(tmp_path) -> None:
    """Telegram refusing must not count as having told somebody.

    Without `--fail` curl exits 0 on an HTTP 400, the script carries on and
    writes "down, already alerted" into the state file, and the next tick
    says nothing. The outage is then entirely silent for as long as it lasts,
    which is worse than having no health check, because the health check is
    believed to be working.
    """
    class Refusing(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - http.server's name
            self.send_response(400)
            self.end_headers()
            self.wfile.write(b'{"ok":false,"description":"chat not found"}')

        def log_message(self, *args) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Refusing)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        result = run(
            tmp_path, age_seconds=1200,
            env={"TELEGRAM_API_BASE": f"http://127.0.0.1:{server.server_port}"},
        )
    finally:
        server.shutdown()

    assert result.returncode != 0
    state = tmp_path / "var" / "healthcheck.state"
    assert not state.exists() or "STATE=down" not in state.read_text(), (
        "a refused send was recorded as an alert that had been delivered - "
        "the next tick will stay quiet and the outage goes unreported"
    )


def test_it_survives_cron_s_empty_environment(tmp_path) -> None:
    """Run the way cron runs it, which is not the way a test harness does.

    `set -u` and an *absent* variable is a different thing from `set -u` and
    an empty one, and every test here passed the whole of `os.environ`, so
    nothing was ever absent. The script died on the server at the first
    variable it referenced without a default - on the one run that mattered,
    with the bot already down.

    Cron gives a job almost nothing. This gives it the same.
    """
    var = tmp_path / "var"
    var.mkdir(exist_ok=True)
    beat = var / "heartbeat"
    beat.write_text("test\n")
    stamp = time.time() - 1200
    os.utime(beat, (stamp, stamp))

    result = subprocess.run(
        ["bash", str(SCRIPT), "--dry-run"],
        capture_output=True, text=True, cwd=str(tmp_path),
        env={
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "PROJECT_DIR": str(tmp_path),
            "VAR_DIR": str(var),
        },
    )

    assert "unbound variable" not in result.stderr, result.stderr
    assert "WOULD SEND" in result.stdout, (
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )


def test_status_says_where_the_alert_would_go(tmp_path) -> None:
    """"Healthy" alone lets an unwired alarm sit there looking fine.

    This was not hypothetical: on 28 November the script refused to run on
    the server because nobody had filled in the chat id, while `--status`
    cheerfully reported a healthy bot. The two facts a person needs are
    whether the bot is up and whether anything would tell them if it were
    not, and only one of them was being answered.
    """
    wired = run(tmp_path, "--status", age_seconds=20)
    assert "Alerts go to chat -1001234567890" in wired.stdout

    unwired = run(tmp_path, "--status", age_seconds=20, env={"HEALTHCHECK_CHAT_ID": ""})
    assert "NOWHERE" in unwired.stdout


def test_a_configured_chat_id_wins_over_the_cache(tmp_path) -> None:
    """Explicit configuration must not be quietly overridden by something
    this script worked out for itself three weeks ago."""
    (tmp_path / "var").mkdir(exist_ok=True)
    (tmp_path / "var" / "healthcheck.chat").write_text("-100999999")

    result = run(tmp_path, "--status", age_seconds=20)
    assert "-1001234567890" in result.stdout
    assert "-100999999" not in result.stdout


def test_a_cached_chat_id_is_used_when_nothing_is_configured(tmp_path) -> None:
    """The lookup needs the database, and the alert is most needed when
    things are broken. Once a healthy run has cached the number, a later
    outage does not depend on Postgres answering."""
    (tmp_path / "var").mkdir(exist_ok=True)
    (tmp_path / "var" / "healthcheck.chat").write_text("-100555000")

    result = run(tmp_path, "--status", age_seconds=20, env={"HEALTHCHECK_CHAT_ID": ""})
    assert "Alerts go to chat -100555000" in result.stdout


def test_status_answers_whether_cron_is_running(tmp_path) -> None:
    """Who watches the watcher.

    If cron stops, this script stops, and nothing says so - the one hole in
    the design. It cannot be closed from inside the same script, but it can
    be made answerable in one command instead of requiring somebody to
    reason about it under pressure.
    """
    never = run(tmp_path, "--status", age_seconds=20)
    assert "never run from cron" in never.stdout

    run(tmp_path, "--dry-run", age_seconds=20)
    after = run(tmp_path, "--status", age_seconds=20)
    assert "last ran" in after.stdout


def test_it_refuses_quietly_rather_than_pretending_when_unconfigured(tmp_path) -> None:
    """No chat id means nobody is told. That must be loud, not assumed.

    An unconfigured health check that exits 0 is the worst outcome available
    here: it looks installed, it looks green, and it will never say a word.
    """
    result = run(
        tmp_path, age_seconds=9999,
        env={"HEALTHCHECK_CHAT_ID": "", "BOT_TOKEN": ""},
    )

    assert result.returncode != 0
    assert "HEALTHCHECK_CHAT_ID" in result.stderr
    assert "select telegram_chat_id" in result.stderr, (
        "the refusal should say how to find the chat id, not just name it"
    )
