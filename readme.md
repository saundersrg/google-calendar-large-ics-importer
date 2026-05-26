# gcal_import

A Python command-line tool for importing `.ics` calendar files into Google Calendar via the Google Calendar API. Handles large files, recurring events, modified instances, attendees, batch folder imports, and pre-import duplicate detection — without triggering any notifications or meeting responses.

---

## Features

- **No file size limit** — bypasses Google Calendar's 1 MB browser import cap
- **Recurring events** — imports series masters with full RRULE/EXDATE/RDATE support
- **Modified instances** — patches individual overrides back onto their parent series (RECURRENCE-ID)
- **Attendees** — preserves email, display name, RSVP status, and organiser flag
- **Duplicate detection** — two-layer check (iCalUID + content fingerprint) before every import
- **Batch import** — process a whole folder of `.ics` files in one run
- **Calendar name selection** — target any calendar by display name
- **Dry run** — preview exactly what would be imported, patched, or skipped without writing anything
- **Silent import** — `sendUpdates="none"` is hardcoded; no invites or notifications are ever sent
- **Rate-limit safe** — exponential backoff on 429/500/503 errors
- **Workspace admin support** — service account with domain-wide delegation for multi-user environments

---

## Requirements

- Python 3.10+
- A Google account or Google Workspace account
- A Google Cloud project with the Calendar API enabled

---

## Installation

### 1. Clone the repository

```bash
git clone https://github.com/your-username/gcal_import.git
cd gcal_import
```

### 2. Create and activate a virtual environment (recommended)

```bash
python3 -m venv venv
source venv/bin/activate        # macOS / Linux
venv\Scripts\activate           # Windows
```

### 3. Install dependencies

```bash
pip install google-auth google-auth-oauthlib google-auth-httplib2 google-api-python-client icalendar
```

> **Homebrew users (macOS):** If you installed Python via Homebrew, use `python3 -m pip install ...` to ensure you're installing into the correct environment, or use a virtual environment as shown above.

---

## Google Cloud Setup

Before using the tool you need to create OAuth 2.0 credentials in Google Cloud.

### 1. Create a project and enable the Calendar API

1. Go to [console.cloud.google.com](https://console.cloud.google.com)
2. Create a new project (or select an existing one)
3. Navigate to **APIs & Services → Library**
4. Search for **Google Calendar API** and click **Enable**

### 2. Create OAuth 2.0 credentials

1. Go to **APIs & Services → Credentials**
2. Click **Create Credentials → OAuth client ID**
3. Select **Desktop app** as the application type
4. Give it a name and click **Create**
5. Click **Download JSON** and save the file as `credentials.json` in the same folder as `gcal_import.py`

### 3. Configure the OAuth consent screen

1. Go to **APIs & Services → OAuth consent screen**
2. Select **External** (unless you are on Google Workspace and want Internal)
3. Fill in the required fields (App name, support email)
4. Add your Google account email under **Test users**
5. Save

> **Note:** You do not need to publish the app. Test mode is sufficient for personal use.

---

## Authentication

### First run (OAuth)

On first use, the script opens a browser window for Google sign-in. After you authorise, a `token.json` file is saved alongside `credentials.json`. Subsequent runs use this cached token automatically.

```bash
python3 gcal_import.py --list-calendars
```

### Token refresh

The token is refreshed automatically when it expires. You do not need to re-authenticate manually.

### Service account (Google Workspace admins)

For bulk imports across multiple users, or to run unattended, use a service account with domain-wide delegation:

1. Go to **IAM & Admin → Service Accounts** in Google Cloud Console
2. Create a service account and download the JSON key
3. In the **Google Workspace Admin Console**, go to **Security → API Controls → Domain-wide Delegation**
4. Add the service account's client ID with the scope `https://www.googleapis.com/auth/calendar`

Then pass the service account file and the user to impersonate:

```bash
python3 gcal_import.py --file export.ics --calendar "Work" \
  --service-account sa.json --impersonate user@yourdomain.com
```

---

## Usage

### List your calendars

Before importing, use this to find the exact display name of your target calendar:

```bash
python3 gcal_import.py --list-calendars
```

Output:

```
Name                                          ID
──────────────────────────────────────────────────────────────────────────────────────────
Birthdays                                     ...@group.calendar.google.com
My Calendar                                   your@gmail.com
Work                                          ...@group.calendar.google.com
```

---

### Import a single ICS file

```bash
python3 gcal_import.py --file export.ics --calendar "My Calendar"
```

---

### Import a folder of ICS files

All `.ics` files in the folder are processed in alphabetical order. Duplicate detection is shared across files so the same event is never imported twice even if it appears in multiple files.

```bash
python3 gcal_import.py --folder ./ics_exports --calendar "My Calendar"
```

---

### Dry run (preview without importing)

Scans the ICS file(s) and prints a table of what would be imported, patched, skipped, or failed — without making any changes to your calendar.

```bash
python3 gcal_import.py --file export.ics --calendar "My Calendar" --dry-run
python3 gcal_import.py --folder ./exports --calendar "My Calendar" -n
```

Example output:

```
  DRY RUN — destination: 'My Calendar'
────────────────────────────────────────────────────────────────────────────────────────────────
  File              Event                                         Start                      Status  Reason
────────────────────────────────────────────────────────────────────────────────────────────────
  export.ics        Team Standup                                  2024-03-15T09:00:00+00:00  ✚ ADD
  export.ics        Weekly Review                                 2024-03-22T09:00:00+00:00  ⊘ SKIP   bare-UID match (abc123)
  export.ics        Client Call                                   2024-04-01T14:00:00+00:00  ✚ ADD
  export.ics        Team Standup (moved)                          2024-03-22T10:00:00+00:00  ✎ PATCH  modified instance @ 2024-03-22T09:00:00+00:00
  export.ics        Board Meeting                                 2024-05-10T10:00:00+00:00  ✖ FAIL   parse error (no DTSTART)
────────────────────────────────────────────────────────────────────────────────────────────────
  TOTAL: 5  │  ✚ Would import: 2  │  ✎ Would patch: 1  │  ⊘ Would skip: 1  │  ✖ Would fail: 1
────────────────────────────────────────────────────────────────────────────────────────────────
  No changes were made to your calendar.
```

---

### Verbose output

Add `-v` or `--verbose` to see debug-level detail including full UID values and fingerprint match strings on skipped events:

```bash
python3 gcal_import.py --file export.ics --calendar "My Calendar" -v
python3 gcal_import.py --file export.ics --calendar "My Calendar" --dry-run --verbose
```

---

## All options

| Flag | Short | Description |
|---|---|---|
| `--file FILE` | | Path to a single `.ics` file |
| `--folder FOLDER` | | Path to a folder of `.ics` files |
| `--calendar NAME` | | Destination calendar display name |
| `--list-calendars` | | List all available calendar names and exit |
| `--dry-run` | `-n` | Preview without importing |
| `--service-account FILE` | | Path to service account JSON |
| `--impersonate EMAIL` | | User to impersonate (requires domain-wide delegation) |
| `--verbose` | `-v` | Enable debug logging |

---

## How it works

### Duplicate detection

Before any event is imported, the script builds an in-memory index of every event already in the destination calendar. Each incoming event is checked against two layers:

1. **iCalUID match** — the authoritative identifier. Checks both the raw UID and a bare version with any `@domain` suffix stripped, since Google normalises UIDs on ingest (e.g. `abc123@outlook.com` becomes `abc123@google.com`).

2. **Content fingerprint** — fallback for events whose UIDs were regenerated by the source system on re-export. Matches on `normalised_title + start_datetime`. If an event with the same title exists at the same start time it is skipped.

Any event matching either layer is skipped. The indexes are updated after each successful import, so duplicates are caught across multiple files in the same batch run.

### Recurring events

The script uses a two-pass approach within each file:

**Pass 1 — Masters:** VEVENTs without a `RECURRENCE-ID` are imported as series masters. RRULE, EXDATE, and RDATE are all preserved. The Google event ID returned by the API is stored in a local map keyed by iCalUID.

**Pass 2 — Modified instances:** VEVENTs with a `RECURRENCE-ID` (a single occurrence that was edited — different title, time, location, etc.) are patched onto their parent series using the map from Pass 1. The script pages through `events.instances()` to find the specific instance by matching `originalStartTime`, then PATCHes it with the modified data. If the master cannot be found (e.g. it pre-existed in the calendar before this import), the instance is inserted as a standalone event.

### Notification suppression

- `events.import()` suppresses notifications by design
- `events.insert()` (fallback path) has `sendUpdates="none"` hardcoded
- `events.patch()` (instance patching) has `sendUpdates="none"` hardcoded

No invites, RSVPs, or organiser notifications are ever sent regardless of calendar settings or event content.

### Rate limiting

The script inserts a 120 ms delay between requests (~8/sec sustained). On 429, 500, or 503 errors it backs off exponentially (2^n + 0.5 seconds) up to 5 retries before logging a failure and moving on.

---

## Performance

At the default rate of ~8 requests/second:

| Events | Estimated time |
|---|---|
| 500 | ~1 minute |
| 2,000 | ~4 minutes |
| 8,500 | ~18 minutes |

The pre-import index fetch adds a small amount of time proportional to the number of events already in the destination calendar (roughly 1–2 minutes per 10,000 existing events).

---

## Files created at runtime

| File | Description |
|---|---|
| `credentials.json` | OAuth client credentials — **you provide this** |
| `token.json` | Cached OAuth token — created automatically on first run |

Neither file should be committed to version control. Both are listed in `.gitignore`.

---

## .gitignore

```
credentials.json
token.json
venv/
__pycache__/
*.pyc
```

---

## Known limitations

- **No recursive folder scan** — only processes `.ics` files directly in the specified folder, not subfolders
- **Content fingerprint false positives** — two legitimately different events with identical titles at identical start times will have the second one skipped. Use `--verbose` to audit skipped events
- **Instance fallback** — if a modified instance's master is not present in the current import and not already in the calendar, the instance is inserted as a standalone event rather than silently dropped
- **`file_cache` warning** — a harmless deprecation notice from the Google API client library may appear in output. It does not affect functionality

---

## Troubleshooting

**`ModuleNotFoundError: No module named 'google'`**
The dependencies are not installed for the Python version being used. Run:
```bash
python3 -m pip install google-auth google-auth-oauthlib google-auth-httplib2 google-api-python-client icalendar
```
Or use a virtual environment (recommended).

**`HTTP 400 participantIsNeitherOrganizerNorAttendee`**
The script handles this automatically by falling back to `events.insert()`. Personal events with no attendees (travel, reminders, etc.) are imported cleanly via this path.

**`HTTP 403 insufficientPermissions`**
The authenticated account does not have write access to the target calendar. Check sharing settings or ensure you are authenticated as the correct account.

**Calendar not found**
Run `--list-calendars` to see the exact display name. Names are case-insensitive but must match exactly.

**Token expired or invalid**
Delete `token.json` and re-run. The OAuth flow will prompt you to sign in again.

---

## Dependencies

| Package | Licence |
|---|---|
| `google-auth` | Apache 2.0 |
| `google-auth-oauthlib` | Apache 2.0 |
| `google-auth-httplib2` | Apache 2.0 |
| `google-api-python-client` | Apache 2.0 |
| `icalendar` | BSD |

---

## Licence

MIT — see `LICENSE` for details.

---

## Contributing

Issues and pull requests welcome. Please open an issue before submitting a large change so we can discuss the approach first.