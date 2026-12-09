# CalSync

<img src="https://upload.wikimedia.org/wikipedia/commons/c/c7/KLM_logo.svg" alt="KLM logo" height="60" align="right">

A Python script, that can be automatically run via the Task Planner of a Synology NAS, like a DS718+. 
It Syncs an KLM ICS flight roster to a Synology Calendar (DAViCal).
Travel leave entries are automatically filtered out before import.

## How it works

1. Downloads an `.ics` file from a configured URL
2. Strips any events whose `SUMMARY` matches a skip list (default: `reisverlof`)
3. Imports the filtered calendar via DAViCal's `load_calendar.php` using `replace` mode, so deleted or changed flights are kept in sync

## Requirements

- Python 3
- Synology NAS with the Calendar package installed (DAViCal)
- PHP available on the NAS (e.g. `/usr/local/bin/php74`)
- `sudo` access to run as the `synocalendar` system user

## Setup

1. Clone the repository on your Synology NAS:
   ```bash
   git clone https://github.com/webwings74/calsync.git /volume1/Projects/calsync
   ```

2. Copy the example config and fill in your values:
   ```bash
   cp config-example.py config.py
   nano config.py
   ```

3. Run manually to verify:
   ```bash
   python3 calsync.py
   ```

## Family roster

`family-roster.py` builds a simplified calendar for the family from the same
ICS feed: one event per duty, from check-in (`aanmelden`) to check-out
(`afmelden`). A multi-day trip with night stops becomes a single event, titled
`Richard: Vliegen`, located at `P30 Personeelsparkeerterrein`, with the
destinations, flights and night stops listed in the description. A stop of
more than one night shows the whole days off, e.g. `-- Dag over: NTE (15-12) --`
or `-- Dagen over: NTE (15-12 t/m 16-12) --`. Simulator and
training sessions (`Loe Check`, `FCL check`, `Type Recurrent`) become a
`Richard: Simulator` event. Its location comes from the `PLACES` table in the
script, matched on the roster title (e.g. `SPL-Oost`), with an exact map pin for
Apple Calendar; unknown places get no location. Leave, holidays and other items
are left out. All events are marked as *free* (`TRANSP:TRANSPARENT`), so they
don't block anyone's availability.

Example description of a trip:

```
Aanmelden 22-11 14:15 - afmelden 24-11 23:35
Bestemmingen: MUC, OPO, LIN, BHX
22-11 15:20  KL1855 AMS-MUC
22-11 17:35  KL1856 MUC-AMS
22-11 20:50  KL1577 AMS-OPO
-- Nachtstop: OPO --
23-11 17:10  KL1574 OPO-AMS
...
```

Times in the description use the local time zone of the machine running the
script, so make sure the NAS is set to Europe/Amsterdam.

```bash
python3 family-roster.py              # duties from today onwards
python3 family-roster.py --all        # include past duties
python3 family-roster.py -o out.ics   # different output file
python3 family-roster.py -q           # don't print the overview
```

The duties are always written to `family-roster.ics` (excluded from git).

### Syncing to a shared iCloud calendar

With `--upload` the duties are written straight into an iCloud calendar via
CalDAV, so it can be shared with the family the normal iCloud way — no public
URL needed. Create an app-specific password at account.apple.com and add
`ICLOUD_USER`, `ICLOUD_APP_PASSWORD` and `ICLOUD_CALENDAR` to `config.py`.

```bash
python3 family-roster.py --upload --dry-run   # show what would change
python3 family-roster.py --upload -q          # sync (e.g. daily via Task Scheduler)
```

New duties are added, changed ones updated and duties that disappeared from
the roster are removed. Only events created by this script (UID starting with
`family-roster-`) are ever touched, and past events are left alone. Each
event has a stable UID based on its start time, so running it repeatedly never
creates duplicates.

### Syncing to a shared Synology calendar

`synology-roster.py` is a copy of `family-roster.py` that puts exactly the same
events into a (shared) Synology Calendar via CalDAV instead of iCloud. The
only difference: simulator and training sessions keep their original roster
title (e.g. `Loe Check in SPL-Oost Z734`) instead of `Richard: Simulator`. In
Synology Calendar, open the calendar's menu (⋮) → *CalDAV Account* and copy
the CalDAV URL into `SYNOLOGY_CALDAV_URL`, together with `SYNOLOGY_USER` and
`SYNOLOGY_PASSWORD` in `config.py`. The calendar can then be shared with the
family via a Synology sharing link.

```bash
python3 synology-roster.py --list-calendars     # find the right CalDAV URL
python3 synology-roster.py --upload --dry-run   # show what would change
python3 synology-roster.py --upload -q          # sync (e.g. daily via Task Scheduler)
```

It works exactly like the iCloud sync: add, update, remove future events,
never touching events it didn't create (UID starting with `synology-roster-`).
The ICS is written to `synology-roster.ics` (excluded from git).

## Mirroring calendars between iCloud and Synology

`icloud-sync.py` copies whole calendars one way, per pair: from iCloud to
Synology (`->`) or from Synology to iCloud (`<-`). The source is leading, so
new, changed and deleted source events follow in the target, and changes made
in the target to synced events are overwritten on the next run. Recurring
events, exceptions and time zones are copied as they are. Attendees and the
organizer are left out (so no invitations are sent), and so are alarms unless
`SYNC_KEEP_ALARMS = True`. Roster events made by `family-roster.py` or
`synology-roster.py` are never copied, so with `synology-roster.py` filling the
Synology calendar each duty appears only once.

Every copied event carries an `X-CALSYNC-SOURCE` fingerprint; only events with
that marker are ever updated or deleted, so events you add in the target
yourself are safe. If the source suddenly returns an empty calendar, nothing
is deleted.

Add `SYNC_CALENDARS` to `config.py`, next to the iCloud and Synology settings
above:

```python
SYNC_CALENDARS = [
    ("Richard", "->", "Richard (Synology)"),   # iCloud → Synology
    ("Gezin",   "<-", "Gezin (Synology)"),     # Synology → iCloud
]
```

The Synology side may also be the CalDAV URL of a calendar shared with you.
The older form `{"Richard": "Richard (Synology)"}` still works and means `->`.

```bash
python3 icloud-sync.py --list-calendars   # names of all iCloud and Synology calendars
python3 icloud-sync.py --dry-run          # show what would change
python3 icloud-sync.py -q                 # sync (e.g. hourly via Task Scheduler)
python3 icloud-sync.py --adopt            # also take over events with the same UID that
                                          # are already in the target (e.g. a manual import)
```

## Merging an iCloud and a Synology calendar

`calendar-merge.py` compares one iCloud calendar with one Synology calendar
and copies the events that are missing on either side to the other, and
carries changes between an original and its copy. Nothing is ever deleted. An event counts as present when the other
side has the same UID, or the same title and start time (compared in UTC), so
events entered by hand on both sides are not doubled. Roster events are
skipped, and so are copies made by `icloud-sync.py` whose original was
deleted, so deleted events don't come back. Copies get the same fingerprint as
with `icloud-sync.py`, so both scripts can be used on the same calendars.

```bash
python3 calendar-merge.py "Gezin" "Gezin (Synology)" --dry-run   # show what would be copied
python3 calendar-merge.py "Gezin" "Gezin (Synology)"             # copy both ways
```

Changes are carried over both ways for an event and its copy (made by
`calendar-merge.py` or `icloud-sync.py`, same UID). So an event you change in
`Richard (Synology)` is changed in the iCloud calendar `Richard` too, even
though `icloud-sync.py` copies that pair from iCloud to Synology. Only what an
event is counts: title, times (compared in UTC), place, description, repeats,
status and so on, not the time zone definitions, timestamps and Apple details
the servers rewrite themselves. The fingerprint in the copy tells which side
was changed; when both were, the most recently changed one (`LAST-MODIFIED`)
wins. When an original takes over a change from its copy, its reminders are
kept. An original with invitees is left alone, so no invitations are sent:
change that one yourself. Run the merge before `icloud-sync.py`, because the
sync overwrites a changed copy whenever its original has changed as well.

Note that a merge can't tell "deleted on one side" from "new on the other":
an event you deleted on one side only is copied back from the other side.

## Adding a calendar subscription to Synology

`add-calendar.py` copies the events of a calendar subscription link
(`webcal://` or `https://`, e.g. a school calendar) into a Synology calendar
and keeps them in step: new events are added, changed ones updated, and
events that disappear from the feed are removed. Attendees are left out, and
alarms unless `SYNC_KEEP_ALARMS = True`.

Each copied event is marked with `X-CALSYNC-FEED` and the feed's name, so a
feed only ever touches its own events: events you add yourself, copies made by
`icloud-sync.py` and other feeds in the same calendar are left alone. Keep a
feed's name the same once it is in use. If the link stops returning a
calendar (e.g. it expired), nothing is deleted.

Add the feeds to `config.py`:

```python
ADD_CALENDARS = [
    ("School", "webcal://...", "Gezin (Synology)"),   # name, link, Synology calendar
]
```

```bash
python3 add-calendar.py --dry-run          # all feeds: show what would change
python3 add-calendar.py School             # only the feed named "School"
python3 add-calendar.py -q                 # sync (e.g. daily via Task Scheduler)
python3 add-calendar.py --url "webcal://..." --to "Gezin (Synology)" --name School --dry-run
```

Don't run `calendar-merge.py` on a Synology calendar that is fed by a
subscription: it would copy the feed's events to iCloud, and an event later
dropped from the feed would then come back through `icloud-sync.py`. A
separate Synology calendar per subscription avoids this altogether.

## Configuration (`config.py`)

| Variable | Description |
|----------|-------------|
| `ICS_URL` | Personal ICS URL of your flight roster |
| `CAL_PATH` | DAViCal calendar path (e.g. `/username/calendar-id/`) |
| `PHP_BIN` | Path to the PHP binary on the NAS |
| `LOAD_SCRIPT` | Path to DAViCal's `load_calendar.php` |
| `LOG_FILE` | Path for the log file |
| `ICLOUD_USER` | Apple ID (only for `family-roster.py --upload`) |
| `ICLOUD_APP_PASSWORD` | App-specific password from account.apple.com |
| `ICLOUD_CALENDAR` | Exact name of the (shared) iCloud calendar, e.g. `Familie` |
| `SYNOLOGY_CALDAV_URL` | CalDAV URL of the Synology calendar (only for `synology-roster.py --upload`) |
| `SYNOLOGY_USER` / `SYNOLOGY_PASSWORD` | DSM account that may edit that calendar |
| `SYNOLOGY_VERIFY_SSL` | `False` to accept a self-signed certificate (default `True`) |
| `SYNC_CALENDARS` | `icloud-sync.py`: list of `("iCloud name", "->" or "<-", "Synology name or CalDAV URL")` |
| `SYNC_KEEP_ALARMS` | `True` to copy alarms too (default `False`); also used by `calendar-merge.py` and `add-calendar.py` |
| `ADD_CALENDARS` | `add-calendar.py`: list of `("name", "webcal://...", "Synology name or CalDAV URL")` |

`config.py` is excluded from version control via `.gitignore`.

## Scheduling on Synology

Schedule the script in Synology Task Scheduler:
- **Task type**: User-defined script
- **User**: `root`
- **Schedule**: e.g. daily at 04:00
- **Command**:
  ```bash
  python3 /volume1/Projects/calsync/calsync.py
  ```

For the family calendar, add a second task the same way (no `sudo` needed, so
any user that can read `config.py` will do), e.g. daily at 04:15:

```bash
python3 /volume1/Projects/calsync/family-roster.py --upload -q
```

And likewise for the Synology calendar:

```bash
python3 /volume1/Projects/calsync/synology-roster.py --upload -q
```

To keep the iCloud and Synology calendars in step, add a task for
`icloud-sync.py`, e.g. hourly (tab *Schedule*: *Run on the following days*
daily, *First run time* 00:05, *Frequency* every hour, *Last run time*
23:05). Like the
roster tasks it needs no `sudo`. Run it after `family-roster.py` and
`synology-roster.py`, so new duties are in place first, although roster events
are never copied either way:

```bash
python3 /volume1/Projects/calsync/icloud-sync.py -q
```

Calendar subscriptions can be kept up to date the same way, e.g. daily:

```bash
python3 /volume1/Projects/calsync/add-calendar.py -q
```

`calendar-merge.py` is meant to be run by hand, once or now and then, with a
`--dry-run` first; it is not suited to a schedule, as it brings back events
that were deleted on one side only.

Both scripts run on the Python 3.8 that DSM 7 ships. It lacks the `zoneinfo`
module, so `calendar-merge.py` then converts start times with the time zone
definition (VTIMEZONE) that each event carries itself, which gives the same
result.

With `-q` only the totals are printed; to keep them, turn on *Settings* →
*Save output results* in Task Scheduler, or append
`>> /volume1/Projects/calsync/icloud-sync.log 2>&1` to the command (`*.log` is
excluded from git).

## License

Licensed under the [PolyForm Noncommercial License 1.0.0](LICENSE). You may use, modify, and distribute this code for any noncommercial purpose.
