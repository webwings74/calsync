#!/usr/bin/env python3
"""
CalSync - merge an iCloud and a Synology calendar
Compares one iCloud calendar with one Synology calendar and copies the events
that are missing on one side to the other, both ways. Nothing is ever changed
or deleted: it only adds what is missing.

An event counts as present on the other side when it has the same UID, or the
same title and start time (so manual duplicates are not copied again).
Skipped: roster events (made by family-roster.py / synology-roster.py) and
copies made by icloud-sync.py whose original is gone, so deleted events don't
come back.

Uses the same settings as icloud-sync.py (config.py).

Usage:
  python3 calendar-merge.py --list-calendars
  python3 calendar-merge.py "Gezin" "Gezin (Synology)" --dry-run
  python3 calendar-merge.py "Gezin" "Gezin (Synology)"
"""

import argparse
import hashlib
import importlib.util
import sys
from pathlib import Path
from urllib.parse import urljoin

import config

# Reuse the CalDAV code of icloud-sync.py (its name has a hyphen, so no plain import)
_spec = importlib.util.spec_from_file_location(
    "icloud_sync", Path(__file__).with_name("icloud-sync.py"))
sync = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sync)


def read_side(dav, url: str) -> list:
    events = []
    for obj in dav.objects(url):
        lines = sync.unfold(obj["data"])
        uid = sync.event_value(lines, "UID")
        if not uid:
            continue
        events.append({
            "uid": uid,
            "summary": sync.display(sync.event_value(lines, "SUMMARY")),
            "start": sync.start_key(lines),
            "copy": bool(sync.event_value(lines, sync.MARKER)),
            "data": obj["data"],
        })
    return events


def match_key(ev: dict) -> tuple:
    return (ev["summary"].strip().lower(), ev["start"])


def copy_missing(src: list, src_dav, dst: list, dst_dav, dst_url: str,
                 keep_alarms: bool, dry_run: bool, quiet: bool) -> None:
    prefix = "[dry-run] " if dry_run else ""
    have_uid = {e["uid"] for e in dst}
    have_key = {match_key(e) for e in dst}
    copied = present = roster = orphans = 0

    for ev in src:
        if ev["uid"].startswith(sync.SKIP_UID_PREFIXES):
            roster += 1
        elif ev["uid"] in have_uid or match_key(ev) in have_key:
            present += 1
        elif ev["copy"]:
            orphans += 1        # a synced copy whose original is gone: don't revive it
        else:
            if not quiet:
                print(f"{prefix}+ {src_dav.label} → {dst_dav.label}: {ev['summary']}")
            if not dry_run:
                _, _, _, ics = sync.transform(ev["data"], keep_alarms)
                name = hashlib.sha1(ev["uid"].encode("utf-8")).hexdigest() + ".ics"
                dst_dav.put(urljoin(dst_url, name), ics)
            copied += 1

    extra = []
    if roster:
        extra.append(f"{roster} rooster-afspraken niet gekopieerd")
    if orphans:
        extra.append(f"{orphans} kopieën zonder origineel overgeslagen")
    print(f"{prefix}{src_dav.label} → {dst_dav.label}: {copied} gekopieerd, "
          f"{present} stonden er al" + "".join(", " + x for x in extra))


def main() -> None:
    p = argparse.ArgumentParser(
        description="Copy the events missing on either side between an iCloud and a Synology calendar.")
    p.add_argument("icloud", nargs="?", help="name of the iCloud calendar")
    p.add_argument("synology", nargs="?", help="name (or CalDAV URL) of the Synology calendar")
    p.add_argument("--list-calendars", action="store_true",
                   help="list the iCloud and Synology calendars and exit")
    p.add_argument("--dry-run", action="store_true", help="only show what would be copied")
    p.add_argument("-q", "--quiet", action="store_true", help="only print the totals")
    args = p.parse_args()

    try:
        icloud, icloud_cals, syno, syno_cals = sync.connect()
    except RuntimeError as e:
        sys.exit(str(e))

    if args.list_calendars:
        for label, cals in (("iCloud", icloud_cals), ("Synology", syno_cals)):
            print(f"{label}:")
            for name, url in cals:
                print(f"  {name:30} {url}")
            print()
        return
    if not args.icloud or not args.synology:
        p.error("give the iCloud and the Synology calendar, e.g. \"Gezin\" \"Gezin (Synology)\"")

    keep_alarms = getattr(config, "SYNC_KEEP_ALARMS", False)
    try:
        icloud_url = sync.resolve(icloud_cals, args.icloud, "iCloud")
        syno_url = sync.resolve(syno_cals, args.synology, "Synology")
        # Read both sides first, so events copied one way aren't copied back
        icloud_events = read_side(icloud, icloud_url)
        syno_events = read_side(syno, syno_url)
        print(f"iCloud '{args.icloud}': {len(icloud_events)} afspraken, "
              f"Synology '{args.synology}': {len(syno_events)} afspraken\n")
        copy_missing(icloud_events, icloud, syno_events, syno, syno_url,
                     keep_alarms, args.dry_run, args.quiet)
        copy_missing(syno_events, syno, icloud_events, icloud, icloud_url,
                     keep_alarms, args.dry_run, args.quiet)
    except RuntimeError as e:
        sys.exit(str(e))


if __name__ == "__main__":
    main()
