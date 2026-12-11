"""
CLI test for POC enrichment. Run after you paste API keys into .env.

Usage:
    python test_poc_enrichment.py --company "Tata Steel" --domain tatasteel.com
    python test_poc_enrichment.py --company "ABC Realty" --domain abcrealty.com --titles "CFO,Director"
    python test_poc_enrichment.py --dry-run     # only run free permutator+SMTP
    python test_poc_enrichment.py --check-keys  # report which providers are active

Outputs which provider was hit, what each returned, and final merged result.
"""

import argparse
import logging
import os
import sys

from dotenv import load_dotenv

load_dotenv()

# Bring repo root onto path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from processors.poc_enrichment import POCEnricher, POCResult  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)


def check_keys():
    keys = {
        "APOLLO_API_KEY": os.getenv("APOLLO_API_KEY"),
        "HUNTER_API_KEY": os.getenv("HUNTER_API_KEY"),
        "SNOV_USER_ID": os.getenv("SNOV_USER_ID"),
        "SNOV_SECRET": os.getenv("SNOV_SECRET"),
        "SKRAPP_API_KEY": os.getenv("SKRAPP_API_KEY"),
        "ROCKETREACH_API_KEY": os.getenv("ROCKETREACH_API_KEY"),
        "LUSHA_API_KEY": os.getenv("LUSHA_API_KEY"),
    }
    print("\n=== API key status ===")
    for k, v in keys.items():
        status = "[OK]" if v else "[MISSING]"
        masked = (v[:6] + "..." + v[-4:]) if v and len(v) > 12 else ("set" if v else "")
        print(f"  {status:10s} {k:24s} {masked}")
    active = sum(1 for v in keys.values() if v)
    print(f"\n{active} of {len(keys)} provider keys configured.")
    if active == 0:
        print("Only the free permutator + SMTP verifier will run.")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--company", help="Company name")
    ap.add_argument("--domain", help="Company website domain (e.g. tatasteel.com)")
    ap.add_argument("--titles", default="CFO,Finance Head,Director,Founder,CEO",
                    help="Comma-separated POC titles to target")
    ap.add_argument("--name", default="",
                    help="If you already know a person's name, enrich just them")
    ap.add_argument("--dry-run", action="store_true",
                    help="Skip API providers, only run free permutator + SMTP")
    ap.add_argument("--check-keys", action="store_true",
                    help="Just report which providers have keys configured")
    args = ap.parse_args()

    if args.check_keys:
        check_keys()
        return

    if not args.company or not args.domain:
        ap.error("--company and --domain are required (unless --check-keys)")

    if args.dry_run:
        # Hide all API keys so only permutator runs
        for k in ["APOLLO_API_KEY", "HUNTER_API_KEY", "SNOV_USER_ID", "SNOV_SECRET",
                  "SKRAPP_API_KEY", "ROCKETREACH_API_KEY", "LUSHA_API_KEY"]:
            os.environ.pop(k, None)

    titles = [t.strip() for t in args.titles.split(",") if t.strip()]

    enricher = POCEnricher()
    print(f"\nLooking up POC for: {args.company} ({args.domain})")
    print(f"Target titles: {titles}\n")

    result: POCResult = enricher.find_poc(
        company=args.company,
        domain=args.domain,
        known_name=args.name,
        target_titles=titles,
    )

    print("\n=== RESULT ===")
    if not result.is_complete() and not result.email:
        print("No POC found. Possible reasons:")
        print("  - All free credits exhausted")
        print("  - Domain has no public emails / Hunter has no records")
        print("  - SMTP server is catch-all or blocking probes")
    else:
        for k, v in result.to_dict().items():
            print(f"  {k:18s}: {v}")

    print(f"\nCredits used: {enricher.credits.report()}")


if __name__ == "__main__":
    main()
