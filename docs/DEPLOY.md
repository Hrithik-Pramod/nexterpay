# Deploying the server

UAT today; see **Standing up production** below for what differs on the live box.

> ## This deployment (created 25 August 2026)
>
> | | |
> |---|---|
> | Server | `nexterpay-test` |
> | IP | `168.119.101.79` |
> | Type | CPX12 — 2 vCPU AMD, 2 GB RAM, 40 GB |
> | Location | Falkenstein, Germany (`fsn1`) |
> | Image | Ubuntu 24.04 LTS |
> | Cost | €11.99/month including IPv4, billed hourly |
> | Access | **root password**, emailed by Hetzner — no SSH key installed |
>
> The €4.35 CX22 was unavailable: Hetzner's cost-optimized shared plans showed
> "Temporarily not available" in both Falkenstein and Helsinki. CPX12 is the
> cheapest plan that could actually be created.
>
> **Because there is no SSH key, password logins stay enabled.** The bootstrap
> script detects this and deliberately does *not* disable them, since doing so
> would lock you out. Add a key when convenient and re-run the script — see
> "Adding a key later" below.
>
> Steps 1 and 2 below are already done. Start at step 3.


Written for someone who has not set up a server before. Follow it in order and
the bot will be running in about 40 minutes, most of which is waiting.

Target: **Hetzner Cloud, Falkenstein or Helsinki**, Ubuntu 24.04, running the
bot, Postgres and Redis together. Around **€4.35/month** for the CX22, billed
hourly, so a week of testing costs about a pound.

> **Scope.** This is a test server for UAT. It is not the production
> deployment — that decision, whose cloud account it lives in, is still open
> with NexterPay. Use a **separate test bot** from BotFather so the eventual
> production token never touches this machine.

---

## Read this first: Hetzner has no UK location

Hetzner Cloud runs from six places: **Falkenstein** and **Nuremberg**
(Germany), **Helsinki** (Finland), Ashburn and Hillsboro (USA), and Singapore.
There is no London.

For a UAT server with invented test data this does not matter — Germany and
Finland are inside the EU, Hetzner owns those data centres outright, and the
company is subject to GDPR.

It does matter for **production**, and it is worth putting to NexterPay before
anyone assumes this box becomes the live one. If they turn out to need UK
residency for client settlement data, Hetzner cannot host it and you would move
to a provider with a London region. That is a five-minute conversation now and
a migration later.

**Choose Falkenstein (`fsn1`)** unless you have a reason not to. It is
Hetzner's largest site and has the best availability of server types.

---

## What you are building

```
     Telegram  ←──── outbound only ────  [ your server ]
                                            ├── bot        (aiogram)
                                            ├── postgres   (the data)
                                            └── redis      (send queue)
```

The bot dials out to Telegram. Nothing dials in. No domain name, no SSL
certificate, no open ports except SSH. That is why this is a 40-minute job
rather than a day.

---

## 1 · Create a Hetzner account (10 min)

1. Go to **https://console.hetzner.cloud** and sign up.
2. Verify your email, then add a payment card.
3. New accounts are sometimes asked for ID verification. If that happens it can
   take a few hours — annoying if you are trying to finish today, so start this
   step first and do the group setup while you wait.

---

## 2 · Create the server (5 min)

In the Hetzner Cloud Console:

1. **New Project** → call it `NexterPay`.
2. **Add Server**.

| Setting | Choose |
|---|---|
| Location | **Falkenstein** (or Helsinki) |
| Image | **Ubuntu 24.04** |
| Type | **Shared vCPU → x86 → CX22** (2 vCPU, 4 GB, 40 GB) |
| Networking | IPv4 + IPv6, leave as default |
| SSH key | **Add your public key** — see below |
| Name | `nexterpay-test` |

Confirm the price shown at checkout; Hetzner adjusted some plans during 2026
and the figure above may have moved.

CX22's 4 GB is comfortable for Postgres, Redis and the bot together. Do not
drop to a 2 GB plan to save a euro — the way you discover you were short is the
database being killed mid-test, which looks like a mystery bug.

### Your SSH key

On Windows, in PowerShell:

```powershell
ssh-keygen -t ed25519 -C "nexterpay"
# press Enter three times to accept the defaults
type $env:USERPROFILE\.ssh\id_ed25519.pub
```

Copy the whole line it prints — it starts `ssh-ed25519` — and paste it into
Hetzner's SSH key box.

> Use a key, not a password. A password-accessible server on a public IP gets
> found and attacked within hours. That is not caution, it is just what
> automated scanners do all day.

Click **Create & Buy Now**. Ready in about 30 seconds. Note the IPv4 address.

---

## 3 · Prepare the server (5 min)

From PowerShell on your machine:

```powershell
ssh root@YOUR_SERVER_IP
```

Say `yes` to the fingerprint prompt. You are now on the server.

Run the bootstrap script. It installs Docker, creates a non-root user, sets up
a firewall, disables password logins and turns on automatic security updates:

```bash
curl -fsSL -o bootstrap.sh \
  https://raw.githubusercontent.com/YOUR_ORG/nexterpay-ops/main/scripts/bootstrap-server.sh
bash bootstrap.sh
```

**No repository yet?** Paste the file across instead:

```bash
nano bootstrap-server.sh
# paste the contents, then Ctrl+O, Enter, Ctrl+X
bash bootstrap-server.sh
```

When it finishes, log back in as the application user:

```bash
exit
ssh nexterpay@YOUR_SERVER_IP
```

---

## 4 · Get the code onto the server (5 min)

**If you have a Git repository:**

```bash
git clone https://github.com/YOUR_ORG/nexterpay-ops.git
cd nexterpay-ops
```

**If you do not**, copy it from your machine. In PowerShell, from the folder
*above* the project:

```powershell
scp -r C:\Users\hrith\Nexterpay\nexterpay-ops nexterpay@YOUR_SERVER_IP:~/
```

Then on the server: `cd ~/nexterpay-ops`

> Getting this into Git today is worth twenty minutes. Deploying an update
> becomes `git pull && docker compose up -d --build` rather than copying
> folders over SCP, and you will be deploying updates all week.

---

## 5 · Configure it (5 min)

```bash
cp .env.example .env
nano .env
```

Fill in four things:

```ini
BOT_TOKEN=8123456789:AAF...        # from BotFather, the TEST bot
POSTGRES_PASSWORD=                 # see below
ADMIN_BOOTSTRAP_ID=123456789       # your Telegram numeric id
HEALTHCHECK_CHAT_ID=               # fill in after section 7 — see below
LOG_LEVEL=INFO
```

`HEALTHCHECK_CHAT_ID` is where the alert goes when the bot stops, and you
cannot know it until the Operations group exists, so leave it blank for now
and come back after section 7.

Generate the database password on the server rather than inventing one:

```bash
openssl rand -base64 24
```

Your Telegram id comes from messaging **@userinfobot**. Without it you cannot
register any groups.

Save with `Ctrl+O`, `Enter`, `Ctrl+X`, then:

```bash
chmod 600 .env    # nobody else on the box should be able to read the token
```

---

## 6 · Start it (5 min)

```bash
docker compose up -d --build
```

The first run pulls images and builds — two or three minutes. Then:

```bash
docker compose ps          # db and redis healthy, migrate exited 0, bot running
docker compose logs -f bot
```

You want to see:

```
Reply routing strategy: reply_to_ack
Starting as @YourTestBot
```

`Ctrl+C` stops following the logs. It does not stop the bot.

---

## 7 · Set up the Telegram groups (10 min)

Follow **`docs/INTERNAL_TEST_RUNBOOK.md`** section 0 for group creation, then
register them by sending these *inside the groups themselves*:

```
/npregisterops support                          ← in the Operations group
/npregisterclient support Acme Payments         ← in the client group
/npadduser senior_operator support               ← as a reply to yourself
```

Then confirm everything before anyone tests:

```bash
docker compose exec bot python scripts/preflight.py
```

Fix whatever it reports. It catches the five setup mistakes that otherwise eat
your first half hour.

### The rest of the setup, in order

Everything above was written in August, when registering a group and a person
was the whole of it. These came later and a live desk needs them. Order
matters: each one depends on the one above it.

```
/npsetcode ACME                     ← in the client group. Four letters.
                                      Without it references read #1000 rather
                                      than ACME-1000.
/npsetgroupcode ACME                ← in the same group, if you want #ACME
                                      shorthand. Answers in Operations, not
                                      in the counterparty's room.
/npsetlead                          ← as a reply to the person, in their
                                      group. Who the desk tags by default.
/npwallet <address>                 ← in Finance Operations. The address
                                      incoming settlements are watched at.
                                      Nothing matches payments until this is
                                      set.
```

Then load the supplier account list, if NexterPay have sent one:

```bash
docker compose run --rm -v /root/ClientBalances.csv:/tmp/accounts.csv bot \
  python -m scripts.import_supplier_accounts /tmp/accounts.csv --supplier BBS
```

Dry run by default; add `--confirm` to write. **Register the client companies
first** - the importer links each account row to a client by name, and rows
that match nothing are stored unresolved and do nothing until a reload.

### Check it before anyone trades

```
/npgroups                           ← in Operations. Every group on the desk
                                      and its code, including the gaps.
/npfx                               ← should be empty on a new server.
/npbook                             ← should be empty too.
```

An empty book on a new server is the point. If either shows anything, the
database is not as new as you think.

---

## Running it day to day

| What | Command |
|---|---|
| See what is running | `docker compose ps` |
| Watch the logs | `docker compose logs -f bot` |
| Last 100 log lines | `docker compose logs --tail=100 bot` |
| Restart the bot | `docker compose restart bot` |
| Deploy an update | `git pull && docker compose up -d --build` |
| Stop everything | `docker compose down` |
| Re-check permissions | `docker compose exec bot python scripts/preflight.py` |
| Database shell | `docker compose exec db psql -U nexterpay nexterpay_ops` |
| Free memory | `free -h` |

### Back up the database

**Not optional, and not "later".** This project has already lost its database
once, during UAT, to a `docker compose down -v`. That was survivable because
it held test data. The same five seconds with real client requests in it is a
different conversation entirely.

Take one now:

```bash
cd /root/nexterpay
bash scripts/backup.sh
```

The script refuses to keep a dump that is empty, truncated, corrupt, or from
the wrong database, so a green result means you actually have a backup rather
than a file with the right name.

Then schedule it. `crontab -e`, and add:

```
0 2 * * * cd /root/nexterpay && /bin/bash scripts/backup.sh >> /var/log/nexterpay-backup.log 2>&1
```

Adjust the path if you cloned somewhere else. Cron has a minimal `PATH`, so
run it once by hand first — if it works from cron's environment it will keep
working.

**Then verify it, rather than trusting it.** Tomorrow, run:

```bash
bash scripts/backup.sh --check
```

That fails loudly if the newest backup is missing, corrupt, suspiciously
small, or more than 30 hours old. Worth running occasionally; a backup job
that silently stopped six weeks ago is the normal way this goes wrong.

Backups keep for 14 days, and the **newest seven are never deleted whatever
their age** — otherwise a job that stopped running a fortnight ago would
delete every copy you have on the day you next need one.

### Know when the bot stops

**The one failure that cannot announce itself.** Everything else this platform
gets wrong, it says so. If the bot stops, polling just ceases: clients send
messages into their groups and get silence, which looks exactly like a quiet
night, and the first you hear is somebody asking why nobody answered.

So the check runs on the host, under cron, in no container, and messages you
with the bot's own token — Telegram does not care that our process has
stopped.

It finds the Finance Operations group by itself and remembers the chat id, so
there is nothing to configure. Check that it did, before trusting it:

```bash
bash scripts/healthcheck.sh --status
bash scripts/healthcheck.sh --dry-run    # says what it would send, sends nothing
```

`--status` prints where the alert would go. If it says **NOWHERE**, nothing
will ever tell you the bot has stopped — set `HEALTHCHECK_CHAT_ID` in `.env`
by hand:

```bash
docker compose exec db psql -U nexterpay -d nexterpay_ops \
  -c "select telegram_chat_id, kind, department from chats where kind = 'operations';"
```

The number is negative; keep the minus sign.

Then schedule it. `crontab -e`, and add:

```
*/5 * * * * cd /root/nexterpay && /bin/bash scripts/healthcheck.sh >> /var/log/nexterpay-health.log 2>&1
```

It alerts once when the bot goes down, repeats hourly while it stays down, and
says so again when it comes back. A heartbeat that has never been written
counts as down — "not started" and "working" must not look the same.

What it proves when it is quiet: the bot process is alive, its event loop is
turning, Telegram answers and the token is valid, and the database is
reachable. The bot re-proves all four every minute before writing the
heartbeat. What it does not prove is that the polling loop is still consuming
updates — a loop that turned without polling would stay quiet. No failure seen
so far does that, but it is the honest edge.

**Who watches the watcher:** nothing. If cron stops, this stops silently.
`bash scripts/healthcheck.sh --status` says when it last ran, which makes that
answerable in one command — worth doing alongside `backup.sh --check`.

### Restore

```bash
bash scripts/restore.sh              # lists what is available
bash scripts/restore.sh ~/backups/nexterpay-2026-08-30-0200.sql.gz
```

It checks the file is a real NexterPay dump, makes you type `RESTORE` rather
than accepting a stray `y`, takes a safety copy of the current database first,
stops the bot, restores, and starts it again. Restoring the wrong file is a
normal mistake; the safety copy makes it a recoverable one.

Afterwards, confirm the platform came back:

```bash
docker compose exec bot python scripts/preflight.py
```

**Practise this once before go-live.** A restore you have never performed is
not a recovery plan.

### Wipe test data before the pilot

> **`-v` destroys the database. There is no undo and no confirmation prompt.**
>
> It removes the `pgdata` volume: every registered group, every staff record
> and every work item, gone in under a second. `docker system prune
> --volumes` does the same thing. Run this **only** in the deliberate gap
> between UAT finishing and the pilot starting - never to restart the stack,
> never to pick up new code, never to fix a container that is misbehaving.
>
> To restart or deploy, the safe form is always:
>
> ```bash
> docker compose down          # no -v
> docker compose up -d --build # every service, not just `bot`
> ```

UAT fills the database with nonsense. When you are genuinely finished with it,
take a backup first so the decision is reversible, then wipe:

```bash
bash scripts/backup.sh     # verifies the dump before keeping it
bash scripts/backup.sh --check

docker compose down -v
docker compose up -d
```

Re-registration after a wipe is manual: `/npregisterops`, `/npregisterclient`
for each client group, and `/npadduser` for every member of staff. Budget for
it rather than discovering it with the client waiting.

---

## If something goes wrong

| Symptom | Likely cause | What to do |
|---|---|---|
| `bot` keeps restarting | Bad token, or database not up | `docker compose logs bot` |
| `Unauthorized` in the logs | Token wrong or revoked | Check `.env`, get a fresh token from BotFather |
| `migrate` exited non-zero | Database was not ready yet | `docker compose up -d` again; it retries |
| Bot silent in a group | Group not registered | `/npregisterops` or `/npregisterclient` |
| No topics created | Topics off, or no Manage Topics | Run `preflight.py`; it names the problem |
| Messages arriving twice | Two bot processes | Only ever run one. `docker compose ps` |
| Container killed unexpectedly | Out of memory | `free -h`; rescale in the console |
| Cannot SSH in | Password login now disabled | Use your key. Hetzner's web Console gives emergency access |

For anything else, start with `docker compose logs --tail=200 bot`. The logs
name the chat and the work item, so they are usually enough.

### Adding a key later

Worth doing before UAT week, because password logins on a public IP get probed
constantly. Takes two minutes.

On your machine:

```powershell
ssh-keygen -t ed25519 -C "nexterpay"
type $env:USERPROFILE\.ssh\id_ed25519.pub
```

On the server, as the `nexterpay` user:

```bash
mkdir -p ~/.ssh && chmod 700 ~/.ssh
nano ~/.ssh/authorized_keys      # paste the key, Ctrl+O, Enter, Ctrl+X
chmod 600 ~/.ssh/authorized_keys
```

Test it works from a *second* terminal before closing the first — `ssh
nexterpay@168.119.101.79` should let you in without a password. Once it does:

```bash
sudo bash ~/nexterpay-ops/scripts/bootstrap-server.sh
```

It will now see the key and disable password logins.

> Do not disable password logins before confirming the key works. Keep the
> original session open until you have logged in successfully in another
> window — if the key is wrong, that open session is how you fix it.

### Rescaling

Hetzner can rescale in place: power off, **Rescaling**, choose a larger type,
power on. Picking "upgrade CPU and RAM only" keeps the disk, and is reversible.
A rescale that also grows the disk cannot be undone.

---

## Cost and cleanup

Around €4.35/month, billed hourly, so a week is roughly a pound.

When UAT is finished, **delete the server** in the console rather than leaving
it idle. It holds test data and a bot token and there is no reason to keep
either lying around. Note Hetzner's rule: *a powered-off server is still
billed.* Only deleting it stops the charge.

---

## Standing up production

Everything above builds a test server, and production differs in five ways.
Written 28 November, the day before go-live.

**A separate machine.** Not this one. Sandbox and live sharing a box means
every test after go-live runs against real client data, and there is then
nowhere to test a change before it reaches a client.

**A separate bot.** A new token from BotFather, and Group Privacy turned
**off** on it or it cannot see group messages at all. Reusing the test token
is the quickest way to have a client receive a message meant for a test
group - one bot cannot tell the two sets of chats apart.

**An empty database.** Which is the right way to start, and means the groups,
staff, clients, codes and wallet all go in by hand - about an hour with the
bot, and it cannot begin until the live groups exist in Telegram. Follow
section 7 in order.

**Decide the region before creating it.** See the note at the top of this
file: Hetzner has no UK location. If NexterPay need UK residency for client
data, production needs a different provider, and that is far easier to settle
now than to move a running server later.

**Decide whose account it lives in.** This one is in a personal Hetzner
account. For a payments business running live client traffic that is worth
settling explicitly rather than by default.

### Order on the day

1. Create the server, run `bootstrap-server.sh`, clone, configure `.env`.
2. `docker compose up -d` and check `docker compose ps` shows everything
   healthy.
3. Set `ADMIN_BOOTSTRAP_ID` to the first administrator's Telegram id, so
   there is somebody who can register anything at all.
4. Register the groups, staff, clients, codes and wallet - section 7.
5. `preflight.py`, and fix whatever it reports.
6. Clear `ADMIN_BOOTSTRAP_ID` and restart, now that real administrators
   exist in the database.
7. Take a backup before the first real trade, so there is a known-good
   starting point: `bash scripts/backup.sh`.
8. Install both cron lines and prove them: `bash scripts/healthcheck.sh
   --status` (it must name a chat, not say NOWHERE) and `bash
   scripts/backup.sh --check`.
   Do this on the day, not in the first quiet week — the night nobody is
   watching is the first one.

---

## Before this becomes production

Fine for UAT, not sufficient for live client data:

- No off-site backup of the database.
- Alerting is one cron job and one heartbeat file. It covers the bot stopping,
  which was the gap that mattered; it is not monitoring. Nothing watches disk,
  memory, certificate expiry or the database's own health, nothing records
  history, and nothing watches the cron job itself.
- It is in your account, not NexterPay's — an open question with them, and the
  answer probably ought to be theirs.
- The bot token is a test one, which is correct now and must be replaced.
- **It is in Germany or Finland, not the UK.** If NexterPay require UK
  residency, production needs a different provider.

Worth raising once UAT passes, rather than letting this quietly become the
live system.
