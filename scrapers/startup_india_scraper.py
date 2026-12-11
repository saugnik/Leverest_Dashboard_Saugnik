"""
Startup India Scraper — scrapes DIPP-recognized startups from the
Startup India portal (https://www.startupindia.gov.in).

By DEFAULT scrapes pan-India (no state filter applied; results sorted
by registration date desc, most recent first). Set
config.startup_india_state = "West Bengal" (or any other state name
as it appears on the portal) to filter to that state. This config
applies ONLY to the Startup India scraper — RERA / Parivesh / WBPCB
remain West Bengal-only by design.

How it actually works (after a rewrite on 2026-04-17):

  - URL-parameter filtering does NOT work. The SPA initializes
    searchFilter.states = [] on page load regardless of ?states=...,
    so we must toggle the state checkbox programmatically inside the
    rendered DOM.

  - The WB filter checkbox has a fixed internal-ID value on the portal:
      <input type="checkbox" value="5f48ce592a9bb065cdf9fb40" />
    (matched by the `<label><span>West Bengal</span>` label). Clicking
    it triggers the portal's onFilterChange handler, which re-POSTs the
    correctly-filtered search to /api/noauth/search/profiles and
    renders the results server-side into .search-card divs.

  - Each real result card is:
        <div class="category-card search-card new-eco-card">
          <a class="img-wrap" href="/content/sih/en/profile.Startup.XYZ.html">
            <div class="events-details">
              <h3>COMPANY NAME PVT LTD</h3>
              <ul>
                <li><span class="highlighted-text">Ideation</span></li>
                <li class="location">
                  <span>Kolkata,</span><span>West Bengal</span>
                </li>
              </ul>
            </div>
            <div class="down-dept"><span class="dept">Healthcare</span></div>
          </a>
        </div>

  - Pagination is driven by the "Load More" button
    (#loadmoreicon onclick="searchNext()"). Each click APPENDS 9 more
    cards. We loop until the button becomes display:none or until we
    plateau (no new cards after a click).

  - CloudFront occasionally WAF-blocks the IP. If the page loads as
    "ERROR: The request could not be satisfied" we return [] with a
    loud warning; the sheet-writer's empty-leads guard preserves the
    prior tab content.
"""

from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import (
    TimeoutException, NoSuchElementException, StaleElementReferenceException,
)
from bs4 import BeautifulSoup
import logging
import time
import re
from datetime import datetime

logger = logging.getLogger(__name__)


class StartupIndiaScraper:
    BASE_URL = "https://www.startupindia.gov.in"
    SEARCH_URL = BASE_URL + "/content/sih/en/search.html"

    # Stable internal identifier of the "West Bengal" filter option on
    # the portal. If the portal ever rotates this ID we'll need to
    # re-discover via label-text match; see `_find_wb_checkbox_via_label`.
    WB_STATE_ID = "5f48ce592a9bb065cdf9fb40"

    MAX_LOAD_MORE_CLICKS = 80   # safety cap — WB has ~500-1500 startups total
    LOAD_MORE_WAIT_SECONDS = 8  # how long to wait for cards to append

    def __init__(self, config, last_scrape_date=None):
        self.config = config
        self.last_scrape_date = last_scrape_date
        self.driver = None
        # Pan-India by default. Set config.startup_india_state = "West Bengal"
        # (or any other state name as it appears on the portal) to filter
        # results to that state only. Empty string / unset = no filter.
        self.state_filter = (
            (config.get("startup_india_state") or "").strip()
        )

    # ------------------------------------------------------------------
    # Driver lifecycle
    # ------------------------------------------------------------------
    def _get_driver(self):
        if self.driver is None:
            options = Options()
            if self.config.get("headless", True):
                options.add_argument("--headless")
            options.add_argument("--no-sandbox")
            options.add_argument("--disable-dev-shm-usage")
            options.add_argument("--disable-gpu")
            options.add_argument("--window-size=1920,1080")
            options.add_argument("--disable-blink-features=AutomationControlled")
            options.add_argument(
                "--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0 Safari/537.36"
            )
            self.driver = webdriver.Chrome(options=options)
            self.driver.set_page_load_timeout(
                max(90, self.config.get("page_load_timeout", 30))
            )
        return self.driver

    def close(self):
        if self.driver:
            try:
                self.driver.quit()
            except Exception:
                pass
            self.driver = None

    # ------------------------------------------------------------------
    # Main entry
    # ------------------------------------------------------------------
    def scrape(self):
        leads = []
        try:
            driver = self._get_driver()
        except Exception as e:
            logger.error(f"Startup India: driver init failed: {e}")
            return []

        try:
            # 1. Load the search page (no query params — filter is set via DOM)
            driver.get(self.SEARCH_URL)

            # 2. Wait for the search page to finish bootstrapping. If
            #    we're filtering by state we need the state-filter
            #    checkboxes to be present; if pan-India we just need
            #    the search-card container to start populating.
            try:
                WebDriverWait(driver, 45).until(
                    lambda d: (
                        len(d.find_elements(By.CSS_SELECTOR, ".search-card")) > 0
                        or self._try_find_state_checkbox(d) is not None
                        or "ERROR: The request could not be satisfied" in d.page_source
                    )
                )
            except TimeoutException:
                logger.error(
                    "Startup India: search page never finished bootstrapping "
                    "within 45s — likely CloudFront throttling"
                )
                return []

            if "ERROR: The request could not be satisfied" in driver.page_source:
                logger.error(
                    "Startup India: CloudFront blocked this request — IP is "
                    "rate-limited or on the WAF denylist. Scraper returns []. "
                    "Retry from a different IP (e.g., GitHub Actions runner)."
                )
                return []

            # 3. Apply state filter if one is configured. Otherwise scrape
            #    pan-India (the default search has no state filter).
            if self.state_filter:
                cb = self._try_find_state_checkbox(driver, self.state_filter)
                if cb is None:
                    logger.error(
                        f"Startup India: could not locate filter checkbox "
                        f"for state '{self.state_filter}' in the rendered "
                        f"DOM. Portal layout may have changed."
                    )
                    return []
                try:
                    driver.execute_script("arguments[0].click();", cb)
                except Exception as e:
                    logger.error(
                        f"Startup India: state-checkbox click failed: {e}"
                    )
                    return []
                # Let the filter apply
                time.sleep(6)
                logger.info(
                    f"Startup India: applied state filter '{self.state_filter}'"
                )
            else:
                logger.info(
                    "Startup India: no state filter configured — scraping "
                    "pan-India (most-recent startups first)"
                )
                # Still give the page a moment to render initial cards
                time.sleep(4)

            # 5. Click "Load More" until exhausted (each click appends 9 cards)
            self._load_all_pages(driver)

            # 6. Parse the fully-loaded page
            leads = self._parse_all_cards(driver.page_source)

        except Exception as e:
            logger.error(
                f"Startup India: scrape failed with {type(e).__name__}: {e}"
            )
        finally:
            self.close()

        logger.info(f"Startup India: {len(leads)} startups scraped")
        return leads

    # ------------------------------------------------------------------
    # DOM helpers
    # ------------------------------------------------------------------
    def _try_find_state_checkbox(self, driver, state_name=None):
        """Locate a state-filter checkbox.

        - state_name=None  -> return ANY state checkbox (used as a
          'page is ready' signal during bootstrap wait).
        - state_name="West Bengal" (or any other state) -> return that
          specific state's checkbox via its label text.

        Special-case WB: we keep the known stable internal ID as a fast-
        path lookup since we hard-coded it for the WB-only era.
        """
        # Fast path for WB (known stable ID)
        if state_name and state_name.strip().lower() == "west bengal":
            try:
                el = driver.find_element(
                    By.CSS_SELECTOR,
                    f'input[type=checkbox][value="{self.WB_STATE_ID}"]',
                )
                if el:
                    return el
            except NoSuchElementException:
                pass

        # Label-text match — works for any state
        if state_name:
            xp = (
                f"//label[.//span[normalize-space(text())="
                f"'{state_name}']]//input[@type='checkbox']"
            )
            try:
                return driver.find_element(By.XPATH, xp)
            except NoSuchElementException:
                return None

        # No specific state — return ANY visible state checkbox
        # (used as a "filter UI loaded" probe during bootstrap)
        try:
            return driver.find_element(
                By.CSS_SELECTOR, "input[type=checkbox]"
            )
        except NoSuchElementException:
            return None

    def _load_all_pages(self, driver):
        """Repeatedly click the Load More button until it disappears
        (display:none), the card count plateaus, or the safety cap."""
        prev_card_count = 0
        stalls = 0
        for click_i in range(self.MAX_LOAD_MORE_CLICKS):
            # Is the Load More button still visible / present?
            try:
                btn = driver.find_element(By.ID, "loadmoreicon")
            except NoSuchElementException:
                logger.info(
                    "Startup India: Load More button disappeared — "
                    "assumed end of list"
                )
                break

            parent_style = (
                btn.find_element(By.XPATH, "..").get_attribute("style") or ""
            )
            if "display: none" in parent_style.replace(" ", ""):
                logger.info(
                    "Startup India: Load More parent hidden — end of list"
                )
                break

            try:
                driver.execute_script("arguments[0].click();", btn)
            except Exception as e:
                logger.warning(
                    f"Startup India: Load More click {click_i + 1} failed: {e}"
                )
                break

            time.sleep(self.LOAD_MORE_WAIT_SECONDS)

            current_count = len(driver.find_elements(By.CSS_SELECTOR, ".search-card"))
            if current_count <= prev_card_count:
                stalls += 1
                if stalls >= 2:
                    logger.info(
                        f"Startup India: card count plateaued at "
                        f"{current_count} after click {click_i + 1}; "
                        f"assuming end of list"
                    )
                    break
            else:
                stalls = 0
                logger.info(
                    f"Startup India: clicked Load More "
                    f"[{click_i + 1}/{self.MAX_LOAD_MORE_CLICKS}] — "
                    f"cards now {current_count}"
                )
            prev_card_count = current_count

    # ------------------------------------------------------------------
    # HTML -> lead dicts
    # ------------------------------------------------------------------
    def _parse_all_cards(self, html):
        soup = BeautifulSoup(html, "lxml")
        cards = soup.select(".search-card")
        leads = []
        seen_urls = set()
        for card in cards:
            lead = self._card_to_lead(card)
            if not lead:
                continue
            url_key = lead.get("startup_url") or lead["id"]
            if url_key in seen_urls:
                continue
            seen_urls.add(url_key)
            leads.append(lead)
        return leads

    def _card_to_lead(self, card):
        """Map one .search-card element to our standard lead dict."""
        # Name — inside h3 under .events-details
        name_el = card.select_one("h3")
        name = name_el.get_text(strip=True) if name_el else ""
        if not name:
            return None

        # Profile URL
        link = card.select_one("a.img-wrap")
        profile_url = ""
        startup_token = ""
        if link and link.get("href"):
            href = link["href"]
            profile_url = (
                href if href.startswith("http") else self.BASE_URL + href
            )
            # Profile URLs look like .../profile.Startup.XYZ.html — grab XYZ
            m = re.search(r"profile\.\w+\.([A-Za-z0-9]+)\.html", href)
            if m:
                startup_token = m.group(1)

        # Stage — first .highlighted-text
        stage_el = card.select_one(".highlighted-text")
        stage = stage_el.get_text(strip=True) if stage_el else ""

        # Location — two spans in .location for city + state.
        # Default empty (NOT "West Bengal" — pan-India now), the card's
        # own location element will fill in the actual state per startup.
        city = ""
        state = ""
        loc = card.select_one(".location")
        if loc:
            spans = loc.select("span")
            if len(spans) >= 2:
                city = spans[0].get_text(strip=True).rstrip(",").strip()
                state = spans[1].get_text(strip=True)
            elif len(spans) == 1:
                # Only one span — fall back to splitting by comma
                raw = spans[0].get_text(strip=True)
                if "," in raw:
                    parts = [p.strip() for p in raw.split(",", 1)]
                    city, state = parts[0], parts[1] if len(parts) > 1 else state

        # Sector — inside .dept
        dept_el = card.select_one(".dept")
        sector = dept_el.get_text(strip=True) if dept_el else ""

        startup_id = startup_token or re.sub(
            r"[^A-Za-z0-9]+", "_", name.lower()
        )[:80]

        return {
            "id":              startup_id,
            "company_name":    name[:200],
            "company":         name[:200],
            "promoter_name":   "",  # not on search card
            "sector":          sector[:80],
            "industry":        "",  # portal conflates industry/sector on cards
            "state":           state[:40],
            "city":            city[:80],
            "stage":           stage[:40],
            "recognised_on":   "",  # not shown on search card
            "startup_url":     profile_url,
            "project_url":     profile_url,
            "source":          "startup_india",
            "scrape_date":     datetime.now().strftime("%Y-%m-%d"),
            "is_new":          False,
            "scored_priority": 0,
            "promoter_email":  "",
            "promoter_mobile": "",
        }
