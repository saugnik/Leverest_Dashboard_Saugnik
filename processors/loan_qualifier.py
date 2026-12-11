"""
Loan Qualifier — uses Groq (Llama 3.3 70B) to score each lead 0-100 on
how "loan-worthy" the company is for Leverest Financial's corporate-
finance products.

Score interpretation:
  90-100  Strong fit — established mid-large business, clear cap-need
          signal, decision-maker reachable. Top-priority outreach.
  70-89   Good fit — solid business, some signal of cap need.
  50-69   Maybe — small business or unclear signals.
  30-49   Weak — likely too small or wrong sector.
   0-29   Filter out — individual proprietor / govt body / startup
          with no traction / wrong geography.

The scorer reads only fields the scrapers actually populate (no
external lookups), so it adds ~0.5-1 sec per lead, no money cost
(Groq free tier).

Filtering happens DOWNSTREAM in the sheet writers — leads are scored
here and then optionally hidden from the per-source sheet if the
score falls below `loan_score_threshold`.
"""

import json
import logging
import os
import re
import time

logger = logging.getLogger(__name__)

DEFAULT_PROMPT = """\
You are a credit analyst at Leverest Financial, a corporate-finance
advisory firm in West Bengal. Leverest helps mid-to-large Indian
companies (typically ₹50 cr - ₹5,000 cr revenue) raise debt and
structured finance: working-capital loans, term loans, bond issues,
NBFC-arranged lending. Pan-India with East-India tilt.

You are given one lead. Score 0-100 how attractive it is for Leverest
as a target to pitch corporate-finance services to.

Reward (push score UP):
  - Real established company (Pvt Ltd / Ltd / LLP suffix) — NOT
    individual proprietor, NOT govt body, NOT a tiny startup.
  - Concrete capital-need signal: large project cost (>5 cr), recent
    fund-raise news, expansion announcement, big govt order won.
  - Sectors Leverest serves well: real estate, manufacturing,
    industrials, infrastructure, cement, steel, chemicals, power,
    logistics, MSMEs (mid-size).
  - Decision-maker contact reachable (SPOC email present, website
    found).
  - West Bengal / East India geography (slight bias).

Penalize (push score DOWN):
  - Individual / proprietorship / single-person operation.
  - Govt department, municipality, panchayat, PSU subsidiary.
  - Very small project (<1 cr cost) or no cost data at all.
  - Wrong sectors: pure-software startup pre-revenue, retail-shop,
    restaurant, hyperlocal services.
  - Non-Indian or unidentified company.
  - No website, no contact, name looks fake/garbled.

Be strict — most leads should land in 30-69 range. Only the genuinely
strong cases should clear 70+.

Lead data:
---
Source:           {SOURCE}
Company name:     {COMPANY}
Project name:     {PROJECT_NAME}
Project cost:     {PROJECT_COST}
Sector:           {SECTOR}
State:            {STATE}
City/District:    {CITY}
Status:           {STATUS}
Website found:    {WEBSITE}
SPOC email found: {SPOC_EMAIL}
Source context:   {CONTEXT}
---

Respond with ONLY a JSON object, no markdown:
{
  "score": <integer 0-100>,
  "reasoning": "<one short sentence — what tipped the score up or down>",
  "company_type": "<one of: 'private-ltd', 'public-ltd', 'llp', 'partnership', 'proprietorship', 'individual', 'government', 'startup', 'unknown'>"
}
"""


class LoanQualifier:
    def __init__(self, config: dict):
        self.config = config or {}
        self.model = config.get("groq_model", "llama-3.3-70b-versatile")
        self.threshold = int(config.get("loan_score_threshold", 50))
        # Self-throttle to stay inside Groq's 30-RPM free-tier budget
        self.rps = float(config.get("loan_qualifier_rps", 0.5))
        self.prompt_template = config.get("loan_prompt", DEFAULT_PROMPT)
        self.cap = int(config.get("loan_qualifier_cap", 200))
        self._client = None

    def _client_or_skip(self):
        if self._client is not None:
            return self._client
        api_key = os.environ.get("GROQ_API_KEY", "").strip()
        if not api_key:
            logger.warning(
                "LoanQualifier: GROQ_API_KEY not set — leads pass "
                "through without scoring (loan_score=0)"
            )
            return None
        try:
            from groq import Groq
            self._client = Groq(api_key=api_key)
            return self._client
        except Exception as e:
            logger.error(f"LoanQualifier: Groq init failed: {e}")
            return None

    # ------------------------------------------------------------------
    def score_leads_in_place(self, leads):
        """Add `loan_score` (int 0-100), `loan_reasoning` (str),
        `company_type` (str) to each lead. Mutates in place. Caps total
        Groq calls per run via `loan_qualifier_cap` so runtime stays
        bounded."""
        if not leads:
            return leads
        client = self._client_or_skip()
        if client is None:
            for l in leads:
                l.setdefault("loan_score", 0)
                l.setdefault("loan_reasoning", "")
                l.setdefault("company_type", "unknown")
            return leads

        # Only score leads we haven't scored yet AND that have at least
        # a company name. New + high-priority leads first.
        candidates = [
            l for l in leads
            if (
                not l.get("loan_score")
                and (
                    l.get("company")
                    or l.get("company_name")
                    or l.get("industry_name")
                )
            )
        ]
        candidates.sort(
            key=lambda l: (
                0 if l.get("is_new") else 1,
                -int(l.get("scored_priority") or 0),
            )
        )
        to_score = candidates[: self.cap]
        logger.info(
            f"LoanQualifier: {len(candidates)} unscored | scoring "
            f"{len(to_score)} this run (cap={self.cap}, threshold={self.threshold})"
        )

        sleep_between = 1.0 / self.rps if self.rps > 0 else 0
        scored = 0
        passed = 0
        for i, lead in enumerate(to_score):
            try:
                result = self._score_one(client, lead)
                lead["loan_score"]      = result.get("score", 0)
                lead["loan_reasoning"]  = result.get("reasoning", "")
                lead["company_type"]    = result.get("company_type", "unknown")
                scored += 1
                if lead["loan_score"] >= self.threshold:
                    passed += 1
            except Exception as e:
                logger.warning(
                    f"LoanQualifier: scoring '{self._lead_name(lead)}' "
                    f"failed: {type(e).__name__}: {e}"
                )
                lead.setdefault("loan_score", 0)
                lead.setdefault("loan_reasoning", "")
                lead.setdefault("company_type", "unknown")
            if (i + 1) % 25 == 0:
                logger.info(f"LoanQualifier: {i + 1}/{len(to_score)} done")
            if sleep_between:
                time.sleep(sleep_between)

        # Backfill any leads not scored this run with default 0
        for l in leads:
            l.setdefault("loan_score", 0)
            l.setdefault("loan_reasoning", "")
            l.setdefault("company_type", "unknown")

        logger.info(
            f"LoanQualifier: scored {scored} | "
            f"{passed} passed threshold {self.threshold}"
        )
        return leads

    # ------------------------------------------------------------------
    def _score_one(self, client, lead):
        prompt = (self.prompt_template
            .replace("{SOURCE}",        lead.get("source", "") or "unknown")
            .replace("{COMPANY}",       self._lead_name(lead))
            .replace("{PROJECT_NAME}",  (lead.get("project_name") or "")[:200])
            .replace("{PROJECT_COST}",  (lead.get("project_cost") or "") or "(not disclosed)")
            .replace("{SECTOR}",        (lead.get("sector") or lead.get("industry") or ""))
            .replace("{STATE}",         (lead.get("state") or "") or "(unknown)")
            .replace("{CITY}",          (lead.get("city") or lead.get("district") or ""))
            .replace("{STATUS}",        (lead.get("status") or ""))
            .replace("{WEBSITE}",       "yes" if lead.get("website") else "no")
            .replace("{SPOC_EMAIL}",    "yes" if lead.get("spoc_email") else "no")
            .replace("{CONTEXT}",       self._context(lead)[:300])
        )
        resp = client.chat.completions.create(
            model=self.model,
            messages=[{"role": "user", "content": prompt}],
            temperature=0.1,
            max_tokens=200,
            response_format={"type": "json_object"},
        )
        raw = resp.choices[0].message.content or "{}"
        return self._parse_json(raw)

    @staticmethod
    def _lead_name(lead):
        return (
            lead.get("company")
            or lead.get("company_name")
            or lead.get("industry_name")
            or lead.get("applicant_name")
            or lead.get("promoter_name")
            or ""
        ).strip()[:200]

    @staticmethod
    def _context(lead):
        """Source-specific one-liner that helps the AI judge size."""
        src = lead.get("source", "")
        if src == "rera":
            return f"RERA registration of {lead.get('project_name', '')}"
        if src == "parivesh":
            return (
                f"Parivesh {lead.get('clearance_type', '')} for "
                f"{lead.get('project_name', '')}"
            )
        if src == "wbpcb":
            return (
                f"WBPCB {lead.get('category', '')} consent at "
                f"{lead.get('district', '')}"
            )
        if src == "startup_india":
            return (
                f"DIPP-recognised {lead.get('stage', '')} startup in "
                f"{lead.get('sector', '')}"
            )
        if src == "news":
            return f"News headline: {lead.get('headline', '')}"
        return ""

    @staticmethod
    def _parse_json(raw):
        if not raw:
            return {}
        raw = raw.strip()
        if raw.startswith("```"):
            raw = re.sub(r"^```(?:json)?\s*", "", raw)
            raw = re.sub(r"\s*```$", "", raw)
        try:
            d = json.loads(raw)
        except Exception:
            m = re.search(r"\{.*\}", raw, re.DOTALL)
            if not m:
                return {}
            try:
                d = json.loads(m.group(0))
            except Exception:
                return {}
        # Sanitize
        try:
            score = int(d.get("score", 0))
        except Exception:
            score = 0
        return {
            "score":        max(0, min(100, score)),
            "reasoning":    str(d.get("reasoning", ""))[:300],
            "company_type": str(d.get("company_type", "unknown"))[:30],
        }
