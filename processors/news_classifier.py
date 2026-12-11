"""
News Classifier — sends each scraped article to Groq's LLM (Llama 3.3 70B
by default) and asks it to classify the article as relevant-to-Leverest
or not.

Cost / speed:
  - Groq's free tier typically covers ~14,400 requests/day on Llama 3.3.
  - 200-400 articles/day = comfortably inside the free limit.
  - Each article = one API call = ~1-2 seconds.
  - Total add-on time for the daily run: ~5-15 min.

Auth:
  - Reads GROQ_API_KEY from environment (never config.yaml). Locally
    that means a .env file in the repo root; on GitHub Actions it's a
    repository secret. If the env var is missing, classification is
    SKIPPED and the raw articles pass through un-categorised — the
    sheet will still get the headlines, just without the category/company
    columns populated.

The prompt itself is in `DEFAULT_PROMPT` below and is overridable via
config.news_relevance_prompt, so you can tune what "relevant" means
without touching code.
"""

import json
import logging
import os
import re
import time

logger = logging.getLogger(__name__)

DEFAULT_PROMPT = """\
You are a research analyst at Leverest Financial, a corporate-finance
advisory firm headquartered in West Bengal. Leverest helps mid-to-large
Indian companies (roughly ₹50 cr - ₹5,000 cr revenue) raise debt and
structured finance: working-capital loans, term loans, bond issues,
structured products, NBFC-arranged lending. Geography is pan-India with
an East India / West Bengal tilt. Sectors they serve most: real estate
& construction, manufacturing, industrials, infrastructure, cement,
steel, chemicals, power, logistics, MSMEs.

You are given one news article. Classify it into exactly ONE of:

  LEAD          — A specific company just won a large order/contract,
                   announced an expansion / new plant / fundraise, or did
                   any concrete action suggesting they may now need
                   corporate finance. Must name a real company.
  REGULATORY    — RBI / SEBI / NABARD / SIDBI / IRDAI / MCA / RoC /
                   Ministry of Finance news that changes the rules for
                   corporate lending, NBFCs, capital markets, credit
                   rating, loan classification, or similar.
  OPPORTUNITY   — Macro / sector news that creates demand for corporate
                   finance (working-capital stress due to commodity
                   spike, new govt scheme from SIDBI / NABARD / MUDRA /
                   PLI, sector-wide trend like a boom or crisis).
  NOT_RELEVANT  — Politics, sports, entertainment, small-ticket personal
                   finance, foreign news with no India nexus, recycled
                   opinion pieces, pure market commentary with no
                   company-specific signal.

Respond with ONLY a JSON object, no markdown, no backticks, no prose:
{
  "category": "LEAD" | "REGULATORY" | "OPPORTUNITY" | "NOT_RELEVANT",
  "company": "<Company name if mentioned, else empty string>",
  "amount": "<Amount if mentioned, keep units e.g. '500 Cr' or '2 bn USD', else empty string>",
  "sector": "<Industry sector in 1-3 words, else empty string>",
  "confidence": <0.0-1.0 float — how sure are you about the classification>,
  "why_relevant": "<One sentence explaining why this matters to Leverest, or empty string if NOT_RELEVANT>",
  "one_line_summary": "<One sentence summary of the news itself>"
}

Article:
---
Headline: {headline}
Source: {source}
Published: {published}
Summary: {summary}
---
"""


class NewsClassifier:
    def __init__(self, config):
        self.config = config
        self.model = config.get("groq_model", "llama-3.3-70b-versatile")
        self.prompt_template = config.get(
            "news_relevance_prompt", DEFAULT_PROMPT
        )
        # Requests-per-second self-throttle so we don't exhaust Groq's
        # free-tier RPM budget if we're processing a big backlog.
        self.rate_limit_per_sec = float(
            config.get("news_classifier_rps", 0.5)  # 30 RPM default
        )
        self._client = None

    def _get_client(self):
        if self._client is not None:
            return self._client
        api_key = os.environ.get("GROQ_API_KEY")
        if not api_key:
            logger.warning(
                "News: GROQ_API_KEY not set — news articles will be saved "
                "without AI classification. Set it in .env (local) or as a "
                "GitHub Actions secret (CI) to enable classification."
            )
            return None
        try:
            from groq import Groq
        except ImportError:
            logger.error(
                "News: `groq` package not installed. Add to requirements.txt: "
                "  groq>=0.11.0"
            )
            return None
        try:
            self._client = Groq(api_key=api_key)
            return self._client
        except Exception as e:
            logger.error(f"News: Groq client init failed: {e}")
            return None

    # ------------------------------------------------------------------
    def classify_all(self, articles):
        """Mutates each article dict in-place with classification fields.
        Returns the same list (for chaining)."""
        if not articles:
            return articles

        client = self._get_client()
        if client is None:
            # No API key / package missing — pass through with blanks so the
            # sheet-writer's column layout stays consistent.
            for a in articles:
                a.update(self._blank_fields())
            return articles

        sleep_between = 1.0 / self.rate_limit_per_sec if self.rate_limit_per_sec > 0 else 0
        n = len(articles)
        for i, article in enumerate(articles):
            try:
                result = self._classify_one(client, article)
                article.update(result)
            except Exception as e:
                logger.warning(
                    f"News: classify failed for '{article.get('headline', '')[:60]}': "
                    f"{type(e).__name__}: {e}"
                )
                article.update(self._blank_fields(error=str(e)[:100]))
            if sleep_between:
                time.sleep(sleep_between)
            if (i + 1) % 25 == 0:
                logger.info(f"News: classified {i + 1}/{n}")
        logger.info(f"News: finished classifying {n} articles")
        return articles

    # ------------------------------------------------------------------
    def _classify_one(self, client, article):
        # Use .replace() rather than .format() because the prompt template
        # contains an example JSON object with literal { ... } braces,
        # which .format() tries to interpret as template variables and
        # blows up with KeyError. .replace() leaves braces untouched.
        prompt = (
            self.prompt_template
            .replace("{headline}",  article.get("headline", "")[:300])
            .replace("{source}",    article.get("source_name", ""))
            .replace("{published}", article.get("published", ""))
            .replace("{summary}",   article.get("summary", "")[:1200])
        )
        response = client.chat.completions.create(
            model=self.model,
            messages=[{"role": "user", "content": prompt}],
            temperature=0.1,
            max_tokens=400,
            response_format={"type": "json_object"},
        )
        raw = response.choices[0].message.content or "{}"
        parsed = self._parse_json_loose(raw)

        category = (parsed.get("category") or "NOT_RELEVANT").upper().strip()
        if category not in ("LEAD", "REGULATORY", "OPPORTUNITY", "NOT_RELEVANT"):
            category = "NOT_RELEVANT"

        return {
            "category": category,
            "relevant_flag": "Yes" if category != "NOT_RELEVANT" else "No",
            "company": (parsed.get("company") or "").strip()[:150],
            "amount":  (parsed.get("amount") or "").strip()[:50],
            "sector":  (parsed.get("sector") or "").strip()[:80],
            "confidence": self._to_float(parsed.get("confidence")),
            "why_relevant": (parsed.get("why_relevant") or "").strip()[:300],
            "one_line_summary": (parsed.get("one_line_summary") or "").strip()[:400],
            "classifier_error": "",
        }

    @staticmethod
    def _blank_fields(error=""):
        return {
            "category": "NOT_RELEVANT",
            "relevant_flag": "",
            "company": "",
            "amount": "",
            "sector": "",
            "confidence": 0.0,
            "why_relevant": "",
            "one_line_summary": "",
            "classifier_error": error,
        }

    @staticmethod
    def _parse_json_loose(raw):
        """Parse a JSON object from the LLM's response, tolerating
        accidental markdown wrappers or trailing prose."""
        if not raw:
            return {}
        # Strip common markdown fences
        raw = raw.strip()
        if raw.startswith("```"):
            raw = re.sub(r"^```(?:json)?\s*", "", raw)
            raw = re.sub(r"\s*```$", "", raw)
        # Try straight parse first
        try:
            return json.loads(raw)
        except Exception:
            pass
        # Find the first {...} block
        m = re.search(r"\{.*\}", raw, re.DOTALL)
        if m:
            try:
                return json.loads(m.group(0))
            except Exception:
                return {}
        return {}

    @staticmethod
    def _to_float(v):
        try:
            return float(v)
        except Exception:
            return 0.0
