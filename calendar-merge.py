#!/usr/bin/env python3
"""
CalSync - merge an iCloud and a Synology calendar
Compares one iCloud calendar with one Synology calendar and copies the events
that are missing on one side to the other, both ways. Nothing is ever deleted.

An event counts as present on the other side when it has the same UID, or the
same title and start time (so manual duplicates are not copied again).
Skipped: roster events (made by family-roster.py / synology-roster.py) and
copies made by icloud-sync.py whose original is gone, so deleted events don't
come back.

Changes are also carried over, for an original and its copy (made by this
script or icloud-sync.py, same UID): when one of them was changed, the other
is brought in line, whichever side the change was made on. Only what an event
is counts (title, times, place, description, repeats and so on), not the
details the servers rewrite themselves. When both were changed, the most
recently changed one wins. The reminders of an original are kept when it
takes over a change from its copy. An original with invitees (ATTENDEE) is
never changed this way, so no invitations are sent: change it yourself.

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


# What an event *is*. Everything else (VTIMEZONE, DTSTAMP, LAST-MODIFIED,
# SEQUENCE, X-... properties, the order of the lines) is rewritten by the
# servers themselves, so it is left out when an original and its copy are
# compared. Times are compared in UTC.
CONTENT_PROPS = {"SUMMARY", "LOCATION", "DESCRIPTION", "DTSTART", "DTEND", "DURATION",
                 "RRULE", "RDATE", "EXDATE", "RECURRENCE-ID", "STATUS", "TRANSP",
                 "CLASS", "URL", "CATEGORIES"}
TIME_PROPS = {"DTSTART", "DTEND", "RDATE", "EXDATE", "RECURRENCE-ID"}
DEFAULTS = {("TRANSP", "OPAQUE"), ("CLASS", "PUBLIC")}     # like empty values: the same as leaving them out


def vevents(lines: list) -> list:
    """The VEVENT blocks of a calendar object, each as its own list of lines."""
    blocks, cur = [], None
    for line in lines:
        if line == "BEGIN:VEVENT":
            cur = [line]
        elif cur is not None:
            cur.append(line)
            if line == "END:VEVENT":
                blocks.append(cur)
                cur = None
    return blocks


def own_lines(block: list) -> list:
    """The property lines of a VEVENT block itself, without its VALARMs."""
    out, depth = [], 0
    for line in block[1:-1]:
        if line.startswith("BEGIN:"):
            depth += 1
        elif line.startswith("END:"):
            depth -= 1
        elif depth == 0 and ":" in line:
            out.append(line)
    return out


def timezones(lines: list) -> list:
    """Only the VTIMEZONE blocks of a calendar object."""
    out, inside = [], False
    for line in lines:
        if line == "BEGIN:VTIMEZONE":
            inside = True
        if inside:
            out.append(line)
        if line == "END:VTIMEZONE":
            inside = False
    return out


def utc_value(line: str, tz_lines: list) -> str:
    """The value(s) of a date/time property, in UTC where they have a time."""
    head, value = line.split(":", 1)
    params = head[len(prop_name(line)):]
    return ",".join(sync.start_key(tz_lines + ["BEGIN:VEVENT", f"DTSTART{params}:{v}",
                                               "END:VEVENT"])
                    for v in value.split(","))


def prop_name(line: str) -> str:
    return sync.prop_name(line)


def recurrence_id(block: list, tz_lines: list) -> str:
    line = next((l for l in own_lines(block) if prop_name(l) == "RECURRENCE-ID"), "")
    return utc_value(line, tz_lines) if line else ""


def content(lines: list) -> tuple:
    """What the event is, comparable between servers (see CONTENT_PROPS)."""
    tz_lines = timezones(lines)
    result = []
    for block in vevents(lines):
        props = []
        for line in own_lines(block):
            name = prop_name(line)
            if name not in CONTENT_PROPS:
                continue
            value = (utc_value(line, tz_lines) if name in TIME_PROPS
                     else line.split(":", 1)[1].strip())
            if value and (name, value.upper()) not in DEFAULTS:
                props.append((name, value))
        result.append(tuple(sorted(props)))
    return tuple(sorted(result))


def last_modified(lines: list) -> str:
    """The latest LAST-MODIFIED of the object's VEVENTs ("" when there is none)."""
    return max((l.split(":", 1)[1].strip() for b in vevents(lines) for l in own_lines(b)
                if prop_name(l) == "LAST-MODIFIED"), default="")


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
            "marker": sync.first_value(lines, sync.MARKER),
            "lines": lines,
            "href": obj["href"],
            "etag": obj["etag"],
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


def with_alarms(new_lines: list, old_lines: list) -> list:
    """
    The new version with the reminders (VALARMs) of the old version put back
    into the matching VEVENTs, for VEVENTs that have no reminders of their own.
    """
    old_tz, new_tz = timezones(old_lines), timezones(new_lines)
    alarms = {}
    for block in vevents(old_lines):
        found, inside = [], False
        for line in block:
            if line == "BEGIN:VALARM":
                inside = True
            if inside:
                found.append(line)
            if line == "END:VALARM":
                inside = False
        alarms[recurrence_id(block, old_tz)] = found

    out, block = [], None
    for line in new_lines:
        if line == "BEGIN:VEVENT":
            block = [line]
        elif block is not None:
            block.append(line)
            if line == "END:VEVENT":
                if "BEGIN:VALARM" not in block:
                    block[-1:-1] = alarms.get(recurrence_id(block, new_tz), [])
                out.extend(block)
                block = None
        else:
            out.append(line)
    return out


def sync_changes(a: list, a_dav, b: list, b_dav, keep_alarms: bool,
                 dry_run: bool, quiet: bool) -> None:
    """
    For every original on one side with its copy on the other (same UID, the
    copy carrying the X-CALSYNC-SOURCE marker), brings the side that wasn't
    changed in line with the side that was.
    """
    prefix = "[dry-run] " if dry_run else ""
    by_uid = {e["uid"]: e for e in b}
    to_b = to_a = invitees = 0

    for ev_a in a:
        ev_b = by_uid.get(ev_a["uid"])
        if (ev_b is None or ev_a["copy"] == ev_b["copy"]
                or ev_a["uid"].startswith(sync.SKIP_UID_PREFIXES)):
            continue
        if content(ev_a["lines"]) == content(ev_b["lines"]):
            continue
        (orig, orig_dav), (copy, copy_dav) = sorted(
            ((ev_a, a_dav), (ev_b, b_dav)), key=lambda x: x[0]["copy"])

        # The marker holds the fingerprint of the original as it was copied:
        # if it still matches, the original wasn't touched and the copy was.
        orig_changed = sync.transform(orig["data"], keep_alarms)[2] != copy["marker"]
        copy_wins = (not orig_changed
                     or last_modified(copy["lines"]) > last_modified(orig["lines"]))
        both = " (beide gewijzigd, de nieuwste wint)" if orig_changed and copy_wins else ""

        if not copy_wins:
            if not quiet:
                print(f"{prefix}~ {orig_dav.label} → {copy_dav.label}: {orig['summary']}")
            if not dry_run:
                copy_dav.put(copy["href"], sync.transform(orig["data"], keep_alarms)[3],
                             copy["etag"])
        elif sync.event_line(orig["lines"], "ATTENDEE"):
            print(f"{prefix}! niet overgenomen (heeft genodigden, pas het zelf aan in "
                  f"{orig_dav.label}): {copy['summary']}")
            invitees += 1
            continue
        else:
            if not quiet:
                print(f"{prefix}~ {copy_dav.label} → {orig_dav.label}: {copy['summary']}{both}")
            if not dry_run:
                lines = [l for l in copy["lines"] if not prop_name(l).startswith(sync.DROP_PREFIX)]
                if not keep_alarms:
                    lines = with_alarms(lines, orig["lines"])
                orig_dav.put(orig["href"], "\r\n".join(sync.fold(l) for l in lines) + "\r\n",
                             orig["etag"])
                # Copy the original back as the server stored it, so the copy's
                # marker matches the original again (icloud-sync.py sees no change).
                _, stored = orig_dav.request("GET", orig["href"])
                copy_dav.put(copy["href"], sync.transform(stored, keep_alarms)[3], copy["etag"])

        if (copy_dav if copy_wins else orig_dav) is a_dav:
            to_b += 1
        else:
            to_a += 1

    print(f"{prefix}Wijzigingen: {to_b} {a_dav.label} → {b_dav.label}, "
          f"{to_a} {b_dav.label} → {a_dav.label}"
          + (f", {invitees} niet overgenomen (genodigden)" if invitees else ""))


def main() -> None:
    p = argparse.ArgumentParser(
        description="Copy the events missing on either side between an iCloud and a Synology "
                    "calendar, and carry changes between originals and their copies.")
    p.add_argument("icloud", nargs="?", help="name of the iCloud calendar")
    p.add_argument("synology", nargs="?", help="name (or CalDAV URL) of the Synology calendar")
    p.add_argument("--list-calendars", action="store_true",
                   help="list the iCloud and Synology calendars and exit")
    p.add_argument("--dry-run", action="store_true", help="only show what would be copied or changed")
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
        sync_changes(icloud_events, icloud, syno_events, syno,
                     keep_alarms, args.dry_run, args.quiet)
    except RuntimeError as e:
        sys.exit(str(e))


if __name__ == "__main__":
    main()
