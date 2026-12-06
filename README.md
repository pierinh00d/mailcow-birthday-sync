# 🎂 mailcow-birthday-sync

Automatically syncs **birthdays stored in contacts** (CardDAV) of every [Mailcow](https://mailcow.email/) mailbox into a dedicated **"Compleanni"** (Birthdays) calendar (CalDAV) inside **SOGo**, for each user.

A single container, no database, no local state: on every cycle the calendar is realigned with the address books.

## Features

- A birthday calendar created automatically for every active mailbox, with configurable name and color
- **Yearly** (`RRULE:FREQ=YEARLY`) **all-day** events, marked as *transparent* (they don't block your time) and *private*
- Optional reminder (`VALARM`) at a chosen hour on the day of the birthday
- **Idempotent** sync: only creates, updates and removes what actually changed (content hash comparison)
- Handles edge cases:
  - birthdays **without a year** (`--MMDD`, `--MM-DD`, `XXXX-MM-DD`, `0000`, Apple's `1604`, the `X-APPLE-OMIT-YEAR` parameter)
  - **February 29th**: in non-leap years the event falls on Feb 28th
  - display name taken from `FN`, falling back to `N`, then `ORG`
  - when the year is known, the event description includes the full date of birth
- User passwords are never needed: a **dedicated app password** (`birthday-sync`) limited to the `dav_access` protocol is used
- Hardened container: unprivileged user, read-only filesystem, no capabilities

## How it works

For every active mailbox with DAV access enabled:

1. **Mailcow API**: fetches the mailbox list and creates (if missing) the `birthday-sync` app password, restricted to `dav_access`.
   The password is derived deterministically as `HMAC-SHA256(SYNC_SECRET, user)`, so it never needs to be stored anywhere.
2. **CardDAV**: reads the `BDAY` field of contacts from all of the user's **personal address books** (the GAL and shared address books are ignored).
3. **CalDAV**: creates the calendar if it doesn't exist, then creates/updates/deletes events.

The sync **only** touches events with a UID of the form `bday-<id>@mailcow-birthdays`: any other event you add manually to the calendar is neither modified nor deleted. Manual edits to events managed by the sync, on the other hand, are overwritten on the next cycle.

## Requirements

- Mailcow with SOGo and DAV access enabled on the target mailboxes
- A Mailcow **read-write API key** (*System → Access → API*), preferably restricted to the IP of the container/host
- Docker and Docker Compose

## Quick start

```bash
git clone https://github.com/pierinhood/mailcow-birthday-sync.git
cd mailcow-birthday-sync

# Configuration
nano .env            # fill in the three required variables (see below)

# Start
docker compose up -d
docker compose logs -f
```

To generate a suitable value for `SYNC_SECRET`:

```bash
openssl rand -hex 32
```

> ⚠️ Keep `SYNC_SECRET` safe: users' app passwords are derived from it. If you change it, the script detects the 401 error and automatically recreates the app passwords using the new secret.

### docker-compose.yaml

```yaml
services:
  birthday-sync:
    image: pierinhood/mailcow-birthday-sync:latest
    container_name: mailcow-birthday-sync
    restart: unless-stopped
    pull_policy: always
    init: true
    env_file: .env
    read_only: true
    tmpfs:
      - /tmp
    cap_drop:
      - ALL
    security_opt:
      - no-new-privileges:true
    healthcheck:
      test: ["CMD", "python", "/app/birthday_sync.py", "--healthcheck"]
      interval: 5m
      timeout: 10s
      start_period: 2m
      retries: 2
```

## Configuration

All configuration is done through environment variables (the `.env` file).

### Required

| Variable | Description |
|---|---|
| `MAILCOW_HOSTNAME` | Mailcow hostname (e.g. `mail.example.com`), without `https://` |
| `MAILCOW_API_KEY` | Mailcow read-write API key |
| `SYNC_SECRET` | Secret from which each user's app password is derived |

### Optional

| Variable | Default | Description |
|---|---|---|
| `INTERVAL_SECONDS` | `900` | Interval between two syncs (at least 5 s between cycles) |
| `CALENDAR_NAME` | `Compleanni` | Display name of the calendar |
| `CALENDAR_ID` | `compleanni` | Calendar identifier (slug) in the CalDAV URL |
| `CALENDAR_COLOR` | `#E91E63` | Calendar color |
| `SUMMARY_TEMPLATE` | `Compleanno di {name}` | Event title; `{name}` is the contact's name |
| `ALARM_HOUR` | *(empty)* | Hour (0-23) of the reminder on the birthday; empty = no reminder. Note: `0` means midnight, not "disabled" |
| `ONLY_USERS` | *(empty)* | Comma-separated list of mailboxes; empty = all. Handy for first tests |
| `VERIFY_TLS` | `true` | Set to `false` to disable TLS certificate verification (not recommended) |
| `LOG_LEVEL` | `INFO` | Log level (`DEBUG`, `INFO`, `WARNING`, ...) |

> 💡 To get English event titles and calendar name, set for example `CALENDAR_NAME=Birthdays`, `CALENDAR_ID=birthdays` and `SUMMARY_TEMPLATE={name}'s birthday`. Note that the event description (`Data di nascita: ...`) and log messages are currently in Italian.

## Usage

### Single run (testing)

Recommended the first time, possibly with `ONLY_USERS` set to a single mailbox:

```bash
docker compose run --rm birthday-sync --once
```

The container exits with code `0` if everything went well, `1` if at least one mailbox had errors.

### Log example

```
INFO Trovate 5 mailbox abilitate DAV
INFO mario@example.com: 42 compleanni | nuovi 3, aggiornati 0, rimossi 1, invariati 38
```

(In order: mailboxes found with DAV enabled; per user, the number of birthdays plus new / updated / removed / unchanged events.)

### Healthcheck

After every completed cycle the script updates the `/tmp/birthday-sync.last` file. The `--healthcheck` command fails if the last cycle is older than `2 × INTERVAL_SECONDS + 120` seconds, or if no cycle has ever completed (for example when the Mailcow API is unreachable).

```bash
docker inspect --format '{{.State.Health.Status}}' mailcow-birthday-sync
```

## Local build

```bash
docker build -t mailcow-birthday-sync .
```

Then replace `image:` in `docker-compose.yaml` with `mailcow-birthday-sync` (and remove `pull_policy: always`).

## Security

- The process runs as a non-root user (UID `10001`), with a read-only filesystem, `tmpfs` on `/tmp`, all capabilities dropped and `no-new-privileges`
- User passwords are never used: DAV access relies on a dedicated app password limited to the `dav_access` protocol only
- Restrict the Mailcow API key to the IP the container runs from
- Protect the `.env` file (`chmod 600 .env`) and never commit it to the repository

## Troubleshooting

Log messages are in Italian; the table shows them verbatim.

| Symptom | Likely cause |
|---|---|
| `variabili d'ambiente mancanti` (missing environment variables) | `MAILCOW_HOSTNAME`, `MAILCOW_API_KEY` or `SYNC_SECRET` not set |
| `impossibile ottenere l'elenco mailbox` (cannot fetch the mailbox list) | Wrong API key, IP not allowed, wrong hostname or invalid certificate |
| `HTTP 401` on PROPFIND | App password not yet propagated (the script retries and, if needed, recreates it) |
| `Trovate 0 mailbox abilitate DAV` (0 DAV-enabled mailboxes found) | DAV access disabled on the mailboxes, or `ONLY_USERS` filter too restrictive |
| A birthday is missing from the calendar | The contact has no `BDAY`, the date is invalid, or the contact is in a shared address book/GAL |

For more detailed output set `LOG_LEVEL=DEBUG`.

## Repository layout

```
.
├── birthday_sync.py      # sync script
├── Dockerfile            # image based on python:3.13-slim
├── docker-compose.yaml   # hardened deployment
└── .env                  # configuration (don't commit secrets)
```

## License

Add the project license here (e.g. MIT).
