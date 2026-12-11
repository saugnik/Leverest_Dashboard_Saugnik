"""
Outreach Agent — for each lead:
  1. Finds the company's website (DuckDuckGo HTML search, no API needed).
  2. Scrapes the homepage + /contact + /about for public email addresses.
  3. Uses Groq (Llama 3.3 70B) to rank the emails by likely-SPOC-ness
     AND to draft a personalized outreach email for Leverest Financial.
  4. Returns a list of outreach-ready dicts.

Everything here is free: DuckDuckGo HTML, standard HTTP, Groq free tier.
No Hunter / Apollo / paid email-finder APIs.

Intentional design choices:
  - Process only NEW leads from a run (not the entire DB every time) so
    the run stays bounded.
  - Per-lead cap (default 50) so a first bootstrap run doesn't take 6 hours.
  - Cache website discovery per company name for one run — same company
    appearing in multiple sources (rare but possible) doesn't double-hit.
  - Respect robots: 1.5 s between site fetches, 0.6 s between Groq calls.
  - NO automatic sending. This agent ONLY drafts; the user reviews in
    the "Outreach Queue" tab and marks APPROVED → a later-phase sender
    will pick up only APPROVED rows.
"""

import json
import logging
import os
import re
import time
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

# Generic / role-based mailboxes that are almost never the right person
# for a financial-services pitch. We still keep them, but rank them low.
_GENERIC_EMAIL_PREFIXES = {
    "info", "contact", "enquiry", "enquiries", "support", "help",
    "admin", "webmaster", "postmaster", "noreply", "no-reply",
    "hello", "hi", "mail", "office", "reception", "team",
    "feedback", "marketing", "sales",
}

# Likely-SPOC prefixes for a corporate-finance pitch.
_VALUABLE_PREFIXES = {
    "cfo", "finance", "fin", "accounts", "treasury", "md",
    "managing.director", "director", "ceo", "coo", "founder",
    "chairman", "investor.relations", "ir",
}

EMAIL_RE = re.compile(
    r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b"
)

# Trailing file extensions that get falsely matched as email TLDs —
# most commonly Retina image filenames like "image@2x.png". Used to
# filter out non-email regex hits.
_EMAIL_FALSE_TLDS = (
    ".jpg", ".jpeg", ".png", ".gif", ".svg", ".webp", ".bmp", ".ico",
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".zip", ".mp4", ".mp3",
)


class OutreachAgent:
    def __init__(self, config):
        self.config = config
        self.max_leads_per_run = int(
            config.get("outreach_max_leads_per_run", 50)
        )
        self.groq_model = config.get(
            "groq_model", "llama-3.3-70b-versatile"
        )
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent":
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/122.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,*/*;q=0.9",
        })
        self.timeout = (10, 25)
        self._website_cache = {}   # company_name -> website_url
        self._groq = None
        # Note: paid-API email waterfall (Apollo / Hunter / Snov etc.)
        # lives in processors/poc_enrichment.py and runs as the [7/7]
        # step AFTER this OutreachAgent. We just do the cheap stuff
        # here: discover the company website, scrape generic emails
        # off /contact / /about, scrape a phone number. POCEnricher
        # then takes over to find named decision-maker contacts.

    def close(self):
        try:
            self.session.close()
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Groq lazy init — same pattern as news_classifier.py
    # ------------------------------------------------------------------
    def _groq_client(self):
        if self._groq is not None:
            return self._groq
        key = os.environ.get("GROQ_API_KEY")
        if not key:
            logger.warning(
                "Outreach: GROQ_API_KEY not set — will scrape emails but "
                "skip AI ranking / drafting. Set it in .env or CI Secrets."
            )
            return None
        try:
            from groq import Groq
            self._groq = Groq(api_key=key)
            return self._groq
        except Exception as e:
            logger.error(f"Outreach: Groq init failed: {e}")
            return None

    # ------------------------------------------------------------------
    # Main entry: enrich leads in place (adds 'website', 'spoc_email',
    # 'all_spoc_emails' to each lead dict) so downstream sheet writers
    # can show them as columns.
    # ------------------------------------------------------------------
    def enrich_leads_in_place(self, leads):
        """Mutates `leads` — adds website + spoc_email + all_spoc_emails
        fields to each. Processes at most `max_leads_per_run` total (new
        leads prioritised). Safe to call on the combined lead list from
        all scrapers; we dedup by company name so the same company across
        different sources isn't looked up twice."""
        if not leads:
            return leads

        # Process any lead that doesn't already have a website/email
        # filled in on its dict (the sheet is overwritten every run,
        # so "previously enriched" doesn't help — each scrape returns
        # leads with empty website/spoc_email fields). NEW leads and
        # higher-priority leads go to the front of the queue so they
        # get enriched first when the per-run cap is binding.
        candidates = [
            l for l in leads
            if not l.get("spoc_email") and not l.get("website")
        ]
        candidates.sort(
            key=lambda l: (
                0 if l.get("is_new") else 1,
                -int(l.get("scored_priority") or 0),
            )
        )
        to_process = candidates[: self.max_leads_per_run]

        # Dedup by normalised company name so processing L&T from RERA
        # and L&T from News doesn't cost 2 API calls.
        by_company = {}
        for lead in to_process:
            company = self._lead_company_name(lead)
            if not company:
                continue
            by_company.setdefault(company.lower(), []).append(lead)

        logger.info(
            f"Outreach: {len(leads)} total leads | {len(candidates)} new+unenriched | "
            f"{len(by_company)} unique companies to look up (cap={self.max_leads_per_run})"
        )

        processed = 0
        for company_lower, group in by_company.items():
            sample = group[0]
            try:
                website, emails, phone = self._discover(sample)
                best = emails[0] if emails else ""
                all_str = ", ".join(emails[:10])
                # Apply to every lead of this company (RERA + News etc.)
                for l in group:
                    l["website"] = website
                    l["spoc_email"] = best
                    l["all_spoc_emails"] = all_str
                    l["spoc_phone"] = phone
                processed += len(group)
            except Exception as e:
                logger.warning(
                    f"Outreach: enrichment failed for '{sample.get('company') or sample.get('company_name')}': "
                    f"{type(e).__name__}: {e}"
                )
            if (processed % 10) == 0 and processed:
                logger.info(f"Outreach: enriched {processed} lead(s)")
            time.sleep(0.4)

        logger.info(f"Outreach: finished — enriched {processed} leads")
        return leads

    def _discover(self, lead):
        """Given a lead, find its website + generic emails + phone.
        Returns (website_url, [ranked emails], phone_or_empty).

        We scrape the public website (homepage + ~30 known contact-page
        URL patterns). Named-POC discovery via paid APIs lives in the
        downstream POCEnricher step — keeping this module's job small."""
        company = self._lead_company_name(lead)
        if not company:
            return "", [], ""
        website = self._find_company_website(company)
        if not website:
            return "", [], ""
        emails, _scraped = self._scrape_emails(website)
        phone = self._scrape_phone(website)
        return website, emails, phone

    @staticmethod
    def _lead_company_name(lead):
        return (
            lead.get("company")
            or lead.get("company_name")
            or lead.get("industry_name")    # WBPCB field
            or lead.get("applicant_name")
            or lead.get("promoter_name")
            or ""
        ).strip()

    # ------------------------------------------------------------------
    # Per-lead pipeline
    # ------------------------------------------------------------------
    def _process_one(self, lead):
        # Normalise company name across sources (RERA uses 'company',
        # Startup India uses 'company_name', news uses 'company').
        company = (
            lead.get("company")
            or lead.get("company_name")
            or lead.get("promoter_name")
            or lead.get("applicant_name")
            or ""
        ).strip()
        if not company:
            return None

        # 1. Find the company website
        website = self._find_company_website(company)
        if not website:
            logger.debug(f"Outreach: no website found for '{company}'")
            return self._minimal_entry(lead, company, website="", emails=[])

        # 2. Scrape emails from homepage + /contact + /about
        emails, scraped_text = self._scrape_emails(website)

        # 3. Groq-rank + draft (skips gracefully if no key)
        best_email, ai_draft, ai_subject, ai_summary = \
            self._rank_and_draft(lead, company, website, emails, scraped_text)

        return {
            "company":         company,
            "source":          lead.get("source", ""),
            "source_context":  self._source_context_line(lead),
            "website":         website,
            "best_email":      best_email or (emails[0] if emails else ""),
            "all_emails":      ", ".join(emails),
            "ai_summary":      ai_summary,
            "ai_subject":      ai_subject,
            "ai_body":         ai_draft,
            "status":          "DRAFT",
            "generated_at":    time.strftime("%Y-%m-%d %H:%M"),
        }

    @staticmethod
    def _minimal_entry(lead, company, website, emails):
        """Entry used when we couldn't find a website or emails. Still
        goes into the sheet so you can see which leads need manual follow-
        up — don't drop them silently."""
        return {
            "company":         company,
            "source":          lead.get("source", ""),
            "source_context":  OutreachAgent._source_context_line(lead),
            "website":         website,
            "best_email":      emails[0] if emails else "",
            "all_emails":      ", ".join(emails),
            "ai_summary":      "",
            "ai_subject":      "",
            "ai_body":         "",
            "status":          "NO_EMAIL" if not emails else "DRAFT",
            "generated_at":    time.strftime("%Y-%m-%d %H:%M"),
        }

    @staticmethod
    def _source_context_line(lead):
        """One-line context about why this lead matters, for the AI and
        for the reviewer scanning the sheet."""
        src = lead.get("source", "")
        if src == "rera":
            return (
                f"RERA registration — {lead.get('project_name', '')} | "
                f"Reg #{lead.get('registration_no', '')} | "
                f"Cost: {lead.get('project_cost') or 'n/a'}"
            )
        if src == "parivesh":
            return (
                f"Parivesh {lead.get('clearance_type', '')} — "
                f"{lead.get('project_name', '')} | "
                f"Sector: {lead.get('sector', '')}"
            )
        if src == "wbpcb":
            return (
                f"WBPCB {lead.get('category', '')} consent granted — "
                f"{lead.get('industry_name', '')} | "
                f"{lead.get('district', '')}"
            )
        if src == "startup_india":
            return (
                f"DIPP-recognised startup — {lead.get('stage', '')} stage | "
                f"{lead.get('sector', '')} | {lead.get('city', '')}"
            )
        if src == "news":
            return (
                f"News: {lead.get('category', '')} — "
                f"{lead.get('headline', '')[:120]}"
            )
        return str(src)

    # ------------------------------------------------------------------
    # Company-website discovery: DuckDuckGo → fallback to Groq-guess
    # ------------------------------------------------------------------
    def _find_company_website(self, company_name):
        """Chain of strategies:
             1. DuckDuckGo HTML POST search (best quality when it works)
             2. Fall back to Groq-guessing the domain, verified by HTTP fetch
        DDG can rate-limit aggressively; the Groq fallback keeps the
        agent functional in those cases."""
        cached = self._website_cache.get(company_name.lower())
        if cached is not None:
            return cached

        # --- Strategy 1: DuckDuckGo HTML POST ---
        website = self._ddg_search_site(company_name)
        if not website:
            # --- Strategy 2: ask Groq + verify by fetch ---
            website = self._groq_guess_site(company_name)

        self._website_cache[company_name.lower()] = website or ""
        return website or ""

    def _ddg_search_site(self, company_name):
        query = f"{company_name} India official website"
        try:
            r = self.session.post(
                "https://html.duckduckgo.com/html/",
                data={"q": query, "kl": "in-en"},
                timeout=self.timeout,
            )
        except Exception:
            return ""
        if r.status_code != 200:
            return ""  # 202 = DDG rate-limited / JS-challenge; caller falls back
        soup = BeautifulSoup(r.text, "lxml")
        results = soup.select("a.result__a")
        bad_domains = (
            "facebook.com", "linkedin.com", "twitter.com", "x.com",
            "youtube.com", "wikipedia.org", "indiamart.com",
            "justdial.com", "tradeindia.com", "zaubacorp.com",
            "instafinancials.com", "tofler.in",
        )
        for a in results[:5]:
            href = a.get("href", "")
            if not href:
                continue
            if "/l/?" in href:
                from urllib.parse import parse_qs, urlparse as _u, unquote
                q = parse_qs(_u(href).query).get("uddg", [""])[0]
                href = unquote(q) if q else href
            parsed = urlparse(href)
            if not parsed.netloc:
                continue
            if any(bd in parsed.netloc for bd in bad_domains):
                continue
            time.sleep(1.2)  # polite pacing on DDG
            return f"{parsed.scheme}://{parsed.netloc}"
        return ""

    def _groq_guess_site(self, company_name):
        """Ask Groq to guess the most likely domain, then verify by
        fetching it. Only accepts if the HTTP response is 2xx/3xx with
        actual HTML content — prevents accepting hallucinated domains."""
        groq = self._groq_client()
        if groq is None:
            return ""
        prompt = (
            f"What is the most likely official website domain for the "
            f"Indian company '{company_name}'? Respond with ONLY the "
            f"domain (e.g. 'rdbindia.com'), no protocol, no path, no "
            f"explanation. If you genuinely don't know, respond with "
            f"the single word 'unknown'."
        )
        try:
            resp = groq.chat.completions.create(
                model=self.groq_model,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.2,
                max_tokens=40,
            )
            guess = (resp.choices[0].message.content or "").strip().lower()
        except Exception:
            return ""
        # Clean up the guess — strip protocol, path, quotes
        guess = re.sub(r"^https?://", "", guess)
        guess = guess.split("/")[0].strip("\"' .,()")
        if (not guess) or guess == "unknown" or " " in guess or "." not in guess:
            return ""
        # Verify by fetching — try www/naked AND alternate TLDs.
        # Indian companies often use .in / .co.in when .com is taken,
        # so if the .com guess fails we try these too.
        base = guess
        # If the guess ends in a common TLD, also try alternates.
        alts = [base]
        for ext in (".com", ".net", ".org"):
            if base.endswith(ext):
                stem = base[:-len(ext)]
                alts.extend([f"{stem}.in", f"{stem}.co.in"])
                break
        candidates = []
        for b in alts:
            candidates.extend([f"https://www.{b}", f"https://{b}"])

        for candidate in candidates:
            try:
                r = self.session.get(
                    candidate, timeout=(10, 15), allow_redirects=True,
                )
                if 200 <= r.status_code < 400 and "text/html" in r.headers.get("content-type", ""):
                    parsed = urlparse(r.url)
                    return f"{parsed.scheme}://{parsed.netloc}"
            except Exception:
                continue
        return ""

    # ------------------------------------------------------------------
    # Scrape emails from homepage + /contact + /about
    # ------------------------------------------------------------------
    def _scrape_emails(self, website):
        """Returns (dedup'd list of emails, concatenated scraped text
        for Groq context)."""
        if not website:
            return [], ""

        # Expanded page coverage (Phase C). Indian company sites scatter
        # contact info across wildly different URL conventions. Cost of
        # checking 30 paths is ~1 sec per site (most 404 quickly), so
        # the trade-off favors thorough coverage. We also crawl team /
        # leadership pages because director emails are often listed
        # alongside their photos.
        pages_to_try = [
            website,
            # Contact pages
            urljoin(website + "/", "contact"),
            urljoin(website + "/", "contact-us"),
            urljoin(website + "/", "contactus"),
            urljoin(website + "/", "contact-us.html"),
            urljoin(website + "/", "contact.html"),
            urljoin(website + "/", "contact.php"),
            urljoin(website + "/", "reach-us"),
            urljoin(website + "/", "reachus"),
            urljoin(website + "/", "get-in-touch"),
            urljoin(website + "/", "getintouch"),
            urljoin(website + "/", "enquiry"),
            urljoin(website + "/", "connect"),
            urljoin(website + "/", "connect-with-us"),
            # About / company pages
            urljoin(website + "/", "about"),
            urljoin(website + "/", "about-us"),
            urljoin(website + "/", "aboutus"),
            urljoin(website + "/", "about.html"),
            urljoin(website + "/", "company"),
            urljoin(website + "/", "company-profile"),
            urljoin(website + "/", "imprint"),
            # Investor pages
            urljoin(website + "/", "investor-relations"),
            urljoin(website + "/", "investors"),
            urljoin(website + "/", "investor"),
            # Team / leadership — emails of named decision-makers often
            # appear alongside their photos here
            urljoin(website + "/", "team"),
            urljoin(website + "/", "our-team"),
            urljoin(website + "/", "leadership"),
            urljoin(website + "/", "management"),
            urljoin(website + "/", "people"),
            urljoin(website + "/", "founders"),
            urljoin(website + "/", "directors"),
            urljoin(website + "/", "board"),
        ]

        seen = set()
        emails = []
        combined_text = ""
        for url in pages_to_try:
            try:
                # Default verify=True; companies generally have valid certs.
                # If a handful error out, we just skip that page — no
                # need to blanket-disable verification.
                r = self.session.get(url, timeout=self.timeout)
            except Exception:
                continue
            if r.status_code != 200 or not r.text:
                continue
            # Extract emails from raw HTML (catches mailto: + text)
            for m in EMAIL_RE.findall(r.text):
                m_lower = m.lower()
                # Skip Retina image filenames and other file-ext false positives
                if any(m_lower.endswith(ext) for ext in _EMAIL_FALSE_TLDS):
                    continue
                if m_lower in seen:
                    continue
                seen.add(m_lower)
                emails.append(m)
            # Pull plain text from page for Groq context (only first page
            # to keep the prompt bounded)
            if not combined_text:
                soup = BeautifulSoup(r.text, "lxml")
                for bad in soup(["script", "style", "noscript"]):
                    bad.decompose()
                combined_text = (
                    re.sub(r"\s+", " ", soup.get_text(" ", strip=True))[:3000]
                )
            time.sleep(0.4)

        # Sort: valuable prefixes first, generic last
        def _rank(email):
            local = email.split("@", 1)[0].lower()
            if any(v in local for v in _VALUABLE_PREFIXES):
                return 0
            if local in _GENERIC_EMAIL_PREFIXES:
                return 2
            return 1
        emails.sort(key=_rank)
        return emails, combined_text

    # ------------------------------------------------------------------
    # Phone-number scraper (Phase C)
    # ------------------------------------------------------------------
    def _scrape_phone(self, website):
        """Pull the most likely contact phone number from the homepage +
        /contact pages. Returns "" if nothing convincing.

        Indian mobile pattern: 10 digits starting 6-9, optionally with
        +91 / 91 / 0 prefix, optionally with separators (space, hyphen)."""
        if not website:
            return ""
        # Reuse the same set of likely contact pages
        from urllib.parse import urljoin
        candidates_to_check = [
            website,
            urljoin(website + "/", "contact"),
            urljoin(website + "/", "contact-us"),
            urljoin(website + "/", "about-us"),
        ]
        for url in candidates_to_check:
            try:
                r = self.session.get(url, timeout=self.timeout)
            except Exception:
                continue
            if r.status_code != 200 or not r.text:
                continue

            text = r.text
            # Decode tel: links first — most explicit
            tel_match = re.search(
                r'href=[\'"]tel:([\+\d\-\s\(\)]+)[\'"]', text, re.IGNORECASE
            )
            if tel_match:
                phone = self._normalise_phone(tel_match.group(1))
                if phone:
                    return phone

            # Strip HTML and search the plain text
            from bs4 import BeautifulSoup
            try:
                soup = BeautifulSoup(text, "lxml")
                for bad in soup(["script", "style", "noscript"]):
                    bad.decompose()
                plain = soup.get_text(" ", strip=True)
            except Exception:
                plain = re.sub(r"<[^>]+>", " ", text)

            # Indian mobile: optional +91/91/0 prefix, then 10 digits
            # starting 6-9. Allow hyphen/space inside.
            patterns = [
                r"\+91[\s\-]?[6-9]\d{2}[\s\-]?\d{3}[\s\-]?\d{4}",
                r"\b91[\s\-]?[6-9]\d{2}[\s\-]?\d{3}[\s\-]?\d{4}\b",
                r"(?<![\d])[6-9]\d{4}[\s\-]\d{5}(?![\d])",
                r"(?<![\d])[6-9]\d{2}[\s\-]\d{3}[\s\-]\d{4}(?![\d])",
                r"(?<![\d])[6-9]\d{9}(?![\d])",
            ]
            for pat in patterns:
                m = re.search(pat, plain)
                if m:
                    phone = self._normalise_phone(m.group(0))
                    if phone:
                        return phone
            time.sleep(0.3)
        return ""

    @staticmethod
    def _normalise_phone(raw):
        """Clean a matched phone candidate. Drops leading 0s/91/+91 and
        keeps only the canonical 10-digit form so dedup works."""
        if not raw:
            return ""
        digits = re.sub(r"\D+", "", raw)
        # Strip 0/91/+91 country prefixes
        if digits.startswith("91") and len(digits) == 12:
            digits = digits[2:]
        if digits.startswith("0") and len(digits) == 11:
            digits = digits[1:]
        if len(digits) != 10 or digits[0] not in "6789":
            return ""
        return f"+91 {digits[:5]} {digits[5:]}"

    # ------------------------------------------------------------------
    # Groq: pick best email + draft outreach
    # ------------------------------------------------------------------
    def _rank_and_draft(self, lead, company, website, emails, scraped_text):
        """Returns (best_email, body, subject, summary) — blanks if Groq
        is unavailable."""
        groq = self._groq_client()
        if groq is None:
            return "", "", "", ""

        # Trim the context so the prompt never exceeds sane token counts
        context = self._source_context_line(lead)[:500]
        emails_str = "\n".join(f"- {e}" for e in emails[:15]) or "(none found)"
        site_blurb = (scraped_text or "")[:1800]

        prompt = _DRAFT_PROMPT.replace("{COMPANY}", company) \
            .replace("{SOURCE_CONTEXT}", context) \
            .replace("{WEBSITE}", website or "(unknown)") \
            .replace("{SITE_TEXT}", site_blurb) \
            .replace("{EMAILS}", emails_str)
        try:
            resp = groq.chat.completions.create(
                model=self.groq_model,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.4,
                max_tokens=800,
                response_format={"type": "json_object"},
            )
            raw = resp.choices[0].message.content or "{}"
            parsed = self._parse_json_loose(raw)
            return (
                (parsed.get("best_email") or "").strip(),
                (parsed.get("email_body") or "").strip(),
                (parsed.get("email_subject") or "").strip()[:200],
                (parsed.get("company_summary") or "").strip()[:400],
            )
        except Exception as e:
            logger.warning(f"Outreach: Groq draft failed for {company}: {e}")
            return "", "", "", ""
        finally:
            time.sleep(0.6)  # self-throttle inside Groq RPM

    @staticmethod
    def _parse_json_loose(raw):
        raw = raw.strip()
        if raw.startswith("```"):
            raw = re.sub(r"^```(?:json)?\s*", "", raw)
            raw = re.sub(r"\s*```$", "", raw)
        try:
            return json.loads(raw)
        except Exception:
            m = re.search(r"\{.*\}", raw, re.DOTALL)
            if m:
                try:
                    return json.loads(m.group(0))
                except Exception:
                    return {}
        return {}


_DRAFT_PROMPT = """\
You are writing a cold outreach email on behalf of Leverest Financial,
a corporate-finance advisory firm in West Bengal that helps mid-to-large
Indian companies raise working-capital loans, term loans, structured
finance, and bond issues. Tone: professional, concise, NOT salesy.
Target: 120-160 words in the body.

You are given one lead:

Company:         {COMPANY}
Website:         {WEBSITE}
Source context:  {SOURCE_CONTEXT}
Website snippet: {SITE_TEXT}

Candidate email addresses scraped from the website:
{EMAILS}

Tasks:

1. Pick the SINGLE best email to reach for a corporate-finance pitch.
   Prefer, in order: CFO / finance / treasury / MD / CEO / founder
   > investor-relations > director / office > generic info/contact. If
   all you have is generic, pick the most credible one. If the list is
   empty, return an empty string.

2. Write a one-sentence `company_summary` about what the company does,
   inferred from the website snippet. Keep it factual.

3. Write an email. The `email_subject` must be under 70 chars,
   specific, and NOT generic ("Partnership opportunity" → reject).
   Example good subject: "Working-capital facility for {COMPANY}'s
   expansion". The `email_body` is plain text (no HTML), addresses the
   likely recipient generically ("Dear Team" unless you know a name),
   mentions ONE specific detail from the source context to prove this
   isn't mass-mail, describes Leverest's value in 2-3 short lines,
   ends with a soft ask (15-min call), and signs off as Shaikat Saha,
   Leverest Financial. Do NOT invent specific financial figures, deal
   sizes, or claims about the target company beyond what the source
   context provides.

Respond with a JSON object, nothing else, no markdown:
{
  "best_email":      "<single email or empty string>",
  "company_summary": "<one sentence>",
  "email_subject":   "<subject line>",
  "email_body":      "<email body, plain text, with \\n for line breaks>"
}
"""
