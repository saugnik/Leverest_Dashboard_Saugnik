"""
Parivesh Scraper - Scrapes environmental-clearance proposals from the
MoEFCC Parivesh portal using the public `trackYourProposal` APIs
(the ones that back the https://parivesh.nic.in/newupgrade/#/trackYourProposal page).

Data sources (public, no auth):
  1. GET /parivesh_api/trackYourProposal/advanceSearchData
     - Returns the full all-India proposal database (~155k rows).
     - We filter client-side for state == "WEST BENGAL".
     - Gives us: proposalNo, projectName, nameOfUserAgency (company),
       proposalStatus, dateOfSubmission, category, sector, certificateUrl,
       singleWindowNumber, cafnumber, other_property (activity/sector JSON).

  2. GET /parivesh_api/trackYourProposal/dataOfProposalNo?proposalNo=X
     - Optional per-proposal enrichment (same schema, sometimes fresher).
     - Used only if advanceSearchData missed a field for a row.

KEY FIX (vs. the old scraper):
  - Old code hit `newupgrade/api/masterDetails/getAllProposals` which now
    returns 401 Unauthorized. That forced a fall-back to a Selenium scrape
    of environmentclearance.nic.in, whose results table only reliably
    exposes the project name — hence the user's "only project name, no
    company name" problem.
  - New code uses the correct public endpoint and maps
    `nameOfUserAgency` -> lead["company"], so the company/proponent name
    is always present.
"""

import requests
from bs4 import BeautifulSoup
import logging
import time
import json
import os
import re
from datetime import datetime

# Tokens that mark a name as a company / legal entity rather than an
# individual. Matched as whole words, case-insensitive.
_COMPANY_TOKENS = (
    r"LIMITED", r"LTD", r"LTD\.", r"PVT", r"PRIVATE", r"PUBLIC",
    r"CORPORATION", r"CORP", r"CORPN", r"COMPANY", r"CO\.",
    r"LLP", r"LLC", r"INC", r"INCORPORATED",
    r"INDUSTRIES", r"INDUSTRY", r"ENTERPRISES", r"ENTERPRISE",
    r"GROUP", r"HOLDINGS", r"TRUST", r"SOCIETY", r"FOUNDATION",
    r"PROJECTS", r"PROJECT", r"INFRA", r"INFRASTRUCTURE",
    r"POWER", r"CEMENT", r"STEELS?", r"ALLOYS?", r"MINERALS?",
    r"CHEMICALS?", r"PAPER", r"TEXTILES?", r"ENGINEERING",
    r"MANUFACTURING", r"MFG", r"TRADING", r"DEVELOPMENT",
    r"AGENCIES", r"AGENCY", r"AUTHORITY", r"BOARD", r"COUNCIL",
    r"DEPARTMENT", r"DEPTT?", r"MINISTRY", r"NIGAM", r"UDYOG",
    r"& SONS", r"AND SONS", r"BROTHERS", r"ASSOCIATES",
    r"NAGAR PARISHAD", r"MUNICIPALITY", r"MUNICIPAL",
    r"PANCHAYAT", r"ZILLA", r"DISTRICT MAGISTRATE",
)
_COMPANY_RE = re.compile(
    r"\b(" + "|".join(_COMPANY_TOKENS) + r")\b", re.IGNORECASE
)


def _looks_like_company(name):
    """True if `name` appears to be a legal entity (company/trust/govt body)
    rather than an individual human name."""
    if not name:
        return False
    return bool(_COMPANY_RE.search(name))

logger = logging.getLogger(__name__)


class PariveshScraper:
    BASE_API = "https://parivesh.nic.in/parivesh_api"
    ADV_SEARCH = f"{BASE_API}/trackYourProposal/advanceSearchData"
    BY_PROP_NO = f"{BASE_API}/trackYourProposal/dataOfProposalNo"
    CACHE_FILE = "data/parivesh_bulk_cache.json"
    CACHE_TTL_HOURS = 20  # refresh bulk data at most once per ~day

    def __init__(self, config, last_scrape_date=None):
        self.config = config
        self.last_scrape_date = last_scrape_date
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) "
                          "Chrome/122.0 Safari/537.36",
            "Accept": "application/json, text/plain, */*",
            "Referer": "https://parivesh.nic.in/newupgrade/",
            "Origin": "https://parivesh.nic.in",
        })
        self.timeout = self.config.get("page_load_timeout", 60)

    # This scraper doesn't use Selenium but run_daily.py may still call close()
    def close(self):
        try:
            self.session.close()
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Main entry
    # ------------------------------------------------------------------
    def scrape(self):
        leads = []

        items = self._get_bulk_data()
        if not items:
            logger.warning("Parivesh: bulk advanceSearchData returned nothing")
            return leads

        wb_items = [
            x for x in items
            if isinstance(x, dict)
            and (x.get("state") or "").strip().upper() == "WEST BENGAL"
        ]
        logger.info(f"Parivesh: {len(wb_items)} West Bengal proposals in bulk data")

        for item in wb_items:
            lead = self._item_to_lead(item)
            if lead:
                # Apply date filter if configured
                if self._before_last_scrape(lead.get("submission_date")):
                    continue
                leads.append(lead)

        logger.info(f"Parivesh: {len(leads)} leads after date filter")
        return leads

    # ------------------------------------------------------------------
    # Bulk listing
    # ------------------------------------------------------------------
    def _get_bulk_data(self):
        """
        Fetch /trackYourProposal/advanceSearchData with a local file cache
        so repeated runs in the same day don't re-download ~168 MB.
        """
        cache_path = self.CACHE_FILE
        cache_dir = os.path.dirname(cache_path)
        if cache_dir and not os.path.exists(cache_dir):
            os.makedirs(cache_dir, exist_ok=True)

        if os.path.exists(cache_path):
            age_hrs = (time.time() - os.path.getmtime(cache_path)) / 3600.0
            if age_hrs < self.CACHE_TTL_HOURS:
                logger.info(
                    f"Parivesh: using cached bulk data "
                    f"(age {age_hrs:.1f}h, TTL {self.CACHE_TTL_HOURS}h)"
                )
                try:
                    with open(cache_path, "r", encoding="utf-8") as f:
                        return json.load(f).get("data", [])
                except Exception as e:
                    logger.warning(f"Parivesh: cache unreadable ({e}), refetching")

        logger.info(f"Parivesh: fetching bulk data from {self.ADV_SEARCH}")
        # advanceSearchData returns ~168 MB of JSON (all proposals across
        # India). The config's page_load_timeout (30-60s) is for Selenium
        # page loads, not a 168 MB streamed download — on slower runners
        # it times out and we silently get 0 leads. Use a dedicated
        # (connect, read) timeout: 30s to connect, 10 min to finish
        # reading the body.
        try:
            resp = self.session.get(
                self.ADV_SEARCH,
                timeout=(30, 600),
            )
            if resp.status_code != 200:
                logger.error(f"Parivesh: advanceSearchData HTTP {resp.status_code}")
                return []
            payload = resp.json()
        except Exception as e:
            logger.error(f"Parivesh: advanceSearchData failed: {e}")
            return []

        try:
            with open(cache_path, "w", encoding="utf-8") as f:
                json.dump(payload, f)
        except Exception as e:
            logger.warning(f"Parivesh: couldn't write cache ({e})")

        return payload.get("data", []) or []

    # ------------------------------------------------------------------
    # Field mapping
    # ------------------------------------------------------------------
    def _item_to_lead(self, item):
        """
        Map a Parivesh advanceSearchData row to our standard lead dict.

        Key mapping:
          nameOfUserAgency  -> company / proponent_name  (THE FIX)
          projectName       -> project_name
          proposalNo        -> proposal_no
          proposalStatus    -> status
          sector            -> sector
          category          -> category
          dateOfSubmission  -> submission_date
          certificate_url   -> certificate_url
          other_property    -> parsed into activity / proposal_for / sector_code
        """
        project_name = (item.get("projectName") or "").strip()
        agency       = (item.get("nameOfUserAgency") or "").strip()  # <-- KEY FIELD
        proposal_no  = (item.get("proposalNo") or "").strip()

        if not project_name and not agency:
            return None

        # Parivesh public API exposes only ONE name — the applicant.
        # Route it into the right column based on whether it looks like a
        # legal entity (LTD/CORP/etc.) or an individual's name.
        # (The distinct promoter-of-company linkage lives in the CAF form,
        #  which is behind login auth.)
        if _looks_like_company(agency):
            company = agency
            promoter_name = ""
        else:
            company = ""
            promoter_name = agency

        # Parse the JSON-encoded other_property list
        activity, proposal_for, sector_code = "", "", ""
        raw_other = item.get("other_property") or ""
        if isinstance(raw_other, str) and raw_other.strip().startswith("["):
            try:
                parsed = json.loads(raw_other)
                for entry in parsed:
                    label = (entry.get("label") or "").lower()
                    value = entry.get("value") or ""
                    if "activity" in label:
                        activity = value
                    elif "proposal for" in label:
                        proposal_for = value
                    elif "sector" in label and not sector_code:
                        sector_code = value
            except Exception:
                pass

        # Prefer the rich `sector` column over the 3-letter code
        sector_name = (item.get("sector") or sector_code or "").strip()

        # Certificate URL: advanceSearchData returns either certificate_url
        # or certificateUrl depending on proposal type
        cert_url = (item.get("certificate_url")
                    or item.get("certificateUrl") or "")

        submission = (item.get("dateOfSubmission") or "").strip()
        # Normalise to YYYY-MM-DD for downstream consistency
        norm_date = submission.split(" ")[0] if submission else ""

        frontend_url = ""
        pid = item.get("proposal_id") or item.get("id")
        if pid:
            frontend_url = (
                "https://parivesh.nic.in/newupgrade/#/trackYourProposal"
                f"/proposal-details/?proposalId={proposal_no}&proposal={pid}"
            )

        return {
            "id":                proposal_no or str(pid or project_name[:30]),
            "proposal_no":       proposal_no,
            "single_window_no":  item.get("singleWindowNumber") or "",
            "caf_number":        item.get("cafnumber") or "",
            "project_name":      project_name,
            "company":           company,              # filled only if entity-like
            "promoter_name":     promoter_name,        # filled only if person-like
            "applicant_name":    agency,               # always the raw value
            "proposal_type":     item.get("proposalType") or "",
            "clearance_type":    item.get("clearanceType") or "",
            "category":          item.get("category") or "",
            "sector":            sector_name,
            "activity":          activity,
            "proposal_for":      proposal_for,
            "state":             item.get("state") or "West Bengal",
            "district":          "West Bengal",        # bulk API lacks district
            "status":            item.get("proposalStatus") or "",
            "issuing_authority": item.get("issuing_authority") or "",
            "moefcc_file_no":    item.get("moefccFileNumber") or "",
            "submission_date":   norm_date,
            "last_updated":      (item.get("app_updated_on") or "").split(" ")[0],
            "certificate_url":   cert_url,
            "project_url":       frontend_url,
            "company_email":     "",  # not exposed by public API
            "promoter_email":    "",
            "promoter_mobile":   "",
            "source":            "parivesh",
            "scrape_date":       datetime.now().strftime("%Y-%m-%d"),
            "is_new":            False,
            "scored_priority":   0,
        }

    # ------------------------------------------------------------------
    # Optional detail enrichment (RERA-style)
    # ------------------------------------------------------------------
    def enrich_with_details(self, leads):
        """
        For each lead, hit trackYourProposal/dataOfProposalNo to refresh any
        empty fields. Keeps the RERA-style "fetch the detail page" UX.
        """
        if not leads:
            return leads

        for i, lead in enumerate(leads):
            pn = lead.get("proposal_no")
            if not pn:
                continue
            try:
                resp = self.session.get(
                    self.BY_PROP_NO, params={"proposalNo": pn}, timeout=20
                )
                if resp.status_code != 200:
                    continue
                data = (resp.json() or {}).get("data") or []
                if not data:
                    continue
                d = data[0] if isinstance(data, list) else data

                # Only fill blanks — don't overwrite values from bulk
                if not lead.get("applicant_name"):
                    raw = d.get("nameOfUserAgency") or ""
                    lead["applicant_name"] = raw
                    if _looks_like_company(raw):
                        lead["company"] = raw
                    else:
                        lead["promoter_name"] = raw
                if not lead.get("status"):
                    lead["status"] = d.get("proposalStatus") or ""
                if not lead.get("category"):
                    lead["category"] = d.get("category") or ""
                if not lead.get("certificate_url"):
                    lead["certificate_url"] = (
                        d.get("certificateUrl") or d.get("certificate_url") or ""
                    )
                if not lead.get("single_window_no"):
                    lead["single_window_no"] = d.get("singleWindowNumber") or ""

                if (i + 1) % 25 == 0:
                    logger.info(f"  Parivesh enriched {i + 1}/{len(leads)}")
                time.sleep(0.2)
            except Exception as e:
                logger.debug(f"  dataOfProposalNo failed for {pn}: {e}")
                continue

        logger.info(f"  Parivesh: enriched {len(leads)} leads")
        return leads

    # ------------------------------------------------------------------
    # Cost enrichment — Selenium-based because the V3 report pages are
    # Angular SPAs and the underlying /api/report endpoints return 401
    # without the SPA's JWT (which we can't easily mint ourselves).
    # ------------------------------------------------------------------
    # Maps a proposal's proposalType → the URL fragment segment used by
    # the V3 "report" route (`/newupgrade/#/report/<seg>`). Default to
    # 'ec' (Environmental Clearance), which is the most common.
    _REPORT_TYPE_MAP = {
        "EC":  "ec",
        "FC":  "fc",
        "CRZ": "crz",
        "WL":  "wl",
    }

    def enrich_with_cost(self, leads, cap=50):
        """Visit each lead's report page via Selenium, extract 'Total
        Cost of the Project' from the rendered DOM, store it on
        lead["project_cost"].

        Only processes leads that are missing project_cost. Capped at
        `cap` per run (~12 sec/lead = ~10 min at cap=50).

        Safe to call from runs that might get CloudFront-blocked: any
        page that doesn't render the expected section is skipped with
        a debug log, no crash, no data loss.
        """
        if not leads:
            return leads

        candidates = [l for l in leads if not l.get("project_cost")]
        candidates.sort(
            key=lambda l: (
                0 if l.get("is_new") else 1,
                -int(l.get("scored_priority") or 0),
            )
        )
        to_process = candidates[:cap]
        if not to_process:
            logger.info("Parivesh cost: all leads already have project_cost")
            return leads

        logger.info(
            f"Parivesh cost: {len(candidates)} need enrichment | "
            f"processing {len(to_process)} this run (cap={cap})"
        )

        # Lazy imports — only needed here. Keeps import cost off the
        # main-path Parivesh scrape for users who disable cost-enrich.
        from selenium import webdriver
        from selenium.webdriver.chrome.options import Options
        from selenium.webdriver.support.ui import WebDriverWait
        from selenium.common.exceptions import TimeoutException, WebDriverException

        opts = Options()
        if self.config.get("headless", True):
            opts.add_argument("--headless")
        opts.add_argument("--no-sandbox")
        opts.add_argument("--disable-dev-shm-usage")
        opts.add_argument("--disable-gpu")
        opts.add_argument("--window-size=1920,1080")
        opts.add_argument("--disable-blink-features=AutomationControlled")
        opts.add_argument(
            "--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0 Safari/537.36"
        )

        try:
            driver = webdriver.Chrome(options=opts)
        except Exception as e:
            logger.error(f"Parivesh cost: Chrome init failed: {e}")
            return leads
        driver.set_page_load_timeout(60)

        enriched = 0
        try:
            for i, lead in enumerate(to_process):
                try:
                    cost = self._extract_cost_for_lead(driver, lead)
                    if cost:
                        lead["project_cost"] = cost
                        enriched += 1
                except WebDriverException as e:
                    # Chrome session died — recreate and continue
                    logger.warning(
                        f"Parivesh cost: driver error on lead "
                        f"{lead.get('proposal_no')}, recycling: {e}"
                    )
                    try:
                        driver.quit()
                    except Exception:
                        pass
                    try:
                        driver = webdriver.Chrome(options=opts)
                        driver.set_page_load_timeout(60)
                    except Exception as e2:
                        logger.error(f"Parivesh cost: driver recreate failed: {e2}")
                        break
                except Exception as e:
                    logger.debug(
                        f"Parivesh cost: extract failed for "
                        f"{lead.get('proposal_no')}: {e}"
                    )
                if (i + 1) % 10 == 0:
                    logger.info(
                        f"Parivesh cost: {i + 1}/{len(to_process)} visited | "
                        f"{enriched} extracted so far"
                    )
                time.sleep(1.0)  # polite pacing — Parivesh is govt infra
        finally:
            try:
                driver.quit()
            except Exception:
                pass

        logger.info(
            f"Parivesh cost: enrichment complete — {enriched}/{len(to_process)} "
            f"leads got a project_cost value"
        )
        return leads

    def _extract_cost_for_lead(self, driver, lead):
        """Try each candidate ID field on the lead to construct a report
        URL, loading each until one renders the cost section. Returns
        the cost string (e.g. '700000 Lakhs') or empty string."""
        proposal_type = (lead.get("proposal_type") or "EC").upper()
        seg = self._REPORT_TYPE_MAP.get(proposal_type, "ec")

        # The V3 report URL's `proposalId` doesn't consistently map to
        # any single bulk-data field across proposals. Try the most
        # likely candidates in order; first one that produces the
        # rendered cost section wins.
        id_candidates = [
            lead.get("proposal_id"),
            lead.get("form_id"),
            lead.get("id"),
            lead.get("project_id"),
            lead.get("application_id"),
        ]
        id_candidates = [str(c) for c in id_candidates if c]
        # Dedup while preserving order
        seen = set()
        id_candidates = [
            c for c in id_candidates if not (c in seen or seen.add(c))
        ]

        for pid in id_candidates:
            url = (
                f"https://parivesh.nic.in/newupgrade/#/report/{seg}"
                f"?proposalId={pid}&legacyApplicationId=0"
            )
            try:
                # Force a hard reload — Angular hash routing doesn't
                # re-fetch when only the URL fragment changes, so a
                # second call to driver.get() with a new proposalId
                # would silently keep showing the previous proposal's
                # data. Navigating to about:blank first guarantees the
                # SPA re-bootstraps from scratch on the new URL.
                driver.get("about:blank")
                driver.get(url)
            except Exception:
                continue

            # The Angular template has the "Total Cost of the Project"
            # LABEL baked in as static markup — it appears immediately,
            # before any data loads. So WebDriverWait(label_text in page)
            # returns in milliseconds while the cost cell is still
            # empty, which empirically gave 0/8 extractions on GHA.
            #
            # Most reliable fix: just sleep long enough for the SPA's
            # data fetch to complete (~15s observed on real probes).
            # No fancy wait conditions, no early-return false positives.
            time.sleep(15)

            html = driver.page_source
            if "ERROR: The request could not be satisfied" in html:
                logger.warning(
                    "Parivesh cost: CloudFront blocked this IP — aborting "
                    "further cost-enrichment this run"
                )
                return ""
            if "No records found" in html and "Total Cost" not in html:
                continue

            cost_val = self._scrape_cost_from_html(html)
            if cost_val:
                return cost_val

        return ""

    @staticmethod
    def _scrape_cost_from_html(html):
        """Extract the numeric "Total Cost of the Project" value from
        the rendered report HTML. Returns a formatted string like
        '700000 Lakhs' or empty string if not found / "N/A".

        Verified DOM structure from a live report page (2026-05-02):
            <span>Total Cost of the Project at current price level</span>
            </td><td class="col-form-label"> 700000 </td>
        Some proposals show literal "N/A" instead — many applicants
        don't disclose cost. We treat N/A / empty as missing.
        """
        # Pattern A: cost is in the next <td> after the label's </span>.
        # This is the layout actually rendered by the V3 report SPA.
        pat_a = re.compile(
            r"Total Cost of the Project[^<]*</span>\s*</td>\s*"
            r"<td[^>]*>\s*([^<]+?)\s*<",
            re.IGNORECASE | re.DOTALL,
        )
        m = pat_a.search(html)
        if m:
            cell = m.group(1).strip()
            # Many proposals show N/A literally — treat as missing
            if cell.lower() in ("n/a", "na", "none", "-", ""):
                return ""
            # Extract the number — handles "700000", "7,00,000", "150.5"
            num_match = re.search(r"[\d][\d,\.]*", cell)
            if num_match:
                raw = num_match.group(0).replace(",", "").strip()
                try:
                    val = float(raw)
                    if val > 0:
                        return f"{raw} Lakhs"
                except ValueError:
                    pass

        # Pattern B: fallback — any "Total Cost of the Project" label
        # followed by a number within ~200 chars of markup. Skips
        # matches that have N/A between label and number.
        pat_b = re.compile(
            r"Total Cost of the Project[^\d<]{0,200}([\d][\d,\.]+)",
            re.IGNORECASE | re.DOTALL,
        )
        m = pat_b.search(html)
        if m:
            # Confirm there's no N/A between the label and the number
            head, _, _ = html[m.start():m.end()].partition(m.group(1))
            if re.search(r"\b[Nn]/?[Aa]\b", head):
                return ""
            raw = m.group(1).replace(",", "").strip()
            try:
                val = float(raw)
                if val > 0:
                    return f"{raw} Lakhs"
            except ValueError:
                pass

        return ""

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _before_last_scrape(self, date_str):
        """Return True if `date_str` (YYYY-MM-DD) is older than last_scrape_date."""
        if not self.last_scrape_date or self.last_scrape_date == "all" or not date_str:
            return False
        try:
            d   = datetime.strptime(date_str, "%Y-%m-%d")
            ref = datetime.strptime(self.last_scrape_date, "%Y-%m-%d")
            return d < ref
        except Exception:
            return False
