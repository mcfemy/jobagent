# JobAgent — Full Pipeline Setup

## Files
```
jobagent/
  master-profile.json     ← your profile (already complete)
  job_scorer.py           ← scores jobs 0-100, learns from decisions
  job_scraper.py          ← pulls from USAJobs, Indeed, Glassdoor
  cv_generator.py         ← ATS CV PDF per job via Claude API
  cover_letter.py         ← cover letter PDF per job via Claude API
  approve_queue.py        ← FastAPI backend for dashboard
  approve_ui.html         ← approve queue dashboard (served by backend)
  form_filler.py          ← Playwright fills forms on approval
  scheduler.py            ← registers Windows Task Scheduler tasks
  requirements.txt
  jobagent.db             ← SQLite DB (auto-created)
  output/
    cvs/                  ← generated CV PDFs
    cover_letters/        ← generated cover letter PDFs
```

## One-time Setup (Anaconda Prompt)

```powershell
pip install -r requirements.txt --break-system-packages
playwright install chromium

# Set your keys (or hardcode in job_scraper.py)
setx USAJOBS_API_KEY "your_key_here"
setx ANTHROPIC_API_KEY "your_key_here"
```

## Daily Usage

### Terminal 1 — Start approve queue server (keep open)
```powershell
cd path\to\jobagent
python approve_queue.py
# Opens http://localhost:8765
```

### Terminal 2 — Run a scrape cycle now
```powershell
python job_scraper.py
# Scrapes all sources, scores everything, ready in queue
```

### Browser — Open dashboard
```
http://localhost:8765
```
- See all pending jobs ranked by score
- Click **prepare** → generates CV + cover letter
- Click **approve** → form filler launches, fills the application
- Review prefilled form, hit submit yourself (30-sec job)
- Mark outcome (interview/rejection) for the learning loop

## 24/7 Automation (Windows Task Scheduler)
```powershell
# Run as Administrator
python scheduler.py --install
```
This registers:
- Scraper every 6 hours (auto-finds + scores new jobs)
- Scorer every 30 min (scores any missed jobs)
- Approve queue starts on login (dashboard always available)

Check status:
```powershell
python scheduler.py --status
```

## Manual Commands

```powershell
# Score a specific job
python job_scorer.py --demo

# Generate CV for a job ID
python cv_generator.py --job-id abc123def456

# Generate cover letter for a job ID
python cover_letter.py --job-id abc123def456

# Run form filler on a URL
python form_filler.py --url "https://jobs.example.com/apply/123" --job-id abc123

# View scoring stats + learned weights
python job_scorer.py --stats

# Pending queue in terminal
python job_scorer.py --queue
```

## Learning Loop
Every approve/skip updates scorer weights automatically.
After ~20 decisions the agent knows your preferences.
After outcomes (interview/rejection) are marked, it correlates
which CV styles and companies respond — shifts generation accordingly.

## Visa / OPT handling
- Clearance-required roles get -20 penalty (likely filtered out)
- Federal roles flagged as visa-risk in tags
- "Work authorization: F1/OPT" pre-filled on all forms
- Claude proactively mentions OPT in cover letters positively
