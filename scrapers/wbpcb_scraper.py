"""
WBPCB Scraper — scrapes industrial consent data (CTO/CTE) from the West
Bengal Pollution Control Board's public OCMMS portal.

The old EMIS subdomain (emis.wbpcb.gov.in) is permanently offline. The
replacement is the Online Consent Management & Monitoring System at
https://wbocmms.nic.in/, whose "Granted Application Search" form lists
every granted Consent-to-Operate and Consent-to-Establish. No login.

How it works:
  1. GET  /userMaster/grantedApplicationSearch   (establish session)
  2. POST /userMaster/grantApplicationSearch     (note: no 'ed' in action)
       with specific filter values — the server requires non-"None"
       values for applicationType, applicationForInd, certificateFor AND
       group (regional office). Submitting with None returns an empty
       results block.

Result-table columns:
  [0] Sl. No.
  [1] Application No.
  [2] Application Name            <- industry / company name
  [3] Application Type            CTO | CTE
  [4] District
  [5] Application Date
  [6] Last Submission Date (Clarification)
  [7] Granted Date
  [8] Application For             air | water | both
  [9] Certificate For             new | renew | autoReNew
  [10] Consent Order              link to the consent-order PDF

For a 14-day lookback we iterate the 4D product
  (type, scope, cert, regional_office) and filter server-side by
  applicationDate range. ~ 37 offices × 2 × 3 × 3 = 666 requests, but the
  server is fast (~300-600 ms each) and we short-circuit empty responses.
"""

import logging
import re
import time
from datetime import datetime, timedelta

import requests
import urllib3
from bs4 import BeautifulSoup

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
logger = logging.getLogger(__name__)


class WBPCBScraper:
    BASE_URL   = "https://wbocmms.nic.in"
    FORM_URL   = f"{BASE_URL}/userMaster/grantedApplicationSearch"
    SUBMIT_URL = f"{BASE_URL}/userMaster/grantApplicationSearch"  # no 'ed'


    _RESULT_HEADER = [
        "SI. No.", "Application No.", "Application Name", "Application Type",
        "District", "Application Date", "Last Submission Date(Clarification)",
        "Granted Date", "Application For", "Certificate For", "Consent Order",
    ]

    _APP_TYPES = ["CTO", "CTE"]
    _SCOPES    = ["air", "water", "both"]
    _CERTS     = ["new", "renew", "autoReNew"]

    # Regional-office IDs pulled from the <select name="group"> options.
    # Name → numeric group_id. Covers all 37 offices (WBSPCB regional +
    # DIC offices + Waste Management Cell + Industry).
    _GROUPS = {
        "Kolkata RO":           "2088",
        "Alipore RO":           "2089",
        "Barrackpore RO":       "2090",
        "Durgapur RO":          "2091",
        "Haldia RO":            "2092",
        "Hooghly RO":           "2093",
        "Howrah RO":            "2094",
        "Malda RO":             "2095",
        "Siliguri RO":          "2097",
        "Asansol RO":           "2098",
        "Salt Lake RO":         "2096",
        "Waste Mgmt Cell":      "2744",
        "Industry (WBSPCB)":    "33266",
        "Darjeeling DIC":       "621958",
        "Coochbehar DIC":       "621962",
        "Jalpaiguri DIC":       "621967",
        "Alipurduar DIC":       "621970",
        "Uttar Dinajpur DIC":   "621975",
        "Dakshin Dinajpur DIC": "621978",
        "Malda DIC":            "621985",
        "Murshidabad DIC":      "622008",
        "Purulia DIC":          "622009",
        "Bankura DIC":          "622013",
        "Birbhum DIC":          "622014",
        "Purba Bardhaman DIC":  "622016",
        "Paschim Bardhaman DIC":"622020",
        "Jhargram DIC":         "622021",
        "Hooghly DIC":          "622024",
        "Nadia DIC":            "622027",
        "Howrah DIC":           "622029",
        "North 24 Pgs DIC":     "622032",
        "South 24 Pgs DIC":     "622033",
        "Kolkata DIC":          "622034",
        "Kalimpong DIC":        "622037",
        "Purba Medinipur DIC":  "622089",
        "Paschim Medinipur DIC":"622092",

    }

    def __init__(self, config, last_scrape_date=None):
        self.config = config
        self.last_scrape_date = last_scrape_date
        self.timeout = int(config.get("page_load_timeout", 30))

        self.session = requests.Session()
        self.session.verify = False  # OCMMS uses a chain some CA stores miss
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) "
                          "Chrome/122.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": self.FORM_URL,
        })

    # run_daily.py may still call close() from the Selenium-era contract
    def close(self):
        try:
            self.session.close()
        except Exception:
            pass

    # Entry

    def scrape(self):
        leads = []
        seen = set()  # dedup within the run; same (app_no, type) can show up
                      # under multiple (scope, cert) axes

        # Establish a session cookie by loading the form once
        try:
            self.session.get(self.FORM_URL, timeout=self.timeout)
        except Exception as e:
            logger.error(f"WBPCB: couldn't reach OCMMS form ({e})")
            return leads

        # Resolve the date window
        start, end = self._resolve_window()
        logger.info(
            f"WBPCB: fetching OCMMS grants {start:%d-%m-%Y} to {end:%d-%m-%Y} "
            f"({len(self._GROUPS)} offices x {len(self._APP_TYPES)}x"
            f"{len(self._SCOPES)}x{len(self._CERTS)} combos)"
        )

        # Iterate 4D product. Server filters strictly: each dimension must
        # be a specific value (not None) for the results block to populate.
        queries_run = 0
        total_offices = len(self._GROUPS)
        for oi, (group_name, group_id) in enumerate(self._GROUPS.items(), start=1):
            office_start_count = len(leads)
            office_t0 = time.time()
            for app_type in self._APP_TYPES:
                for scope in self._SCOPES:
                    for cert in self._CERTS:
                        queries_run += 1
                        rows = self._search(
                            start=start, end=end,
                            app_type=app_type, scope=scope,
                            cert=cert, group_id=group_id,
                        )
                        for row in rows:
                            key = (row.get("application_no"), app_type, scope)
                            if key in seen:
                                continue
                            seen.add(key)
                            leads.append(self._row_to_lead(
                                row, scope=scope, cert=cert,
                                group_name=group_name,
                            ))
                        # gentle pacing — OCMMS is run on shared infra
                        time.sleep(0.15)
            # Per-office progress log — so the user can see it's alive and
            # not stuck. Only log offices that either found leads or are
            # milestones (every 5th) to keep the log readable.
            new_this_office = len(leads) - office_start_count
            elapsed = time.time() - office_t0
            if new_this_office > 0 or oi % 5 == 0 or oi == total_offices:
                logger.info(
                    f"WBPCB: [{oi}/{total_offices}] {group_name:22s} "
                    f"+{new_this_office} leads ({elapsed:.1f}s) | "
                    f"running total: {len(leads)}"
                )

        logger.info(f"WBPCB: {len(leads)} leads from {queries_run} OCMMS queries")
        return leads

    # ------------------------------------------------------------------
    # Date window
    # ------------------------------------------------------------------
    def _resolve_window(self):
        """Parse `last_scrape_date` (YYYY-MM-DD) into a start datetime,
        with today as the end."""
        end = datetime.now()
        start = None
        if self.last_scrape_date and self.last_scrape_date != "all":
            try:
                start = datetime.strptime(self.last_scrape_date, "%Y-%m-%d")
            except Exception:
                start = None
        if start is None:
            start = end - timedelta(days=14)
        return start, end

    # ------------------------------------------------------------------
    # One POST submission
    # ------------------------------------------------------------------
    def _search(self, start, end, app_type, scope, cert, group_id):
        """Submit one grantApplicationSearch POST and return a list of
        row-dicts (raw cell text). Empty on failure — errors are logged
        at DEBUG since we expect many combos to yield zero rows."""
        data = {
            "searchOp": "Others",
            "autocomplete_parameter":  "",
            "autocomplete_parameter1": "",
            "start_date_year":   str(start.year),
            "start_date_month":  str(start.month),
            "start_date_day":    str(start.day),
            "start_date_hour":   "0",
            "start_date_minute": "0",
            "start_date":        start.strftime("%d/%m/%Y"),
            "start_date_value":  start.strftime("%d/%m/%Y"),
            "end_date_year":     str(end.year),
            "end_date_month":    str(end.month),
            "end_date_day":      str(end.day),
            "end_date_hour":     "23",
            "end_date_minute":   "59",
            "end_date":          end.strftime("%d/%m/%Y"),
            "end_date_value":    end.strftime("%d/%m/%Y"),
            "applicationType":   app_type,
            "applicationForInd": scope,
            "applicationForNone": "None",
            "group":             group_id,
            "certificateFor":    cert,
            "Search":            "Search",
        }

        try:
            resp = self.session.post(
                self.SUBMIT_URL, data=data, timeout=self.timeout,
            )
        except Exception as e:
            logger.debug(
                f"OCMMS POST failed ({app_type}/{scope}/{cert}/{group_id}): {e}"
            )
            return []

        if resp.status_code != 200:
            logger.debug(
                f"OCMMS HTTP {resp.status_code} ({app_type}/{scope}/{cert})"
            )
            return []

        return self._parse_result_table(resp.text)

    # ------------------------------------------------------------------
    # HTML parsing
    # ------------------------------------------------------------------
    def _parse_result_table(self, html):
        """
        Find the OCMMS results table (headers match self._RESULT_HEADER
        exactly) and return a list of dicts, one per data row.
        """
        soup = BeautifulSoup(html, "lxml")
        rows_out = []

        for table in soup.find_all("table"):
            trs = table.find_all("tr")
            for hi, tr in enumerate(trs):
                headers = [c.get_text(strip=True) for c in tr.find_all(["th", "td"])]
                if headers != self._RESULT_HEADER:
                    continue
                # Found the header row — data follows
                for dr in trs[hi + 1:]:
                    tds = dr.find_all("td")
                    if len(tds) < 11:
                        continue
                    sl_no = tds[0].get_text(strip=True)
                    if not sl_no.isdigit():
                        continue
                    # Consent-Order cell: OCMMS uses
                    #   <a href="#" onclick="window.open(
                    #     '/applicationProcessingDetails/openCerificate/<APP_ID>',
                    #     'ApplicationHistory', '...')">View Certificate</a>
                    # The real URL is the FIRST argument to window.open().
                    # The bare `href="#"` is just a placeholder — grabbing
                    # it gives every row the same "https://wbocmms.nic.in/#"
                    # value (which was the user-reported bug).
                    cert_link = tds[10].find("a")
                    cert_href = ""
                    if cert_link:
                        onclick = cert_link.get("onclick", "") or ""
                        m = re.search(
                            r"window\.open\s*\(\s*['\"]([^'\"]+)['\"]",
                            onclick,
                        )
                        if m:
                            cert_href = m.group(1)
                        # Fallback to href only if no onclick URL is found
                        # AND href is a real path (not just "#")
                        elif (cert_link.get("href") or "").strip() not in ("", "#"):
                            cert_href = cert_link.get("href", "")
                    if cert_href and not cert_href.startswith("http"):
                        cert_href = (
                            f"{self.BASE_URL}/{cert_href.lstrip('/')}"
                        )
                    rows_out.append({
                        "sl_no":           sl_no,
                        "application_no":  tds[1].get_text(strip=True),
                        "name":            tds[2].get_text(strip=True),
                        "app_type":        tds[3].get_text(strip=True),
                        "district":        tds[4].get_text(strip=True),
                        "application_date": tds[5].get_text(strip=True),
                        "last_submission": tds[6].get_text(strip=True),
                        "granted_date":    tds[7].get_text(strip=True),
                        "app_for":         tds[8].get_text(strip=True),
                        "cert_for":        tds[9].get_text(strip=True),
                        "consent_order_url": cert_href,
                    })
                return rows_out  # first matching table is THE table
        return rows_out

    # ------------------------------------------------------------------
    # Map → lead dict (schema expected by Google Sheets writer)
    # ------------------------------------------------------------------
    def _row_to_lead(self, row, scope, cert, group_name):
        name = row.get("name", "").strip()
        app_no = row.get("application_no", "").strip()
        # Normalise granted date "DD/MM/YYYY" → "YYYY-MM-DD" for sheet sort
        granted_iso = self._iso_date(row.get("granted_date", ""))
        applied_iso = self._iso_date(row.get("application_date", ""))
        return {
            "id":               f"{app_no}_{row.get('app_type','')}",
            "application_no":   app_no,
            "industry_name":    name,
            "company":          name,
            "category":         row.get("app_type", ""),       # CTO / CTE
            "district":         row.get("district", ""),
            "address":          "",   # not exposed on the list page
            "mobile":           "",   # not exposed on the list page
            "status":           "Granted",
            "consent_expiry":   "",   # not exposed — would need per-app detail
            "application_date": applied_iso,
            "granted_date":     granted_iso,
            "scope":            scope,                         # air/water/both
            "certificate_type": cert,                          # new/renew/autoReNew
            "regional_office":  group_name,
            "consent_order_url": row.get("consent_order_url", ""),
            "source":           "wbpcb",
            "scrape_date":      datetime.now().strftime("%Y-%m-%d"),
            "is_new":           False,
            "scored_priority":  0,
        }

    @staticmethod
    def _iso_date(s):
        """Convert DD/MM/YYYY (or similar) to YYYY-MM-DD. Return original
        on failure so the value is preserved rather than lost."""
        if not s:
            return ""
        s = s.strip()
        for fmt in ("%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d"):
            try:
                return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
            except Exception:
                continue
        return s
