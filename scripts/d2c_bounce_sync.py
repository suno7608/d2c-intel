#!/usr/bin/env python3
"""
D2C Intel — Bounce Sync
=======================
Finds permanent (5xx) bounces of the D2C report mails in Gmail and moves the
bounced addresses out of the subscriber tab into the '반송·제외' tab of the
same spreadsheet. Nothing is deleted without being recorded first.

Usage:
    python scripts/d2c_bounce_sync.py [--days 3] [--dry-run]

Environment:
    D2C_SUBSCRIBER_SPREADSHEET_ID — subscriber spreadsheet (default: same as sender)
    GOOGLE_TOKEN_PATH             — OAuth token file (no scope list is forced)

Safety:
    * only mailer-daemon/postmaster messages whose thread contains one of OUR
      sent "[LG D2C]" mails are considered
    * only permanent failures (5xx) are acted on; temporary 4xx are ignored
    * addresses already in the '반송·제외' tab are skipped (idempotent)
    * the sending account itself is never excluded
"""

import argparse
import base64
import logging
import os
import re
import sys
from datetime import date

from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build

SPREADSHEET_ID = os.environ.get(
    "D2C_SUBSCRIBER_SPREADSHEET_ID",
    "1pRSw05o8UKOzFZxvvX2zvq02N2NFJ25uPyZQy31EzJg",
)
SUBSCRIBER_TAB = "설문지 응답 시트1"
EXCLUDE_TAB = "반송·제외"
EMAIL_COL = 1  # column B in the subscriber tab (0-based)
EXCLUDE_HEADER = ["이메일", "반송일", "사유", "원래 탭", "원래 행 번호", "원래 행 값 전체"]
PROTECTED = {"suno7608@gmail.com"}
TOKEN_PATH = os.environ.get(
    "GOOGLE_TOKEN_PATH",
    os.path.expanduser("~/.openclaw/workspace/tools/google-token.json"),
)

BOUNCE_QUERY = (
    "(from:mailer-daemon OR from:postmaster) newer_than:{days}d "
    '(subject:"Returned mail" OR subject:"Undeliverable" '
    'OR subject:"Delivery Status Notification" OR subject:"Mail delivery failed")'
)
ADDR_RE = r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,63}"
# "yuh@lge.com (reason: 550 ...)" / "Final-Recipient: rfc822; yuh@lge.com" / "<yuh@lge.com>: host said: 550 ..."
FATAL_BLOCK_RE = re.compile(r"permanent fatal errors[-\s]*\n(.*?)(?:\n\s*\n|-----|\Z)", re.S | re.I)
REASON_RE = re.compile(rf"({ADDR_RE})\s*\(reason:\s*(5\d\d)", re.I)
DSN_RE = re.compile(
    rf"Final-Recipient:\s*rfc822;\s*({ADDR_RE}).*?Status:\s*(5\.\d+\.\d+)", re.S | re.I
)
SMTP_RE = re.compile(rf"<?({ADDR_RE})>?:?[^\n]{{0,200}}?\b(5[0-9]{{2}})[ -]", re.I)

logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(levelname)s: %(message)s")
log = logging.getLogger("d2c_bounce_sync")


def _creds():
    creds = Credentials.from_authorized_user_file(TOKEN_PATH)  # no forced scopes
    creds.refresh(Request())
    return creds


def _text(payload) -> str:
    out = []
    if payload.get("body", {}).get("data"):
        out.append(base64.urlsafe_b64decode(payload["body"]["data"]).decode("utf-8", "replace"))
    for part in payload.get("parts", []) or []:
        out.append(_text(part))
    return "\n".join(out)


def parse_bounces(text: str) -> dict:
    """Return {address: reason} for permanent failures found in a bounce body."""
    found = {}
    for m in REASON_RE.finditer(text):
        found[m.group(1).lower()] = m.group(2)
    for m in DSN_RE.finditer(text):
        found.setdefault(m.group(1).lower(), m.group(2))
    if not found:
        for blk in FATAL_BLOCK_RE.findall(text):
            for m in SMTP_RE.finditer(blk):
                found.setdefault(m.group(1).lower(), m.group(2))
    return found


def collect_bounces(gmail, days: int) -> dict:
    res = gmail.users().messages().list(userId="me", q=BOUNCE_QUERY.format(days=days), maxResults=100).execute()
    bounced = {}
    for ref in res.get("messages", []):
        thread = gmail.users().threads().get(userId="me", id=ref["threadId"], format="full").execute()
        ours = any(
            "SENT" in m.get("labelIds", [])
            and any(h["name"].lower() == "subject" and "[LG D2C]" in h["value"] for h in m["payload"]["headers"])
            for m in thread["messages"]
        )
        if not ours:
            continue
        msg = gmail.users().messages().get(userId="me", id=ref["id"], format="full").execute()
        for addr, code in parse_bounces(_text(msg["payload"])).items():
            if addr not in PROTECTED:
                bounced.setdefault(addr, f"{code} (postmaster 반송)")
    return bounced


def sync(sheets, bounced: dict, dry_run: bool) -> list:
    meta = sheets.spreadsheets().get(spreadsheetId=SPREADSHEET_ID).execute()
    tabs = {s["properties"]["title"]: s["properties"]["sheetId"] for s in meta["sheets"]}
    if SUBSCRIBER_TAB not in tabs:
        raise RuntimeError(f"subscriber tab not found: {SUBSCRIBER_TAB}")

    existing = set()
    if EXCLUDE_TAB in tabs:
        vals = sheets.spreadsheets().values().get(
            spreadsheetId=SPREADSHEET_ID, range=f"'{EXCLUDE_TAB}'!A2:A").execute().get("values", [])
        existing = {(r[0] if r else "").strip().lower() for r in vals}
    todo = {a: r for a, r in bounced.items() if a not in existing}
    if not todo:
        log.info("No new bounced addresses.")
        return []

    rows = sheets.spreadsheets().values().get(
        spreadsheetId=SPREADSHEET_ID, range=f"'{SUBSCRIBER_TAB}'!A1:H",
        valueRenderOption="FORMATTED_VALUE").execute().get("values", [])

    records, delete_rows = [], []
    today = date.today().isoformat()
    for addr, reason in todo.items():
        hits = [i for i, r in enumerate(rows, 1)
                if i > 1 and len(r) > EMAIL_COL and r[EMAIL_COL].strip().lower() == addr]
        if not hits:  # e.g. only in REPORT_RECIPIENTS — still record so the sender skips it
            records.append([addr, today, reason, "(구독자 탭에 없음)", "", ""])
        for i in hits:
            records.append([addr, today, reason, SUBSCRIBER_TAB, str(i), " | ".join(rows[i - 1])])
            delete_rows.append(i)
    log.info("New bounced: %s; rows to move: %s", sorted(todo), sorted(delete_rows))
    if dry_run:
        return records

    reqs = []
    if EXCLUDE_TAB not in tabs:
        reqs.append({"addSheet": {"properties": {"title": EXCLUDE_TAB}}})
        sheets.spreadsheets().batchUpdate(spreadsheetId=SPREADSHEET_ID, body={"requests": reqs}).execute()
        sheets.spreadsheets().values().update(
            spreadsheetId=SPREADSHEET_ID, range=f"'{EXCLUDE_TAB}'!A1", valueInputOption="RAW",
            body={"values": [EXCLUDE_HEADER]}).execute()
    # 1) record first, 2) only then delete from the subscriber tab
    sheets.spreadsheets().values().append(
        spreadsheetId=SPREADSHEET_ID, range=f"'{EXCLUDE_TAB}'!A1", valueInputOption="RAW",
        insertDataOption="INSERT_ROWS", body={"values": records}).execute()
    if delete_rows:
        sid = tabs[SUBSCRIBER_TAB]
        sheets.spreadsheets().batchUpdate(spreadsheetId=SPREADSHEET_ID, body={"requests": [
            {"deleteDimension": {"range": {"sheetId": sid, "dimension": "ROWS",
                                           "startIndex": i - 1, "endIndex": i}}}
            for i in sorted(set(delete_rows), reverse=True)  # bottom-up keeps indexes valid
        ]}).execute()
    return records


def main() -> int:
    ap = argparse.ArgumentParser(description="Move hard-bounced subscribers to the '반송·제외' tab")
    ap.add_argument("--days", type=int, default=3)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    if not os.path.exists(TOKEN_PATH):
        log.error("Google token not found: %s", TOKEN_PATH)
        return 1
    creds = _creds()
    gmail = build("gmail", "v1", credentials=creds)
    sheets = build("sheets", "v4", credentials=creds)
    bounced = collect_bounces(gmail, args.days)
    log.info("Permanent bounces in last %sd: %s", args.days, sorted(bounced))
    moved = sync(sheets, bounced, args.dry_run)
    print(f"[d2c_bounce_sync] {'would move' if args.dry_run else 'moved'} {len(moved)} record(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
