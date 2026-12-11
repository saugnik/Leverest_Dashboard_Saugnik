"""
POC Enrichment - Multi-source waterfall for finding emails + mobile numbers.

Sits alongside the existing outreach_agent.py. The outreach_agent finds
generic SPOC emails from public websites (info@, contact@). This module
goes deeper: finds NAMED point-of-contact (CFO / Founder / Director)
with personal work emails and mobile numbers.

Source waterfall (cheapest -> most expensive credits):
  1. Free email permutation + SMTP verify  (zero cost)
  2. Hunter.io domain-search                (25 free / mo)
  3. Apollo.io people-search                (60 emails + 5 mobiles / mo)
  4. Snov.io domain + people search         (50 free / mo)
  5. Skrapp domain + people                 (50 free / mo)
  6. RocketReach lookup                     (5 free / mo)
  7. Lusha for mobile numbers               (5 free / mo)

Each provider is gated by its API key in .env. Missing key -> provider
silently skipped. Credit usage is tracked per run and logged so you
don't blow free tiers.

Usage:
    from processors.poc_enrichment import POCEnricher
    enricher = POCEnricher(config)
    result = enricher.find_poc(
        company="ABC Realty Pvt Ltd",
        domain="abcrealty.com",
        target_titles=["CFO", "Finance Head", "Director"],
    )
    # -> {"name": "...", "title": "...", "email": "...", "mobile": "...",
    #     "source": "apollo", "confidence": "high", "verified": True}
"""

from __future__ import annotations

import logging
import os
import re
import smtplib
import socket
import time
from dataclasses import dataclass, field, asdict
from typing import Iterable

import requests

logger = logging.getLogger(__name__)


# ============================================================
# Result types
# ============================================================
@dataclass
class POCResult:
    name: str = ""
    title: str = ""
    email: str = ""
    mobile: str = ""
    linkedin_url: str = ""
    source: str = ""           # which provider returned this
    confidence: str = ""       # high | medium | low
    verified: bool = False     # did SMTP verification pass?

    def is_complete(self) -> bool:
        return bool(self.email) and bool(self.name)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class CreditTracker:
    """Tracks per-provider credit usage across a run so we can stop
    hitting a provider once its free tier is exhausted."""
    used: dict = field(default_factory=dict)
    limits: dict = field(default_factory=lambda: {
        "apollo_email": 60,
        "apollo_mobile": 5,
        "hunter": 25,
        "snov": 50,
        "skrapp": 50,
        "rocketreach": 5,
        "lusha": 5,
    })

    def consume(self, key: str, n: int = 1) -> bool:
        """Returns True if we still have credits for this provider."""
        self.used[key] = self.used.get(key, 0) + n
        return self.used[key] <= self.limits.get(key, 999999)

    def can_use(self, key: str) -> bool:
        return self.used.get(key, 0) < self.limits.get(key, 999999)

    def report(self) -> str:
        if not self.used:
            return "no API credits used"
        return ", ".join(
            f"{k}={v}/{self.limits.get(k, '?')}"
            for k, v in sorted(self.used.items())
        )


# ============================================================
# Free: email permutator + SMTP verifier
# ============================================================
class EmailPermutator:
    """Generates likely email patterns from a name + domain. No API."""

    PATTERNS = [
        "{first}.{last}@{domain}",
        "{first}{last}@{domain}",
        "{first}_{last}@{domain}",
        "{first}@{domain}",
        "{f}{last}@{domain}",
        "{first}.{l}@{domain}",
        "{f}.{last}@{domain}",
        "{last}.{first}@{domain}",
    ]

    @classmethod
    def generate(cls, name: str, domain: str) -> list[str]:
        if not name or not domain:
            return []
        parts = re.sub(r"[^a-zA-Z\s]", "", name).strip().lower().split()
        if len(parts) < 2:
            return []
        first, last = parts[0], parts[-1]
        ctx = {
            "first": first,
            "last": last,
            "f": first[0],
            "l": last[0],
            "domain": domain.lower().lstrip("@").strip(),
        }
        return [p.format(**ctx) for p in cls.PATTERNS]


class SMTPVerifier:
    """Verifies an email address by talking to its SMTP server.

    Caveats:
      - Many providers (Gmail, Outlook) accept-all and will say YES to any
        address. Use this as a SIGNAL, not a guarantee.
      - Some servers will block our IP after a few queries.
      - Only run from a host with reverse DNS set, otherwise you'll be
        rejected immediately.
    """

    def __init__(self, sender: str = "verify@example.com", timeout: int = 8):
        self.sender = sender
        self.timeout = timeout
        self._mx_cache: dict[str, str] = {}

    def _get_mx(self, domain: str) -> str | None:
        if domain in self._mx_cache:
            return self._mx_cache[domain]
        try:
            import dns.resolver  # type: ignore
            answers = dns.resolver.resolve(domain, "MX", lifetime=self.timeout)
            mx = sorted(answers, key=lambda r: r.preference)[0]
            host = str(mx.exchange).rstrip(".")
            self._mx_cache[domain] = host
            return host
        except Exception:
            # Fallback: try the domain itself as MX
            try:
                socket.gethostbyname(domain)
                self._mx_cache[domain] = domain
                return domain
            except Exception:
                self._mx_cache[domain] = ""
                return None

    def verify(self, email: str) -> tuple[bool, str]:
        """Returns (is_valid, reason)."""
        if not re.match(r"^[\w\.\-+]+@[\w\.\-]+\.\w+$", email):
            return False, "bad_format"
        domain = email.split("@", 1)[1]
        mx_host = self._get_mx(domain)
        if not mx_host:
            return False, "no_mx"
        try:
            with smtplib.SMTP(mx_host, 25, timeout=self.timeout) as srv:
                srv.helo("leverestfin.com")
                srv.mail(self.sender)
                code, _ = srv.rcpt(email)
                if code in (250, 251):
                    return True, "smtp_ok"
                if code == 550:
                    return False, "smtp_rejected"
                return False, f"smtp_{code}"
        except Exception as e:
            return False, f"smtp_error:{type(e).__name__}"


# ============================================================
# API clients - one per provider
# ============================================================
class _BaseClient:
    """Common shape: every client either returns POCResult or None.

    Sub-classes override two methods:
      - find_by_company(company, domain, titles): search by company
      - find_by_name(name, domain): enrich a known person
    """
    name = "base"

    def __init__(self, api_key: str = "", credit_tracker: CreditTracker | None = None):
        self.api_key = api_key or ""
        self.credits = credit_tracker or CreditTracker()
        self.enabled = bool(self.api_key)

    def _get(self, url, **kw) -> dict | None:
        try:
            r = requests.get(url, timeout=15, **kw)
            if r.status_code == 200:
                return r.json()
            logger.debug(f"{self.name} GET {url} -> {r.status_code} {r.text[:200]}")
        except Exception as e:
            logger.debug(f"{self.name} GET error: {e}")
        return None

    def _post(self, url, **kw) -> dict | None:
        try:
            r = requests.post(url, timeout=15, **kw)
            if r.status_code in (200, 201):
                return r.json()
            logger.debug(f"{self.name} POST {url} -> {r.status_code} {r.text[:200]}")
        except Exception as e:
            logger.debug(f"{self.name} POST error: {e}")
        return None

    def find_by_company(self, company, domain, titles): return None
    def find_by_name(self, name, domain): return None


class HunterClient(_BaseClient):
    """Hunter.io - 25 free domain searches + 50 verifies/mo."""
    name = "hunter"

    def find_by_company(self, company, domain, titles):
        if not self.enabled or not domain or not self.credits.can_use("hunter"):
            return None
        self.credits.consume("hunter")
        data = self._get(
            "https://api.hunter.io/v2/domain-search",
            params={"domain": domain, "api_key": self.api_key, "limit": 25},
        )
        if not data or "data" not in data:
            return None
        emails = data["data"].get("emails", [])
        # Score by title match
        ranked = self._rank_by_title(emails, titles)
        if not ranked:
            return None
        e = ranked[0]
        return POCResult(
            name=f"{e.get('first_name','')} {e.get('last_name','')}".strip(),
            title=e.get("position", ""),
            email=e.get("value", ""),
            linkedin_url=e.get("linkedin", ""),
            source="hunter",
            confidence="high" if e.get("confidence", 0) > 80 else "medium",
        )

    @staticmethod
    def _rank_by_title(emails, titles):
        if not titles:
            return emails
        title_lc = [t.lower() for t in titles]
        def score(e):
            pos = (e.get("position") or "").lower()
            return sum(1 for t in title_lc if t in pos)
        return sorted(emails, key=score, reverse=True)


class ApolloClient(_BaseClient):
    """Apollo.io - 60 emails + 5 mobiles/mo on free."""
    name = "apollo"

    def find_by_company(self, company, domain, titles):
        if not self.enabled:
            return None
        if not self.credits.can_use("apollo_email"):
            return None
        self.credits.consume("apollo_email")
        payload = {
            "api_key": self.api_key,
            "q_organization_domains": domain,
            "person_titles": titles or [],
            "page": 1,
            "per_page": 5,
        }
        data = self._post(
            "https://api.apollo.io/v1/mixed_people/search",
            json=payload,
            headers={"Cache-Control": "no-cache", "Content-Type": "application/json"},
        )
        if not data or not data.get("people"):
            return None
        p = data["people"][0]
        mobile = ""
        if self.credits.can_use("apollo_mobile") and p.get("id"):
            self.credits.consume("apollo_mobile")
            mobile = self._get_mobile(p["id"]) or ""
        return POCResult(
            name=p.get("name", ""),
            title=p.get("title", ""),
            email=p.get("email", ""),
            mobile=mobile,
            linkedin_url=p.get("linkedin_url", ""),
            source="apollo",
            confidence="high",
        )

    def _get_mobile(self, person_id):
        data = self._post(
            "https://api.apollo.io/v1/people/match",
            json={"api_key": self.api_key, "id": person_id, "reveal_phone_number": True},
            headers={"Content-Type": "application/json"},
        )
        if not data:
            return ""
        person = data.get("person", {})
        for ph in person.get("phone_numbers", []) or []:
            if ph.get("sanitized_number"):
                return ph["sanitized_number"]
        return ""


class SnovClient(_BaseClient):
    """Snov.io - 50 free credits/mo. Uses OAuth2 user-id + secret."""
    name = "snov"

    def __init__(self, user_id="", secret="", credit_tracker=None):
        super().__init__(api_key=user_id, credit_tracker=credit_tracker)
        self.secret = secret
        self.enabled = bool(user_id and secret)
        self._token = None
        self._token_at = 0

    def _auth(self):
        if self._token and time.time() - self._token_at < 3000:
            return self._token
        data = self._post(
            "https://api.snov.io/v1/oauth/access_token",
            data={
                "grant_type": "client_credentials",
                "client_id": self.api_key,
                "client_secret": self.secret,
            },
        )
        if data and "access_token" in data:
            self._token = data["access_token"]
            self._token_at = time.time()
            return self._token
        return None

    def find_by_company(self, company, domain, titles):
        if not self.enabled or not domain or not self.credits.can_use("snov"):
            return None
        token = self._auth()
        if not token:
            return None
        self.credits.consume("snov")
        data = self._post(
            "https://api.snov.io/v2/domain-emails-with-info",
            data={"access_token": token, "domain": domain, "type": "personal", "limit": 10},
        )
        if not data or not data.get("emails"):
            return None
        emails = data["emails"]
        if titles:
            tlc = [t.lower() for t in titles]
            emails.sort(
                key=lambda e: sum(1 for t in tlc if t in (e.get("position") or "").lower()),
                reverse=True,
            )
        e = emails[0]
        return POCResult(
            name=f"{e.get('firstName','')} {e.get('lastName','')}".strip(),
            title=e.get("position", ""),
            email=e.get("email", ""),
            source="snov",
            confidence="high",
        )


class SkrappClient(_BaseClient):
    """Skrapp.io - 50 free emails/mo."""
    name = "skrapp"

    def find_by_name(self, name, domain):
        if not self.enabled or not name or not domain or not self.credits.can_use("skrapp"):
            return None
        parts = name.strip().split()
        if len(parts) < 2:
            return None
        self.credits.consume("skrapp")
        data = self._get(
            "https://api.skrapp.io/api/v3/find",
            params={
                "first_name": parts[0],
                "last_name": parts[-1],
                "domain": domain,
            },
            headers={"X-Access-Key": self.api_key},
        )
        if not data or not data.get("email"):
            return None
        return POCResult(
            name=name, email=data["email"], source="skrapp",
            confidence="medium",
        )


class RocketReachClient(_BaseClient):
    """RocketReach - 5 free lookups/mo."""
    name = "rocketreach"

    def find_by_name(self, name, domain):
        if not self.enabled or not name or not domain or not self.credits.can_use("rocketreach"):
            return None
        self.credits.consume("rocketreach")
        data = self._get(
            "https://api.rocketreach.co/v2/api/lookupProfile",
            params={"name": name, "current_employer": domain},
            headers={"Api-Key": self.api_key},
        )
        if not data or not data.get("emails"):
            return None
        emails = data["emails"]
        primary = next((e["email"] for e in emails if e.get("type") == "professional"), emails[0]["email"])
        return POCResult(
            name=data.get("name", name),
            title=data.get("current_title", ""),
            email=primary,
            mobile=(data.get("phones") or [{}])[0].get("number", "") if data.get("phones") else "",
            linkedin_url=data.get("linkedin_url", ""),
            source="rocketreach", confidence="high",
        )


class LushaClient(_BaseClient):
    """Lusha - 5 free mobile credits/mo. Best for India numbers."""
    name = "lusha"

    def find_by_name(self, name, domain):
        if not self.enabled or not name or not domain or not self.credits.can_use("lusha"):
            return None
        parts = name.strip().split()
        if len(parts) < 2:
            return None
        self.credits.consume("lusha")
        data = self._get(
            "https://api.lusha.com/person",
            params={
                "firstName": parts[0],
                "lastName": parts[-1],
                "company": domain,
            },
            headers={"api_key": self.api_key},
        )
        if not data or not data.get("data"):
            return None
        d = data["data"]
        mobile = ""
        for ph in d.get("phoneNumbers", []) or []:
            if ph.get("internationalNumber"):
                mobile = ph["internationalNumber"]
                break
        return POCResult(
            name=f"{d.get('firstName','')} {d.get('lastName','')}".strip(),
            title=(d.get("jobTitle") or {}).get("title", ""),
            email=(d.get("emailAddresses") or [{}])[0].get("email", ""),
            mobile=mobile,
            linkedin_url=d.get("linkUrl", ""),
            source="lusha", confidence="high",
        )


# ============================================================
# Orchestrator
# ============================================================
class POCEnricher:
    """Top-level orchestrator. Stop early when we have name + verified email."""

    def __init__(self, config: dict | None = None):
        self.config = config or {}
        self.credits = CreditTracker()
        self.permutator = EmailPermutator()
        self.verifier = SMTPVerifier()

        # Build clients from .env (fall back gracefully if keys missing)
        self.hunter = HunterClient(os.getenv("HUNTER_API_KEY", ""), self.credits)
        self.apollo = ApolloClient(os.getenv("APOLLO_API_KEY", ""), self.credits)
        self.snov = SnovClient(
            os.getenv("SNOV_USER_ID", ""),
            os.getenv("SNOV_SECRET", ""),
            self.credits,
        )
        self.skrapp = SkrappClient(os.getenv("SKRAPP_API_KEY", ""), self.credits)
        self.rocketreach = RocketReachClient(os.getenv("ROCKETREACH_API_KEY", ""), self.credits)
        self.lusha = LushaClient(os.getenv("LUSHA_API_KEY", ""), self.credits)

        self._log_active_providers()

    def _log_active_providers(self):
        active = [
            c.name for c in
            [self.hunter, self.apollo, self.snov, self.skrapp,
             self.rocketreach, self.lusha]
            if c.enabled
        ]
        logger.info(f"POC enricher: active providers = {active or 'NONE (only free permutator + SMTP)'}")

    # --------------------------------------------------------
    # Public API
    # --------------------------------------------------------
    def find_poc(self, company: str, domain: str = "",
                 known_name: str = "",
                 target_titles: Iterable[str] | None = None) -> POCResult:
        """Run the waterfall. Returns the best POCResult we could assemble.
        Empty POCResult if nothing found."""
        target_titles = list(target_titles or [])
        result = POCResult()

        # 1. Provider waterfall (cheapest first)
        for client in [self.hunter, self.apollo, self.snov]:
            if not client.enabled:
                continue
            r = client.find_by_company(company, domain, target_titles)
            if r and r.email:
                result = self._merge(result, r)
                if result.is_complete():
                    break

        # 2. If we have a name (from above or known_name) but no email, try
        #    name-based providers.
        name_for_lookup = result.name or known_name
        if name_for_lookup and not result.email:
            for client in [self.skrapp, self.rocketreach]:
                if not client.enabled:
                    continue
                r = client.find_by_name(name_for_lookup, domain)
                if r and r.email:
                    result = self._merge(result, r)
                    break

        # 3. Permutator fallback - costs zero, run if we still don't have email
        if name_for_lookup and domain and not result.email:
            for guess in self.permutator.generate(name_for_lookup, domain):
                ok, reason = self.verifier.verify(guess)
                if ok:
                    result.email = guess
                    result.source = "permutator+smtp"
                    result.confidence = "low"
                    result.verified = True
                    break

        # 4. Verify whatever email we ended up with, if not already verified
        if result.email and not result.verified:
            ok, _ = self.verifier.verify(result.email)
            result.verified = ok

        # 5. Mobile number fill - Lusha is the only mobile-strong free option
        if result.name and not result.mobile and self.lusha.enabled:
            r = self.lusha.find_by_name(result.name, domain)
            if r and r.mobile:
                result.mobile = r.mobile

        return result

    @staticmethod
    def _merge(base: POCResult, new: POCResult) -> POCResult:
        """Merge new fields onto base without overwriting good values."""
        for k, v in new.to_dict().items():
            if v and not getattr(base, k):
                setattr(base, k, v)
        return base

    # --------------------------------------------------------
    # Bulk: enrich many leads in place
    # --------------------------------------------------------
    def enrich_leads_in_place(self, leads: list[dict],
                              title_filter: list[str] | None = None,
                              max_per_run: int | None = None) -> list[dict]:
        """Mutates each lead dict adding poc_name, poc_title, poc_email,
        poc_mobile, poc_source, poc_confidence."""
        title_filter = title_filter or ["CFO", "Finance Head", "Director",
                                        "Founder", "CEO", "Managing Director"]
        max_per_run = max_per_run or len(leads)

        processed = 0
        for lead in leads:
            if processed >= max_per_run:
                break
            company = (
                lead.get("company") or lead.get("company_name")
                or lead.get("promoter_name") or lead.get("applicant_name")
                or ""
            ).strip()
            domain = lead.get("website_domain") or self._extract_domain(lead.get("website", ""))
            if not company or not domain:
                continue
            try:
                r = self.find_poc(company, domain, target_titles=title_filter)
                lead["poc_name"] = r.name
                lead["poc_title"] = r.title
                lead["poc_email"] = r.email
                lead["poc_mobile"] = r.mobile
                lead["poc_source"] = r.source
                lead["poc_confidence"] = r.confidence
                lead["poc_verified"] = r.verified
                processed += 1
            except Exception as e:
                logger.warning(f"POC enrich failed for '{company}': {e}")

        logger.info(f"POC enrichment: {processed} leads processed | credits used: {self.credits.report()}")
        return leads

    @staticmethod
    def _extract_domain(url: str) -> str:
        if not url:
            return ""
        m = re.search(r"https?://(?:www\.)?([^/]+)", url)
        return (m.group(1) if m else url.replace("www.", "")).strip().lower()
