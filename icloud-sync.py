#!/usr/bin/env python3
"""
CalSync - iCloud ⇄ Synology Calendar
Mirrors calendars between iCloud and Synology via CalDAV, one way per pair:
e.g. "Richard" (iCloud) → "Richard (Synology)", or "Gezin (Synology)" →
"Gezin" (iCloud). The source is leading; changes made in the target to
synced events are overwritten on the next run.

Every copied event gets an X-CALSYNC-SOURCE property holding a fingerprint of
the source version. Only events carrying that marker are ever updated or
deleted, so events you create in the target yourself are left alone.

Usage:
  python3 icloud-sync.py --list-calendars    # show iCloud and Synology calendars
  python3 icloud-sync.py --dry-run           # show what would change
  python3 icloud-sync.py -q                  # sync (e.g. daily via Task Scheduler)
  python3 icloud-sync.py --adopt             # also overwrite existing events with the same UID
"""

import argparse
import base64
import hashlib
import ssl
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import re
from datetime import datetime, timedelta, timezone
try:                        # Python 3.9+; Synology DSM may still ship 3.8
    from zoneinfo import ZoneInfo
except ImportError:
    ZoneInfo = None
from urllib.parse import urljoin

import config

ICLOUD_URL = "https://caldav.icloud.com/"
NS = {"d": "DAV:", "c": "urn:ietf:params:xml:ns:caldav"}
MARKER = "X-CALSYNC-SOURCE"

# Removed from every copied event: attendees and organizer (Synology could
# otherwise send invitations), and our own marker if it ever comes back.
DROP_PROPS = {"ATTENDEE", "ORGANIZER"}
DROP_PREFIX = "X-CALSYNC-"     # every calsync marker (X-CALSYNC-SOURCE, X-CALSYNC-FEED)

# Events made by this repo's roster scripts are never copied: the roster is
# put into Synology by synology-roster.py, so copying would show it twice.
SKIP_UID_PREFIXES = ("family-roster-", "synology-roster-")


# ── iCalendar helpers ─────────────────────────────────────────────────────────

def unfold(raw: str) -> list:
    """RFC 5545: lines starting with a space or tab continue the previous line."""
    lines = []
    for line in raw.replace("\r\n", "\n").split("\n"):
        if line[:1] in (" ", "\t") and lines:
            lines[-1] += line[1:]
        elif line:
            lines.append(line)
    return lines


def fold(line: str) -> str:
    """Folds lines longer than 75 octets (RFC 5545)."""
    out, cur = [], b""
    for ch in line:
        b = ch.encode("utf-8")
        if len(cur) + len(b) > (75 if not out else 74):
            out.append(cur.decode("utf-8"))
            cur = b""
        cur += b
    out.append(cur.decode("utf-8"))
    return "\r\n ".join(out)


def prop_name(line: str) -> str:
    return line.split(":", 1)[0].split(";", 1)[0].upper()


def first_value(lines: list, name: str) -> str:
    return next((l.split(":", 1)[1] for l in lines
                 if ":" in l and prop_name(l) == name), "")


def event_line(lines: list, name: str) -> str:
    """The first `name` line directly inside a VEVENT (not in a VTIMEZONE or VALARM)."""
    stack = []
    for line in lines:
        if line.startswith("BEGIN:"):
            stack.append(line[6:].upper())
        elif line.startswith("END:"):
            if stack:
                stack.pop()
        elif stack and stack[-1] == "VEVENT" and ":" in line and prop_name(line) == name:
            return line
    return ""


def event_value(lines: list, name: str) -> str:
    line = event_line(lines, name)
    return line.split(":", 1)[1] if line else ""


def display(text: str) -> str:
    return (text.replace("\\n", " ").replace("\\,", ",")
                .replace("\\;", ";").replace("\\\\", "\\"))


GMT_OFFSET_RE = re.compile(r"^(?:GMT|UTC)([+-])(\d{1,2}):?(\d{2})?$", re.IGNORECASE)


def tz_for(tzid: str):
    """A tzinfo for a TZID, or None when it can't be resolved on this machine."""
    m = GMT_OFFSET_RE.match(tzid)
    if m:                   # e.g. "GMT+0200" (Apple), a fixed offset
        delta = timedelta(hours=int(m.group(2)), minutes=int(m.group(3) or 0))
        return timezone(delta if m.group(1) == "+" else -delta)
    if ZoneInfo is None:
        return None
    try:
        return ZoneInfo(tzid)
    except Exception:       # unknown name (e.g. a Windows zone) or no tz database
        return None


WEEKDAYS = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"]


def parse_offset(text: str):
    """"+0200" or "-070000" → timedelta."""
    m = re.match(r"^([+-])(\d{2})(\d{2})(\d{2})?$", text.strip())
    if not m:
        return None
    delta = timedelta(hours=int(m.group(2)), minutes=int(m.group(3)),
                      seconds=int(m.group(4) or 0))
    return delta if m.group(1) == "+" else -delta


def nth_weekday(year: int, month: int, weekday: int, n: int):
    """The n-th weekday of a month (n < 0 counts from the end), or None."""
    if n > 0:
        first = datetime(year, month, 1)
        day = first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))
    else:
        nxt = datetime(year + month // 12, month % 12 + 1, 1)
        last = nxt - timedelta(days=1)
        day = last - timedelta(days=(last.weekday() - weekday) % 7 + 7 * (-n - 1))
    return day if day.month == month else None


def vtimezone_offset(lines: list, tzid: str, local: datetime):
    """
    The UTC offset at `local` according to the VTIMEZONE for `tzid` inside the
    object itself (as sent by iCloud and Synology). Handles the usual yearly
    rules (e.g. last Sunday of March) and RDATEs. None if it can't tell.
    """
    blocks, cur, in_tz, this_tz = [], None, False, False
    for line in lines:
        if line == "BEGIN:VTIMEZONE":
            in_tz, this_tz = True, False
        elif line == "END:VTIMEZONE":
            in_tz = False
        elif in_tz and line in ("BEGIN:STANDARD", "BEGIN:DAYLIGHT"):
            cur = {"rdates": []}
        elif in_tz and line in ("END:STANDARD", "END:DAYLIGHT") and cur is not None:
            if this_tz:
                blocks.append(cur)
            cur = None
        elif in_tz and ":" in line:
            name, value = prop_name(line), line.split(":", 1)[1].strip()
            if cur is None:
                if name == "TZID" and value.strip('"') == tzid:
                    this_tz = True
            elif name == "DTSTART":
                cur["start"] = value
            elif name == "TZOFFSETTO":
                cur["to"] = parse_offset(value)
            elif name == "TZOFFSETFROM":
                cur["from"] = parse_offset(value)
            elif name == "RRULE":
                cur["rrule"] = dict(p.split("=", 1) for p in value.split(";") if "=" in p)
            elif name == "RDATE":
                cur["rdates"] += value.split(",")

    onsets = []             # (local onset time, offset from then on)
    for b in blocks:
        try:
            start = datetime.strptime(b["start"][:15], "%Y%m%dT%H%M%S")
        except (KeyError, ValueError):
            continue
        if b.get("to") is None:
            continue
        onsets.append((start, b["to"]))
        for rd in b["rdates"]:
            try:
                onsets.append((datetime.strptime(rd[:15], "%Y%m%dT%H%M%S"), b["to"]))
            except ValueError:
                pass
        rule = b.get("rrule")
        if not rule or rule.get("FREQ") != "YEARLY" or "BYMONTH" not in rule:
            continue
        m = re.match(r"^([+-]?\d)?(MO|TU|WE|TH|FR|SA|SU)$", rule.get("BYDAY", ""))
        if not m:
            continue
        until = None
        if "UNTIL" in rule:
            try:
                until = datetime.strptime(rule["UNTIL"][:8], "%Y%m%d") + timedelta(days=1)
            except ValueError:
                pass
        for year in (local.year - 1, local.year):
            day = nth_weekday(year, int(rule["BYMONTH"]), WEEKDAYS.index(m.group(2)),
                              int(m.group(1) or 1))
            if day is None:
                continue
            onset = day.replace(hour=start.hour, minute=start.minute, second=start.second)
            if onset >= start and (until is None or onset < until):
                onsets.append((onset, b["to"]))

    before = [o for o in onsets if o[0] <= local]
    if before:
        return max(before, key=lambda o: o[0])[1]
    if blocks and blocks[0].get("from") is not None:
        return blocks[0]["from"]
    return None


def start_key(lines: list) -> str:
    """
    DTSTART of the event for comparing calendars: in UTC when it has a time,
    so 14:15 Europe/Amsterdam equals 13:15Z. Without the tz database (Python
    3.8) the object's own VTIMEZONE is used; a TZID that still can't be
    resolved is kept in the key, so identical copies still match.
    """
    line = event_line(lines, "DTSTART")
    if not line:
        return ""
    head, value = line.split(":", 1)
    value = value.strip()
    if len(value) == 8 or value.endswith("Z"):
        return value
    tzid = next((p.split("=", 1)[1].strip('"') for p in head.split(";")[1:]
                 if p.upper().startswith("TZID=")), None)
    try:
        dt = datetime.strptime(value, "%Y%m%dT%H%M%S")
    except ValueError:
        return f"{value};{tzid}"
    if tzid:
        tz = tz_for(tzid)
        if tz is None:      # e.g. Python 3.8 without zoneinfo: use the object's VTIMEZONE
            offset = vtimezone_offset(lines, tzid, dt)
            if offset is None:
                return f"{value};{tzid}"
            tz = timezone(offset)
        dt = dt.replace(tzinfo=tz)
    else:
        dt = dt.astimezone()    # floating time: the local time of this machine
    return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def transform(raw: str, keep_alarms: bool, marker: str = MARKER, tag: str = "") -> tuple:
    """
    Prepares a calendar object for the other server. Returns
    (uid, summary, marker value, ics text with marker). The marker value is
    `tag` plus a fingerprint of the cleaned object, so any change in the
    source (or in the sync settings) is seen.
    """
    lines, skipping = [], False
    for line in unfold(raw):
        if line == "BEGIN:VALARM" and not keep_alarms:
            skipping = True
        name = prop_name(line)
        if not skipping and name not in DROP_PROPS and not name.startswith(DROP_PREFIX):
            lines.append(line)
        if line == "END:VALARM":
            skipping = False

    # DTSTAMP may change without the event changing; leave it out of the hash.
    digest = tag + hashlib.sha1("\n".join(
        l for l in lines if prop_name(l) != "DTSTAMP").encode("utf-8")).hexdigest()
    out = []
    for line in lines:
        if line == "END:VEVENT":
            out.append(f"{marker}:{digest}")
        out.append(line)
    ics = "\r\n".join(fold(l) for l in out) + "\r\n"
    return event_value(lines, "UID"), display(event_value(lines, "SUMMARY")), digest, ics


# ── CalDAV ────────────────────────────────────────────────────────────────────

class CalDAV:
    def __init__(self, label: str, user: str, password: str, verify_ssl: bool = True):
        token = base64.b64encode(f"{user}:{password}".encode()).decode()
        self.label = label
        self.auth = f"Basic {token}"
        self.ctx = None if verify_ssl else ssl._create_unverified_context()

    def request(self, method: str, url: str, body: str = None, headers: dict = None):
        h = {"Authorization": self.auth}
        if body is not None:
            h["Content-Type"] = "application/xml; charset=utf-8"
        h.update(headers or {})
        req = urllib.request.Request(url, data=body.encode("utf-8") if body else None,
                                     headers=h, method=method)
        try:
            with urllib.request.urlopen(req, timeout=60, context=self.ctx) as resp:
                return resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            if e.code == 401:
                sys.exit(f"{self.label}: login refused - check the user name and password in config.py")
            raise RuntimeError(f"{self.label} {method} {url}: HTTP {e.code} {e.reason}") from None
        except urllib.error.URLError as e:
            raise RuntimeError(f"{self.label} {method} {url}: {e.reason}") from None

    def propfind(self, url: str, props: str, depth: str = "0"):
        body = (f'<?xml version="1.0" encoding="utf-8"?>'
                f'<d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
                f'<d:prop>{props}</d:prop></d:propfind>')
        _, text = self.request("PROPFIND", url, body, {"Depth": depth})
        return ET.fromstring(text)

    def list_calendars(self, base: str) -> list:
        """Returns [(displayname, url)] of all calendars of the logged-in user."""
        root = self.propfind(base, "<d:current-user-principal/>")
        href = root.find(".//d:current-user-principal/d:href", NS)
        principal = urljoin(base, href.text) if href is not None else base

        root = self.propfind(principal, "<c:calendar-home-set/>")
        href = root.find(".//c:calendar-home-set/d:href", NS)
        home = urljoin(principal, href.text) if href is not None else principal

        root = self.propfind(home, "<d:displayname/><d:resourcetype/>", depth="1")
        found = []
        for r in root.findall("d:response", NS):
            if r.find(".//d:resourcetype/c:calendar", NS) is None:
                continue
            dn = r.find(".//d:displayname", NS)
            found.append((dn.text if dn is not None and dn.text else "?",
                          urljoin(home, r.find("d:href", NS).text)))
        return found

    def objects(self, cal_url: str) -> list:
        """Returns [{"href", "etag", "data"}] for every event object in the calendar."""
        body = ('<?xml version="1.0" encoding="utf-8"?>'
                '<c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
                '<d:prop><d:getetag/><c:calendar-data/></d:prop>'
                '<c:filter><c:comp-filter name="VCALENDAR">'
                '<c:comp-filter name="VEVENT"/></c:comp-filter></c:filter>'
                '</c:calendar-query>')
        _, text = self.request("REPORT", cal_url, body, {"Depth": "1"})
        found = []
        for r in ET.fromstring(text).findall("d:response", NS):
            data = r.find(".//c:calendar-data", NS)
            if data is None or not data.text:
                continue
            etag = r.find(".//d:getetag", NS)
            found.append({"href": urljoin(cal_url, r.find("d:href", NS).text),
                          "etag": etag.text if etag is not None else None,
                          "data": data.text})
        return found

    def put(self, url: str, ics: str, etag: str = None) -> None:
        h = {"Content-Type": "text/calendar; charset=utf-8"}
        h.update({"If-Match": etag} if etag else {"If-None-Match": "*"})
        self.request("PUT", url, ics, h)

    def delete(self, url: str, etag: str = None) -> None:
        self.request("DELETE", url, None, {"If-Match": etag} if etag else {})


def resolve(calendars: list, name: str, label: str) -> str:
    """Finds a calendar URL by display name; a value starting with http is used as is."""
    if name.startswith("http"):
        return name.rstrip("/") + "/"
    hits = [url for dn, url in calendars if dn == name]
    if len(hits) == 1:
        return hits[0]
    if hits:
        raise RuntimeError(f"{label}: more than one calendar is called '{name}' - "
                           f"put its URL in SYNC_CALENDARS instead (see --list-calendars)")
    raise RuntimeError(f"{label}: calendar '{name}' not found. "
                       f"Available: {', '.join(dn for dn, _ in calendars)}")


# ── Sync ──────────────────────────────────────────────────────────────────────

def sync_pair(src_dav: CalDAV, src_url: str, dst_dav: CalDAV, dst_url: str,
              label: str, keep_alarms: bool, adopt: bool, dry_run: bool,
              quiet: bool = False, marker: str = MARKER, tag: str = "") -> bool:
    """
    Makes the target match the source. Only target events whose `marker`
    property starts with `tag` belong to this sync and may be updated or
    deleted; everything else is left alone.
    """
    prefix = "[dry-run] " if dry_run else ""

    def detail(text: str) -> None:
        if not quiet:
            print(prefix + text)

    wanted, roster = {}, 0
    for obj in src_dav.objects(src_url):
        uid, summary, digest, ics = transform(obj["data"], keep_alarms, marker, tag)
        if uid.startswith(SKIP_UID_PREFIXES):
            roster += 1
        elif uid:
            # A source event that is itself a copy of a target event (made by
            # calendar-merge.py or a sync the other way) must not overwrite it.
            mirror = bool(event_value(unfold(obj["data"]), MARKER))
            wanted[uid] = {"summary": summary, "digest": digest, "ics": ics, "mirror": mirror}

    managed, foreign = {}, {}
    for obj in dst_dav.objects(dst_url):
        lines = unfold(obj["data"])
        uid = event_value(lines, "UID")
        digest = first_value(lines, marker)
        mine = bool(digest) and digest.startswith(tag)
        (managed if mine else foreign)[uid] = dict(obj, digest=digest)

    if not wanted and not roster and managed:
        print(f"{label}: {src_dav.label} gave no events at all while {dst_dav.label} has "
              f"{len(managed)} synced ones - skipped, nothing deleted")
        return False

    added = updated = deleted = unchanged = skipped = 0
    for uid, ev in wanted.items():
        old = managed.get(uid) or (foreign.get(uid) if adopt else None)
        if old is None and uid in foreign and ev["mirror"]:
            unchanged += 1      # the original is already there
        elif old is None and uid in foreign:
            print(f"{prefix}! overgeslagen (bestond al in {dst_dav.label}, zie --adopt): {ev['summary']}")
            skipped += 1
        elif old is None:
            detail(f"+ nieuw:     {ev['summary']}")
            if not dry_run:
                name = hashlib.sha1(uid.encode("utf-8")).hexdigest() + ".ics"
                dst_dav.put(urljoin(dst_url, name), ev["ics"])
            added += 1
        elif old["digest"] != ev["digest"]:
            detail(f"~ gewijzigd: {ev['summary']}")
            if not dry_run:
                dst_dav.put(old["href"], ev["ics"], old["etag"])
            updated += 1
        else:
            unchanged += 1

    for uid, old in managed.items():
        if uid in wanted:
            continue
        detail(f"- verwijderd: {display(event_value(unfold(old['data']), 'SUMMARY'))}")
        if not dry_run:
            dst_dav.delete(old["href"], old["etag"])
        deleted += 1

    print(f"{prefix}{label}: {added} nieuw, {updated} gewijzigd, {deleted} verwijderd, "
          f"{unchanged} ongewijzigd" + (f", {skipped} overgeslagen" if skipped else "")
          + (f", {roster} rooster-afspraken niet gekopieerd" if roster else "") + "\n")
    return True


def parse_pairs(pairs) -> list:
    """
    SYNC_CALENDARS is a list of (iCloud name, direction, Synology name), with
    direction "->" (iCloud to Synology) or "<-" (Synology to iCloud). The old
    form, a dict {iCloud name: Synology name}, means "->" for every pair.
    """
    if isinstance(pairs, dict):
        return [(i, "->", s) for i, s in pairs.items()]
    result = []
    for entry in pairs:
        if (not isinstance(entry, (tuple, list)) or len(entry) != 3
                or entry[1] not in ("->", "<-")):
            raise ValueError(f"{entry!r} should be (\"iCloud name\", \"->\" or \"<-\", "
                             f"\"Synology name\")")
        result.append(tuple(entry))
    return result


def connect_synology() -> tuple:
    for key in ("SYNOLOGY_CALDAV_URL", "SYNOLOGY_USER", "SYNOLOGY_PASSWORD"):
        if not getattr(config, key, None):
            sys.exit(f"{key} missing in config.py (see config-example.py)")
    syno = CalDAV("Synology", config.SYNOLOGY_USER, config.SYNOLOGY_PASSWORD,
                  getattr(config, "SYNOLOGY_VERIFY_SSL", True))
    # Discovery starts at the server's /caldav/ root, whatever path is configured
    syno_base = urljoin(config.SYNOLOGY_CALDAV_URL, "/caldav/")
    return syno, syno.list_calendars(syno_base)


def connect() -> tuple:
    for key in ("ICLOUD_USER", "ICLOUD_APP_PASSWORD"):
        if not getattr(config, key, None):
            sys.exit(f"{key} missing in config.py (see config-example.py)")
    syno, syno_cals = connect_synology()
    icloud = CalDAV("iCloud", config.ICLOUD_USER, config.ICLOUD_APP_PASSWORD)
    return icloud, icloud.list_calendars(ICLOUD_URL), syno, syno_cals


def main() -> None:
    p = argparse.ArgumentParser(description="Mirror calendars between iCloud and Synology Calendar.")
    p.add_argument("--list-calendars", action="store_true",
                   help="list the iCloud and Synology calendars and exit")
    p.add_argument("--dry-run", action="store_true", help="only show what would change")
    p.add_argument("--adopt", action="store_true",
                   help="also overwrite target events with the same UID that this script "
                        "did not create (e.g. from an earlier manual import)")
    p.add_argument("-q", "--quiet", action="store_true", help="only print the totals")
    args = p.parse_args()

    try:
        icloud, icloud_cals, syno, syno_cals = connect()
    except RuntimeError as e:
        sys.exit(str(e))

    if args.list_calendars:
        for label, cals in (("iCloud", icloud_cals), ("Synology", syno_cals)):
            print(f"{label}:")
            for name, url in cals:
                print(f"  {name:30} {url}")
            print()
        return

    pairs = getattr(config, "SYNC_CALENDARS", None)
    if not pairs:
        sys.exit("SYNC_CALENDARS missing in config.py (see config-example.py)")
    keep_alarms = getattr(config, "SYNC_KEEP_ALARMS", False)

    try:
        pairs = parse_pairs(pairs)
    except ValueError as e:
        sys.exit(f"SYNC_CALENDARS: {e}")

    ok = True
    for icloud_name, direction, syno_name in pairs:
        if direction == "->":
            src = (icloud, icloud_cals, icloud_name)
            dst = (syno, syno_cals, syno_name)
        else:
            src = (syno, syno_cals, syno_name)
            dst = (icloud, icloud_cals, icloud_name)
        label = f"{src[0].label} '{src[2]}' → {dst[0].label} '{dst[2]}'"
        try:
            src_url = resolve(src[1], src[2], src[0].label)
            dst_url = resolve(dst[1], dst[2], dst[0].label)
            ok &= sync_pair(src[0], src_url, dst[0], dst_url, label,
                            keep_alarms, args.adopt, args.dry_run, args.quiet)
        except RuntimeError as e:
            print(f"{label}: {e}", file=sys.stderr)
            ok = False
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
