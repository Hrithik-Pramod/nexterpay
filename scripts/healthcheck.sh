#!/usr/bin/env bash
#
# Say something when the bot stops.
#
#     bash scripts/healthcheck.sh             # check, and alert if needed
#     bash scripts/healthcheck.sh --dry-run   # say what it would send, send nothing
#     bash scripts/healthcheck.sh --status    # one line, for a human
#
# Runs from the host's cron, in no container, and talks to Telegram directly
# with curl. That is the entire point: the thing that would have told you the
# bot is down is the bot, so the check cannot be part of it. It reads the
# heartbeat file the bot rewrites every minute (app/services/heartbeat.py) and
# alerts when it goes stale.
#
# Install:
#
#     */5 * * * * cd /root/nexterpay && bash scripts/healthcheck.sh >> /var/log/nexterpay-health.log 2>&1
#
# Three things it deliberately does:
#
#   * A missing heartbeat counts as down, not as fine. "Never written" and
#     "working" must never produce the same answer - that is the failure mode
#     this whole file exists to prevent, and it would be comic to rebuild it
#     here.
#
#   * It alerts once when the bot goes down and once when it comes back, then
#     repeats at most hourly while it is still down. An alert per cron tick is
#     an alert nobody reads by breakfast.
#
#   * It sends with the bot's own token. Telegram does not care that our
#     process has stopped; the API is still there and the token still works.
#     The only outage this cannot report is a revoked token, and nothing could.
#
# What it does NOT cover, written here rather than left to be discovered: if
# cron itself stops, nobody is watching the watcher. `--status` prints when
# this last ran so that is answerable, but it is a question somebody has to
# think to ask.

set -euo pipefail

PROJECT_DIR="${PROJECT_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
cd "$PROJECT_DIR"

VAR_DIR="${VAR_DIR:-${PROJECT_DIR}/var}"
HEARTBEAT_FILE="${HEARTBEAT_FILE:-${VAR_DIR}/heartbeat}"
STATE_FILE="${STATE_FILE:-${VAR_DIR}/healthcheck.state}"
LAST_RUN_FILE="${LAST_RUN_FILE:-${VAR_DIR}/healthcheck.lastrun}"

# Five minutes, against a heartbeat written every sixty seconds. Wide enough
# that a slow getMe or a database hiccup does not cry wolf; tight enough that
# a real stop is known about before anybody has typed a message into a group
# and waited.
STALE_SECONDS="${STALE_SECONDS:-300}"

# While it stays down, say so again this often. Not per tick.
REMIND_SECONDS="${REMIND_SECONDS:-3600}"

MODE="check"
case "${1:-}" in
  --dry-run) MODE="dry-run" ;;
  --status)  MODE="status" ;;
  "")        ;;
  *) echo "Usage: bash scripts/healthcheck.sh [--dry-run|--status]" >&2; exit 2 ;;
esac

# shellcheck disable=SC1091
[[ -f .env ]] && set -a && . ./.env && set +a

mkdir -p "$VAR_DIR"

now=$(date +%s)

# --------------------------------------------------------------------------
# How old is the proof?
# --------------------------------------------------------------------------
# `age` is seconds; `reason` is what a person needs to be told.
if [[ -f "$HEARTBEAT_FILE" ]]; then
  age=$(( now - $(stat -c %Y "$HEARTBEAT_FILE") ))
  if (( age <= STALE_SECONDS )); then
    healthy=1
    reason="last beat ${age}s ago"
  else
    healthy=0
    reason="no sign of life for $(( age / 60 )) minutes"
  fi
else
  # Missing is down. See the note at the top.
  age=-1
  healthy=0
  reason="the bot has never written a heartbeat"
fi

# `--status` is handled below rather than here, because it reports where the
# alert would go and that needs `where_to_send`, which is defined further
# down. Worth the awkwardness: "healthy, and the alarm is wired to this
# group" is the answer somebody actually wants, and "healthy" alone is the
# answer that lets an unwired alarm sit there looking fine.

# --------------------------------------------------------------------------
# What was it last time?
# --------------------------------------------------------------------------
previous="unknown"
last_alert=0
if [[ -f "$STATE_FILE" ]]; then
  # shellcheck disable=SC1090
  . "$STATE_FILE" || true
  previous="${STATE:-unknown}"
  last_alert="${LAST_ALERT:-0}"
fi

remember() {
  printf 'STATE=%s\nLAST_ALERT=%s\nSINCE=%s\n' "$1" "$2" "$3" > "$STATE_FILE"
}

CHAT_CACHE="${CHAT_CACHE:-${VAR_DIR}/healthcheck.chat}"

where_to_send() {
  # Configured explicitly wins, always.
  if [[ -n "${HEALTHCHECK_CHAT_ID:-}" ]]; then
    printf '%s' "$HEALTHCHECK_CHAT_ID"
    return 0
  fi

  # Otherwise look it up and remember it.
  #
  # Added after watching this refuse to run on the server for want of one
  # number that the database already knows. A health check that needs a
  # manual step before it works is a health check that spends its first
  # fortnight not working, and nobody finds out, because not working looks
  # exactly like nothing being wrong.
  #
  # Cached because the lookup needs the database, and the alert is most
  # needed precisely when things are broken. Once a healthy run has written
  # the cache, a later outage does not depend on Postgres answering.
  if [[ -s "$CHAT_CACHE" ]]; then
    cat "$CHAT_CACHE"
    return 0
  fi

  command -v docker >/dev/null 2>&1 || return 1

  local found
  found=$(docker compose exec -T db psql -U "${POSTGRES_USER:-nexterpay}" \
            -d "${POSTGRES_DB:-nexterpay_ops}" -tAc \
            "select telegram_chat_id from chats
              where kind::text = 'operations'
              order by (department::text = 'finance') desc, id
              limit 1;" 2>/dev/null | tr -d '[:space:]') || true

  if [[ -n "$found" ]]; then
    printf '%s' "$found" > "$CHAT_CACHE"
    printf '%s' "$found"
    return 0
  fi
  return 1
}

if [[ "$MODE" == "status" ]]; then
  if (( healthy )); then
    echo "Bot: healthy (${reason})"
  else
    echo "Bot: NOT HEALTHY - ${reason}"
  fi

  destination="$(where_to_send || true)"
  if [[ -n "$destination" ]]; then
    echo "Alerts go to chat ${destination}"
  else
    echo "Alerts go NOWHERE - no HEALTHCHECK_CHAT_ID and no Operations group found"
  fi

  if ! command -v curl >/dev/null 2>&1; then
    echo "Alerts CANNOT be sent - curl is not installed (apt-get install -y curl)"
  fi

  if [[ -f "$LAST_RUN_FILE" ]]; then
    echo "This check last ran $(( ( now - $(stat -c %Y "$LAST_RUN_FILE") ) / 60 )) minutes ago"
  else
    echo "This check has never run from cron - is the crontab installed?"
  fi
  exit 0
fi

# Recorded before any alerting, so "did the check run?" is answerable even
# when the alert itself failed.
: > "$LAST_RUN_FILE"

send() {
  local text="$1"
  local chat
  chat="$(where_to_send || true)"

  if [[ "$MODE" == "dry-run" ]]; then
    printf 'WOULD SEND to %s: %s\n' "${chat:-<nowhere - no Operations group found>}" "$text"
    return 0
  fi
  # Configuration before environment, deliberately. Both are reasons the
  # alert cannot be sent, but only one of them is something the person
  # reading this has to decide anything about: a missing chat id means
  # nobody has said where alerts go, while a missing curl is a one-line fix
  # the message itself contains. Reporting curl first buried the question on
  # a machine that had neither.
  if [[ -z "${BOT_TOKEN:-}" || -z "$chat" ]]; then
    echo "healthcheck: nowhere to send the alert." >&2
    echo "  BOT_TOKEN must be in .env, and either HEALTHCHECK_CHAT_ID is set" >&2
    echo "  or an Operations group must be registered for me to find one." >&2
    echo "  To set it by hand, the chat id comes from:" >&2
    echo "    docker compose exec db psql -U \${POSTGRES_USER:-nexterpay} -d \${POSTGRES_DB:-nexterpay_ops} \\" >&2
    echo "      -c \"select telegram_chat_id, kind, department from chats where kind = 'operations';\"" >&2
    return 1
  fi

  # Checked rather than assumed. curl is on almost every host and is not on
  # some - python:3.12-slim, where this suite runs on the server, has none at
  # all. Without this the alert fails with "curl: command not found" at the
  # one moment anybody needed it, having already been recorded as sent.
  if ! command -v curl >/dev/null 2>&1; then
    echo "healthcheck: curl is not installed - the alert cannot be sent." >&2
    echo "  apt-get install -y curl" >&2
    return 1
  fi
  # `$chat`, not `$HEALTHCHECK_CHAT_ID`.
  #
  # This line said `${HEALTHCHECK_CHAT_ID}` until the first time anything ran
  # it, which was on the server with the bot deliberately stopped. Two faults
  # in one expression: under `set -u` an unset variable aborts the script, so
  # the alert did not merely go astray - it was never sent and the state file
  # was never written; and had it been set to empty rather than absent, it
  # would have quietly thrown away the chat id the lookup had just found.
  #
  # Nothing caught it because every test either passed --dry-run, which
  # returns above this line, or stopped at the refusal above it. The curl had
  # never been executed by anything. That is the same "never run is not the
  # same as works" that the importer, restore.sh and the first three commands
  # of DEPLOY.md each turned out to be, and it is why TELEGRAM_API_BASE
  # exists below: so a test can point this at a local server and actually
  # make the call.
  #
  # --fail so an HTTP error from Telegram is a failure here too. Under
  # `set -e` that aborts before the state file is written, which means the
  # next tick tries again - the right behaviour for an alert that did not
  # arrive.
  curl -sS --fail --max-time 20 \
    -X POST "${TELEGRAM_API_BASE:-https://api.telegram.org}/bot${BOT_TOKEN}/sendMessage" \
    --data-urlencode "chat_id=${chat}" \
    --data-urlencode "text=${text}" \
    -o /dev/null
}

# --------------------------------------------------------------------------
# Decide, and say it once
# --------------------------------------------------------------------------
# When the outage began, as opposed to when we noticed it.
#
# These are not the same instant and the difference is the whole gap between
# ticks - up to five minutes from cron, and far more when somebody runs this
# by hand. Recorded live on 28 November as "The bot is responding again, after
# 1 minute(s)" for a bot that had been down for seven: SINCE was being set to
# the moment of the alert.
#
# A wrong duration in an incident message is worse than no duration. Somebody
# reading it tomorrow is deciding how much traffic was lost, and the number
# they are given should be the one the heartbeat already knows.
if (( age >= 0 )); then
  outage_began=$(( now - age ))
else
  outage_began=$now
fi

if (( healthy )); then
  if [[ "$previous" == "down" ]]; then
    minutes=$(( ( now - ${SINCE:-$now} ) / 60 ))
    if (( minutes == 1 )); then duration="1 minute"; else duration="${minutes} minutes"; fi
    send "The bot is responding again. It was out for ${duration}. Anything a client sent while it was down is still in their group - it was not delivered to a topic here."
    echo "recovered after ${minutes}m"
  fi
  remember ok 0 "$now"
  exit 0
fi

# Down.
message="⚠️ The bot has stopped responding — ${reason}.

Nothing is being relayed in either direction while this lasts. On the server:

    cd /root/nexterpay
    docker compose ps
    docker compose logs --tail=50 bot
    docker compose up -d bot"

if [[ "$previous" != "down" ]]; then
  send "$message"
  remember down "$now" "$outage_began"
  echo "ALERT SENT: ${reason}"
elif (( now - last_alert >= REMIND_SECONDS )); then
  send "$message"
  remember down "$now" "${SINCE:-$now}"
  echo "ALERT REPEATED: ${reason}"
else
  remember down "$last_alert" "${SINCE:-$now}"
  echo "still down (${reason}); already alerted"
fi

# Non-zero so cron's own mail, and anything wrapping this, also knows.
exit 1
