#!/usr/bin/env python3
"""
CalSync - calendar subscription → Synology Calendar
Copies the events of a calendar subscription link (webcal:// or https://,
e.g. a school calendar) into a Synology calendar, and keeps them in step:
new events are added, changed ones updated, and events that disappeared from
the feed are removed.

Every copied event gets an X-CALSYNC-FEED property with the feed's name, so
each feed only ever touches its own events: events you add yourself, and
those of icloud-sync.py or another feed in the same calendar, are left alone.

Usage:
  python3 add-calendar.py --list-calendars        # show the Synology calendars
  python3 add-calendar.py --dry-run               # all feeds in ADD_CALENDARS (config.py)
  python3 add-calendar.py School                  # only the feed named "School"
  python3 add-calendar.py -q                      # sync (e.g. daily via Task Scheduler)
  python3 add-calendar.py --url "webcal://..." --to "Gezin (Synology)" --name School --dry-run
"""

import argparse
import hashlib
import importlib.util
import sys
import urllib.error
import urllib.request
from pathlib import Path

import config

# Reuse the CalDAV and sync code of icloud-sync.py (its name has a hyphen)
_spec = importlib.util.spec_from_file_location(
    "icloud_sync", Path(__file__).with_name("icloud-sync.py"))
sync = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sync)

FEED_MARKER = "X-CALSYNC-FEED"


class Feed:
    """A calendar subscription, read like a CalDAV calendar by sync.sync_pair."""

    def __init__(self, name: str, url: str):
        self.label = f"Feed '{name}'"
        self.url = "https://" + url[len("webcal://"):] if url.lower().startswith("webcal://") else url

    def download(self) -> str:
        req = urllib.request.Request(self.url, headers={"User-Agent": "calsync"})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"{self.label}: HTTP {e.code} {e.reason}") from None
        except urllib.error.URLError as e:
            raise RuntimeError(f"{self.label}: {e.reason}") from None
        if "BEGIN:VCALENDAR" not in raw[:1000]:
            raise RuntimeError(f"{self.label}: the link did not return a calendar "
                               f"(expired or wrong link?)")
        return raw

    def objects(self, _url=None) -> list:
        """Splits the feed into one calendar object per event (UID), like CalDAV."""
        lines = sync.unfold(self.download())
        prodid = sync.first_value(lines, "PRODID") or "-//calsync//add-calendar//NL"
        timezones, events, block, depth = [], {}, None, 0
        for line in lines:
            if line.startswith("BEGIN:"):
                depth += 1
                if depth == 2:
                    block = [line]
                    continue
            if block is not None:
                block.append(line)
            if line.startswith("END:"):
                depth -= 1
                if depth == 1 and block is not None:
                    kind = block[0][6:].upper()
                    if kind == "VTIMEZONE":
                        timezones.append(block)
                    elif kind == "VEVENT":
                        uid = sync.event_value(block, "UID")
                        if not uid:     # a feed without UIDs: derive a stable one
                            uid = "calsync-" + hashlib.sha1(
                                (sync.event_value(block, "DTSTART") + "|" +
                                 sync.event_value(block, "SUMMARY")).encode("utf-8")).hexdigest()
                            block.insert(1, f"UID:{uid}")
                        events.setdefault(uid, []).append(block)
                    block = None

        objects = []
        for blocks in events.values():
            body = [l for b in blocks for l in b]
            text = "\n".join(body)
            used = [tz for tz in timezones
                    if f"TZID={sync.first_value(tz, 'TZID')}" in text
                    or f'TZID="{sync.first_value(tz, "TZID")}"' in text]
            obj = (["BEGIN:VCALENDAR", "VERSION:2.0", f"PRODID:{prodid}", "CALSCALE:GREGORIAN"]
                   + [l for tz in used for l in tz] + body + ["END:VCALENDAR"])
            objects.append({"data": "\n".join(obj)})
        return objects


def feeds_from_config() -> list:
    feeds = getattr(config, "ADD_CALENDARS", None)
    if not feeds:
        sys.exit("ADD_CALENDARS missing in config.py (see config-example.py), "
                 "or use --url and --to")
    for entry in feeds:
        if not isinstance(entry, (tuple, list)) or len(entry) != 3:
            sys.exit(f"ADD_CALENDARS: {entry!r} should be (\"name\", \"webcal://...\", "
                     f"\"Synology calendar\")")
    return [tuple(e) for e in feeds]


def main() -> None:
    p = argparse.ArgumentParser(
        description="Copy the events of calendar subscription links into Synology calendars.")
    p.add_argument("names", nargs="*", help="only these feeds from ADD_CALENDARS")
    p.add_argument("--url", help="a subscription link (webcal:// or https://), instead of config.py")
    p.add_argument("--to", help="with --url: the Synology calendar (name or CalDAV URL)")
    p.add_argument("--name", default="feed",
                   help="with --url: a short name for this feed (default: feed); "
                        "use the same name every time, it marks the feed's events")
    p.add_argument("--list-calendars", action="store_true",
                   help="list the Synology calendars and exit")
    p.add_argument("--dry-run", action="store_true", help="only show what would change")
    p.add_argument("-q", "--quiet", action="store_true", help="only print the totals")
    args = p.parse_args()

    try:
        syno, syno_cals = sync.connect_synology()
    except RuntimeError as e:
        sys.exit(str(e))

    if args.list_calendars:
        print("Synology:")
        for name, url in syno_cals:
            print(f"  {name:30} {url}")
        return

    if args.url:
        if not args.to:
            p.error("--url needs --to \"Synology calendar\"")
        feeds = [(args.name, args.url, args.to)]
    else:
        feeds = feeds_from_config()
        if args.names:
            unknown = set(args.names) - {f[0] for f in feeds}
            if unknown:
                sys.exit(f"Not in ADD_CALENDARS: {', '.join(sorted(unknown))}")
            feeds = [f for f in feeds if f[0] in args.names]

    keep_alarms = getattr(config, "SYNC_KEEP_ALARMS", False)
    ok = True
    for name, url, target in feeds:
        feed = Feed(name, url)
        label = f"{feed.label} → Synology '{target}'"
        try:
            dst_url = sync.resolve(syno_cals, target, "Synology")
            ok &= sync.sync_pair(feed, url, syno, dst_url, label, keep_alarms,
                                 adopt=False, dry_run=args.dry_run, quiet=args.quiet,
                                 marker=FEED_MARKER, tag=f"{name}|")
        except RuntimeError as e:
            print(f"{label}: {e}", file=sys.stderr)
            ok = False
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
