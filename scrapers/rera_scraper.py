"""
RERA WB Scraper - Scrapes real estate project registrations from West Bengal RERA
FIXED: Correct column indices, promoter extraction, detail page parsing
"""

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.chrome.options import Options
from selenium.common.exceptions import TimeoutException
from bs4 import BeautifulSoup
import logging
import time
import re
from datetime import datetime

logger = logging.getLogger(__name__)


class RERAScraper:
    BASE_URL = "https://rera.wb.gov.in"

    def __init__(self, config, last_scrape_date=None, login_creds=None):
        self.config = config
        self.last_scrape_date = last_scrape_date
        self.driver = None
        self.login_creds = login_creds
        self.logged_in = False

    def _get_driver(self):
        if self.driver is None:
            options = Options()
            if self.config.get("headless", True):
                # Plain --headless (legacy). We tried --headless=new briefly
                # but it gave 0 leads across all districts on the user's
                # Chrome 147 Windows setup; reverted because the legacy flag
                # was empirically working on the same machine the day before.
                options.add_argument("--headless")
            options.add_argument("--no-sandbox")
            options.add_argument("--disable-dev-shm-usage")
            options.add_argument("--disable-gpu")
            options.add_argument("--window-size=1920,1080")
            # Reduce the chance of bot-detection scripts destabilizing page
            # loads mid-navigation.
            options.add_argument("--disable-blink-features=AutomationControlled")
            options.add_argument(
                "--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
            )
            self.driver = webdriver.Chrome(options=options)
            # RERA's Kolkata list page (~530 rows) occasionally exceeds 30s.
            # Bump to 60s while still bounded.
            self.driver.set_page_load_timeout(
                max(60, self.config.get("page_load_timeout", 30))
            )
        return self.driver

    def close(self):
        if self.driver:
            try:
                self.driver.quit()
            except Exception:
                pass
            self.driver = None

    def scrape_all_districts(self, districts):
        all_leads = []
        # Per-district driver recycling: if Chrome crashes or chromedriver's
        # session becomes unresponsive (as in the WinError stacktrace from
        # 2026-04-16), we don't want the damage to cascade across all 23
        # districts. Instead, close the driver on any failure so the next
        # district starts with a fresh process. One district's 0 leads ≠
        # 22 districts silently 0.
        try:
            for district in districts:
                try:
                    driver = self._get_driver()
                    leads = self.scrape_district(
                        driver, district["code"], district["name"]
                    )
                    all_leads.extend(leads)
                    logger.info(f"  {district['name']}: {len(leads)} projects")
                    time.sleep(1)
                except Exception as e:
                    logger.error(
                        f"  {district['name']}: Failed - {type(e).__name__}: {e}"
                    )
                    # Driver likely broken — recycle it before next district
                    self.close()
        finally:
            self.close()

        # Sort newest-first by registration date. Two reasons:
        #   1. When enrichment is capped, the cap hits the oldest entries,
        #      not the most recent — which are the most valuable leads.
        #   2. The sheet is already sorted by reg_date downstream, but
        #      downstream code can't easily recover ordering once the
        #      list is cut, so we do it here.
        def _reg_key(l):
            try:
                return datetime.strptime(
                    l.get("registration_date", ""), "%d-%m-%Y"
                )
            except Exception:
                return datetime.min
        all_leads.sort(key=_reg_key, reverse=True)
        return all_leads

    def scrape_district(self, driver, district_code, district_name):
        """
        Verified column layout on district_project.php (as of April 2026):
          cells[0]: Sl. No.
          cells[1]: Project ID            e.g. "WBRERA/NPR-003382"
          cells[2]: Project Name          hyperlink to detail page
          cells[3]: Completion Date
          cells[4]: Registration No       e.g. "WBRERA/P/KOL/2025/002427"
          cells[5]: Registration Date

        The old code assumed cells[1]=Project Name and cells[2]=Promoter,
        which silently swapped Project ID into the project_name field and
        Project Name into the company/promoter_name fields for every lead.

        Also: the server IGNORES the `page=` param. Every request returns
        the full district list (~530 rows for Kolkata). The old `while True`
        loop never terminated because `len(rows) < 20` never became true,
        so the scraper kept re-fetching the same page until Selenium timed
        out — occasionally yielding 0 leads for the whole run. One request
        per district is correct.

        No date filter here: RERA registrations stay valid for years, so
        a 14-day cutoff drops ~99% of legitimate leads (a project
        registered 3 months ago is still a live developer to reach out
        to). Dedup against SQLite keeps previously-seen leads from being
        re-surfaced as "new", but they still populate the sheet.

        Promoter/company/status come from the per-project detail page, not
        the list — use `enrich_with_details()` to populate them.
        """
        leads = []
        url = f"{self.BASE_URL}/district_project.php?dcode={district_code}"

        # Intentionally do NOT wrap driver.get / driver.page_source in a
        # try/except here. Selenium-level failures (WebDriverException,
        # InvalidSessionIdException, etc.) must propagate so that
        # scrape_all_districts can recycle the driver. If we swallow them,
        # the recycling logic never fires and every district returns [].
        # Parse-level issues (table missing, no rows) are NOT exceptions —
        # we return [] for those.
        driver.get(url)
        try:
            WebDriverWait(driver, 20).until(
                EC.presence_of_element_located((By.TAG_NAME, "table"))
            )
        except TimeoutException:
            logger.warning(f"  {district_name}: table never loaded within 20s")
            return leads

        soup = BeautifulSoup(driver.page_source, "lxml")
        table = soup.find("table")
        if not table:
            logger.warning(f"  {district_name}: no <table> in page source")
            return leads

        rows = table.find_all("tr")[1:]  # skip header
        if not rows:
            logger.warning(f"  {district_name}: table had no data rows")
            return leads

        for row in rows:
            cells = row.find_all("td")
            if len(cells) < 6:
                continue  # spacer / paginator row

            sl_no = cells[0].get_text(strip=True)
            if not sl_no.isdigit():
                continue  # non-data row

            project_id    = cells[1].get_text(strip=True)
            project_cell  = cells[2]
            project_name  = project_cell.get_text(strip=True)
            completion_dt = cells[3].get_text(strip=True)
            reg_no        = cells[4].get_text(strip=True)
            reg_date      = cells[5].get_text(strip=True)

            # No date filter: see class docstring. Dedup downstream
            # separates "new" from "previously seen".

            # Detail-page link is usually on the Project Name cell,
            # sometimes on the Project ID cell — try both.
            link = project_cell.find("a") or cells[1].find("a")
            href = link.get("href", "") if link else ""
            if href.startswith("http"):
                project_url = href
            elif href:
                project_url = f"{self.BASE_URL}/{href.lstrip('/')}"
            else:
                project_url = ""

            proj_id = project_id
            if not proj_id:
                for param in ["procode=", "id=", "pid="]:
                    if param in href:
                        proj_id = href.split(param)[-1].split("&")[0]
                        break
            if not proj_id:
                proj_id = reg_no  # last-resort unique key

            lead = {
                "id": proj_id,
                "project_id": project_id,
                "project_name": project_name,
                "company": "",                # populated from detail page
                "promoter_name": "",          # populated from detail page
                "registration_no": reg_no,
                "registration_date": reg_date,
                "completion_date": completion_dt,
                "status": "",                 # populated from detail page
                "district": district_name,
                "project_url": project_url,
                "source": "rera",
                "scrape_date": datetime.now().strftime("%Y-%m-%d"),
                "is_new": False,
                "scored_priority": 0,
                "promoter_email": "",
                "promoter_mobile": "",
                "category": "",
                "rating": "",
                "project_cost": "",
            }
            leads.append(lead)

        return leads

    def enrich_with_details(self, leads):
        """Enrich leads with contact/cost details from the individual project page"""
        if not leads:
            return leads

        driver = self._get_driver()

        for i, lead in enumerate(leads):
            try:
                if not lead.get("project_url"):
                    continue

                driver.get(lead["project_url"])
                try:
                    WebDriverWait(driver, 10).until(
                        EC.presence_of_element_located((By.TAG_NAME, "body"))
                    )
                except Exception:
                    pass

                soup = BeautifulSoup(driver.page_source, "lxml")

                # Build label->value map from table rows
                detail_map = {}
                for row in soup.find_all("tr"):
                    cells = row.find_all("td")
                    for j in range(len(cells) - 1):
                        label = cells[j].get_text(strip=True).lower().rstrip(":")
                        value = cells[j + 1].get_text(strip=True)
                        if label and value and len(label) < 60:
                            detail_map[label] = value

                # Company / promoter name (only update if blank from list page)
                if not lead.get("company"):
                    for key in [
                        "name of promoter", "promoter name", "company name",
                        "name of company", "applicant name", "developer name",
                        "promoter / developer", "promoter"
                    ]:
                        if key in detail_map and detail_map[key]:
                            lead["company"] = detail_map[key][:150]
                            lead["promoter_name"] = detail_map[key][:150]
                            break

                # Email
                if not lead.get("promoter_email"):
                    emails = re.findall(r"[\w.\-+]+@[\w.\-]+\.\w{2,}", soup.get_text())
                    if emails:
                        lead["promoter_email"] = emails[0]

                # Mobile (Indian numbers start 6-9, 10 digits)
                if not lead.get("promoter_mobile"):
                    clean = soup.get_text().replace(" ", "").replace("-", "")
                    phones = re.findall(r"(?<!\d)[6-9]\d{9}(?!\d)", clean)
                    if phones:
                        lead["promoter_mobile"] = phones[0]

                # Category
                if not lead.get("category"):
                    for key in ["type of project", "project type", "category", "type"]:
                        if key in detail_map and detail_map[key]:
                            lead["category"] = detail_map[key][:80]
                            break

                # Status
                if not lead.get("status"):
                    for key in ["registration status", "status", "project status"]:
                        if key in detail_map and detail_map[key]:
                            lead["status"] = detail_map[key][:80]
                            break

                # Project cost — try the richest set of field-name variants
                # we've seen on RERA WB detail pages across different project
                # layouts. First match wins; we don't overwrite an already-
                # populated value (so manual edits / list-page values stay).
                if not lead.get("project_cost"):
                    for key in [
                        "project cost", "estimated cost", "total project cost",
                        "cost of project", "total investment", "project value",
                        "estimated project cost", "total cost of project",
                        "cost of development", "cost of development work",
                        "estimated cost of the project", "project value (inr)",
                        "project estimated cost", "total estimated cost",
                        "budget", "investment", "projectcost",
                        "cost estimated of the project",
                    ]:
                        if key in detail_map and detail_map[key]:
                            lead["project_cost"] = detail_map[key][:50]
                            break
                    # Also try matching by substring in case the label has
                    # extra prefix/suffix like "1.5 Project Cost (in lakhs):"
                    if not lead.get("project_cost"):
                        for label, value in detail_map.items():
                            if ("project cost" in label or
                                "estimated cost" in label or
                                "total investment" in label):
                                if value:
                                    lead["project_cost"] = value[:50]
                                    break

                time.sleep(0.5)
                if (i + 1) % 10 == 0:
                    logger.info(f"  Enriched {i + 1}/{len(leads)} leads...")

            except Exception as e:
                logger.warning(f"  Failed details for {lead.get('project_name')}: {e}")
                continue

        self.close()
        logger.info(f"  Enriched {len(leads)} leads")
        return leads
