"""
Google Sheets Integration - Updates lead data in Google Sheets.

Tabs written:
  - RERA Leads        sorted newest-first, date-partitioned by Registration Date
  - Industry Leads    WBPCB feed (currently disabled — source offline)
  - Parivesh Leads    sorted newest-first, date-partitioned by Submission Date
  - Daily Summary     one row per run (append-only, latest run at bottom)
  - Run Log           notifications feed: one row per scrape run with counts
                      and status, newest at top
"""

import logging
import re
from datetime import datetime, date

from google.oauth2 import service_account
from googleapiclient.discovery import build

logger = logging.getLogger(__name__)

# Visual divider used as a date-partition row in sheets
_PARTITION_PREFIX = "─── "
_PARTITION_SUFFIX = " ───"


class GoogleSheetsManager:
    SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

    def __init__(self, credentials_file, spreadsheet_id, config=None):
        # `config` is the full loaded config dict (optional, defaults to
        # empty so existing callers don't break). We read
        # lead_scoring.loan_score_threshold from it to filter low-score
        # leads out of the per-source tabs.
        self.credentials_file = credentials_file
        self.spreadsheet_id = spreadsheet_id
        self.config = config or {}
        self.service = self._authenticate()

    def _authenticate(self):
        try:
            credentials = service_account.Credentials.from_service_account_file(
                self.credentials_file, scopes=self.SCOPES
            )
            return build("sheets", "v4", credentials=credentials)
        except Exception as e:
            logger.error(f"Google Sheets auth failed: {e}")
            raise

    # ------------------------------------------------------------------
    # Top-level
    # ------------------------------------------------------------------
    def update_all_sheets(self, rera_leads, wbpcb_leads, parivesh_leads,
                          startup_leads=None, news_articles=None,
                          outreach_entries=None, cpcb_leads=None,
                          wbpcb_hearing_leads=None):
        # All new args default to [] so older callers don't break.
        # outreach_entries is now ignored (kept for back-compat) — the
        # email enrichment fields live on the lead dicts themselves and
        # show up as columns on each per-source tab.
        startup_leads = startup_leads or []
        news_articles = news_articles or []
        cpcb_leads = cpcb_leads or []
        wbpcb_hearing_leads = wbpcb_hearing_leads or []
        try:
            self._update_rera_sheet(rera_leads)
            self._update_wbpcb_sheet(wbpcb_leads)
            self._update_parivesh_sheet(parivesh_leads)
            self._update_startup_sheet(startup_leads)
            self._update_news_sheet(news_articles)
            self._update_cpcb_sheet(cpcb_leads)
            self._update_wbpcb_hearing_sheet(wbpcb_hearing_leads)
            self._update_summary_sheet(rera_leads, wbpcb_leads, parivesh_leads)
            self._append_run_log(rera_leads, wbpcb_leads, parivesh_leads)
            logger.info("All sheets updated successfully")
        except Exception as e:
            logger.error(f"Sheet update failed: {e}")

    # ------------------------------------------------------------------
    # RERA
    # ------------------------------------------------------------------
    def _update_rera_sheet(self, leads):
        sheet_name = "RERA Leads"
        headers = [
            "Project Name", "Company / Promoter", "Registration No",
            "Registration Date", "Completion Date", "District", "Category",
            "Status", "Rating", "Project Cost", "Promoter Name", "Email",
            "Mobile", "Project URL",
            "Website", "SPOC Email", "SPOC Phone",   # ← outreach enrichment
            "POC Name", "POC Title", "POC Email", "POC Mobile",
            "POC Source", "POC Verified",  # ← named-POC enrichment columns
            "Loan Score", "Loan Reasoning", "Company Type",  # ← AI loan qualifier
            "New Lead", "Priority Score", "Scrape Date",
        ]
        # Apply loan-score filter: hide rows whose AI score is below
        # the configured threshold. Score 0 (= unscored) bypasses the
        # filter so first-run unscored leads still appear.
        leads = self._filter_by_loan_score(leads)

        # Preserve existing sheet data when the scraper returns nothing.
        # RERA scrapes via Selenium across 23 districts — if Chrome fails
        # or the portal is down, all districts can come back empty. A
        # failed scrape shouldn't nuke years of prior leads. The Run Log
        # and Daily Summary tabs still record the empty run.
        if not leads:
            logger.warning(
                "RERA: scraper returned 0 leads — skipping sheet overwrite "
                "to preserve existing data"
            )
            return

        def parse_crore(cost_str):
            if not cost_str:
                return 0
            cost_str = cost_str.upper()
            nums = re.findall(r"[\d\.]+", cost_str.replace(",", ""))
            if not nums:
                return 0
            if "CR" in cost_str or "CRORE" in cost_str or "CROR" in cost_str:
                return float(nums[0])
            if "LAKH" in cost_str:
                return float(nums[0]) / 100
            return 0

        # Gentler filter than before: only drop leads the user has explicitly
        # marked as invalid via status/rating. Don't silently drop leads just
        # because the category field is blank or non-matching.
        filtered = []
        for lead in leads:
            cost_crore = parse_crore(lead.get("project_cost", ""))
            lead["project_cost_crore"] = cost_crore if cost_crore > 0 else 0
            filtered.append(lead)

        # Sort newest first by registration date
        filtered.sort(
            key=lambda x: _parse_date_any(x.get("registration_date", "")),
            reverse=True,
        )
        logger.info(f"RERA: {len(filtered)}/{len(leads)} leads for sheet")

        def row(l):
            return [
                l.get("project_name", ""),
                l.get("company", ""),
                l.get("registration_no", ""),
                l.get("registration_date", ""),
                l.get("completion_date", ""),
                l.get("district", ""),
                l.get("category", ""),
                l.get("status", ""),
                l.get("rating", ""),
                l.get("project_cost", ""),
                l.get("promoter_name", ""),
                l.get("promoter_email", ""),
                l.get("promoter_mobile", ""),
                l.get("project_url", ""),
                l.get("website", ""),        # outreach enrichment
                l.get("spoc_email", ""),     # outreach enrichment
                l.get("spoc_phone", ""),     # outreach enrichment (Phase C)
                l.get("poc_name", ""),       # POC enrichment
                l.get("poc_title", ""),
                l.get("poc_email", ""),
                l.get("poc_mobile", ""),
                l.get("poc_source", ""),
                "Yes" if l.get("poc_verified") else "",
                l.get("loan_score", 0),      # AI loan qualifier
                l.get("loan_reasoning", ""),
                l.get("company_type", ""),
                "Yes" if l.get("is_new") else "No",
                l.get("scored_priority", 0),
                l.get("scrape_date", ""),
            ]

        # Merge mode: preserve historical RERA registrations even if a
        # future run drops them. RERA already serves the full active list
        # so this is a safety net for any future filter changes.
        self._merge_write(
            sheet_name=sheet_name,
            headers=headers,
            leads=filtered,
            id_field="registration_no",
            row_builder=row,
            sort_date_field="Registration Date",
        )

    # ------------------------------------------------------------------
    # WBPCB
    # ------------------------------------------------------------------
    def _update_wbpcb_sheet(self, leads):
        sheet_name = "Industry Leads"
        headers = [
            "Application No", "Industry Name", "Type (CTO/CTE)",
            "Scope", "Certificate For", "District", "Regional Office",
            "Application Date", "Granted Date", "Status",
            "Consent Order URL",
            "Website", "SPOC Email", "SPOC Phone",   # ← outreach enrichment
            "POC Name", "POC Title", "POC Email", "POC Mobile",
            "POC Source", "POC Verified",  # ← named-POC enrichment
            "Loan Score", "Loan Reasoning", "Company Type",  # ← AI loan qualifier
            "New Lead", "Priority Score", "Scrape Date",
        ]
        leads = self._filter_by_loan_score(leads)

        # Preserve existing sheet data when the scraper returns nothing.
        # WBPCB scrapes the OCMMS portal — a transient API failure
        # shouldn't nuke prior granted consents. The Run Log and Daily
        # Summary tabs still record the empty run.
        if not leads:
            logger.warning(
                "WBPCB: scraper returned 0 leads — skipping sheet overwrite "
                "to preserve existing data"
            )
            return

        def row(l):
            return [
                l.get("application_no", ""),
                l.get("industry_name", ""),
                l.get("category", ""),               # CTO / CTE
                l.get("scope", ""),                  # air/water/both
                l.get("certificate_type", ""),       # new/renew/autoReNew
                l.get("district", ""),
                l.get("regional_office", ""),
                l.get("application_date", ""),
                l.get("granted_date", ""),
                l.get("status", ""),
                l.get("consent_order_url", ""),
                l.get("website", ""),        # outreach enrichment
                l.get("spoc_email", ""),     # outreach enrichment
                l.get("spoc_phone", ""),     # outreach enrichment (Phase C)
                l.get("poc_name", ""),       # POC enrichment
                l.get("poc_title", ""),
                l.get("poc_email", ""),
                l.get("poc_mobile", ""),
                l.get("poc_source", ""),
                "Yes" if l.get("poc_verified") else "",
                l.get("loan_score", 0),      # AI loan qualifier
                l.get("loan_reasoning", ""),
                l.get("company_type", ""),
                "Yes" if l.get("is_new") else "No",
                l.get("scored_priority", 0),
                l.get("scrape_date", ""),
            ]

        # Merge mode: WBPCB scrapes a rolling 15-day window. Without
        # merge, any consent granted >15 days ago vanishes from the sheet
        # on the next run — even if we previously alerted on it. With
        # merge: preserve historical rows by Application No.
        self._merge_write(
            sheet_name=sheet_name,
            headers=headers,
            leads=leads,
            id_field="application_no",
            row_builder=row,
            sort_date_field="Granted Date",
        )

    # ------------------------------------------------------------------
    # Parivesh
    # ------------------------------------------------------------------
    # Column order for the Parivesh Leads tab. Kept as an instance-level
    # constant so _update_parivesh_sheet and the merge-read path agree
    # on index positions.
    _PARIVESH_HEADERS = [
        "Proposal No", "Single Window No", "Project Name", "Company",
        "Promoter Name", "Applicant (raw)", "Proposal Type",
        "Clearance Type", "Category", "Sector", "Activity", "Proposal For",
        "Issuing Authority", "Status", "State", "District",
        "Submission Date", "Last Updated", "MoEFCC File No", "CAF Number",
        "Certificate URL", "Project URL", "Company Email",
        "Project Cost",            # ← Parivesh cost enrichment
        "Website", "SPOC Email", "SPOC Phone",   # ← outreach enrichment
        "POC Name", "POC Title", "POC Email", "POC Mobile",
        "POC Source", "POC Verified",  # ← named-POC enrichment columns
        "Loan Score", "Loan Reasoning", "Company Type",  # ← AI loan qualifier
        "New Lead", "Priority Score", "Scrape Date",
    ]

    def _update_parivesh_sheet(self, leads):
        sheet_name = "Parivesh Leads"
        headers = self._PARIVESH_HEADERS

        # Preserve existing sheet data when the scraper returns nothing.
        # Parivesh downloads ~168 MB from a flaky government API; a single
        # failed fetch shouldn't nuke the whole tab. If we genuinely did
        # scrape a run with zero results (rare), the Run Log and Daily
        # Summary tabs still record that — this tab stays intact so prior
        # leads remain visible.
        if not leads:
            logger.warning(
                "Parivesh: scraper returned 0 leads — skipping sheet overwrite "
                "to preserve existing data"
            )
            return

        def row(l):
            return [
                l.get("proposal_no", ""), l.get("single_window_no", ""),
                l.get("project_name", ""), l.get("company", ""),
                l.get("promoter_name", ""), l.get("applicant_name", ""),
                l.get("proposal_type", ""), l.get("clearance_type", ""),
                l.get("category", ""), l.get("sector", ""),
                l.get("activity", ""), l.get("proposal_for", ""),
                l.get("issuing_authority", ""), l.get("status", ""),
                l.get("state", ""), l.get("district", ""),
                l.get("submission_date", ""), l.get("last_updated", ""),
                l.get("moefcc_file_no", ""), l.get("caf_number", ""),
                l.get("certificate_url", ""), l.get("project_url", ""),
                l.get("company_email", ""),
                l.get("project_cost", ""),   # Parivesh cost enrichment
                l.get("website", ""),        # outreach enrichment
                l.get("spoc_email", ""),     # outreach enrichment
                l.get("spoc_phone", ""),     # outreach enrichment (Phase C)
                l.get("poc_name", ""),       # POC enrichment
                l.get("poc_title", ""),
                l.get("poc_email", ""),
                l.get("poc_mobile", ""),
                l.get("poc_source", ""),
                "Yes" if l.get("poc_verified") else "",
                l.get("loan_score", 0),      # AI loan qualifier
                l.get("loan_reasoning", ""),
                l.get("company_type", ""),
                "Yes" if l.get("is_new") else "No",
                l.get("scored_priority", 0), l.get("scrape_date", ""),
            ]

        # Merge mode (requested 2026-04-20): read existing sheet rows,
        # keep any whose Proposal No is NOT in this run's scrape, then
        # overlay the fresh scrape on top. Result: a local run that
        # returns fewer leads than are already visible in the sheet
        # CANNOT drop historical rows — they just stay unchanged while
        # the rows this run did fetch get updated in place.
        existing_rows = self._read_parivesh_existing_rows(sheet_name)
        scraped_by_id = {
            (l.get("proposal_no") or "").strip(): row(l)
            for l in leads
            if (l.get("proposal_no") or "").strip()
        }

        merged_rows = []
        scraped_ids_used = set()
        # 1. Keep existing rows that weren't touched by this scrape
        for old_row in existing_rows:
            prop_no = (old_row[0] if len(old_row) > 0 else "").strip()
            if not prop_no:
                continue  # skip divider / empty rows
            if prop_no in scraped_by_id:
                merged_rows.append(scraped_by_id[prop_no])
                scraped_ids_used.add(prop_no)
            else:
                # Pad / truncate to current column count in case schema
                # shifted between runs.
                padded = list(old_row) + [""] * max(
                    0, len(headers) - len(old_row)
                )
                merged_rows.append(padded[: len(headers)])
        # 2. Append fresh scraped rows we haven't already placed
        for prop_no, r in scraped_by_id.items():
            if prop_no not in scraped_ids_used:
                merged_rows.append(r)

        # 3. Sort all rows newest-first by Submission Date (col 16)
        submission_col = headers.index("Submission Date")
        merged_rows.sort(
            key=lambda r: _parse_date_any(
                r[submission_col] if len(r) > submission_col else ""
            ),
            reverse=True,
        )

        values = [headers] + merged_rows
        logger.info(
            f"Parivesh: writing {len(merged_rows)} leads to sheet "
            f"({len(scraped_by_id)} scraped this run, "
            f"{len(existing_rows) - len(scraped_ids_used)} preserved from prior runs)"
        )
        self._overwrite_sheet(sheet_name, values)

    def _filter_by_loan_score(self, leads):
        """Drop leads whose AI loan-score is below the configured
        threshold. Leads with score=0 (= not yet scored) bypass the
        filter so first-run / unscored leads still appear. Threshold
        of 0 disables filtering entirely."""
        threshold = int(
            (self.config.get("lead_scoring") or {}).get("loan_score_threshold", 0)
        )
        if threshold <= 0:
            return leads
        kept = []
        dropped = 0
        for l in leads:
            score = int(l.get("loan_score") or 0)
            # Keep all unscored leads (score=0) so a first run with
            # GROQ_API_KEY missing doesn't hide everything.
            if score == 0 or score >= threshold:
                kept.append(l)
            else:
                dropped += 1
        if dropped:
            logger.info(
                f"Loan filter: hid {dropped} leads with score below "
                f"{threshold}, kept {len(kept)}"
            )
        return kept

    def _read_parivesh_existing_rows(self, sheet_name):
        """Backward-compat wrapper around _read_existing_rows. New
        callers should use the generic helper directly."""
        return self._read_existing_rows(sheet_name)

    # ------------------------------------------------------------------
    # Generic merge-mode helpers — used by every per-source sheet so a
    # daily scrape that only sees the last 15 days doesn't drop older
    # leads we previously alerted on. (Without merge, the source goes
    # outside its scrape window -> next overwrite removes it.)
    # ------------------------------------------------------------------
    def _read_existing_rows(self, sheet_name):
        """Read existing rows from `sheet_name` so we can merge-update
        without dropping rows a partial scrape wouldn't have re-fetched.
        Returns list of row-lists (no header, no dividers).
        Empty list if the sheet doesn't exist yet."""
        try:
            result = self.service.spreadsheets().values().get(
                spreadsheetId=self.spreadsheet_id,
                range=f"'{sheet_name}'!A:ZZ",
            ).execute()
        except Exception as e:
            logger.info(
                f"Merge read: '{sheet_name}' not readable ({e}); "
                f"starting fresh"
            )
            return []
        rows = result.get("values", [])
        if not rows:
            return []
        out = []
        for r in rows[1:]:
            if not r:
                continue
            first_cell = (r[0] if r else "") or ""
            if first_cell.startswith("─") or first_cell.startswith("———"):
                continue
            out.append(r)
        return out

    def _merge_write(self, sheet_name, headers, leads, id_field,
                     row_builder, sort_date_field, header_id_col=None):
        """Merge-mode sheet write:
          - Read existing rows.
          - For each existing row whose ID is in this run's scrape,
            replace it with the freshly-built row.
          - Preserve existing rows whose ID was NOT re-fetched.
          - Append rows from this run that didn't exist before.
          - Sort all rows newest-first by `sort_date_field`.

        `id_field`         - lead dict key used as stable identity
                              (e.g. "application_no", "registration_no").
        `row_builder`      - fn(lead) -> list[cells] in column order.
        `sort_date_field`  - header name to sort by (e.g. "Granted Date").
        `header_id_col`    - if the ID column header name differs from
                              the title-cased id_field, pass it explicitly.
        """
        existing_rows = self._read_existing_rows(sheet_name)

        # Determine which column in existing rows holds the ID
        id_col_name = header_id_col or self._header_for_id_field(id_field, headers)
        try:
            id_col_idx = headers.index(id_col_name)
        except ValueError:
            id_col_idx = 0   # assume first column

        # Index this run's scrape by ID
        scraped_by_id = {}
        for lead in leads:
            lid = (lead.get(id_field) or "").strip()
            if not lid:
                continue
            scraped_by_id[lid] = row_builder(lead)

        merged_rows = []
        scraped_ids_used = set()
        # 1. Preserve / refresh existing rows
        for old_row in existing_rows:
            row_id = (old_row[id_col_idx] if id_col_idx < len(old_row) else "").strip()
            if not row_id:
                continue
            if row_id in scraped_by_id:
                merged_rows.append(scraped_by_id[row_id])
                scraped_ids_used.add(row_id)
            else:
                # Pad existing row to current column count
                padded = list(old_row) + [""] * max(0, len(headers) - len(old_row))
                merged_rows.append(padded[: len(headers)])
        # 2. Append rows from this run that weren't already in the sheet
        for lid, r in scraped_by_id.items():
            if lid not in scraped_ids_used:
                merged_rows.append(r)

        # 3. Sort newest-first by the date column
        try:
            date_col_idx = headers.index(sort_date_field)
            merged_rows.sort(
                key=lambda r: _parse_date_any(
                    r[date_col_idx] if len(r) > date_col_idx else ""
                ),
                reverse=True,
            )
        except (ValueError, Exception):
            pass

        values = [headers] + merged_rows
        logger.info(
            f"{sheet_name}: writing {len(merged_rows)} rows "
            f"({len(scraped_by_id)} scraped this run, "
            f"{len(existing_rows) - len(scraped_ids_used)} preserved from prior runs)"
        )
        self._overwrite_sheet(sheet_name, values)

    @staticmethod
    def _header_for_id_field(id_field, headers):
        """Map common lead-dict id_field names to their header column."""
        mapping = {
            "application_no":   "Application No",
            "registration_no":  "Registration No",
            "proposal_no":      "Proposal No",
            "id":               "ID",
            "url":              "Article URL",
        }
        if id_field in mapping and mapping[id_field] in headers:
            return mapping[id_field]
        # Fall back: title-case the field name
        return id_field.replace("_", " ").title()

    # ------------------------------------------------------------------
    # Startup India
    # ------------------------------------------------------------------
    def _update_startup_sheet(self, leads):
        sheet_name = "Startup Leads"
        headers = [
            "Startup Name", "Sector", "Industry", "Stage", "City", "State",
            "Recognised On", "Startup URL", "Company Email",
            "Website", "SPOC Email", "SPOC Phone",   # ← outreach enrichment
            "POC Name", "POC Title", "POC Email", "POC Mobile",
            "POC Source", "POC Verified",  # ← named-POC enrichment columns
            "Loan Score", "Loan Reasoning", "Company Type",  # ← AI loan qualifier
            "New Lead", "Priority Score", "Scrape Date",
        ]
        leads = self._filter_by_loan_score(leads)

        # Same preserve-sheet-on-empty guard as the other tabs. Startup
        # India's CloudFront WAF can block the scraper from home IPs;
        # an empty scrape must NOT wipe prior data.
        if not leads:
            logger.warning(
                "Startup India: scraper returned 0 leads — skipping sheet "
                "overwrite to preserve existing data"
            )
            return

        # Sort newest-first by recognition date if parseable.
        leads = sorted(
            leads,
            key=lambda x: _parse_date_any(x.get("recognised_on", "")),
            reverse=True,
        )

        def row(l):
            return [
                l.get("company_name", "") or l.get("company", ""),
                l.get("sector", ""),
                l.get("industry", ""),
                l.get("stage", ""),
                l.get("city", ""),
                l.get("state", ""),
                l.get("recognised_on", ""),
                l.get("startup_url", "") or l.get("project_url", ""),
                l.get("promoter_email", ""),
                l.get("website", ""),        # outreach enrichment
                l.get("spoc_email", ""),     # outreach enrichment
                l.get("spoc_phone", ""),     # outreach enrichment (Phase C)
                l.get("poc_name", ""),       # POC enrichment
                l.get("poc_title", ""),
                l.get("poc_email", ""),
                l.get("poc_mobile", ""),
                l.get("poc_source", ""),
                "Yes" if l.get("poc_verified") else "",
                l.get("loan_score", 0),      # AI loan qualifier
                l.get("loan_reasoning", ""),
                l.get("company_type", ""),
                "Yes" if l.get("is_new") else "No",
                l.get("scored_priority", 0),
                l.get("scrape_date", ""),
            ]

        values = _build_partitioned_rows(
            headers=headers,
            leads=leads,
            date_key="recognised_on",
            row_builder=row,
            col_count=len(headers),
        )
        logger.info(f"Startup India: writing {len(leads)} leads to sheet")
        self._overwrite_sheet(sheet_name, values)

    # ------------------------------------------------------------------
    # News Leads (AI-classified business news from RSS feeds)
    # ------------------------------------------------------------------
    def _update_news_sheet(self, articles):
        sheet_name = "News Leads"
        headers = [
            "Date", "Source", "Category", "Company", "Amount", "Sector",
            "Headline", "AI Summary", "Why Relevant", "Confidence",
            "Article URL", "Scrape Date",
        ]

        # Same preserve-on-empty guard as other tabs: if the news scraper
        # returned nothing (all RSS feeds down, or GROQ_API_KEY unset and
        # we want to skip writing blank rows), keep the existing tab.
        if not articles:
            logger.warning(
                "News: scraper returned 0 articles — skipping sheet overwrite "
                "to preserve existing data"
            )
            return

        # Show only relevant articles in the sheet (LEAD / REGULATORY /
        # OPPORTUNITY). NOT_RELEVANT ones are hidden from the sheet but
        # still stored in dedup DB so they're not re-classified. This
        # keeps the tab scannable.
        visible = [
            a for a in articles
            if a.get("category") and a["category"] != "NOT_RELEVANT"
        ]
        if not visible:
            logger.warning(
                "News: all articles classified NOT_RELEVANT — skipping "
                "sheet overwrite to preserve prior data"
            )
            return

        # Newest first by published date
        visible.sort(
            key=lambda x: _parse_date_any(x.get("published", "")),
            reverse=True,
        )

        # Order categories: LEAD > OPPORTUNITY > REGULATORY within same date
        cat_rank = {"LEAD": 0, "OPPORTUNITY": 1, "REGULATORY": 2}
        visible.sort(
            key=lambda x: cat_rank.get(x.get("category", ""), 99)
        )

        def row(a):
            return [
                (a.get("published") or "").split(" ")[0],
                a.get("source_name", ""),
                a.get("category", ""),
                a.get("company", ""),
                a.get("amount", ""),
                a.get("sector", ""),
                a.get("headline", ""),
                a.get("one_line_summary", ""),
                a.get("why_relevant", ""),
                round(float(a.get("confidence") or 0), 2),
                a.get("url", ""),
                a.get("scrape_date", ""),
            ]

        # Merge mode: News articles only stay in the RSS feeds for a
        # few days. Without merge, every relevant article we previously
        # categorised + alerted on would disappear within a week.
        # Using Article URL as the stable ID (each article's URL is unique).
        self._merge_write(
            sheet_name=sheet_name,
            headers=headers,
            leads=visible,
            id_field="url",
            row_builder=row,
            sort_date_field="Date",
            header_id_col="Article URL",
        )

    # ------------------------------------------------------------------
    # CPCB (Central Pollution Control Board — letters issued to industries)
    # ------------------------------------------------------------------
    def _update_cpcb_sheet(self, leads):
        sheet_name = "CPCB Leads"
        headers = [
            "Company", "Raw Letter-To", "State", "Letter Date",
            "Source Page",   # ← main CPCB letter-issued page (clickable landing)
            "Letter PDF",    # ← deep link to the specific enforcement-letter PDF
            "Website", "SPOC Email", "SPOC Phone",   # ← outreach enrichment
            "POC Name", "POC Title", "POC Email", "POC Mobile",
            "POC Source", "POC Verified",  # ← POC enrichment
            "Loan Score", "Loan Reasoning", "Company Type",  # ← AI loan qualifier
            "New Lead", "Priority Score", "Scrape Date",
        ]

        # Same preserve-on-empty guard as the other tabs: if the scraper
        # returned nothing (CPCB page down / format change), keep what
        # was there from prior runs.
        if not leads:
            logger.warning(
                "CPCB: scraper returned 0 leads — skipping sheet overwrite "
                "to preserve existing data"
            )
            return

        leads = self._filter_by_loan_score(leads)

        # Newest letter first
        leads = sorted(
            leads,
            key=lambda x: _parse_date_any(x.get("letter_date", "")),
            reverse=True,
        )

        def row(l):
            return [
                l.get("company", ""),
                l.get("raw_letter_to", ""),
                l.get("state", ""),
                l.get("letter_date", ""),
                # Primary link = official CPCB page; PDF kept alongside.
                l.get("source_page", "") or "https://cpcb.nic.in/letter-issued/",
                l.get("letter_pdf", "") or l.get("letter_url", ""),
                l.get("website", ""),
                l.get("spoc_email", ""),
                l.get("spoc_phone", ""),
                l.get("poc_name", ""),
                l.get("poc_title", ""),
                l.get("poc_email", ""),
                l.get("poc_mobile", ""),
                l.get("poc_source", ""),
                "Yes" if l.get("poc_verified") else "",
                l.get("loan_score", 0),
                l.get("loan_reasoning", ""),
                l.get("company_type", ""),
                "Yes" if l.get("is_new") else "No",
                l.get("scored_priority", 0),
                l.get("scrape_date", ""),
            ]

        # Merge mode: CPCB rarely adds new entries, but we still want
        # to preserve historical rows if a future run drops anything.
        # Each row's stable ID is its lead "id" (e.g. cpcb_Letter-39-1).
        # The Company column holds the cleaned name, not the id, so we
        # need to compare against a hidden ID column or by company name.
        # Using company as the merge key here since that's what's
        # visible in column A.
        self._merge_write(
            sheet_name=sheet_name,
            headers=headers,
            leads=leads,
            id_field="company",
            row_builder=row,
            sort_date_field="Letter Date",
            header_id_col="Company",
        )

    # ------------------------------------------------------------------
    # WBPCB Public Hearings — SEPARATE tab from Industry Leads.
    # Reads the two wbpcb.gov.in public-hearing pages (upcoming +
    # conducted). Only company + hearing date + project, as requested.
    # ------------------------------------------------------------------
    def _update_wbpcb_hearing_sheet(self, leads):
        sheet_name = "Public Hearing Leads"
        headers = [
            "Hearing Type", "Company", "Project", "Hearing Date",
            "Location", "Source URL", "Scrape Date",
        ]

        # Preserve-on-empty guard: if both pages fail to fetch, keep what
        # was there from prior runs.
        if not leads:
            logger.warning(
                "WBPCB Hearing: scraper returned 0 leads — skipping sheet "
                "overwrite to preserve existing data"
            )
            return

        def row(l):
            return [
                l.get("hearing_type", ""),
                l.get("company", ""),
                l.get("project", ""),
                l.get("hearing_date", ""),
                l.get("location", ""),
                l.get("source_url", ""),
                l.get("scrape_date", ""),
            ]

        # Merge mode keyed on the lead's stable "id" (project+date). We
        # surface it through a hidden match on the Project column, which
        # is unique per hearing (each sand-mine code is distinct). Upcoming
        # hearings (future dates) sort to the top; conducted ones below.
        self._merge_write(
            sheet_name=sheet_name,
            headers=headers,
            leads=leads,
            id_field="project",
            row_builder=row,
            sort_date_field="Hearing Date",
            header_id_col="Project",
        )

    # Note: the previous "Outreach Queue" tab is deprecated. Email
    # enrichment is now baked into each per-source tab via the new
    # "Website" and "SPOC Email" columns. If you have a legacy
    # "Outreach Queue" tab from an earlier run, it will simply stop
    # being updated — safe to delete it manually.

    # ------------------------------------------------------------------
    # Daily Summary — APPEND (one row per run)
    # ------------------------------------------------------------------
    def _update_summary_sheet(self, rera_leads, wbpcb_leads, parivesh_leads):
        sheet_name = "Daily Summary"
        headers = [
            "Date", "Time", "RERA Total", "RERA New", "WBPCB Total",
            "WBPCB New", "Parivesh Total", "Parivesh New", "Total Leads",
            "New Leads",
        ]

        now = datetime.now()
        rera_new = sum(1 for l in rera_leads if l.get("is_new"))
        wbpcb_new = sum(1 for l in wbpcb_leads if l.get("is_new"))
        parivesh_new = sum(1 for l in parivesh_leads if l.get("is_new"))

        new_row = [
            now.strftime("%Y-%m-%d"), now.strftime("%H:%M:%S"),
            len(rera_leads), rera_new,
            len(wbpcb_leads), wbpcb_new,
            len(parivesh_leads), parivesh_new,
            len(rera_leads) + len(wbpcb_leads) + len(parivesh_leads),
            rera_new + wbpcb_new + parivesh_new,
        ]
        self._ensure_header_and_append(sheet_name, headers, new_row)

    # ------------------------------------------------------------------
    # Run Log — notification feed (newest at top)
    # ------------------------------------------------------------------
    def _append_run_log(self, rera_leads, wbpcb_leads, parivesh_leads):
        sheet_name = "Run Log"
        headers = ["Timestamp", "Status", "Notification", "Details"]

        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        rera_new     = sum(1 for l in rera_leads     if l.get("is_new"))
        parivesh_new = sum(1 for l in parivesh_leads if l.get("is_new"))
        wbpcb_new    = sum(1 for l in wbpcb_leads    if l.get("is_new"))
        total_new    = rera_new + wbpcb_new + parivesh_new

        if total_new > 0:
            status = "NEW LEADS"
            notif  = f"{total_new} new lead(s) found"
        else:
            status = "OK"
            notif  = "No new leads this run"

        details = (
            f"RERA: {len(rera_leads)} total / {rera_new} new | "
            f"Parivesh: {len(parivesh_leads)} total / {parivesh_new} new | "
            f"WBPCB: {len(wbpcb_leads)} total / {wbpcb_new} new"
        )

        self._prepend_row(sheet_name, headers, [now, status, notif, details])

    # ------------------------------------------------------------------
    # Sheet-level helpers
    # ------------------------------------------------------------------
    def _overwrite_sheet(self, sheet_name, values):
        """Clear then write — used for data-heavy tabs (RERA / Parivesh / WBPCB)."""
        self._ensure_sheet_exists(sheet_name)
        try:
            self.service.spreadsheets().values().clear(
                spreadsheetId=self.spreadsheet_id,
                range=f"{sheet_name}!A1:ZZ",
            ).execute()
        except Exception as e:
            logger.debug(f"Clear before write failed on {sheet_name}: {e}")

        try:
            self.service.spreadsheets().values().update(
                spreadsheetId=self.spreadsheet_id,
                range=f"{sheet_name}!A1",
                valueInputOption="RAW",
                body={"values": values},
            ).execute()
            logger.info(f"Updated {sheet_name}: {len(values)} rows")
        except Exception as e:
            logger.error(f"Failed to update {sheet_name}: {e}")

    def _ensure_header_and_append(self, sheet_name, headers, row):
        """Append a row; write header first if the tab is empty."""
        self._ensure_sheet_exists(sheet_name)
        existing = self._read_sheet(sheet_name)
        if not existing:
            self.service.spreadsheets().values().update(
                spreadsheetId=self.spreadsheet_id,
                range=f"{sheet_name}!A1",
                valueInputOption="RAW",
                body={"values": [headers, row]},
            ).execute()
        else:
            self.service.spreadsheets().values().append(
                spreadsheetId=self.spreadsheet_id,
                range=f"{sheet_name}!A1",
                valueInputOption="RAW",
                insertDataOption="INSERT_ROWS",
                body={"values": [row]},
            ).execute()
        logger.info(f"Appended 1 row to {sheet_name}")

    def _prepend_row(self, sheet_name, headers, row):
        """Insert a row right under the header (newest at top)."""
        self._ensure_sheet_exists(sheet_name)
        existing = self._read_sheet(sheet_name)

        if not existing:
            new_values = [headers, row]
        else:
            # existing[0] is current header; keep it, insert row at index 1
            hdr = existing[0] if existing else headers
            rest = existing[1:] if len(existing) > 1 else []
            new_values = [hdr, row] + rest

        self.service.spreadsheets().values().clear(
            spreadsheetId=self.spreadsheet_id,
            range=f"{sheet_name}!A1:ZZ",
        ).execute()
        self.service.spreadsheets().values().update(
            spreadsheetId=self.spreadsheet_id,
            range=f"{sheet_name}!A1",
            valueInputOption="RAW",
            body={"values": new_values},
        ).execute()
        logger.info(f"Prepended 1 row to {sheet_name}")

    def _read_sheet(self, sheet_name):
        try:
            result = (
                self.service.spreadsheets()
                .values()
                .get(spreadsheetId=self.spreadsheet_id,
                     range=f"{sheet_name}!A:ZZ")
                .execute()
            )
            return result.get("values", [])
        except Exception as e:
            logger.debug(f"Read {sheet_name} failed: {e}")
            return []

    def _ensure_sheet_exists(self, sheet_name):
        """Create the tab if it doesn't exist yet."""
        try:
            meta = self.service.spreadsheets().get(
                spreadsheetId=self.spreadsheet_id
            ).execute()
            titles = {
                s["properties"]["title"]
                for s in meta.get("sheets", [])
            }
            if sheet_name in titles:
                return
            self.service.spreadsheets().batchUpdate(
                spreadsheetId=self.spreadsheet_id,
                body={"requests": [{"addSheet": {
                    "properties": {"title": sheet_name}
                }}]},
            ).execute()
            logger.info(f"Created sheet tab: {sheet_name}")
        except Exception as e:
            logger.debug(f"Could not ensure sheet {sheet_name}: {e}")

    # ------------------------------------------------------------------
    # Clear
    # ------------------------------------------------------------------
    def clear_all_sheets(self):
        for sheet_name in (
            "RERA Leads", "Industry Leads", "Parivesh Leads",
            "Daily Summary", "Run Log",
        ):
            self._clear_sheet(sheet_name)
        logger.info("All sheets cleared")

    def _clear_sheet(self, sheet_name):
        try:
            self.service.spreadsheets().values().clear(
                spreadsheetId=self.spreadsheet_id,
                range=f"{sheet_name}!A1:ZZ",
            ).execute()
            logger.info(f"Cleared {sheet_name}")
        except Exception as e:
            logger.warning(f"Could not clear {sheet_name}: {e}")


# ----------------------------------------------------------------------
# Module-level helpers
# ----------------------------------------------------------------------
def _parse_date_any(s):
    """
    Best-effort parse of a date string into a `date` for sorting.
    Handles YYYY-MM-DD, DD-MM-YYYY, DD/MM/YYYY. Unparseable -> date.min
    so those rows sink to the bottom in descending sorts.
    """
    if not s:
        return date.min
    s = s.strip().split(" ")[0]
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except Exception:
            continue
    return date.min


def _build_partitioned_rows(headers, leads, date_key, row_builder, col_count):
    """
    Build a sheet-values matrix with a visual date-partition row inserted
    each time the date in `date_key` changes.

        ─── 2026-04-14 ───
        <row> <row> <row>
        ─── 2026-04-13 ───
        <row> <row>
        ...

    Leads with no parseable date are grouped under "Undated".
    """
    values = [headers]
    last_partition = object()

    for l in leads:
        raw = (l.get(date_key) or "").strip().split(" ")[0]
        dt = _parse_date_any(raw)
        partition_label = (
            dt.strftime("%Y-%m-%d") if dt != date.min else "Undated"
        )
        if partition_label != last_partition:
            divider = [f"{_PARTITION_PREFIX}{partition_label}{_PARTITION_SUFFIX}"]
            divider += [""] * (col_count - 1)
            values.append(divider)
            last_partition = partition_label

        values.append(row_builder(l))

    return values
