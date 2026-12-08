# Copy this file to config.py and fill in your own values.
ICS_URL     = "https://example.com/your-roster.ics"   # personal ICS URL of your flight roster
CAL_PATH    = "/username/calendar-id/"                 # DAViCal calendar path
PHP_BIN     = "/usr/local/bin/php74"                   # path to PHP binary on the NAS
LOAD_SCRIPT = "/volume1/@appstore/Calendar/davical/scripts/load_calendar.php"
LOG_FILE    = "/volume1/Projects/calsync.log"

# family-roster.py --upload: iCloud calendar to sync the family roster to
ICLOUD_USER         = "you@icloud.com"          # Apple ID
ICLOUD_APP_PASSWORD = "xxxx-xxxx-xxxx-xxxx"     # app-specific password (account.apple.com)
ICLOUD_CALENDAR     = "Familie"                 # exact name of the (shared) iCloud calendar

# synology-roster.py --upload: Synology Calendar to sync the family roster to
SYNOLOGY_CALDAV_URL = "https://your-nas.synology.me:20003/caldav/username/calendar-id/"  # Calendar > ⋮ > CalDAV Account
SYNOLOGY_USER       = "username"                # DSM user that owns (or may edit) the calendar
SYNOLOGY_PASSWORD   = "password"
SYNOLOGY_VERIFY_SSL = True                      # set to False for a self-signed certificate

# icloud-sync.py: (iCloud calendar, direction, Synology calendar or its CalDAV URL)
#   "->" copies iCloud to Synology, "<-" copies Synology to iCloud.
# Uses ICLOUD_USER / ICLOUD_APP_PASSWORD and the SYNOLOGY_* settings above.
SYNC_CALENDARS = [
    ("Richard", "->", "Richard (Synology)"),
    ("Gezin",   "<-", "Gezin (Synology)"),
]
SYNC_KEEP_ALARMS = False                        # True: also copy reminders (alarms) to Synology

# add-calendar.py: (name, subscription link, Synology calendar or its CalDAV URL)
# The name marks the feed's events in Synology: keep it the same once in use.
ADD_CALENDARS = [
    ("School", "webcal://example.com/your-school-feed.ics", "Gezin (Synology)"),
]
