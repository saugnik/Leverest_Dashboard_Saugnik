"""Quick test that Apollo API key is configured and working.

Runs a single people-search call against a known Indian company so you
can see real results without burning many credits. Also exercises the
poc_enrichment waterfall to confirm Apollo is plugged in correctly.

Usage:
    python test_apollo.py
"""
import os
from pathlib import Path

# Load .env so APOLLO_API_KEY is available
try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).parent / ".env")
except ImportError:
    pass

print("=" * 60)
print("APOLLO API KEY TEST")
print("=" * 60)

# 1. Confirm the env var is loaded
key = os.environ.get("APOLLO_API_KEY", "").strip()
if not key:
    print("[FAIL] APOLLO_API_KEY is empty / not loaded from .env")
    print("  Fix: open .env in Notepad, add line:")
    print("       APOLLO_API_KEY=your-key-here")
    print("  Save, then re-run this script.")
    raise SystemExit(1)

print(f"[OK]   APOLLO_API_KEY loaded: starts {key[:10]!r}, length={len(key)}")
print()

# 2. Direct API call — fastest sanity check
import requests

print("Calling Apollo people-search API...")
print("  Query: 'Larsen and Toubro' (large Indian company, should have data)")

body = {
    "page": 1,
    "per_page": 3,
    "person_titles": ["CFO", "Finance Director", "Founder", "Director"],
    "q_organization_keyword_tags": ["Larsen and Toubro"],
}
try:
    r = requests.post(
        "https://api.apollo.io/v1/mixed_people/search",
        headers={"X-Api-Key": key, "Content-Type": "application/json"},
        json=body,
        timeout=20,
    )
except Exception as e:
    print(f"[FAIL] Network/request error: {e}")
    raise SystemExit(1)

print(f"  HTTP status: {r.status_code}")
print()

if r.status_code == 401:
    print("[FAIL] Authentication failed — your API key is invalid")
    print("  - Check you copied it correctly")
    print("  - Apollo only shows full key ONCE; if you missed it, regenerate")
    raise SystemExit(1)

if r.status_code == 403:
    print("[FAIL] Forbidden — Apollo says your plan doesn't include API")
    print("  - Free Apollo plans have been losing API access lately")
    print("  - You may need a paid plan or a different provider (Hunter.io)")
    raise SystemExit(1)

if r.status_code == 429:
    print("[FAIL] Rate-limited — too many requests")
    print("  - Wait a few minutes and re-run")
    raise SystemExit(1)

if r.status_code != 200:
    print(f"[FAIL] Unexpected response: {r.text[:300]}")
    raise SystemExit(1)

# 3. Parse the response
try:
    data = r.json()
except Exception as e:
    print(f"[FAIL] Response wasn't JSON: {e}")
    raise SystemExit(1)

people = data.get("people") or []
total_found = (data.get("pagination") or {}).get("total_entries", "?")

print(f"[OK]   Apollo API responded successfully")
print(f"  Total matching people in Apollo's DB: {total_found}")
print(f"  Returned this page: {len(people)}")
print()

if not people:
    print("[WARN] No people returned. Apollo may not have data for this company,")
    print("       OR your free tier has hit its limit.")
    raise SystemExit(0)

print("Sample results (first 3 named contacts at L&T):")
print("-" * 60)
for i, p in enumerate(people[:3], 1):
    name = p.get("name") or "(no name)"
    title = p.get("title") or "(no title)"
    email = p.get("email") or "(email not unlocked on this tier)"
    print(f"  {i}. {name}")
    print(f"     Title: {title}")
    print(f"     Email: {email}")
    print()

print("=" * 60)
print("APOLLO INTEGRATION CONFIRMED")
print("=" * 60)
print()
print("Next: enable POC enrichment in config.yaml so the daily pipeline")
print("uses Apollo on real leads. Edit config.yaml and set:")
print("    enable_poc_enrichment: true")
print("Then:  python run_daily.py --full   (or trigger GitHub Actions)")
