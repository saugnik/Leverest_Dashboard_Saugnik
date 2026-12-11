"""
CPCB Scraper — scrapes the Central Pollution Control Board's
"Letters Issued to Industries" page at cpcb.nic.in/letter-issued/.

Each row is an enforcement letter sent by CPCB to a specific industry,
which means:
  - the industry is real and operational (CPCB doesn't write letters
    to shell companies),
  - they have a pending compliance / regulatory issue (a soft signal
    that financial advisory may be relevant),
  - they're pan-India by default (Tamil Nadu, Punjab, Delhi, etc.).

Data exposed per row (verified 2026-05-16):
  S No.  |  Letter issued to (name + address)  |  State  |  Issued on  |  Download (PDF link)

The page is a single static HTML table — ~40 rows total, no pagination,
no JavaScript, no captcha. Plain requests + BeautifulSoup is enough.

The portal uses a self-signed-ish certificate (typical for Indian gov
sites running behind nic.in). We disable SSL verification, same as the
WBPCB scraper.
"""

import logging
import re
import urllib3
from datetime import datetime
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
logger = logging.getLogger(__name__)


class CPCBScraper:
    BASE_URL  = "https://cpcb.nic.in"
    INDEX_URL = f"{BASE_URL}/letter-issued/"

    def __init__(self, config, last_scrape_date=None):
        self.config = config
        self.last_scrape_date = last_scrape_date
        # Pan-India by default. Set config.cpcb_state_filter to a state
        # name like "West Bengal" / "Maharashtra" / "Tamil Nadu" to
        # filter to that state only.
        self.state_filter = (
            (config.get("cpcb_state_filter") or "").strip()
        )
        self.session = requests.Session()
        self.session.verify = False     # nic.in cert chain
        self.session.headers.update({
            "User-Agent":
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/122.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
        })
        self.timeout = (10, 30)

    def close(self):
        try:
            self.session.close()
        except Exception:
            pass

    
    def scrape(self):
        leads = []
        try:
            r = self.session.get(self.INDEX_URL, timeout=self.timeout)
        except Exception as e:
            logger.error(f"CPCB: couldn't reach letter-issued page: {e}")
            return leads

        if r.status_code != 200:
            logger.error(f"CPCB: HTTP {r.status_code}")
            return leads

        soup = BeautifulSoup(r.text, "lxml")


        data_table = None
        max_rows = 0
        for t in soup.find_all("table"):
            n = len(t.find_all("tr"))
            if n > max_rows:
                max_rows = n
                data_table = t

        if data_table is None or max_rows < 2:
            logger.warning("CPCB: no data table found on letter-issued page")
            return leads

        rows = data_table.find_all("tr")
        
        for row in rows[1:]:
            try:
                lead = self._row_to_lead(row)
            except Exception as e:
                logger.debug(f"CPCB: row parse failed: {e}")
                continue
            if not lead:
                continue
            # Optional state filter
            if self.state_filter and \
               lead["state"].lower() != self.state_filter.lower():
                continue
            leads.append(lead)

        logger.info(
            f"CPCB: {len(leads)} leads after state filter "
            f"(filter={self.state_filter!r}, raw rows={max_rows - 1})"
        )
        return leads


    def _row_to_lead(self, row):
        cells = row.find_all(["td", "th"])
        if len(cells) < 4:
            return None 

        s_no    = cells[0].get_text(" ", strip=True)
        if not s_no or not re.match(r"^\d+", s_no):
            return None  # likely a sub-header

        raw_name = cells[1].get_text(" ", strip=True)
        state    = cells[2].get_text(" ", strip=True)
        issued   = cells[3].get_text(" ", strip=True)


        letter_url = ""
        link = row.find("a", href=True)
        if link and link.get("href"):
            href = link["href"]
            if href.startswith("http"):
                letter_url = href
            else:
                letter_url = urljoin(self.INDEX_URL, href)

        if not raw_name:
            return None

        # Clean up name — strip "M/s " prefix, dangling addresses
        company = self._clean_company_name(raw_name)
        if not company:
            return None

        # Date normalisation: "30-01-2025" -> "2025-01-30"
        issued_iso = self._normalise_date(issued)

        # Stable ID: prefer the PDF filename (e.g. "Letter-39-1") since
        # those don't shift when CPCB re-orders the list.
        m = re.search(r"Letter[-_]([\w\-]+)\.pdf", letter_url, re.IGNORECASE)
        if m:
            lead_id = "cpcb_" + m.group(1)
        else:
            slug = re.sub(r"[^A-Za-z0-9]+", "_", company.lower())[:60]
            lead_id = f"cpcb_{slug}_{issued_iso or 'unknown'}"

        return {
            "id":              lead_id,
            "company":         company,
            "industry_name":   company,         # alias for WBPCB-style downstream
            "raw_letter_to":   raw_name[:300],  # full original text incl address
            "state":           state[:50],
            "letter_date":     issued_iso or issued,
            # PRIMARY link = the official CPCB letter-issued page (a real
            # landing page), NOT the deep /uploads/direction/ file path.
            # The specific enforcement-letter PDF is still kept below so
            # it isn't lost — it just isn't the headline link.
            "source_page":     self.INDEX_URL,
            "letter_pdf":      letter_url,      # deep link to the specific PDF
            "letter_url":      self.INDEX_URL,  # back-compat alias -> main page
            "project_url":     self.INDEX_URL,  # outreach agent reads this
            "category":        "CPCB Enforcement",
            "source":          "cpcb",
            "scrape_date":     datetime.now().strftime("%Y-%m-%d"),
            "is_new":          False,
            "scored_priority": 0,
        }

    @staticmethod
    def _clean_company_name(raw):
        """Strip 'M/s', address fragments, and common noise from the
        Letter-issued-to cell. Many cells have format like
        'M/s INGA Pharmaceuticals Plot no. B1 (Part)' — we want
        'INGA Pharmaceuticals'."""
        if not raw:
            return ""
        # Drop M/s and variants
        s = re.sub(r"^M\s*/\s*[Ss]\.?\s+", "", raw.strip())
        # Drop the address fragment after the company name. Address
        # usually starts with one of: "Plot ", "Survey ", "Khasra ",
        # "Village", "P.O.", "Sector", "Phase", or a numeric address.
        s = re.split(
            r"\s+(?:Plot\b|Survey\b|Khasra\b|Village\b|P\.O\.|"
            r"Sector\b|Phase\b|Building\b|Unit\b|Block\b|"
            r"[A-Z]\-\d|\d{1,3}[/-])",
            s, maxsplit=1,
        )[0]
        s = s.strip(", ;:-")
        return s[:200]

    @staticmethod
    def _normalise_date(raw):
        """'30-01-2025' or '30/01/2025' -> '2025-01-30'."""
        if not raw:
            return ""
        for fmt in ("%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y", "%Y-%m-%d"):
            try:
                return datetime.strptime(raw.strip(), fmt).strftime("%Y-%m-%d")
            except Exception:
                pass
        return ""
