"""
News Scraper — pulls headlines + summaries from Indian business RSS feeds.

This scraper doesn't do AI classification itself — it just fetches raw
articles. Downstream the news_classifier uses Groq to tag each article
as LEAD / REGULATORY / OPPORTUNITY / NOT_RELEVANT.

Sources are plain RSS (no auth, no scraping), so this is ToS-safe and
reliable. When a feed is temporarily down, we log and skip — empty
results from this scraper don't wipe anything downstream because
the sheet writer has a preserve-on-empty guard.
"""

import logging
import re
import time
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime

import requests

logger = logging.getLogger(__name__)

# Known-good public RSS feeds for Indian business news as of 2026-04-17.
# If a feed goes stale / 404s, the scraper skips it and continues — add
# new ones or remove dead ones here without code changes.
DEFAULT_FEEDS = [
    # Economic Times — reliable, updated minute-by-minute
    ("Economic Times — Top Stories",
     "https://economictimes.indiatimes.com/rssfeedstopstories.cms"),
    ("Economic Times — Markets",
     "https://economictimes.indiatimes.com/markets/rssfeeds/1977021501.cms"),
    ("Economic Times — Economy",
     "https://economictimes.indiatimes.com/news/economy/rssfeeds/1373380680.cms"),
    # Business Standard — may return HTTP 403 to common UAs; we log + skip.
    ("Business Standard — Top Stories",
     "https://www.business-standard.com/rss/home_page_top_stories.rss"),
    ("Business Standard — Companies",
     "https://www.business-standard.com/rss/companies-101.rss"),
    # Livemint — companies/markets. Uses an odd feed structure but parses OK.
    ("Livemint — Companies",
     "https://www.livemint.com/rss/companies"),
    ("Livemint — Markets",
     "https://www.livemint.com/rss/markets"),
    # Times of India Business
    ("Times of India — Business",
     "https://timesofindia.indiatimes.com/rssfeeds/1898055.cms"),
    # Financial Express — corporate desk
    ("Financial Express — Industry",
     "https://www.financialexpress.com/about/industry/feed/"),
    # Note: Moneycontrol RSS feeds were deprecated (stale since mid-2024
    # as of this writing). Dropped — add any live replacement here.
]


class NewsScraper:
    """Fetches business news from configured RSS feeds, returns a flat list
    of article dicts."""

    def __init__(self, config, last_scrape_date=None):
        self.config = config
        self.last_scrape_date = last_scrape_date
        # How many days back to look for articles. RSS feeds typically carry
        # the last 24-72 hours of items; bigger lookback just means we might
        # re-surface articles we already saw (dedup handles that).
        self.lookback_days = int(self.config.get("news_lookback_days", 2))
        self.feeds = self.config.get("news_feeds") or DEFAULT_FEEDS
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent":
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/122.0 Safari/537.36",
            "Accept": "application/rss+xml, application/xml, text/xml",
        })

    def close(self):
        try:
            self.session.close()
        except Exception:
            pass

    # ------------------------------------------------------------------
    def scrape(self):
        articles = []
        cutoff = datetime.utcnow() - timedelta(days=self.lookback_days)

        for source_name, feed_url in self.feeds:
            try:
                n = self._scrape_one_feed(source_name, feed_url, cutoff, articles)
                logger.info(f"News: {source_name}: {n} articles fetched")
                time.sleep(0.3)
            except Exception as e:
                logger.warning(
                    f"News: {source_name} failed: {type(e).__name__}: {e}"
                )

        logger.info(
            f"News: {len(articles)} total articles from "
            f"{len(self.feeds)} feeds (lookback {self.lookback_days}d)"
        )
        return articles

    # ------------------------------------------------------------------
    def _scrape_one_feed(self, source_name, feed_url, cutoff, out):
        """Fetch one RSS feed, parse items, append to `out`."""
        try:
            r = self.session.get(feed_url, timeout=(10, 30))
        except Exception as e:
            logger.warning(f"News: {source_name}: HTTP error: {e}")
            return 0
        if r.status_code != 200:
            logger.warning(f"News: {source_name}: HTTP {r.status_code}")
            return 0

        # Parse RSS with regex instead of pulling in feedparser — keeps the
        # dependency surface small and covers both RSS 2.0 and Atom.
        items = re.findall(r"<item[\s>].*?</item>", r.text, re.DOTALL | re.IGNORECASE)
        if not items:
            items = re.findall(r"<entry[\s>].*?</entry>", r.text, re.DOTALL | re.IGNORECASE)
        count = 0
        for raw in items:
            article = self._parse_item(raw, source_name)
            if not article:
                continue
            # Date-filter
            art_dt = article.get("_parsed_date")
            if art_dt and art_dt < cutoff:
                continue
            out.append(article)
            count += 1
        return count

    def _parse_item(self, raw, source_name):
        """Extract headline / summary / link / date from a single RSS item."""
        title = self._extract_tag(raw, "title")
        link = self._extract_tag(raw, "link")
        description = (
            self._extract_tag(raw, "description")
            or self._extract_tag(raw, "summary")
            or self._extract_tag(raw, "content")
        )
        pub_raw = (
            self._extract_tag(raw, "pubDate")
            or self._extract_tag(raw, "published")
            or self._extract_tag(raw, "updated")
            or self._extract_tag(raw, "dc:date")
        )
        if not title:
            return None

        # Clean up HTML entities and tags from description
        description = self._strip_html(description)
        title = self._strip_html(title)

        # Parse date — RFC 2822 (RSS) or ISO 8601 (Atom)
        parsed_date = None
        if pub_raw:
            try:
                parsed_date = parsedate_to_datetime(pub_raw).replace(tzinfo=None)
            except Exception:
                try:
                    parsed_date = datetime.fromisoformat(
                        pub_raw.replace("Z", "+00:00")
                    ).replace(tzinfo=None)
                except Exception:
                    pass

        # Build an ID stable across runs: hash of link if we have one,
        # else a normalized title.
        if link:
            id_source = link.strip()
        else:
            id_source = re.sub(r"\s+", " ", title.lower().strip())[:200]
        article_id = "news_" + re.sub(r"[^A-Za-z0-9]+", "_", id_source)[:100]

        return {
            "id": article_id,
            "headline": title[:300],
            "summary": (description or "")[:1500],
            "url": link or "",
            "source_name": source_name,
            "published": (
                parsed_date.strftime("%Y-%m-%d %H:%M") if parsed_date else ""
            ),
            "_parsed_date": parsed_date,    # kept for downstream filtering
            "scrape_date": datetime.now().strftime("%Y-%m-%d"),
        }

    @staticmethod
    def _extract_tag(raw, tag):
        """Extract the inner text of <tag>...</tag>, handling both CDATA
        and plain text. Tolerates whitespace between ]]> and </tag> (ET
        RSS feeds have a trailing space there that trips naive regex)."""
        # CDATA form — allow whitespace between ]]> and closing tag.
        m = re.search(
            rf"<{tag}[^>]*><!\[CDATA\[(.*?)\]\]>\s*</{tag}>",
            raw,
            re.DOTALL | re.IGNORECASE,
        )
        if m:
            return m.group(1).strip()
        # Self-closing or plain form
        m = re.search(
            rf"<{tag}[^>]*>(.*?)</{tag}>", raw, re.DOTALL | re.IGNORECASE
        )
        if m:
            return m.group(1).strip()
        # Atom <link href="..."/> form
        if tag == "link":
            m = re.search(
                r"<link[^>]*href=[\"']([^\"']+)[\"'][^>]*/?>", raw, re.IGNORECASE
            )
            if m:
                return m.group(1).strip()
        return ""

    @staticmethod
    def _strip_html(text):
        """Strip HTML tags + decode common entities."""
        if not text:
            return ""
        text = re.sub(r"<[^>]+>", " ", text)
        for entity, char in [
            ("&amp;", "&"), ("&quot;", '"'), ("&apos;", "'"),
            ("&lt;", "<"), ("&gt;", ">"), ("&nbsp;", " "),
            ("&#39;", "'"), ("&ldquo;", '"'), ("&rdquo;", '"'),
            ("&rsquo;", "'"), ("&lsquo;", "'"), ("&mdash;", "—"),
            ("&ndash;", "–"), ("&hellip;", "..."),
        ]:
            text = text.replace(entity, char)
        text = re.sub(r"\s+", " ", text).strip()
        return text
