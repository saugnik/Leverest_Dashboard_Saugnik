"""
WBPCB Public-Hearing Scraper — SEPARATE from the OCMMS consent scraper
(scrapers/wbpcb_scraper.py). This one reads the West Bengal Pollution
Control Board's public-hearing notice pages:

  1. https://www.wbpcb.gov.in/public-hearing-to-be-held
       -> UPCOMING environmental public hearings (the actionable ones —
          a company with a hearing scheduled is about to push a project
          toward clearance and may need project finance).
  2. https://www.wbpcb.gov.in/proceedings-of-public-hearing-conducted--for-category-a-&-b-projects
       -> hearings already CONDUCTED (historical record).

How the site works:
  - wbpcb.gov.in is a React SPA; the page HTML is an empty shell. The
    real content is fetched by the front-end from a JSON API:
        POST https://www.wbpcb.gov.in/api/getpagedata
        body: {"url": "<page-slug>"}
        -> {"status": true, "message": {"title", "content", ...}}
    `content` is a big HTML blob of repeating notice blocks. No Selenium
    needed — we POST to the API directly and parse `content`.

Each notice block exposes, in free-form HTML:
  - the project (e.g. "Rasunpur Sand Mine (MIN_WBUR_13)"),
  - the company ("M/s. West Bengal Mineral Development ... Limited"),
  - the hearing date ("09.07.2026"),
  - the venue / location.

We segment the content into blocks (one per hearing) and extract those
fields with tolerant regex. Verified 2026-06-12: 84 upcoming + 435
conducted hearings parsed cleanly.

This scraper deliberately does NOT touch wbpcb_scraper.py / the
Industry Leads tab. Its leads land in a dedicated "Public Hearing
Leads" sheet tab.
"""

import logging
import re
from datetime import datetime

import requests
import urllib3
from bs4 import BeautifulSoup

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
logger = logging.getLogger(__name__)


# Date like 09.07.2026 / 9-7-2026 / 09/07/2026
_DATE_RE = re.compile(r"(\d{1,2})[.\-/](\d{1,2})[.\-/](\d{4})")
# Company: "M/s. <name>"
_MS_RE = re.compile(r"(M/s\.?\s*[^\n]+)", re.IGNORECASE)
# Project: text after "the proposed" that names a mine/project/plant
_PROJECT_RE = re.compile(
    r"the proposed[\s:]*"
    r"([A-Za-z0-9][^\n]{3,70}?"
    r"(?:Sand Mine|Mine|Project|Quarry|Plant|Colliery|Stone Crusher)"
    r"[^\n]{0,30})",
    re.IGNORECASE,
)


class WBPCBHearingScraper:
    API_URL = "https://www.wbpcb.gov.in/api/getpagedata"

    # (slug, hearing_type, block-start marker regex)
    PAGES = [
        (
            "public-hearing-to-be-held",
            "To Be Held",
            re.compile(r"Public Hearing for", re.IGNORECASE),
        ),
        (
            "proceedings-of-public-hearing-conducted--for-category-a-&-b-projects",
            "Conducted",
            re.compile(r"Proceedings\s+of\s+the\s+public\s+Hearing", re.IGNORECASE),
        ),
    ]

    def __init__(self, config, last_scrape_date=None):
        self.config = config
        self.last_scrape_date = last_scrape_date
        self.session = requests.Session()
        self.session.verify = False
        self.session.headers.update({
            "User-Agent":
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/122.0 Safari/537.36",
            "Content-Type": "application/json",
            "Accept": "application/json",
        })
        self.timeout = (10, 30)

    def close(self):
        try:
            self.session.close()
        except Exception:
            pass

    # ------------------------------------------------------------------
    def scrape(self):
        leads = []
        for slug, hearing_type, marker in self.PAGES:
            try:
                content = self._fetch_content(slug)
            except Exception as e:
                logger.error(
                    f"WBPCB Hearing: fetch failed for '{slug}': {e}"
                )
                continue
            if not content:
                logger.warning(f"WBPCB Hearing: empty content for '{slug}'")
                continue
            page_leads = self._parse_content(content, hearing_type, slug, marker)
            logger.info(
                f"WBPCB Hearing: {len(page_leads)} '{hearing_type}' hearings "
                f"from {slug}"
            )
            leads.extend(page_leads)

        logger.info(f"WBPCB Hearing: {len(leads)} total hearings scraped")
        return leads

    # ------------------------------------------------------------------
    def _fetch_content(self, slug):
        r = self.session.post(
            self.API_URL, json={"url": slug}, timeout=self.timeout
        )
        if r.status_code != 200:
            logger.error(f"WBPCB Hearing: HTTP {r.status_code} for '{slug}'")
            return ""
        data = r.json()
        msg = data.get("message")
        if isinstance(msg, dict):
            return msg.get("content") or ""
        return ""

    # ------------------------------------------------------------------
    def _parse_content(self, content, hearing_type, slug, marker):
        soup = BeautifulSoup(content, "lxml")
        text = soup.get_text("\n", strip=True).replace("\xa0", " ")

        # Segment into one block per hearing at each marker position.
        positions = [m.start() for m in marker.finditer(text)]
        if not positions:
            return []
        positions.append(len(text))

        leads = []
        seen_keys = set()
        page_url = f"https://www.wbpcb.gov.in/{slug.lstrip('/')}"
        for i in range(len(positions) - 1):
            block = text[positions[i]:positions[i + 1]]
            lead = self._block_to_lead(block, hearing_type, page_url)
            if not lead:
                continue
            # Dedup within the run (same project+date can repeat)
            key = (lead["company"].lower(), lead["project"].lower(),
                   lead["hearing_date"])
            if key in seen_keys:
                continue
            seen_keys.add(key)
            leads.append(lead)
        return leads

    def _block_to_lead(self, block, hearing_type, page_url):
        lines = [self._clean(l) for l in block.split("\n") if self._clean(l)]
        if not lines:
            return None
        joined = " ".join(lines)

        # Company
        company = ""
        m = _MS_RE.search(joined)
        if m:
            company = self._clean(m.group(1))
            # Trim at the boundary words that follow the company name
            company = re.split(
                r"\s+(?:held at|is hereby|for the proposed|having|over an area)",
                company, flags=re.IGNORECASE,
            )[0].strip(" ,.;")[:160]

        # Hearing date
        date_iso = ""
        d = _DATE_RE.search(joined)
        if d:
            date_iso = self._normalise_date(d.group(0))

        # Project
        project = ""
        pm = _PROJECT_RE.search(block)
        if pm:
            project = self._clean(pm.group(1))[:120]

        # Skip blocks that have neither a company nor a project — they're
        # boilerplate / page headers, not real hearing entries.
        if not company and not project:
            return None

        # Location (best-effort): text after "at the" / "held at"
        location = ""
        lm = re.search(
            r"(?:held at|at the)\s+([^\n]{5,120})", block, re.IGNORECASE
        )
        if lm:
            location = self._clean(lm.group(1))[:160]

        # Stable id: project + date (each sand-mine code is unique)
        slug_part = re.sub(r"[^A-Za-z0-9]+", "_",
                           (project or company).lower())[:60]
        lead_id = f"wbpcbhearing_{slug_part}_{date_iso or 'undated'}"

        return {
            "id":            lead_id,
            "hearing_type":  hearing_type,           # To Be Held | Conducted
            "company":       company,
            "industry_name": company,                # alias
            "project":       project,
            "hearing_date":  date_iso,
            "location":      location,
            "source_url":    page_url,
            "project_url":   page_url,
            "category":      f"WBPCB Public Hearing ({hearing_type})",
            "source":        "wbpcb_hearing",
            "scrape_date":   datetime.now().strftime("%Y-%m-%d"),
            "is_new":        False,
            "scored_priority": 0,
        }

    # ------------------------------------------------------------------
    @staticmethod
    def _clean(t):
        return re.sub(r"\s+", " ", (t or "").replace("\xa0", " ")).strip()

    @staticmethod
    def _normalise_date(raw):
        """'09.07.2026' -> '2026-07-09'."""
        if not raw:
            return ""
        for fmt in ("%d.%m.%Y", "%d-%m-%Y", "%d/%m/%Y"):
            try:
                return datetime.strptime(raw.strip(), fmt).strftime("%Y-%m-%d")
            except Exception:
                pass
        return raw  # keep raw if it didn't match a known format
