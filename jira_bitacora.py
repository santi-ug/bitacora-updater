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
    python3 jira_bitacora.py --add-rows 10
    python3 jira_bitacora.py --ensure-through 2026-07-17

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
FIRST_WEEK_COL = 2  # Column C, zero-indexed.
WEEK_BLOCK_WIDTH = 6
TOTAL_PRACTICA = "TOTAL PRACTICA"
WEEK_COL_PIXEL_SIZE = 71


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

def get_sheet_props(svc) -> dict:
    for s in svc.spreadsheets().get(spreadsheetId=SPREADSHEET_ID).execute()["sheets"]:
        if s["properties"]["sheetId"] == SHEET_GID:
            return s["properties"]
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

def find_total_practice_col(av: list, whr: int) -> int:
    for i, c in enumerate(av[whr]):
        if normalize(c) == TOTAL_PRACTICA:
            return i
    raise RuntimeError("Could not find TOTAL PRACTICA column in the week header row.")

def week_columns(av: list, whr: int, total_practice_col: int) -> dict[date, int]:
    found = {}
    for col in range(FIRST_WEEK_COL, total_practice_col):
        monday = parse_week_header(av[whr][col] if col < len(av[whr]) else "")
        if monday:
            found[monday] = col
    return found

def week_starts_in_order(av: list, whr: int, total_practice_col: int) -> list[tuple[date, int]]:
    return sorted(week_columns(av, whr, total_practice_col).items())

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
    raise RuntimeError(
        f"No blank activity rows available for {key}. "
        "Run again with --add-rows N or let auto-expansion create rows first."
    )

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

def missing_weeks_through(av: list, whr: int, through_monday: date) -> list[date]:
    total_practice_col = find_total_practice_col(av, whr)
    existing = week_columns(av, whr, total_practice_col)
    if not existing:
        return []

    last_existing = max(existing)
    missing = []
    cursor = last_existing + timedelta(days=7)
    while cursor <= through_monday:
        missing.append(cursor)
        cursor += timedelta(days=7)
    return missing

def a1_range(tab: str, start_col: int, start_row: int, end_col: int, end_row: int) -> str:
    """Build A1 range from zero-indexed inclusive coordinates."""
    return (
        f"'{tab}'!{col_letter(start_col)}{start_row + 1}:"
        f"{col_letter(end_col)}{end_row + 1}"
    )

def values_update(svc, data: list[dict]) -> int:
    if not data:
        return 0
    res = svc.spreadsheets().values().batchUpdate(
        spreadsheetId=SPREADSHEET_ID,
        body={"valueInputOption": "USER_ENTERED", "data": data},
    ).execute()
    return res.get("totalUpdatedCells", 0)

def batch_clear(svc, ranges: list[str]) -> None:
    if not ranges:
        return
    svc.spreadsheets().values().batchClear(
        spreadsheetId=SPREADSHEET_ID,
        body={"ranges": ranges},
    ).execute()

def batch_update(svc, requests_body: list[dict]) -> None:
    if not requests_body:
        return
    svc.spreadsheets().batchUpdate(
        spreadsheetId=SPREADSHEET_ID,
        body={"requests": requests_body},
    ).execute()

def border(style: str = "SOLID", width: int = 1) -> dict:
    return {"style": style, "width": width}

def normalize_week_layout(svc, tab: str) -> None:
    """
    Keep generated week blocks visually aligned with the original table:
    - every week day/total column uses the CI:CN template width (71px)
    - every 6-column week block has medium left/right edges
    - inner week separators remain thin
    """
    av = read_all(svc, tab)
    whr, _, ast = find_structure(av)
    total_row = find_total_row(av, ast)
    total_practice_col = find_total_practice_col(av, whr)
    weeks = week_starts_in_order(av, whr, total_practice_col)
    if not weeks:
        return

    requests_body = [{
        "updateDimensionProperties": {
            "range": {
                "sheetId": SHEET_GID,
                "dimension": "COLUMNS",
                "startIndex": FIRST_WEEK_COL,
                "endIndex": total_practice_col,
            },
            "properties": {"pixelSize": WEEK_COL_PIXEL_SIZE},
            "fields": "pixelSize",
        }
    }]

    for _, start_col in weeks:
        requests_body.append({
            "updateBorders": {
                "range": {
                    "sheetId": SHEET_GID,
                    "startRowIndex": whr,
                    "endRowIndex": total_row + 1,
                    "startColumnIndex": start_col,
                    "endColumnIndex": start_col + WEEK_BLOCK_WIDTH,
                },
                "left": border("SOLID_MEDIUM", 2),
                "right": border("SOLID_MEDIUM", 2),
                "innerVertical": border("SOLID", 1),
            }
        })

    # Keep TOTAL PRACTICA visually framed after week columns are inserted.
    requests_body.append({
        "updateBorders": {
            "range": {
                "sheetId": SHEET_GID,
                "startRowIndex": whr,
                "endRowIndex": total_row + 1,
                "startColumnIndex": total_practice_col,
                "endColumnIndex": total_practice_col + 1,
            },
            "left": border("SOLID_MEDIUM", 2),
            "right": border("SOLID_MEDIUM", 2),
        }
    })

    batch_update(svc, requests_body)
    print("    Layout normalization: week widths and borders refreshed")

def rewrite_all_formulas(svc, tab: str) -> None:
    av = read_all(svc, tab)
    whr, dhr, ast = find_structure(av)
    total_row = find_total_row(av, ast)
    total_practice_col = find_total_practice_col(av, whr)
    weeks = week_starts_in_order(av, whr, total_practice_col)

    if not weeks:
        return

    first_col = FIRST_WEEK_COL
    last_week_total_col = weeks[-1][1] + 5
    formula_updates = []

    # Activity row weekly totals and final practice totals.
    for row in range(ast, total_row):
        row_num = row + 1
        for _, start_col in weeks:
            total_col = start_col + 5
            formula_updates.append({
                "range": f"'{tab}'!{col_letter(total_col)}{row_num}",
                "values": [[
                    f"=SUM({col_letter(start_col)}{row_num}:"
                    f"{col_letter(start_col + 4)}{row_num})"
                ]],
            })

        formula_updates.append({
            "range": f"'{tab}'!{col_letter(total_practice_col)}{row_num}",
            "values": [[
                "=ARRAY_CONSTRAIN(ARRAYFORMULA(SUMPRODUCT("
                f"(${col_letter(first_col)}${dhr + 1}:"
                f"${col_letter(last_week_total_col)}${dhr + 1}=\"TOTAL\")*"
                f"{col_letter(first_col)}{row_num}:"
                f"{col_letter(last_week_total_col)}{row_num})); 1; 1)"
            ]],
        })

    # Bottom TOTAL row formulas for every week/day/weekly-total column.
    total_row_num = total_row + 1
    first_activity_row_num = ast + 1
    last_activity_row_num = total_row
    for col in range(first_col, last_week_total_col + 1):
        formula_updates.append({
            "range": f"'{tab}'!{col_letter(col)}{total_row_num}",
            "values": [[
                f"=SUM({col_letter(col)}{first_activity_row_num}:"
                f"{col_letter(col)}{last_activity_row_num})"
            ]],
        })

    formula_updates.append({
        "range": f"'{tab}'!{col_letter(total_practice_col)}{total_row_num}",
        "values": [[
            f"=SUM({col_letter(total_practice_col)}{first_activity_row_num}:"
            f"{col_letter(total_practice_col)}{last_activity_row_num})"
        ]],
    })

    updated = values_update(svc, formula_updates)
    print(f"    Formula refresh: {updated} cell(s)")
    normalize_week_layout(svc, tab)

def clear_day_inputs_for_rows(svc, tab: str, start_row: int, row_count: int) -> None:
    if row_count <= 0:
        return
    av = read_all(svc, tab)
    whr, _, _ = find_structure(av)
    total_practice_col = find_total_practice_col(av, whr)
    weeks = week_starts_in_order(av, whr, total_practice_col)

    end_row = start_row + row_count - 1
    ranges = [a1_range(tab, 1, start_row, 1, end_row)]
    for _, start_col in weeks:
        ranges.append(a1_range(tab, start_col, start_row, start_col + 4, end_row))
    batch_clear(svc, ranges)

def clear_day_inputs_for_week(svc, tab: str, week_start_col: int) -> None:
    av = read_all(svc, tab)
    _, _, ast = find_structure(av)
    total_row = find_total_row(av, ast)
    batch_clear(svc, [a1_range(tab, week_start_col, ast, week_start_col + 4, total_row - 1)])

def blank_activity_rows(av: list, ast: int, total_row: int) -> list[int]:
    rows = []
    for row in range(ast, total_row):
        label = av[row][1] if row < len(av) and len(av[row]) > 1 else ""
        if not str(label).strip():
            rows.append(row)
    return rows

def existing_activity_keys(av: list, ast: int, total_row: int) -> set[str]:
    keys = set()
    for row in range(ast, total_row):
        label = av[row][1] if row < len(av) and len(av[row]) > 1 else ""
        match = re.match(r"^\s*([A-Z]+-\d+):", str(label))
        if match:
            keys.add(match.group(1))
    return keys

def ensure_activity_rows(svc, tab: str, worklogs: list[dict], manual_rows: int) -> bool:
    av = read_all(svc, tab)
    whr, _, ast = find_structure(av)
    total_row = find_total_row(av, ast)
    total_practice_col = find_total_practice_col(av, whr)
    blanks = blank_activity_rows(av, ast, total_row)
    existing_keys = existing_activity_keys(av, ast, total_row)
    incoming_keys = {wl["issue_key"] for wl in worklogs}
    needed_new_keys = len(incoming_keys - existing_keys)

    rows_to_insert = max(0, manual_rows)
    remaining_after_manual = needed_new_keys - (len(blanks) + rows_to_insert)
    if remaining_after_manual > 0:
        rows_to_insert += remaining_after_manual + 5

    if rows_to_insert <= 0:
        print(f"    Activity rows available: {len(blanks)} blank row(s)")
        return False

    template_row = blanks[-1] if blanks else max(ast, total_row - 1)
    print(
        f"➕  Adding {rows_to_insert} activity row(s) before TOTAL "
        f"(template row {template_row + 1})"
    )

    props = get_sheet_props(svc)
    row_count = props["gridProperties"]["rowCount"]
    col_count = max(props["gridProperties"]["columnCount"], total_practice_col + 1)

    requests_body = [{
        "insertDimension": {
            "range": {
                "sheetId": SHEET_GID,
                "dimension": "ROWS",
                "startIndex": total_row,
                "endIndex": total_row + rows_to_insert,
            },
            "inheritFromBefore": True,
        }
    }]

    for offset in range(rows_to_insert):
        dest_row = total_row + offset
        requests_body.append({
            "copyPaste": {
                "source": {
                    "sheetId": SHEET_GID,
                    "startRowIndex": template_row,
                    "endRowIndex": template_row + 1,
                    "startColumnIndex": 0,
                    "endColumnIndex": col_count,
                },
                "destination": {
                    "sheetId": SHEET_GID,
                    "startRowIndex": dest_row,
                    "endRowIndex": dest_row + 1,
                    "startColumnIndex": 0,
                    "endColumnIndex": col_count,
                },
                "pasteType": "PASTE_NORMAL",
                "pasteOrientation": "NORMAL",
            }
        })

    batch_update(svc, requests_body)
    clear_day_inputs_for_rows(svc, tab, total_row, rows_to_insert)
    rewrite_all_formulas(svc, tab)
    return True

def ensure_week_columns(svc, tab: str, required_weeks: list[date]) -> bool:
    if not required_weeks:
        return False

    changed = False
    target = max(required_weeks)

    while True:
        av = read_all(svc, tab)
        whr, dhr, _ = find_structure(av)
        total_practice_col = find_total_practice_col(av, whr)
        existing = week_columns(av, whr, total_practice_col)
        if not existing:
            raise RuntimeError("No existing week blocks found to use as a template.")

        last_week = max(existing)
        if last_week >= target:
            break

        next_week = last_week + timedelta(days=7)
        template_start = existing[last_week]
        insert_start = total_practice_col
        props = get_sheet_props(svc)
        row_count = props["gridProperties"]["rowCount"]

        print(
            f"➕  Adding week columns: {build_week_header(next_week)} "
            f"before {col_letter(total_practice_col)}"
        )

        batch_update(svc, [
            {
                "insertDimension": {
                    "range": {
                        "sheetId": SHEET_GID,
                        "dimension": "COLUMNS",
                        "startIndex": insert_start,
                        "endIndex": insert_start + WEEK_BLOCK_WIDTH,
                    },
                    "inheritFromBefore": True,
                }
            },
            {
                "copyPaste": {
                    "source": {
                        "sheetId": SHEET_GID,
                        "startRowIndex": 0,
                        "endRowIndex": row_count,
                        "startColumnIndex": template_start,
                        "endColumnIndex": template_start + WEEK_BLOCK_WIDTH,
                    },
                    "destination": {
                        "sheetId": SHEET_GID,
                        "startRowIndex": 0,
                        "endRowIndex": row_count,
                        "startColumnIndex": insert_start,
                        "endColumnIndex": insert_start + WEEK_BLOCK_WIDTH,
                    },
                    "pasteType": "PASTE_NORMAL",
                    "pasteOrientation": "NORMAL",
                }
            },
        ])

        values_update(svc, [
            {
                "range": a1_range(tab, insert_start, whr, insert_start + 5, whr),
                "values": [[build_week_header(next_week), "", "", "", "", ""]],
            },
            {
                "range": a1_range(tab, insert_start, dhr, insert_start + 5, dhr),
                "values": [["LUNES", "MARTES", "MIERCOLES", "JUEVES", "VIERNES", "TOTAL"]],
            },
        ])
        clear_day_inputs_for_week(svc, tab, insert_start)
        changed = True

    if changed:
        rewrite_all_formulas(svc, tab)
    else:
        normalize_week_layout(svc, tab)
    return changed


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
    ap.add_argument(
        "--add-rows", type=int, default=0, metavar="N",
        help="Preallocate N blank activity rows before the TOTAL row.")
    ap.add_argument(
        "--ensure-through", metavar="YYYY-MM-DD",
        help="Create week blocks through the week containing this date.")
    args = ap.parse_args()

    print("─" * 62)
    print(f"  Bitácora Updater — {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    print("─" * 62)

    svc = get_sheet_service()
    tab = get_tab_name(svc)
    weeks_to_ensure = set()

    if args.week:
        weeks = [week_monday(date.fromisoformat(args.week))]
        weeks_to_ensure.update(weeks)
        print("Mode: one requested week\n")
    else:
        av = read_all(svc, tab)
        whr, dhr, ast = find_structure(av)
        total_row = find_total_row(av, ast)
        weeks = discover_incomplete_weeks(av, whr, dhr, total_row)
        current_monday = week_monday(date.today())
        missing_current = missing_weeks_through(av, whr, current_monday)
        weeks.extend(missing_current)
        weeks = sorted(set(weeks))
        weeks_to_ensure.update(weeks)
        print("Mode: auto-fill incomplete weeks")
        if weeks:
            print("Weeks to process:")
            for week in weeks:
                print(f"  - {build_week_header(week)} ({week})")
            print("")
        elif args.add_rows <= 0 and not args.ensure_through:
            print("No incomplete weeks found in the sheet. Nothing to update.")
            return

    if args.ensure_through:
        ensure_target = week_monday(date.fromisoformat(args.ensure_through))
        av = read_all(svc, tab)
        whr, _, _ = find_structure(av)
        weeks_to_ensure.update(missing_weeks_through(av, whr, ensure_target))
        weeks_to_ensure.add(ensure_target)
        print(f"Ensure columns through: {build_week_header(ensure_target)} ({ensure_target})")

    if args.add_rows > 0:
        print(f"Manual row preallocation: {args.add_rows} row(s)")

    # ── 1. Ensure sheet structure exists before worklog writes ───────────────
    if weeks_to_ensure:
        ensure_week_columns(svc, tab, sorted(weeks_to_ensure))
    elif args.ensure_through:
        print("Week columns already cover requested date.")

    if args.add_rows > 0 and not weeks:
        ensure_activity_rows(svc, tab, [], args.add_rows)
        print("No worklog weeks selected. Structural update complete.")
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
        if args.add_rows > 0:
            ensure_activity_rows(svc, tab, [], args.add_rows)
        print("Nothing to update. Exiting.")
        return

    # ── 2. Ensure row capacity, then update Google Sheet ─────────────────────
    ensure_activity_rows(svc, tab, worklogs, args.add_rows)
    update_sheet(svc, tab, worklogs)


if __name__ == "__main__":
    main()
