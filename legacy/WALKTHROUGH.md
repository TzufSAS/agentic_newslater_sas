# SAS Content Agent — Walkthrough

## What Changed

### Fallback Mode (No API Key)

When `OPENAI_API_KEY` is empty or contains a placeholder, the agent now cleanly:
- **Skips LLM analysis entirely** — no OpenAI import, no API call
- **Sends ALL scraped articles** in the email digest (with score 5/10)
- **Shows clear log messages**: `⚠️ No OpenAI API key — skipping LLM analysis`
- **Adjusts email footer**: shows "LLM analysis not configured" instead of "Powered by GPT-4o-mini"

### Files Modified

| File | Change |
|------|--------|
| `analyzer/relevance.py` | Added `_has_valid_api_key()` helper, deferred `openai` import, improved placeholder detection |
| `main.py` | Separate LLM/fallback flow, passes `llm_used` flag to emailer |
| `emailer/sender.py` | Dynamic footer text based on `llm_used` parameter |

---

## How to Run

```bash
# Activate the virtual environment
cd /Users/tzufraif/Projects/scraping_sas_agents
source .venv/bin/activate

# Option 1: Scrape only (fastest, no email)
python main.py --scrape-only

# Option 2: Dry run (scrape + shows what email would contain, no email sent)
python main.py --dry-run

# Option 3: Full run (scrape + send email)
python main.py
```

> **Tip:** To enable communities scraping, run:
> ```bash
> pip install playwright && python -m playwright install chromium
> ```

---

## Push to GitHub & Set Up Daily Action

### 1. Create a GitHub repository

Go to [github.com/new](https://github.com/new) and create a new repo (e.g. `scraping_sas_agents`).

### 2. Push the code

```bash
cd /Users/tzufraif/Projects/scraping_sas_agents
git init
git add .
git commit -m "Initial commit: SAS Content Agent with fallback mode"
git branch -M main
git remote add origin https://github.com/<YOUR_USERNAME>/scraping_sas_agents.git
git push -u origin main
```

### 3. Add GitHub Secrets

Go to **repo → Settings → Secrets and variables → Actions → New repository secret** and add:

| Secret | Value |
|--------|-------|
| `SMTP_SERVER` | `smtp.office365.com` |
| `SMTP_PORT` | `587` |
| `EMAIL_USERNAME` | `tzuf@miac.com` |
| `EMAIL_PASSWORD` | *(your app password)* |
| `EMAIL_RECIPIENTS` | `tzuf@miac.com` |
| `OPENAI_API_KEY` | *(leave empty for now, add later)* |

### 4. The Action is ready!

The workflow at `.github/workflows/daily_digest.yml` will:
- Run **daily at 08:00 Israel time** (06:00 UTC)
- Can be **triggered manually** via the "Run workflow" button in the Actions tab
- When `OPENAI_API_KEY` secret is empty/missing → sends all articles (fallback mode)
- When you add a real API key later → automatically switches to LLM-filtered digest
