#!/usr/bin/env python3
"""
Google Calendar ICS Importer
Supports: recurring events, attendees, batch ICS folders, calendar name selection,
          pre-import duplicate detection via iCalUID index
Usage:
    python gcal_import.py --file calendar.ics --calendar "My Calendar"
    python gcal_import.py --folder ./ics_files  --calendar "My Calendar"
    python gcal_import.py --file calendar.ics   --list-calendars
    python gcal_import.py --file calendar.ics   --service-account sa.json --impersonate user@domain.com
"""

import argparse
import time
import sys
import os
import glob
import logging
from datetime import datetime, date

from google.oauth2.credentials import Credentials
from google.oauth2 import service_account
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from icalendar import Calendar, vDatetime, vDate, vText

# ── Logging ──────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/calendar"]
TOKEN_FILE = "token.json"
CREDENTIALS_FILE = "credentials.json"

# Sustained safe rate: ~8 req/s; burst back-off handled separately
REQUEST_DELAY = 0.12   # seconds between requests


# ── Auth ─────────────────────────────────────────────────────────────────────

def get_oauth_credentials():
    """Interactive OAuth2 flow with token caching."""
    creds = None
    if os.path.exists(TOKEN_FILE):
        creds = Credentials.from_authorized_user_file(TOKEN_FILE, SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not os.path.exists(CREDENTIALS_FILE):
                log.error(
                    "credentials.json not found. Download it from "
                    "Google Cloud Console → APIs & Services → Credentials."
                )
                sys.exit(1)
            flow = InstalledAppFlow.from_client_secrets_file(CREDENTIALS_FILE, SCOPES)
            creds = flow.run_local_server(port=0)
        with open(TOKEN_FILE, "w") as f:
            f.write(creds.to_json())
    return creds


def get_service_account_credentials(sa_file: str, impersonate: str | None = None):
    """Service account auth, optionally impersonating a Workspace user."""
    creds = service_account.Credentials.from_service_account_file(
        sa_file, scopes=SCOPES
    )
    if impersonate:
        creds = creds.with_subject(impersonate)
    return creds


# ── Calendar helpers ──────────────────────────────────────────────────────────

def list_calendars(service) -> list[dict]:
    """Return all calendars the authenticated user can write to."""
    result = service.calendarList().list().execute()
    return result.get("items", [])


def find_calendar_id(service, name: str) -> str:
    """Resolve a calendar display name to its ID. Exits if not found."""
    calendars = list_calendars(service)
    matches = [c for c in calendars if c.get("summary", "").lower() == name.lower()]
    if not matches:
        available = [c.get("summary") for c in calendars]
        log.error("Calendar '%s' not found. Available calendars:\n  %s", name,
                  "\n  ".join(available))
        sys.exit(1)
    if len(matches) > 1:
        log.warning("Multiple calendars named '%s' — using first match.", name)
    return matches[0]["id"]


# ── Duplicate detection ───────────────────────────────────────────────────────

def _extract_start_key(start: dict | None) -> str:
    """Pull the date/dateTime string from a Google API start/end block."""
    if not start:
        return ""
    return start.get("dateTime") or start.get("date") or ""


def make_fingerprint(summary: str, start_key: str) -> str:
    """
    Content fingerprint: normalised title + start datetime/date.
    Used as a fallback when UID matching is unreliable.
    Normalisation: lowercase, collapse whitespace.
    """
    norm = " ".join(summary.lower().split())
    return f"{norm}|{start_key}"


def build_existing_index(service, calendar_id: str) -> tuple[set[str], set[str]]:
    """
    Page through all events and build two parallel indexes:
      - uid_index:         set of raw iCalUIDs as stored by Google
      - uid_index_bare:    same UIDs with any '@...' suffix stripped
                           (Google appends e.g. '@google.com' on ingest)
      - fingerprint_index: set of 'normalised_title|start_dt' strings
                           (fallback when UIDs don't match)

    Returns (uid_index | uid_index_bare, fingerprint_index) as a 2-tuple
    so callers get a single unified UID set to check against.
    """
    log.info("Fetching existing events from calendar for duplicate check…")
    uid_index:         set[str] = set()
    fingerprint_index: set[str] = set()
    page_token = None
    page = 0

    while True:
        page += 1
        kwargs = {
            "calendarId": calendar_id,
            "fields": "nextPageToken,items(iCalUID,summary,start)",
            "maxResults": 2500,
            "showDeleted": False,
            "singleEvents": False,  # recurring masters only, not instances
        }
        if page_token:
            kwargs["pageToken"] = page_token

        try:
            result = service.events().list(**kwargs).execute()
        except HttpError as e:
            log.error("Failed to fetch existing events (page %d): %s", page, e)
            break

        for item in result.get("items", []):
            uid = item.get("iCalUID", "")
            if uid:
                uid_index.add(uid)
                # Also store the bare UID without any '@domain' suffix
                bare = uid.split("@")[0]
                uid_index.add(bare)

            summary   = item.get("summary", "")
            start_key = _extract_start_key(item.get("start"))
            if summary and start_key:
                fingerprint_index.add(make_fingerprint(summary, start_key))

        page_token = result.get("nextPageToken")
        if not page_token:
            break

    log.info(
        "  Index built — %d UID entries, %d content fingerprints",
        len(uid_index), len(fingerprint_index),
    )
    return uid_index, fingerprint_index


def is_duplicate(event: dict,
                 uid_index: set[str],
                 fingerprint_index: set[str]) -> tuple[bool, str]:
    """
    Two-layer duplicate check. Returns (is_dup, reason_string).

    Layer 1 — iCalUID match (authoritative):
      Checks both the raw UID and its bare form (without '@domain' suffix)
      to handle Google's UID normalisation on ingest.

    Layer 2 — Content fingerprint (fallback):
      Matches on normalised(summary) + start datetime/date.
      Catches re-exported ICS files where UIDs were regenerated by the
      source system but the event itself is identical.
      NOT used for events that have no summary or no start — those are
      ambiguous and will be inserted rather than silently dropped.
    """
    uid = event.get("iCalUID", "")

    # Layer 1a: exact UID match
    if uid and uid in uid_index:
        return True, f"UID match ({uid})"

    # Layer 1b: bare UID match (strips '@google.com' etc.)
    bare = uid.split("@")[0] if uid else ""
    if bare and bare in uid_index:
        return True, f"bare-UID match ({bare})"

    # Layer 2: content fingerprint
    summary   = event.get("summary", "")
    start_key = _extract_start_key(event.get("start"))
    if summary and start_key:
        fp = make_fingerprint(summary, start_key)
        if fp in fingerprint_index:
            return True, f"content fingerprint match ({summary!r} @ {start_key})"

    return False, ""


# ── ICS parsing ───────────────────────────────────────────────────────────────

def normalize_dt(dt_value) -> dict:
    """Convert icalendar date/datetime to Google Calendar API format."""
    if dt_value is None:
        return None
    val = dt_value.dt if hasattr(dt_value, "dt") else dt_value
    if isinstance(val, datetime):
        tz = str(val.tzinfo) if val.tzinfo else "UTC"
        return {"dateTime": val.isoformat(), "timeZone": tz}
    elif isinstance(val, date):
        return {"date": val.isoformat()}
    return None


def parse_attendees(component) -> list[dict]:
    """Extract attendees from a VEVENT component."""
    attendees = []
    raw = component.get("ATTENDEE")
    if raw is None:
        return attendees

    # icalendar may return a single value or a list
    entries = raw if isinstance(raw, list) else [raw]

    for entry in entries:
        email = str(entry).replace("mailto:", "").strip()
        if not email:
            continue
        attendee = {"email": email}
        params = entry.params if hasattr(entry, "params") else {}
        cn = params.get("CN")
        if cn:
            attendee["displayName"] = str(cn)
        role = params.get("ROLE", "").upper()
        if role == "CHAIR":
            attendee["organizer"] = True
        rsvp = params.get("RSVP", "").upper()
        if rsvp == "TRUE":
            attendee["responseStatus"] = "needsAction"
        partstat = params.get("PARTSTAT", "").upper()
        status_map = {
            "ACCEPTED": "accepted",
            "DECLINED": "declined",
            "TENTATIVE": "tentative",
            "NEEDS-ACTION": "needsAction",
        }
        if partstat in status_map:
            attendee["responseStatus"] = status_map[partstat]
        attendees.append(attendee)

    return attendees


def parse_rrule(component) -> dict:
    """Extract recurrence rules and exceptions as Google API recurrence strings."""
    recurrence = []

    rrule = component.get("RRULE")
    if rrule:
        # icalendar may return a single vRecur object or a list of them
        rrules = rrule if isinstance(rrule, list) else [rrule]
        for rule in rrules:
            # Rebuild RRULE string from the parsed vRecur object
            parts = []
            for key, values in rule.items():
                formatted = []
                for v in values:
                    if isinstance(v, datetime):
                        formatted.append(v.strftime("%Y%m%dT%H%M%SZ"))
                    elif isinstance(v, date):
                        formatted.append(v.strftime("%Y%m%d"))
                    elif hasattr(v, "name"):          # weekday objects
                        n = v.n
                        formatted.append(f"{n}{v.name}" if n else v.name)
                    else:
                        formatted.append(str(v).upper())
                parts.append(f"{key}={','.join(formatted)}")
            recurrence.append("RRULE:" + ";".join(parts))

    for prop in ("EXDATE", "RDATE"):
        raw = component.get(prop)
        if raw:
            items = raw if isinstance(raw, list) else [raw]
            for item in items:
                recurrence.append(f"{prop}:{item.to_ical().decode()}")

    return recurrence


def build_event(component) -> dict | None:
    """Convert a VEVENT component to a Google Calendar API event dict."""
    dtstart = normalize_dt(component.get("DTSTART"))
    dtend   = normalize_dt(component.get("DTEND"))

    if not dtstart:
        log.warning("Skipping event with no DTSTART: %s", component.get("SUMMARY"))
        return None

    # If no DTEND, default to DTSTART (all-day or zero-duration)
    if not dtend:
        dtend = dtstart

    event = {
        "summary":     str(component.get("SUMMARY", "Untitled")),
        "description": str(component.get("DESCRIPTION", "")),
        "location":    str(component.get("LOCATION", "")),
        "start":       dtstart,
        "end":         dtend,
    }

    # iCal UID — preserves identity for events.import()
    uid = component.get("UID")
    if uid:
        event["iCalUID"] = str(uid)

    # Status
    status = str(component.get("STATUS", "")).upper()
    status_map = {"CONFIRMED": "confirmed", "TENTATIVE": "tentative", "CANCELLED": "cancelled"}
    if status in status_map:
        event["status"] = status_map[status]

    # Visibility
    klass = str(component.get("CLASS", "")).upper()
    class_map = {"PUBLIC": "public", "PRIVATE": "private", "CONFIDENTIAL": "confidential"}
    if klass in class_map:
        event["visibility"] = class_map[klass]

    # Organizer
    organizer = component.get("ORGANIZER")
    if organizer:
        email = str(organizer).replace("mailto:", "").strip()
        params = organizer.params if hasattr(organizer, "params") else {}
        cn = params.get("CN")
        org_entry = {"email": email}
        if cn:
            org_entry["displayName"] = str(cn)
        event["organizer"] = org_entry

    # Attendees
    attendees = parse_attendees(component)
    if attendees:
        event["attendees"] = attendees

    # Recurrence
    recurrence = parse_rrule(component)
    if recurrence:
        event["recurrence"] = recurrence

    # Strip empty strings
    for key in ("description", "location"):
        if not event[key]:
            del event[key]

    return event


# ── API calls with retry ──────────────────────────────────────────────────────

def insert_event_with_retry(service, calendar_id: str, event: dict,
                             retries: int = 5) -> dict | None:
    """
    Insert event using events.import() (preserves UID) with exponential back-off.
    Falls back to events.insert() if import is rejected (e.g. no UID).
    """
    for attempt in range(retries):
        try:
            if "iCalUID" in event:
                return service.events().import_(
                    calendarId=calendar_id, body=event
                ).execute()
            else:
                # sendUpdates='none' suppresses all notifications/invites to
                # attendees and organizers — safety measure for bulk imports
                return service.events().insert(
                    calendarId=calendar_id,
                    body=event,
                    sendUpdates="none",
                ).execute()

        except HttpError as e:
            if e.resp.status == 409:
                # Duplicate — already exists, not an error
                log.debug("Duplicate event skipped: %s", event.get("summary"))
                return None
            if e.resp.status == 400 and "participantIsNeitherOrganizerNorAttendee" in str(e):
                # events.import() requires owner to be organizer or attendee.
                # Fall back to events.insert() which has no such restriction.
                log.debug(
                    "  ↩ Falling back to events.insert() for '%s' "
                    "(owner not organizer/attendee)", event.get("summary")
                )
                try:
                    return service.events().insert(
                        calendarId=calendar_id,
                        body=event,
                        sendUpdates="none",
                    ).execute()
                except HttpError as e2:
                    log.error("insert() fallback also failed for '%s': %s",
                              event.get("summary"), e2)
                    return None
            if e.resp.status in (429, 500, 503):
                wait = (2 ** attempt) + 0.5
                log.warning("Rate limit / server error (attempt %d/%d). Waiting %.1fs…",
                            attempt + 1, retries, wait)
                time.sleep(wait)
            else:
                log.error("HTTP %s importing '%s': %s",
                          e.resp.status, event.get("summary"), e)
                return None
        except Exception as e:
            log.error("Unexpected error importing '%s': %s", event.get("summary"), e)
            return None

    log.error("Gave up on event after %d attempts: %s", retries, event.get("summary"))
    return None



# ── Dry run ───────────────────────────────────────────────────────────────────

# Status labels used in the dry-run table
DR_ADD  = "ADD"
DR_SKIP = "SKIP"
DR_FAIL = "FAIL"

def dry_run_ics_file(filepath: str,
                     uid_index: set[str],
                     fingerprint_index: set[str]) -> list[dict]:
    """
    Parse an ICS file and classify each event without touching the API.
    Returns a list of row dicts for the summary table.
    Mutates uid_index / fingerprint_index so cross-file duplicates are caught.
    """
    rows: list[dict] = []

    try:
        with open(filepath, "rb") as f:
            cal = Calendar.from_ical(f.read())
    except Exception as e:
        log.error("Failed to parse %s: %s", filepath, e)
        return rows

    for component in cal.walk():
        if component.name != "VEVENT":
            continue

        event = build_event(component)
        summary   = str(component.get("SUMMARY", "Untitled"))
        start_key = ""

        if event is None:
            rows.append({
                "file":    os.path.basename(filepath),
                "summary": summary,
                "start":   "",
                "status":  DR_FAIL,
                "reason":  "parse error (no DTSTART)",
            })
            continue

        start_key = _extract_start_key(event.get("start"))
        dup, reason = is_duplicate(event, uid_index, fingerprint_index)

        if dup:
            rows.append({
                "file":    os.path.basename(filepath),
                "summary": event.get("summary", ""),
                "start":   start_key,
                "status":  DR_SKIP,
                "reason":  reason,
            })
        else:
            rows.append({
                "file":    os.path.basename(filepath),
                "summary": event.get("summary", ""),
                "start":   start_key,
                "status":  DR_ADD,
                "reason":  "",
            })
            # Update indexes so later events in the same batch are checked
            uid = event.get("iCalUID", "")
            if uid:
                uid_index.add(uid)
                uid_index.add(uid.split("@")[0])
            if event.get("summary") and start_key:
                fingerprint_index.add(make_fingerprint(event["summary"], start_key))

    return rows


def print_dry_run_table(rows: list[dict], calendar_name: str) -> None:
    """Render the dry-run results as a formatted console table."""
    if not rows:
        print("\nNo events found.")
        return

    # Column widths — cap summary and reason to keep the table readable
    W_FILE    = min(max(len(r["file"])    for r in rows), 30)
    W_SUMMARY = min(max(len(r["summary"]) for r in rows), 45)
    W_START   = 25
    W_STATUS  = 6
    W_REASON  = min(max((len(r["reason"]) for r in rows), default=0), 50)

    def trunc(s: str, w: int) -> str:
        return s if len(s) <= w else s[:w - 1] + "…"

    sep   = "─" * (W_FILE + W_SUMMARY + W_START + W_STATUS + W_REASON + 13)
    hdr   = (f"  {'File':<{W_FILE}}  {'Event':<{W_SUMMARY}}  "
             f"{'Start':<{W_START}}  {'Status':<{W_STATUS}}  {'Reason':<{W_REASON}}")

    add_rows  = [r for r in rows if r["status"] == DR_ADD]
    skip_rows = [r for r in rows if r["status"] == DR_SKIP]
    fail_rows = [r for r in rows if r["status"] == DR_FAIL]

    print(f"\n  DRY RUN — destination: {calendar_name!r}")
    print(sep)
    print(hdr)
    print(sep)

    STATUS_ICON = {DR_ADD: "✚", DR_SKIP: "⊘", DR_FAIL: "✖"}

    for r in rows:
        icon = STATUS_ICON.get(r["status"], " ")
        print(
            f"  {trunc(r['file'], W_FILE):<{W_FILE}}  "
            f"{trunc(r['summary'], W_SUMMARY):<{W_SUMMARY}}  "
            f"{trunc(r['start'], W_START):<{W_START}}  "
            f"{icon} {r['status']:<{W_STATUS - 2}}  "
            f"{trunc(r['reason'], W_REASON):<{W_REASON}}"
        )

    print(sep)
    print(f"  TOTAL: {len(rows)}  │  "
          f"✚ Would import: {len(add_rows)}  │  "
          f"⊘ Would skip: {len(skip_rows)}  │  "
          f"✖ Would fail: {len(fail_rows)}")
    print(sep)
    print("  No changes were made to your calendar.\n")


def dry_run_folder(folder: str,
                   uid_index: set[str],
                   fingerprint_index: set[str]) -> list[dict]:
    """Run dry-run classification across all ICS files in a folder."""
    pattern = os.path.join(folder, "*.ics")
    files   = sorted(glob.glob(pattern))

    if not files:
        log.warning("No .ics files found in: %s", folder)
        return []

    log.info("Dry run — found %d ICS file(s) in %s", len(files), folder)
    all_rows: list[dict] = []

    for i, filepath in enumerate(files, 1):
        log.info("[%d/%d] Scanning %s", i, len(files), os.path.basename(filepath))
        all_rows.extend(
            dry_run_ics_file(filepath, uid_index, fingerprint_index)
        )

    return all_rows


# ── Core importer ─────────────────────────────────────────────────────────────

def import_ics_file(service, calendar_id: str, filepath: str,
                    uid_index: set[str],
                    fingerprint_index: set[str]) -> tuple[int, int, int]:
    """
    Parse and import a single ICS file.
    uid_index and fingerprint_index are mutated in-place as events are imported
    so cross-file duplicates within a batch are also caught.
    Returns (imported, skipped_duplicates, failed) counts.
    """
    log.info("Processing: %s", filepath)
    imported, skipped, failed = 0, 0, 0

    try:
        with open(filepath, "rb") as f:
            cal = Calendar.from_ical(f.read())
    except Exception as e:
        log.error("Failed to parse %s: %s", filepath, e)
        return 0, 0, 0

    events = [c for c in cal.walk() if c.name == "VEVENT"]
    log.info("  Found %d events", len(events))

    for component in events:
        event = build_event(component)
        if event is None:
            failed += 1
            continue

        # ── Two-layer pre-import duplicate check ────────────────────────────
        dup, reason = is_duplicate(event, uid_index, fingerprint_index)
        if dup:
            log.info("  ⊘ Skipped (%s): %s", reason, event.get("summary"))
            skipped += 1
            continue

        result = insert_event_with_retry(service, calendar_id, event)
        if result is not None:
            imported += 1
            # Update both indexes so subsequent files in a batch stay clean
            uid = event.get("iCalUID", "")
            if uid:
                uid_index.add(uid)
                uid_index.add(uid.split("@")[0])
            summary   = event.get("summary", "")
            start_key = _extract_start_key(event.get("start"))
            if summary and start_key:
                fingerprint_index.add(make_fingerprint(summary, start_key))
            log.info("  ✓ Imported: %s", event.get("summary"))
        else:
            # 409 at insert time = race condition duplicate; treat as skipped
            skipped += 1

        time.sleep(REQUEST_DELAY)

    log.info("  File done — imported: %d  |  duplicates skipped: %d  |  failed: %d",
             imported, skipped, failed)
    return imported, skipped, failed


def import_folder(service, calendar_id: str, folder: str,
                  uid_index: set[str],
                  fingerprint_index: set[str]) -> tuple[int, int, int]:
    """
    Import all .ics files found in a folder (non-recursive).
    Both indexes are mutated in-place so cross-file duplicates are caught.
    Returns (imported, skipped, failed) totals.
    """
    pattern = os.path.join(folder, "*.ics")
    files = sorted(glob.glob(pattern))

    if not files:
        log.warning("No .ics files found in: %s", folder)
        return 0, 0, 0

    log.info("Found %d ICS file(s) in %s", len(files), folder)
    total_imported, total_skipped, total_failed = 0, 0, 0

    for i, filepath in enumerate(files, 1):
        log.info("[%d/%d] %s", i, len(files), os.path.basename(filepath))
        imp, skp, fail = import_ics_file(
            service, calendar_id, filepath, uid_index, fingerprint_index)
        total_imported += imp
        total_skipped  += skp
        total_failed   += fail

    return total_imported, total_skipped, total_failed


# ── CLI ───────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="Import ICS file(s) into Google Calendar via the API.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # List your calendars
  python gcal_import.py --list-calendars

  # Import a single file into a named calendar
  python gcal_import.py --file export.ics --calendar "Work"

  # Import a folder of ICS files
  python gcal_import.py --folder ./exports --calendar "Work"

  # Use a service account (Workspace admin)
  python gcal_import.py --file export.ics --calendar "Work" \\
    --service-account sa.json --impersonate user@company.com

  # Dry run — preview what would be imported without writing anything
  python gcal_import.py --file export.ics --calendar "Work" --dry-run
  python gcal_import.py --folder ./exports --calendar "Work" -n
        """,
    )

    source = parser.add_mutually_exclusive_group()
    source.add_argument("--file",   help="Path to a single .ics file")
    source.add_argument("--folder", help="Path to a folder of .ics files")

    parser.add_argument("--calendar",        help="Destination calendar name")
    parser.add_argument("--list-calendars",  action="store_true",
                        help="List available calendar names and exit")
    parser.add_argument("--service-account", metavar="SA_JSON",
                        help="Path to service account JSON (Workspace admin use)")
    parser.add_argument("--impersonate",     metavar="EMAIL",
                        help="User to impersonate (requires domain-wide delegation)")
    parser.add_argument("--dry-run", "-n",  action="store_true",
                        help="Scan ICS file(s) and show what would be imported/skipped without writing anything")
    parser.add_argument("--verbose", "-v",   action="store_true",
                        help="Enable debug logging")

    args = parser.parse_args()

    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    # ── Build credentials ──
    if args.service_account:
        creds = get_service_account_credentials(args.service_account, args.impersonate)
    else:
        creds = get_oauth_credentials()

    service = build("calendar", "v3", credentials=creds)

    # ── List mode ──
    if args.list_calendars:
        calendars = list_calendars(service)
        print(f"\n{'Name':<45} {'ID'}")
        print("-" * 90)
        for c in sorted(calendars, key=lambda x: x.get("summary", "")):
            print(f"{c.get('summary', ''):<45} {c.get('id', '')}")
        return

    # ── Validate args ──
    if not args.file and not args.folder:
        parser.error("Provide --file, --folder, or --list-calendars.")
    if not args.calendar:
        parser.error("--calendar is required for import operations.")

    calendar_id = find_calendar_id(service, args.calendar)
    log.info("Destination calendar: '%s' (%s)", args.calendar, calendar_id)

    # ── Pre-fetch existing events for duplicate detection ──
    uid_index, fingerprint_index = build_existing_index(service, calendar_id)

    # ── Dry run mode ──
    if args.dry_run:
        log.info("Dry run mode — no changes will be made")
        if args.file:
            if not os.path.isfile(args.file):
                log.error("File not found: %s", args.file)
                sys.exit(1)
            rows = dry_run_ics_file(args.file, uid_index, fingerprint_index)
        else:
            if not os.path.isdir(args.folder):
                log.error("Folder not found: %s", args.folder)
                sys.exit(1)
            rows = dry_run_folder(args.folder, uid_index, fingerprint_index)
        print_dry_run_table(rows, args.calendar)
        return

    # ── Live import ──
    start = time.time()

    if args.file:
        if not os.path.isfile(args.file):
            log.error("File not found: %s", args.file)
            sys.exit(1)
        imported, skipped, failed = import_ics_file(
            service, calendar_id, args.file, uid_index, fingerprint_index)
    else:
        if not os.path.isdir(args.folder):
            log.error("Folder not found: %s", args.folder)
            sys.exit(1)
        imported, skipped, failed = import_folder(
            service, calendar_id, args.folder, uid_index, fingerprint_index)

    elapsed = time.time() - start
    log.info("─" * 50)
    log.info(
        "Complete in %.1fs — imported: %d  |  duplicates skipped: %d  |  failed: %d",
        elapsed, imported, skipped, failed,
    )


if __name__ == "__main__":
    main()