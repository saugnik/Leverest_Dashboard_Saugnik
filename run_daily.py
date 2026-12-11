"""
Lead Generation Agent - Main Entry Point
Runs daily at 9 AM to scrape leads from RERA WB, WBPCB, and Parivesh
"""

import os
import sys
import logging
from datetime import datetime, timedelta
from pathlib import Path

import yaml
import schedule
import time

sys.path.insert(0, str(Path(__file__).parent))

# Load .env file if present so GROQ_API_KEY, GMAIL_APP_PASSWORD, etc. are
# available via os.environ. On GitHub Actions these come from Secrets and
# the file is absent — python-dotenv silently does nothing in that case.
try:
    from dotenv import load_dotenv
    load_dotenv(dotenv_path=Path(__file__).parent / ".env", override=False)
except ImportError:
    pass

from scrapers.rera_scraper import RERAScraper
from scrapers.wbpcb_scraper import WBPCBScraper
from scrapers.parivesh_scraper import PariveshScraper
from scrapers.startup_india_scraper import StartupIndiaScraper
from scrapers.news_scraper import NewsScraper
from scrapers.cpcb_scraper import CPCBScraper
from scrapers.wbpcb_hearing_scraper import WBPCBHearingScraper
from processors.news_classifier import NewsClassifier
from processors.outreach_agent import OutreachAgent
from processors.loan_qualifier import LoanQualifier
from processors.poc_enrichment import POCEnricher
from processors.deduplicate import Deduplicator
from processors.lead_scorer import LeadScorer
from integrations.google_sheets import GoogleSheetsManager
from integrations.email_sender import EmailSender


class LeadGenerationAgent:
    def __init__(self, config_path="config.yaml"):
        self.config = self._load_config(config_path)
        self._setup_logging()
        self.deduplicator = Deduplicator(self.config["database"]["path"])
        self.scorer = LeadScorer(self.config["lead_scoring"])
        self.sheets_manager = None
        self.email_sender = None
        self.logger = logging.getLogger(__name__)

    def _load_config(self, config_path):
        with open(config_path, "r") as f:
            return yaml.safe_load(f)

    def _setup_logging(self):
        log_config = self.config.get("logging", {})
        log_file = log_config.get("file", "data/logs/lead_agent.log")
        os.makedirs(os.path.dirname(log_file), exist_ok=True)

        # Windows console defaults to cp1252 — force UTF-8 on both handlers
        # so non-ASCII chars in log messages don't raise UnicodeEncodeError.
        file_handler = logging.FileHandler(log_file, encoding="utf-8")
        stream_handler = logging.StreamHandler()
        try:
            # Python 3.7+: make stdout/stderr tolerate any char by replacing
            # unencodable ones instead of raising.
            if hasattr(sys.stdout, "reconfigure"):
                sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            if hasattr(sys.stderr, "reconfigure"):
                sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

        logging.basicConfig(
            level=getattr(logging, log_config.get("level", "INFO")),
            format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
            handlers=[file_handler, stream_handler],
        )

    def _initialize_integrations(self):
        try:
            if self.config["google_sheets"]["credentials_file"]:
                self.sheets_manager = GoogleSheetsManager(
                    self.config["google_sheets"]["credentials_file"],
                    self.config["google_sheets"]["spreadsheet_id"],
                    config=self.config,
                )
                self.logger.info("Google Sheets initialized")
        except Exception as e:
            self.logger.warning(f"Google Sheets not configured: {e}")

        try:
            # Env var wins over config value — lets GitHub Actions (and
            # any other CI) inject the Gmail app password via a secret
            # without having to commit it to config.yaml.
            app_password = (
                os.environ.get("GMAIL_APP_PASSWORD")
                or self.config["email"].get("app_password", "")
            )
            if self.config["email"].get("sender_email") and app_password:
                self.email_sender = EmailSender(
                    self.config["email"]["smtp_server"],
                    self.config["email"]["smtp_port"],
                    self.config["email"]["sender_email"],
                    app_password,
                )
                self.email_sender.HIGH_PRIORITY_THRESHOLD = self.config["email"].get(
                    "priority_threshold", 80
                )
                self.logger.info("Email sender initialized")
        except Exception as e:
            self.logger.warning(f"Email not configured: {e}")

    def run_full_scrape(self, force_full_window=False):
        start_time = datetime.now()
        self.logger.info("=" * 50)
        self.logger.info("STARTING LEAD GENERATION")
        self.logger.info(f"Time: {start_time.strftime('%Y-%m-%d %H:%M:%S')}")
        if force_full_window:
            self.logger.info("Mode: --full (ignoring incremental window)")
        self.logger.info("=" * 50)

        results = {
            "rera": {"new": 0, "total": 0, "status": "pending"},
            "wbpcb": {"new": 0, "total": 0, "status": "pending"},
            "parivesh": {"new": 0, "total": 0, "status": "pending"},
            "startup_india": {"new": 0, "total": 0, "status": "pending"},
            "news": {"new": 0, "total": 0, "status": "pending"},
            "cpcb": {"new": 0, "total": 0, "status": "pending"},
            "wbpcb_hearing": {"new": 0, "total": 0, "status": "pending"},
        }

        rera_leads, wbpcb_leads, parivesh_leads = [], [], []
        startup_leads = []
        news_articles = []
        cpcb_leads = []
        wbpcb_hearing_leads = []

        try:
            self._initialize_integrations()
            districts = self._get_districts()

            # Incremental lookback:
            #   - First run ever (no scrape_history): use full N-day bootstrap
            #     (default 14) to seed the deduplicator.
            #   - Subsequent runs: start from the last successful scrape date
            #     (with a 1-day overlap so we don't miss leads registered
            #     late in the day). Cap at N days so a long gap doesn't blow
            #     up the window.
            #   - Dedup against SQLite means previously-seen leads are marked
            #     is_new=False even if they reappear in the overlap window.
            ceiling_days = self.config["lead_scoring"].get("days_to_consider", 14)
            now = datetime.now()
            ceiling_date = (now - timedelta(days=ceiling_days)).date()
            # --full forces the bootstrap window regardless of history.
            last_run_str = (
                None if force_full_window
                else self.deduplicator.get_last_successful_scrape_date()
            )

            if last_run_str:
                try:
                    last_run_date = datetime.strptime(last_run_str, "%Y-%m-%d").date()
                except Exception:
                    last_run_date = ceiling_date
                # 1-day overlap to catch anything registered late on the
                # previous run's day
                incremental_lower = last_run_date - timedelta(days=1)
                # Never look further back than the ceiling; never go forward
                # past the ceiling if last_run_date is very old
                lower = max(ceiling_date, incremental_lower)
                gap_days = (now.date() - last_run_date).days
                self.logger.info(
                    f"Incremental run: last successful scrape was {last_run_date} "
                    f"({gap_days} day(s) ago) -> lookback from {lower}"
                )
            else:
                lower = ceiling_date
                self.logger.info(
                    f"Bootstrap run: no previous scrape_history — "
                    f"using full {ceiling_days}-day window from {lower}"
                )

            scrape_date = lower.strftime("%Y-%m-%d")

            # RERA
            if self.config["scrapers"].get("enable_rera", True):
                self.logger.info("[1/3] Scraping RERA WB...")
                try:
                    login_creds = self.config.get("login", {})
                    rera_scraper = RERAScraper(
                        self.config["scrapers"], scrape_date, login_creds
                    )

                    if login_creds.get("rera_username"):
                        self.logger.info("Attempting RERA login...")
                        rera_scraper._login()

                    rera_leads = rera_scraper.scrape_all_districts(districts)

                    # RERA returns every registered project in the district
                    # (scraper no longer filters by date — a 14-day window
                    # would drop 99% of legitimate leads since real-estate
                    # registrations stay valid for years). Dedup decides
                    # what's actually NEW.
                    #
                    # Enrichment is the expensive step (~0.5s per project
                    # page). We enrich any lead whose company/promoter is
                    # empty, not just DB-new ones — because the list page
                    # never exposes promoter info (it lives on the per-
                    # project detail page), and the sheet is OVERWRITTEN
                    # every run rather than merged. So enriching "only
                    # new" leaves previously-seen leads with empty company
                    # columns every subsequent run. A cap keeps it bounded.
                    if self.config["lead_scoring"].get("enrich_details", False) and rera_leads:
                        # Enrich any lead missing ANY of the enrichment
                        # fields — company/promoter OR project_cost. The
                        # first missing field wins: visiting the detail
                        # page fills all of them in one fetch, so the
                        # loop is the same cost regardless of which
                        # field triggered it.
                        needs_enrichment = [
                            l for l in rera_leads
                            if (not l.get("company") and not l.get("promoter_name"))
                            or not l.get("project_cost")
                        ]
                        cap = int(
                            self.config["lead_scoring"].get("rera_enrich_cap", 500)
                        )
                        to_enrich = needs_enrichment[:cap]
                        self.logger.info(
                            f"RERA: {len(rera_leads)} scraped | "
                            f"{len(needs_enrichment)} missing company/cost | "
                            f"enriching {len(to_enrich)} (cap={cap})"
                        )
                        if to_enrich:
                            try:
                                rera_scraper.enrich_with_details(to_enrich)
                            except Exception as e:
                                self.logger.warning(
                                    f"RERA enrich failed (non-fatal): {e}"
                                )

                    rera_processed = self._process_leads(rera_leads, "rera")
                    results["rera"] = rera_processed
                    self.logger.info(
                        f"RERA: {rera_processed['total']} total, {rera_processed['new']} new"
                    )
                    self.deduplicator.log_scrape(
                        "rera", rera_processed["total"], rera_processed["new"]
                    )
                except Exception as e:
                    self.logger.error(f"RERA failed: {e}")

            # WBPCB
            if self.config["scrapers"].get("enable_wbpcb", True):
                self.logger.info("[2/3] Scraping WBPCB...")
                try:
                    wbpcb_scraper = WBPCBScraper(self.config["scrapers"], scrape_date)
                    wbpcb_leads = wbpcb_scraper.scrape()
                    wbpcb_processed = self._process_leads(wbpcb_leads, "wbpcb")
                    results["wbpcb"] = wbpcb_processed
                    self.logger.info(
                        f"WBPCB: {wbpcb_processed['total']} total, {wbpcb_processed['new']} new"
                    )
                    self.deduplicator.log_scrape(
                        "wbpcb", wbpcb_processed["total"], wbpcb_processed["new"]
                    )
                except Exception as e:
                    self.logger.error(f"WBPCB failed: {e}")

            # Parivesh
            self.logger.info("[3/3] Scraping Parivesh...")
            try:
                parivesh_scraper = PariveshScraper(self.config["scrapers"], scrape_date)
                parivesh_leads = parivesh_scraper.scrape()
                parivesh_processed = self._process_leads(parivesh_leads, "parivesh")
                results["parivesh"] = parivesh_processed
                self.logger.info(
                    f"Parivesh: {parivesh_processed['total']} total, {parivesh_processed['new']} new"
                )
                self.deduplicator.log_scrape(
                    "parivesh", parivesh_processed["total"], parivesh_processed["new"]
                )
                # Cost enrichment — Selenium-based, only runs when enabled
                # (keeps runtime predictable). See enrich_with_cost() for
                # the detail on how it hits the V3 report pages.
                if self.config["scrapers"].get("enable_parivesh_cost", False):
                    try:
                        cap = int(
                            self.config["scrapers"].get(
                                "parivesh_cost_cap_per_run", 50
                            )
                        )
                        parivesh_scraper.enrich_with_cost(parivesh_leads, cap=cap)
                    except Exception as e:
                        self.logger.warning(
                            f"Parivesh cost enrichment failed (non-fatal): {e}"
                        )
            except Exception as e:
                self.logger.error(f"Parivesh failed: {e}")

            # Startup India (disabled by default — flip enable_startup_india
            # to true in config.yaml once a successful run confirms it
            # works from your IP / GitHub Actions).
            if self.config["scrapers"].get("enable_startup_india", False):
                self.logger.info("[4/4] Scraping Startup India...")
                try:
                    startup_scraper = StartupIndiaScraper(
                        self.config["scrapers"], scrape_date
                    )
                    startup_leads = startup_scraper.scrape()
                    startup_processed = self._process_leads(
                        startup_leads, "startup_india"
                    )
                    results["startup_india"] = startup_processed
                    self.logger.info(
                        f"Startup India: {startup_processed['total']} total, "
                        f"{startup_processed['new']} new"
                    )
                    self.deduplicator.log_scrape(
                        "startup_india",
                        startup_processed["total"],
                        startup_processed["new"],
                    )
                except Exception as e:
                    self.logger.error(f"Startup India failed: {e}")

            # News (RSS feeds + AI classification via Groq)
            if self.config["scrapers"].get("enable_news", False):
                self.logger.info("[5/5] Scraping news feeds + classifying...")
                try:
                    news_scraper = NewsScraper(self.config["scrapers"], scrape_date)
                    news_articles = news_scraper.scrape()
                    news_scraper.close()
                    if news_articles:
                        # Classify via Groq. If GROQ_API_KEY is missing,
                        # classifier fills blank fields and logs a warning.
                        classifier = NewsClassifier(self.config["scrapers"])
                        classifier.classify_all(news_articles)
                        relevant = [
                            a for a in news_articles
                            if a.get("category") and a["category"] != "NOT_RELEVANT"
                        ]
                        self.logger.info(
                            f"News: {len(news_articles)} total articles, "
                            f"{len(relevant)} classified as relevant "
                            f"(LEAD/REGULATORY/OPPORTUNITY)"
                        )
                        results["news"] = {
                            "new": len(relevant),
                            "total": len(news_articles),
                            "status": "success",
                            "leads": news_articles,
                            "new_leads": relevant,
                        }
                except Exception as e:
                    self.logger.error(f"News pipeline failed: {e}")

            # CPCB — Central Pollution Control Board "Letters Issued to
            # Industries". ~40 enforcement letters pan-India per scrape,
            # each pointing to a real operational industry with a current
            # compliance issue. Static HTML, no Selenium, ~3 sec total.
            if self.config["scrapers"].get("enable_cpcb", False):
                self.logger.info("[5b/8] Scraping CPCB enforcement letters...")
                try:
                    cpcb_scraper = CPCBScraper(self.config["scrapers"], scrape_date)
                    cpcb_leads = cpcb_scraper.scrape()
                    cpcb_scraper.close()
                    cpcb_processed = self._process_leads(cpcb_leads, "cpcb")
                    results["cpcb"] = cpcb_processed
                    self.logger.info(
                        f"CPCB: {cpcb_processed['total']} total, "
                        f"{cpcb_processed['new']} new"
                    )
                    self.deduplicator.log_scrape(
                        "cpcb", cpcb_processed["total"], cpcb_processed["new"]
                    )
                except Exception as e:
                    self.logger.error(f"CPCB failed: {e}")

            # WBPCB Public Hearings — SEPARATE from the OCMMS consent
            # scraper. Reads wbpcb.gov.in's upcoming + conducted public-
            # hearing pages (company + date + project). Lands in its own
            # "Public Hearing Leads" tab. Plain JSON API, no Selenium.
            if self.config["scrapers"].get("enable_wbpcb_hearing", False):
                self.logger.info("[5c/8] Scraping WBPCB public hearings...")
                try:
                    hearing_scraper = WBPCBHearingScraper(
                        self.config["scrapers"], scrape_date
                    )
                    wbpcb_hearing_leads = hearing_scraper.scrape()
                    hearing_scraper.close()
                    hearing_processed = self._process_leads(
                        wbpcb_hearing_leads, "wbpcb_hearing"
                    )
                    results["wbpcb_hearing"] = hearing_processed
                    self.logger.info(
                        f"WBPCB Hearing: {hearing_processed['total']} total, "
                        f"{hearing_processed['new']} new"
                    )
                    self.deduplicator.log_scrape(
                        "wbpcb_hearing",
                        hearing_processed["total"],
                        hearing_processed["new"],
                    )
                except Exception as e:
                    self.logger.error(f"WBPCB Hearing failed: {e}")

            # Outreach enrichment — adds Website + SPOC Email fields to
            # each lead in place. No separate Outreach Queue tab anymore;
            # the enriched fields show up as columns in each lead tab.
            if self.config["scrapers"].get("enable_outreach", False):
                self.logger.info("[6/7] Enriching leads with website + SPOC emails...")
                try:
                    agent = OutreachAgent(self.config["scrapers"])
                    combined = (
                        rera_leads + wbpcb_leads + parivesh_leads + startup_leads + cpcb_leads
                    )
                    agent.enrich_leads_in_place(combined)
                    agent.close()
                except Exception as e:
                    self.logger.error(f"Outreach enrichment failed: {e}")

            # POC enrichment — multi-source waterfall (Apollo / Hunter /
            # Snov / Skrapp / RocketReach / Lusha) to find NAMED point-of-
            # contact (CFO / Director / Founder) with personal work email
            # + mobile. Reads website/domain from the previous step so this
            # MUST run after OutreachAgent. Each provider is gated by its
            # API key in .env; missing key -> provider silently skipped.
            # See processors/poc_enrichment.py for waterfall details.
            if self.config["scrapers"].get("enable_poc_enrichment", False):
                self.logger.info("[7/8] Enriching leads with named POC + mobile...")
                try:
                    enricher = POCEnricher(self.config.get("scrapers", {}))
                    combined = (
                        rera_leads + wbpcb_leads + parivesh_leads + startup_leads + cpcb_leads
                    )
                    titles = self.config["scrapers"].get(
                        "poc_target_titles",
                        ["CFO", "Finance Head", "Director", "Founder",
                         "CEO", "Managing Director"],
                    )
                    cap = self.config["scrapers"].get(
                        "poc_max_leads_per_run", 30
                    )
                    enricher.enrich_leads_in_place(
                        combined, title_filter=titles, max_per_run=cap,
                    )
                except Exception as e:
                    self.logger.error(f"POC enrichment failed: {e}")

            # Loan-eligibility scoring — Groq scores each lead 0-100 on
            # whether it's a worthwhile target for Leverest's corporate-
            # finance pitch. Lead dicts get loan_score / loan_reasoning /
            # company_type fields added in place. The sheet writers then
            # filter out rows below lead_scoring.loan_score_threshold so
            # users only see promising leads. Skipped silently if
            # GROQ_API_KEY is missing.
            if self.config["scrapers"].get("enable_loan_qualifier", False):
                self.logger.info("[8/8] Scoring leads for loan eligibility...")
                try:
                    qualifier = LoanQualifier({
                        **self.config.get("scrapers", {}),
                        **self.config.get("lead_scoring", {}),
                    })
                    combined = (
                        rera_leads + wbpcb_leads + parivesh_leads + startup_leads + cpcb_leads
                    )
                    qualifier.score_leads_in_place(combined)
                except Exception as e:
                    self.logger.error(f"Loan qualifier failed: {e}")

            # Update Sheets
            if self.sheets_manager:
                self.logger.info("Updating Google Sheets...")
                self.sheets_manager.update_all_sheets(
                    rera_leads, wbpcb_leads, parivesh_leads,
                    startup_leads, news_articles,
                    cpcb_leads=cpcb_leads,
                    wbpcb_hearing_leads=wbpcb_hearing_leads,
                )

            self._log_summary(results, start_time)

        except Exception as e:
            self.logger.error(f"Pipeline failed: {e}", exc_info=True)
            raise
        finally:
            # Always send the completion email, even if the pipeline hit an
            # unexpected error partway through — otherwise an overnight run
            # could fail silently and the user would have no way to tell.
            # Individual scraper failures are already swallowed locally, so
            # `results` holds whatever was collected before the crash.
            try:
                if self.email_sender and self.config["email"].get("recipients"):
                    self.logger.info("Sending completion email...")
                    sheet_id = self.config.get("google_sheets", {}).get(
                        "spreadsheet_id", ""
                    )
                    sheet_url = (
                        f"https://docs.google.com/spreadsheets/d/{sheet_id}/edit"
                        if sheet_id else ""
                    )
                    self.email_sender.send_lead_notification(
                        self.config["email"]["recipients"],
                        results,
                        datetime.now().strftime("%Y-%m-%d"),
                        sheet_url=sheet_url,
                    )
            except Exception as email_err:
                self.logger.error(
                    f"Completion email send failed: {email_err}"
                )
            self.deduplicator.close()

    def _get_districts(self):
        if self.config["scrapers"].get("districts") == "all":
            return self.config["districts"]
        return [
            d
            for d in self.config["districts"]
            if d["name"] in self.config["scrapers"].get("districts", [])
        ]

    def _process_leads(self, leads, source):
        new_leads = []
        high_priority = []
        for lead in leads:
            lead_id = f"{source}_{lead.get('id', '')}"
            if self.deduplicator.is_new_lead(source, lead_id):
                lead["is_new"] = True
                lead["scored_priority"] = self.scorer.calculate_priority(lead)
                self.deduplicator.mark_as_seen(source, lead_id)
                new_leads.append(lead)
                if (
                    self.email_sender
                    and lead.get("scored_priority", 0)
                    >= self.email_sender.HIGH_PRIORITY_THRESHOLD
                ):
                    high_priority.append(lead)
            else:
                lead["is_new"] = False

        if high_priority and self.email_sender and self.config["email"]["recipients"]:
            self.logger.info(
                f"Sending high-priority alert for {len(high_priority)} leads from {source}"
            )
            self.email_sender.send_high_priority_alert(
                self.config["email"]["recipients"], high_priority, source
            )

        return {
            "new": len(new_leads),
            "total": len(leads),
            "status": "success",
            "leads": leads,
            "new_leads": new_leads,
        }

    def _log_summary(self, results, start_time):
        duration = datetime.now() - start_time
        self.logger.info("\n" + "=" * 50)
        self.logger.info("COMPLETE")
        self.logger.info(f"Duration: {duration}")
        for source, data in results.items():
            status = "OK" if data["status"] == "success" else "FAIL"
            self.logger.info(
                f"  {status} {source.upper()}: {data['new']} new / {data['total']} total"
            )
        self.logger.info("=" * 50)


def main():
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--run-now", action="store_true")
    parser.add_argument("--schedule", action="store_true")
    parser.add_argument("--clear-sheets", action="store_true")
    parser.add_argument(
        "--full",
        action="store_true",
        help="Force the full lookback window from config (days_to_consider), "
             "ignoring the incremental resume point in scrape_history. Use this "
             "if you want to re-fetch the last N days even if you already ran today.",
    )
    parser.add_argument("--config", default="config.yaml")
    args = parser.parse_args()

    agent = LeadGenerationAgent(args.config)

    if args.clear_sheets:
        agent._initialize_integrations()
        if agent.sheets_manager:
            agent.sheets_manager.clear_all_sheets()
            print("Google Sheets cleared")
        else:
            print("Google Sheets not configured")
        return

    if args.schedule:
        hour, minute = (
            agent.config["scrapers"]["run_hour"],
            agent.config["scrapers"]["run_minute"],
        )
        schedule.every().day.at(f"{hour:02d}:{minute:02d}").do(agent.run_full_scrape)
        print(f"Scheduled daily at {hour:02d}:{minute:02d}")
        while True:
            schedule.run_pending()
            time.sleep(60)
    else:
        agent.run_full_scrape(force_full_window=args.full)


if __name__ == "__main__":
    main()
