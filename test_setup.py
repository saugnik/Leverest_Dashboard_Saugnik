"""
Quick Test Script - Verify all components are working
"""

import sys
from pathlib import Path


def test_imports():
    """Test if all modules can be imported"""
    print("Testing imports...")

    modules = [
        ("yaml", "PyYAML"),
        ("requests", "requests"),
        ("bs4", "beautifulsoup4"),
        ("google.auth", "google-auth"),
        ("googleapiclient", "google-api-python-client"),
        ("schedule", "schedule"),
        ("pandas", "pandas"),
    ]

    all_ok = True
    for module, package in modules:
        try:
            __import__(module)
            print(f"  OK: {package}")
        except ImportError:
            print(f"  MISSING: {package} - run: pip install {package}")
            all_ok = False

    return all_ok


def test_config():
    """Test if config.yaml exists and is valid"""
    print("\nTesting config.yaml...")

    config_path = Path("config.yaml")
    if not config_path.exists():
        print("  MISSING: config.yaml")
        return False

    try:
        import yaml

        with open(config_path) as f:
            config = yaml.safe_load(f)

        required = ["email", "google_sheets", "scrapers", "districts"]
        for key in required:
            if key not in config:
                print(f"  MISSING: {key} in config")

        print("  OK: config.yaml valid")
        return True
    except Exception as e:
        print(f"  ERROR: {e}")
        return False


def test_files():
    """Test if all required files exist"""
    print("\nTesting file structure...")

    required_files = [
        "run_daily.py",
        "config.yaml",
        "requirements.txt",
        "scrapers/__init__.py",
        "scrapers/rera_scraper.py",
        "scrapers/wbpcb_scraper.py",
        "scrapers/parivesh_scraper.py",
        "processors/__init__.py",
        "processors/deduplicate.py",
        "processors/lead_scorer.py",
        "integrations/__init__.py",
        "integrations/google_sheets.py",
        "integrations/email_sender.py",
        "data/logs",
    ]

    all_ok = True
    for file_path in required_files:
        full_path = Path(file_path)
        if full_path.exists():
            print(f"  OK: {file_path}")
        else:
            print(f"  MISSING: {file_path}")
            all_ok = False

    return all_ok


def main():
    print("=" * 50)
    print("LEAD GENERATION AGENT - SETUP TEST")
    print("=" * 50)

    results = []
    results.append(("Imports", test_imports()))
    results.append(("Config", test_config()))
    results.append(("Files", test_files()))

    print("\n" + "=" * 50)
    print("SUMMARY")
    print("=" * 50)

    all_passed = True
    for name, result in results:
        status = "PASS" if result else "FAIL"
        print(f"  {status}: {name}")
        if not result:
            all_passed = False

    print("=" * 50)

    if all_passed:
        print("\nAll checks passed! Run with:")
        print("  python run_daily.py --run-now")
    else:
        print("\nSome checks failed. Please fix the issues above.")

    return all_passed


if __name__ == "__main__":
    success = main()
    sys.exit(0 if success else 1)
