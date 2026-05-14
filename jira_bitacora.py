#!/usr/bin/env python3
"""
jira_bitacora.py — Bitácora Semanal Automator
===============================================
Fetches YOUR worklogs from Jira for a given week using the Jira REST API
(with startedAfter/startedBefore date filtering so even large issues like
AUT-108 only return the entries for that specific week), then writes the
hours directly into your Google Sheets Bitácora.

Usage:
    python3 jira_bitacora.py                      # auto-fill incomplete weeks
    python3 jira_bitacora.py --week 2026-05-04    # any date within the target week

First-time setup:
    pip3 install requests google-auth google-api-python-client

Jira token (one-time):
    1. Go to https://id.atlassian.com/manage/api-tokens
    2. Create a token, then add to your ~/.zshrc:
           export JIRA_API_TOKEN='your-token-here'
       Or save it to a file called  jira_token.txt  next to this script.
"""

import argparse
import base64
from collections import defaultdict
import json
import os
import re
import sys
from datetime import datetime, date, timedelta
from zoneinfo import ZoneInfo

import requests
from google.oauth2 import service_account
from googleapiclient.discovery import build

# ── Jira ─────────────────────────────────────────────────────────────────────
JIRA_BASE  = "https://v3rt3bra.atlassian.net"
JIRA_EMAIL = "suribe.vertebra@gmail.com"
TZ         = ZoneInfo("America/Bogota")

# ── Google Sheets ─────────────────────────────────────────────────────────────
SPREADSHEET_ID = "1oFkGFRm1A7kICvjN8tEK4TkcImduWO_Jul8m-_-wCrE"
SHEET_GID      = 950861883
SCOPES         = ["https://www.googleapis.com/auth/spreadsheets"]
SCRIPT_DIR     = os.path.dirname(os.path.abspath(__file__))
CREDS_FILE     = os.path.join(SCRIPT_DIR, "sheets_credentials.json")

# ── Locale ────────────────────────────────────────────────────────────────────
MONTHS_ES = {
    1:"ENERO", 2:"FEBRERO", 3:"MARZO",    4:"ABRIL",
    5:"MAYO",  6:"JUNIO",   7:"JULIO",    8:"AGOSTO",
    9:"SEPTIEMBRE", 10:"OCTUBRE", 11:"NOVIEMBRE", 12:"DICIEMBRE",
}
MONTHS_ES_TO_NUM = {name: num for num, name in MONTHS_ES.items()}
DAY_HEADERS = {0:"LUNES", 1:"MARTES", 2:"MIERCOLES", 3:"JUEVES", 4:"VIERNES"}
EXPECTED_DAY_HOURS = 8.5


# ═══════════════════════════════════════════════════════════════════════════════
# Jira helpers
# ═══════════════════════════════════════════════════════════════════════════════

def get_jira_token() -> str:
    token = os.environ.get("JIRA_API_TOKEN", "").strip()
    if token:
        return token
    path = os.path.join(SCRIPT_DIR, "jira_token.txt")
    if os.path.exists(path):
        with open(path) as f:
            return f.read().strip()
    print("❌  Jira API token not found.\n")
    print("    Option A (permanent) — add to ~/.zshrc:")
    print("        export JIRA_API_TOKEN='your-token'")
    print("\n    Option B (quick) — save your token to:")
    print(f"        {path}")
    print("\n    Get a token at: https://id.atlassian.com/manage/api-tokens")
    sys.exit(1)


def jira_headers(token: str) -> dict:
    creds = base64.b64encode(f"{JIRA_EMAIL}:{token}".encode()).decode()
    return {
        "Authorization": f"Basic {creds}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


def get_my_account_id(h: dict) -> str:
    r = requests.get(f"{JIRA_BASE}/rest/api/3/myself", headers=h, timeout=15)
    r.raise_for_status()
    return r.json()["accountId"]


def find_issues_with_worklogs(h: dict, account_id: str,
                               start_date: date, end_date: date) -> list[dict]:
    """JQL search: all issues where I logged work this week."""
    jql = (
        f'worklogAuthor = "{account_id}" '
        f'AND worklogDate >= "{start_date}" '
        f'AND worklogDate <= "{end_date}"'
    )

    token, results = None, []
    while True:
        body = {
            "jql": jql,
            "fields": ["summary"],
            "maxResults": 100,
        }
        if token:
            body["nextPageToken"] = token

        r = requests.post(
            f"{JIRA_BASE}/rest/api/3/search/jql",
            headers=h,
            json=body,
            timeout=15,
        )

        try:
            r.raise_for_status()
        except requests.HTTPError as e:
            print("\n❌  Jira JQL search failed.")
            print(f"    URL: {r.url}")
            print(f"    Status: {r.status_code}")
            print(f"    Response: {r.text[:1000]}")
            raise e

        data = r.json()
        issues = data.get("issues", [])
        results.extend({"key": i["key"], "summary": i["fields"]["summary"]}
                       for i in issues)

        token = data.get("nextPageToken")
        if not token:
            break

    return results


def get_issue_worklogs_for_week(h: dict, key: str, account_id: str,
                                 start_ms: int, end_ms: int) -> list[dict]:
    """
    THE KEY FIX: uses startedAfter / startedBefore on the worklog endpoint.
    Even AUT-108 with thousands of historical entries only returns the worklogs
    that fall within the requested date range. No more token-limit explosions.
    """
    start_at, entries = 0, []
    while True:
        r = requests.get(
            f"{JIRA_BASE}/rest/api/3/issue/{key}/worklog",
            headers=h,
            params={
                "startedAfter":  start_ms,
                "startedBefore": end_ms,
                "maxResults":    100,
                "startAt":       start_at,
            },
            timeout=15,
        )
        r.raise_for_status()
        data = r.json()
        for wl in data.get("worklogs", []):
            if wl.get("author", {}).get("accountId") != account_id:
                continue
            secs = wl.get("timeSpentSeconds", 0)
            if secs > 0:
                # started looks like "2026-05-06T08:30:00.000-0500"
                entries.append({
                    "date":  wl["started"][:10],
                    "hours": secs / 3600,
                })
        start_at += len(data.get("worklogs", []))
        if start_at >= data.get("total", 0):
            break
    return entries


def aggregate_worklogs(worklogs: list[dict]) -> list[dict]:
    """Collapse multiple Jira worklog entries into one row per issue/day."""
    by_issue = {}
    hours_by_issue_day = defaultdict(float)

    for wl in worklogs:
        key = wl["issue_key"]
        by_issue[key] = wl["summary"]
        hours_by_issue_day[(key, wl["date"])] += float(wl["hours"])

    aggregated = []
    for (key, worklog_date), hours in sorted(hours_by_issue_day.items(), key=lambda x: (x[0][1], x[0][0])):
        aggregated.append({
            "issue_key": key,
            "summary": by_issue[key],
            "date": worklog_date,
            "hours": round(hours, 2),
        })
    return aggregated


def fetch_worklogs_for_week(h: dict, account_id: str, monday: date) -> list[dict]:
    friday = monday + timedelta(days=4)
    start_ms = int(datetime(monday.year, monday.month, monday.day,
                            0, 0, 0, tzinfo=TZ).timestamp() * 1000)
    end_ms = int(datetime(friday.year, friday.month, friday.day,
                          23, 59, 59, tzinfo=TZ).timestamp() * 1000)

    print(f"\n📅  Week: {build_week_header(monday)}  ({monday} → {friday})")
    issues = find_issues_with_worklogs(h, account_id, monday, friday)
    print(f"    {len(issues)} issue(s) with worklogs:")

    worklogs = []
    for iss in issues:
        key, summary = iss["key"], iss["summary"]
        entries = get_issue_worklogs_for_week(h, key, account_id, start_ms, end_ms)
        for e in entries:
            worklogs.append({"issue_key": key, "summary": summary, **e})
        label = "  ".join(f"{e['date']} {e['hours']}h" for e in entries) or "—"
        print(f"    {key}: {label}")

    return aggregate_worklogs(worklogs)


# ═══════════════════════════════════════════════════════════════════════════════
# Google Sheets helpers
# ═══════════════════════════════════════════════════════════════════════════════

def col_letter(n: int) -> str:
    result = ""
    while True:
        result = chr(n % 26 + 65) + result
        n = n // 26 - 1
        if n < 0:
            break
    return result

def week_monday(d: date) -> date:
    return d - timedelta(days=d.weekday())

def build_week_header(monday: date) -> str:
    friday = monday + timedelta(days=4)
    if monday.month == friday.month:
        return f"{MONTHS_ES[monday.month]} {monday.day} AL {friday.day} DE {monday.year}"
    return (f"{MONTHS_ES[monday.month]} {monday.day} "
            f"AL {MONTHS_ES[friday.month]} {friday.day} DE {monday.year}")

def normalize(s: str) -> str:
    return str(s).upper().strip()

def parse_week_header(value: str) -> date | None:
    """
    Parse sheet headers like:
      MAYO 4 AL 8 DE 2026
      ABRIL 27 AL MAYO 1 DE 2026
    Returns the Monday date for the header.
    """
    text = normalize(value)
    m = re.match(
        r"^([A-Z]+)\s+(\d{1,2})\s+AL\s+(?:[A-Z]+\s+)?\d{1,2}\s+DE\s+(\d{4})$",
        text,
    )
    if not m:
        return None

    month_name, day_s, year_s = m.groups()
    month = MONTHS_ES_TO_NUM.get(month_name)
    if month is None:
        return None

    try:
        parsed = date(int(year_s), month, int(day_s))
    except ValueError:
        return None

    if parsed.weekday() != 0:
        return None
    return parsed

def get_sheet_service():
    if not os.path.exists(CREDS_FILE):
        raise FileNotFoundError(
            f"sheets_credentials.json not found at:\n  {CREDS_FILE}\n"
            "Place your Google service account JSON file there."
        )
    creds = service_account.Credentials.from_service_account_file(
        CREDS_FILE, scopes=SCOPES)
    return build("sheets", "v4", credentials=creds)

def get_tab_name(svc) -> str:
    for s in svc.spreadsheets().get(spreadsheetId=SPREADSHEET_ID).execute()["sheets"]:
        if s["properties"]["sheetId"] == SHEET_GID:
            return s["properties"]["title"]
    raise ValueError(f"No sheet tab with gid={SHEET_GID}")

def read_all(svc, tab: str) -> list:
    return svc.spreadsheets().values().get(
        spreadsheetId=SPREADSHEET_ID,
        range=f"'{tab}'!A1:ZZZ2000",
        valueRenderOption="FORMATTED_VALUE",
    ).execute().get("values", [])

def find_structure(av: list) -> tuple:
    """Locate week-header row, day-header row, and first activity row."""
    whr = dhr = ast = None
    for i, row in enumerate(av):
        text = " ".join(normalize(c) for c in row if c)
        if whr is None and "AL" in text and any(str(y) in text for y in range(2024, 2030)):
            whr = i
            continue
        if whr is not None and dhr is None:
            if any(normalize(c) == "LUNES" for c in row):
                dhr = i
                ast = i + 1
                break
    if whr is None or dhr is None:
        raise RuntimeError(
            "Could not find sheet structure. "
            "Check that week-range and LUNES/MARTES/… headers are intact."
        )
    return whr, dhr, ast

def find_total_row(av: list, ast: int) -> int:
    """Find the TOTAL row index (boundary — new rows go before this)."""
    for i in range(ast, len(av)):
        row = av[i]
        if row and any(normalize(str(c)) == "TOTAL" for c in row[:3]):
            return i
    return len(av)

def find_week_col(week_row: list, monday: date):
    target = normalize(build_week_header(monday))
    for i, c in enumerate(week_row):
        if normalize(c) == target or target[:8] in normalize(c):
            return i
    return None

def find_day_col(day_row: list, week_start: int, day_name: str):
    for i in range(week_start, min(week_start + 10, len(day_row))):
        if normalize(day_row[i]) == day_name:
            return i
    return None

def find_activity_row(av: list, ast: int, key: str,
                      total_row: int, used_rows: set) -> tuple:
    """
    Search column B (index 1) for the issue label between ast and total_row.
    For new activities, claim the first empty column-B row inside the table.
    Never appends past the TOTAL row.
    """
    prefix = normalize(f"{key}:")
    # 1. Already in sheet?
    for i in range(ast, total_row):
        b = av[i][1] if len(av[i]) > 1 else ""
        if normalize(str(b)).startswith(prefix):
            return i, False
    # 2. Find first unclaimed empty row inside the table
    for i in range(ast, total_row):
        b = av[i][1] if len(av[i]) > 1 else ""
        if not str(b).strip() and i not in used_rows:
            used_rows.add(i)
            return i, True
    # 3. Table section full — land right before TOTAL
    used_rows.add(total_row)
    return total_row, True

def cell_value(av: list, row: int, col: int) -> float:
    try:
        return float(str(av[row][col]).replace(",", "."))
    except (IndexError, ValueError, TypeError):
        return 0.0

def discover_incomplete_weeks(av: list, whr: int, dhr: int, total_row: int) -> list[date]:
    """
    Find week headers that already exist in the sheet and whose TOTAL row is
    still below the expected full-day hours for at least one elapsed workday.
    """
    today = date.today()
    current_monday = week_monday(today)
    weeks = []
    seen = set()

    for col, value in enumerate(av[whr]):
        monday = parse_week_header(value)
        if monday is None or monday in seen or monday > current_monday:
            continue

        seen.add(monday)
        is_incomplete = False

        for dow in range(5):
            day = monday + timedelta(days=dow)
            if day > today:
                continue

            day_col = find_day_col(av[dhr], col, DAY_HEADERS[dow])
            if day_col is None:
                continue

            total = cell_value(av, total_row, day_col)
            if total < EXPECTED_DAY_HOURS:
                is_incomplete = True
                break

        if is_incomplete:
            weeks.append(monday)

    return sorted(weeks)


def write_weekly_debug_file(weeks: list[date], worklogs: list[dict]) -> None:
    json_path = os.path.join(SCRIPT_DIR, "weekly_worklogs.json")
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump({
            "weeks": [str(w) for w in weeks],
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "worklogs": worklogs,
        }, f, indent=2, ensure_ascii=False)
    print(f"\n💾  {len(worklogs)} worklog entries saved to weekly_worklogs.json")


def update_sheet(svc, tab: str, worklogs: list[dict]) -> int:
    av = read_all(svc, tab)
    whr, dhr, ast = find_structure(av)
    total_row = find_total_row(av, ast)
    print(f"\n📊  Updating Google Sheet…")
    print(f"    Tab '{tab}' | week headers row {whr+1} | "
          f"day headers row {dhr+1} | activities {ast+1}→{total_row} | TOTAL row {total_row+1}\n")

    week_col_cache: dict = {}
    new_row_cache: dict = {}
    used_rows: set = set()
    updates: list = []

    for wl in worklogs:
        key = wl["issue_key"]
        summary = wl["summary"]
        hours = float(wl["hours"])
        d = date.fromisoformat(wl["date"])
        dow = d.weekday()

        if hours <= 0 or dow > 4:
            continue

        mon = week_monday(d)
        if mon not in week_col_cache:
            c = find_week_col(av[whr], mon)
            if c is None:
                hdr = build_week_header(mon)
                avail = [c for c in av[whr] if "AL" in str(c).upper()]
                print(f"  ⚠  No column for '{hdr}' — add it to the sheet, then rerun.")
                print(f"     Available: {avail}")
            week_col_cache[mon] = c
        wcs = week_col_cache[mon]
        if wcs is None:
            continue

        day_col = find_day_col(av[dhr], wcs, DAY_HEADERS[dow])
        if day_col is None:
            print(f"  ⚠  Could not find {DAY_HEADERS[dow]} column — skipping {key}")
            continue

        if key in new_row_cache:
            row_idx, is_new = new_row_cache[key], False
        else:
            row_idx, is_new = find_activity_row(av, ast, key, total_row, used_rows)

        if is_new:
            label = f"{key}: {summary}"
            print(f"  + New row {row_idx+1}: {label[:60]}")
            updates.append({
                "range": f"'{tab}'!B{row_idx + 1}",
                "values": [[label]],
            })
            new_row_cache[key] = row_idx

        existing = cell_value(av, row_idx, day_col)
        new_val = hours
        cell_ref = f"'{tab}'!{col_letter(day_col)}{row_idx + 1}"
        print(f"  → {key} | {DAY_HEADERS[dow]} | {col_letter(day_col)}{row_idx+1} "
              f"| {existing} → {new_val}")
        updates.append({
            "range": cell_ref,
            "values": [[str(new_val).replace(".", ",")]],
        })

    if not updates:
        print("\nAll cells already up to date.")
        return 0

    res = svc.spreadsheets().values().batchUpdate(
        spreadsheetId=SPREADSHEET_ID,
        body={"valueInputOption": "USER_ENTERED", "data": updates},
    ).execute()
    updated = res.get("totalUpdatedCells", len(updates))
    print(f"\n✅  Done — {updated} cell(s) updated.")
    return updated


# ═══════════════════════════════════════════════════════════════════════════════
# Main
# ═══════════════════════════════════════════════════════════════════════════════

def main():
    ap = argparse.ArgumentParser(
        description="Fetch Jira worklogs and update the Bitácora Google Sheet.")
    ap.add_argument(
        "--week", metavar="YYYY-MM-DD",
        help="Any date within one target week. If omitted, auto-fills incomplete sheet weeks.")
    args = ap.parse_args()

    print("─" * 62)
    print(f"  Bitácora Updater — {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    print("─" * 62)

    svc = get_sheet_service()
    tab = get_tab_name(svc)

    if args.week:
        weeks = [week_monday(date.fromisoformat(args.week))]
        print(f"Mode: one requested week\n")
    else:
        av = read_all(svc, tab)
        whr, dhr, ast = find_structure(av)
        total_row = find_total_row(av, ast)
        weeks = discover_incomplete_weeks(av, whr, dhr, total_row)
        print("Mode: auto-fill incomplete weeks")
        if weeks:
            print("Weeks to process:")
            for week in weeks:
                print(f"  - {build_week_header(week)} ({week})")
            print("")
        else:
            print("No incomplete weeks found in the sheet. Nothing to update.")
            return

    # ── 1. Fetch from Jira ────────────────────────────────────────────────────
    print("🔍  Connecting to Jira…")
    token      = get_jira_token()
    h          = jira_headers(token)
    account_id = get_my_account_id(h)
    print(f"    Logged in as: {account_id}")

    worklogs = []
    for week in weeks:
        worklogs.extend(fetch_worklogs_for_week(h, account_id, week))

    write_weekly_debug_file(weeks, worklogs)

    if not worklogs:
        print("Nothing to update. Exiting.")
        return

    # ── 2. Update Google Sheet ────────────────────────────────────────────────
    update_sheet(svc, tab, worklogs)


if __name__ == "__main__":
    main()
