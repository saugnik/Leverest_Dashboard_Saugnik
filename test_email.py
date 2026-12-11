"""Quick test that the email setup works without running the full
scraper pipeline. Sends ONE test email to the configured recipients.

Usage:
    python test_email.py
"""
import os
import yaml
from pathlib import Path

from dotenv import load_dotenv
load_dotenv(Path(__file__).parent / ".env")

from integrations.email_sender import EmailSender

cfg = yaml.safe_load(open("config.yaml", encoding="utf-8"))
pw = os.environ.get("GMAIL_APP_PASSWORD") or cfg["email"].get("app_password", "")

if not pw:
    print("FAIL: GMAIL_APP_PASSWORD not set anywhere.")
    print("  Add it to .env as: GMAIL_APP_PASSWORD=xxxx xxxx xxxx xxxx")
    raise SystemExit(1)

sender = EmailSender(
    smtp_server=cfg["email"]["smtp_server"],
    smtp_port=cfg["email"]["smtp_port"],
    sender_email=cfg["email"]["sender_email"],
    app_password=pw,
)

# Fake results for the test email
fake_results = {
    "rera":          {"new": 0, "total": 0, "status": "success"},
    "wbpcb":         {"new": 0, "total": 0, "status": "success"},
    "parivesh":      {"new": 0, "total": 0, "status": "success"},
    "startup_india": {"new": 0, "total": 0, "status": "success"},
    "news":          {"new": 0, "total": 0, "status": "success"},
}
sheet_url = (
    f"https://docs.google.com/spreadsheets/d/"
    f"{cfg['google_sheets']['spreadsheet_id']}/edit"
)

print(f"Sending test email...")
print(f"  From: {cfg['email']['sender_email']}")
print(f"  To:   {cfg['email']['recipients']}")

ok = sender.send_lead_notification(
    cfg["email"]["recipients"],
    fake_results,
    "2026-04-24 (TEST)",
    sheet_url=sheet_url,
)
print(f"\n{'SUCCESS' if ok else 'FAILED'}: Check recipients' inboxes (+ spam folder)")
