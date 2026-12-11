"""Quick diagnostic for the news pipeline. Run: python test_news.py"""
import os
import sys
from pathlib import Path

# Load .env
try:
    from dotenv import load_dotenv
    load_dotenv(dotenv_path=Path(__file__).parent / ".env")
    print("[1/6] .env loaded: OK")
except Exception as e:
    print(f"[1/6] .env load FAILED: {e}")
    sys.exit(1)

# Check key is read
key = os.environ.get("GROQ_API_KEY", "")
if not key:
    print("[2/6] GROQ_API_KEY: NOT FOUND in .env")
    print("      Fix: open .env and make sure GROQ_API_KEY=gsk_... is on one line with no quotes")
    sys.exit(1)
print(f"[2/6] GROQ_API_KEY: found, length={len(key)}, starts with '{key[:10]}'")

# Import modules
try:
    from scrapers.news_scraper import NewsScraper
    from processors.news_classifier import NewsClassifier
    from groq import Groq
    print("[3/6] Module imports: OK")
except Exception as e:
    print(f"[3/6] Import FAILED: {type(e).__name__}: {e}")
    sys.exit(1)

# Test Groq API
try:
    client = Groq()
    resp = client.chat.completions.create(
        model="llama-3.3-70b-versatile",
        messages=[{"role": "user", "content": "Respond with one word: HELLO"}],
        max_tokens=10,
    )
    print(f"[4/6] Groq API call: OK -> '{resp.choices[0].message.content.strip()}'")
except Exception as e:
    print(f"[4/6] Groq API FAILED: {type(e).__name__}: {e}")
    print("      Common causes:")
    print("      - AuthenticationError -> key is wrong/revoked/extra whitespace")
    print("      - RateLimitError      -> key shared/exhausted (ROTATE IT)")
    sys.exit(1)

# Test news scraper
try:
    s = NewsScraper({"news_lookback_days": 1})
    articles = s.scrape()
    s.close()
    print(f"[5/6] RSS fetch: got {len(articles)} articles")
except Exception as e:
    print(f"[5/6] RSS fetch FAILED: {type(e).__name__}: {e}")
    sys.exit(1)

# Test classifier on ONE article
if articles:
    try:
        clf = NewsClassifier({})
        one = articles[0]
        print(f"[6/6] Classifying: '{one['headline'][:70]}'")
        classified = clf.classify_all([one])
        print(f"       -> category: {classified[0]['category']}")
        print(f"       -> company:  {classified[0]['company']}")
        print(f"       -> summary:  {classified[0]['one_line_summary']}")
        print()
        print("DIAGNOSTIC PASSED. News pipeline is fully functional.")
    except Exception as e:
        print(f"[6/6] Classification FAILED: {type(e).__name__}: {e}")
        sys.exit(1)
else:
    print("[6/6] Skipped (no articles from step 5)")
