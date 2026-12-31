# Domain Watch

Tracks the expiry dates and registration status of the world's most valuable and best-known domains, and sends an [ntfy](https://ntfy.sh) notification when one is about to be deleted or becomes available.

- Runs a full check twice a day (13:30 and 01:30 UTC): refreshes the list, then queries every domain over RDAP, falling back to WHOIS.
- Re-checks domains in `pendingDelete` every 10 minutes. `.com`/`.net` deletions start at 12:00 UTC each day.
- Python 3.9+, standard library only.

## How the list is built

Each domain gets a score: fame (its [Tranco](https://tranco-list.eu) traffic rank) plus name quality (short name, `.com`, generic dictionary word). Names with digits or hyphens and infrastructure names (CDN, DNS and similar) lose points. The top 1000 by score are tracked. A domain that is close to expiry or in a critical state stays tracked even if it falls out of the top 1000.

| File | Purpose |
|---|---|
| `lists/brands.txt` | Largest companies and brands; always tracked |
| `lists/premium.txt` | Valuable generic names; always tracked |
| `lists/watchlist.txt` | Your own additions; always tracked |
| `lists/exclude.txt` | Never tracked |

## Notifications

The `alerts` setting in `config.ini` selects which alert types are sent.

| Type | Meaning | Priority |
|---|---|---|
| `available` | The domain is no longer registered | Urgent |
| `pending` | Pending delete; drops in about 5 days | Urgent |
| `redemption` | Expired and in the redemption period (about 30 days) | Urgent |
| `hold` | Put on hold by the registrar or registry | High |
| `expiry` | 30, 14, 7, 3 and 1 days before expiry, grouped into one daily message | Default |

Script and lookup failures are always reported.

## Safety nets

- If 3 or more domains that were not pending delete appear unregistered in the same run, it is treated as a registry outage: one warning is sent instead of "available" alerts.
- A domain that cannot be queried for 3 days is reported once.
- A "still running" message is sent once a month. Set `ping_url` in `config.ini` (for example a healthchecks.io check URL) to be alerted even if the server itself goes down.

## Setup

    cp config.example.ini config.ini     # then set a hard-to-guess ntfy topic
    python3 domainwatch.py test          # send a test notification
    python3 domainwatch.py run           # first full run

The ntfy topic name works like a password: anyone who knows it can read your notifications. `config.ini` is not committed.

## Commands

    python3 domainwatch.py upcoming --days 60    # domains expiring soon
    python3 domainwatch.py list -n 100           # tracked domains by score
    python3 domainwatch.py add example.com       # always track
    python3 domainwatch.py exclude example.com   # never track
    python3 domainwatch.py check example.com     # query a single domain
    python3 domainwatch.py test                  # send a test notification
    python3 domainwatch.py run                   # full run: refresh, check, notify
    python3 domainwatch.py watch                 # check pending-delete domains only

## Running as a service

The unit files assume the project lives in `/opt/domain_search`.

    ln -s /opt/domain_search/systemd/domainwatch* ~/.config/systemd/user/
    systemctl --user daemon-reload
    systemctl --user enable --now domainwatch.timer domainwatch-watch.timer
    systemctl --user list-timers                              # next runs
    sudo journalctl _SYSTEMD_USER_UNIT=domainwatch.service    # logs

## Tests

    python3 -m unittest
