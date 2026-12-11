# 24/7 deployment via GitHub Actions

This is what makes the scraper run every day at 9:00 AM IST even when
your laptop is closed, powered off, or travelling.

GitHub's hosted runners execute the `.github/workflows/daily.yml`
workflow on a cron schedule, run the scraper, update the Google Sheet,
email you the summary, then commit the updated dedup DB back to the
repo so the next day's run resumes correctly.

## One-time setup (do this once)

### 1. Create a GitHub repo

Make it **private** — this repo contains your config, your sheet ID,
and the committed dedup DB. Don't put it on a public repo.

```bash
cd "C:\Users\asaug\Desktop\Lead_generation_Agent_new"
git init
git add .
git status   # double-check: credentials.json and config.yaml should NOT be staged
git commit -m "Initial commit"
git branch -M main
git remote add origin https://github.com/<your-username>/<your-repo>.git
git push -u origin main
```

The `.gitignore` already excludes `credentials.json` and `config.yaml`.
Verify before the first push by running `git status` — if you see
either file listed as staged, stop and fix `.gitignore`.

### 2. Add two secrets in GitHub

Go to **repo → Settings → Secrets and variables → Actions → New
repository secret**:

| Name                   | Value                                                                                   |
| ---------------------- | --------------------------------------------------------------------------------------- |
| `GOOGLE_CREDENTIALS`   | Paste the **entire contents** of your local `credentials.json` file (the service account JSON) |
| `GMAIL_APP_PASSWORD`   | Your Gmail app password (the 16-char string Google gives you; spaces are fine)          |

That's all the secrets. Everything else (sheet ID, recipient email,
district list) lives in `config.example.yaml` and is fine to commit.

### 3. Share your Google Sheet with the service account

Open `credentials.json` and find the `client_email` field — it looks
like `something@something.iam.gserviceaccount.com`.

Open your Google Sheet, click **Share**, paste that email, set it to
**Editor**, uncheck "Notify people", and click Share.

### 4. Fire a test run

Go to **repo → Actions → Daily Lead Scrape → Run workflow** (the
button on the right). Tick "Force full 14-day lookback window" so the
first run seeds the dedup DB. Click **Run workflow**.

The workflow takes ~30-60 min on the first run (it's scraping ~12k
RERA projects and running ~650 WBPCB queries). When it finishes you
should see:

- An email in your inbox with the daily summary
- A green checkmark on the workflow run
- A commit on `main` from `lead-gen-bot` with message
  `chore(state): update dedup state from scheduled run [skip ci]`
- Fresh data in your Google Sheet

### 5. That's it — cron takes over

The workflow fires itself at `30 3 * * *` UTC (= 9:00 AM IST) every
day from now on. No further action needed.

## Changing the schedule

Edit `.github/workflows/daily.yml`, line `- cron: "30 3 * * *"`. Cron
format is `minute hour day month day-of-week`. **Times are UTC**, not
IST. IST = UTC + 5:30, so:

| Want IST  | Use UTC   | Cron         |
| --------- | --------- | ------------ |
| 09:00 IST | 03:30 UTC | `30 3 * * *` |
| 18:00 IST | 12:30 UTC | `30 12 * * *`|
| 00:00 IST | 18:30 UTC | `30 18 * * *`|

## Rotating the Gmail app password

If you ever change it:

1. Generate a new app password at <https://myaccount.google.com/apppasswords>
2. Update the `GMAIL_APP_PASSWORD` secret in GitHub
3. (Optional) Revoke the old app password

No code change needed.

## Running locally (unchanged)

```bash
python run_daily.py --run-now            # incremental
python run_daily.py --run-now --full     # force 14-day window
```

Your local `config.yaml` (not committed) keeps the password; the env
var just overrides it when present.

## Troubleshooting

- **First run failed with "GOOGLE_CREDENTIALS secret is empty"** →
  The secret wasn't set. Re-do step 2.
- **Workflow passed but no email** → Check the `GMAIL_APP_PASSWORD`
  secret matches your Gmail app password exactly (spaces intact).
  Also verify in the workflow logs that "Email sender initialized"
  appeared, then "Sending completion email..." near the end.
- **"Could not push" error on state commit** → The workflow has
  `permissions: contents: write`. If you changed that, restore it.
- **Google Sheet not updating** → Verify the service account email
  has Editor access (step 3). Check workflow logs for "Sheet update
  failed" lines.
- **Log artifact** — every run uploads `data/logs/` as a downloadable
  artifact under the workflow run page (kept for 14 days).
