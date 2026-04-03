"""
job_scraper.py — Multi-source job scraper for JobAgent
Sources: USAJobs REST API, Indeed RSS, Glassdoor scraping
Runs on schedule, scores every listing, dumps to SQLite.

Usage:
    python job_scraper.py               # single run, all sources
    python job_scraper.py --source usajobs
    python job_scraper.py --source indeed
    python job_scraper.py --source glassdoor
    python job_scraper.py --daemon      # run every 6 hours forever
"""

import os, sys, json, time, sqlite3, hashlib, argparse, re
from datetime import datetime
import xml.etree.ElementTree as ET

try:
    import requests
except ImportError:
    sys.exit("pip install requests")

try:
    from bs4 import BeautifulSoup
except ImportError:
    sys.exit("pip install beautifulsoup4")

# ── Config — edit these ──────────────────────────────────────────────────────
USAJOBS_API_KEY   = os.environ.get("USAJOBS_API_KEY", "YOUR_USAJOBS_API_KEY")
USAJOBS_EMAIL     = os.environ.get("USAJOBS_EMAIL",   "mcfemy@gmail.com")
DB_PATH           = os.path.join(os.path.dirname(__file__), "jobagent.db")
PROFILE_PATH      = os.path.join(os.path.dirname(__file__), "master-profile.json")
SCRAPE_INTERVAL_H = 6   # hours between runs in daemon mode

SEARCH_KEYWORDS = [
    # Internships
    "cybersecurity intern",
    "security engineer intern",
    "cloud security intern",
    "network security intern",
    "SOC intern",
    "information security intern",
    "IT security intern",
    # Full-time targets
    "cloud security engineer",
    "devsecops engineer",
    "cybersecurity analyst",
    "network security engineer",
    "security operations analyst",
    "information security engineer",
    "AWS security engineer",
    "security architect",
    "penetration tester",
    "vulnerability analyst",
    "threat intelligence analyst",
    "incident response analyst",
    "SIEM engineer",
    "identity access management",
    "GRC analyst",
    "security consultant",
    # Broader roles you can do
    "network engineer security",
    "cloud engineer AWS",
    "systems administrator security",
    "IT security analyst",
    "junior security engineer",
]

LOCATIONS = ["Remote", "Maryland", "Virginia", "Washington DC", "New York", "Texas", "Florida", "Colorado", "Massachusetts", "Pennsylvania", "California", "Texas", "Washington, D.C.", "dc", "San Francisco", "Seattle", "Chicago", "Atlanta", "Boston", "Denver", "Austin", "Los Angeles"]

# ── DB setup ─────────────────────────────────────────────────────────────────
def init_db():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS raw_jobs (
            job_id      TEXT PRIMARY KEY,
            source      TEXT,
            title       TEXT,
            company     TEXT,
            location    TEXT,
            salary      TEXT,
            url         TEXT,
            jd          TEXT,
            posted_at   TEXT,
            scraped_at  TEXT,
            scored      INTEGER DEFAULT 0
        )
    """)
    conn.commit()
    conn.close()

def job_exists(job_id):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT 1 FROM raw_jobs WHERE job_id=?", (job_id,))
    exists = c.fetchone() is not None
    conn.close()
    return exists

def save_job(job):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("""
        INSERT OR IGNORE INTO raw_jobs
        (job_id, source, title, company, location, salary, url, jd, posted_at, scraped_at)
        VALUES (?,?,?,?,?,?,?,?,?,?)
    """, (
        job["job_id"], job["source"], job["title"], job["company"],
        job.get("location",""), job.get("salary",""), job.get("url",""),
        job.get("jd",""), job.get("posted_at",""), datetime.now().isoformat()
    ))
    conn.commit()
    conn.close()

def make_id(source, title, company, url=""):
    raw = f"{source}{title}{company}{url}"
    return hashlib.md5(raw.encode()).hexdigest()[:14]

# ── USAJobs scraper ──────────────────────────────────────────────────────────
def scrape_usajobs(keyword, location="", max_results=25):
    url = "https://data.usajobs.gov/api/search"
    headers = {
        "Host":              "data.usajobs.gov",
        "User-Agent":        USAJOBS_EMAIL,
        "Authorization-Key": USAJOBS_API_KEY,
    }
    params = {
        "Keyword":        keyword,
        "LocationName":   location,
        "ResultsPerPage": max_results,
        "Fields":         "minimum",
        "SortField":      "OpenDate",
        "SortDirection":  "Desc",
    }
    try:
        r = requests.get(url, headers=headers, params=params, timeout=15)
        r.raise_for_status()
        data = r.json()
    except Exception as e:
        print(f"  [USAJobs] Error: {e}")
        return []

    jobs = []
    for item in data.get("SearchResult", {}).get("SearchResultItems", []):
        d = item.get("MatchedObjectDescriptor", {})
        salary_range = d.get("PositionRemuneration", [{}])
        sal = ""
        if salary_range:
            s = salary_range[0]
            sal = f"${s.get('MinimumRange','')}" + (f" – ${s.get('MaximumRange','')}" if s.get('MaximumRange') else "")

        locations = d.get("PositionLocation", [{}])
        loc = locations[0].get("LocationName", "") if locations else ""

        title   = d.get("PositionTitle", "")
        company = d.get("OrganizationName", "")
        app_url = d.get("PositionURI", "")
        jd      = d.get("QualificationSummary", "") or d.get("UserArea", {}).get("Details", {}).get("JobSummary", "")

        job_id = make_id("usajobs", title, company, app_url)
        if job_exists(job_id):
            continue

        jobs.append({
            "job_id":    job_id,
            "source":    "USAJobs",
            "title":     title,
            "company":   company,
            "location":  loc,
            "salary":    sal,
            "url":       app_url,
            "jd":        jd[:3000],
            "posted_at": d.get("PublicationStartDate", ""),
        })
    return jobs

# ── Indeed RSS scraper ───────────────────────────────────────────────────────
def scrape_indeed(keyword, location="remote"):
    kw_encoded  = keyword.replace(" ", "+")
    loc_encoded = location.replace(" ", "+")
    url = f"https://www.indeed.com/rss?q={kw_encoded}&l={loc_encoded}&sort=date"
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    try:
        r = requests.get(url, headers=headers, timeout=15)
        r.raise_for_status()
    except Exception as e:
        print(f"  [Indeed] Error: {e}")
        return []

    jobs = []
    try:
        root  = ET.fromstring(r.content)
        items = root.findall(".//item")
    except ET.ParseError:
        print("  [Indeed] RSS parse error")
        return []

    for item in items[:20]:
        title = (item.findtext("title") or "").strip()
        link  = (item.findtext("link") or "").strip()
        desc  = (item.findtext("description") or "").strip()
        pub   = (item.findtext("pubDate") or "").strip()

        soup = BeautifulSoup(desc, "html.parser")
        jd   = soup.get_text(separator=" ").strip()

        parts   = title.split(" - ")
        role    = parts[0].strip() if parts else title
        company = parts[1].strip() if len(parts) > 1 else "Unknown"

        job_id = make_id("indeed", role, company, link)
        if job_exists(job_id):
            continue

        jobs.append({
            "job_id":    job_id,
            "source":    "Indeed",
            "title":     role,
            "company":   company,
            "location":  location,
            "salary":    "",
            "url":       link,
            "jd":        jd[:3000],
            "posted_at": pub,
        })
    return jobs

# ── Glassdoor scraper ────────────────────────────────────────────────────────
def scrape_glassdoor(keyword, location="remote"):
    kw_slug  = keyword.lower().replace(" ", "-")
    loc_slug = location.lower().replace(" ", "-")
    url = f"https://www.glassdoor.com/Job/{loc_slug}-{kw_slug}-jobs-SRCH_IL.0,6_IS2_KO7,100.htm"
    headers = {
        "User-Agent":      "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept":          "text/html,application/xhtml+xml",
        "Referer":         "https://www.glassdoor.com/",
    }
    try:
        r = requests.get(url, headers=headers, timeout=20)
        r.raise_for_status()
    except Exception as e:
        print(f"  [Glassdoor] Error ({e}) — site may require JS. Skipping.")
        return []

    soup  = BeautifulSoup(r.text, "html.parser")
    cards = soup.find_all("li", class_=re.compile("JobsList_jobListItem"))
    if not cards:
        cards = soup.find_all("div", attrs={"data-test": "jobListing"})

    jobs = []
    for card in cards[:20]:
        try:
            title_el   = card.find(attrs={"data-test": "job-title"}) or card.find("a", class_=re.compile("jobTitle"))
            company_el = card.find(attrs={"data-test": "employer-name"}) or card.find(class_=re.compile("employer"))
            loc_el     = card.find(attrs={"data-test": "emp-location"}) or card.find(class_=re.compile("location"))
            sal_el     = card.find(attrs={"data-test": "detailSalary"}) or card.find(class_=re.compile("salary"))
            link_el    = card.find("a", href=True)

            title   = title_el.get_text(strip=True)   if title_el   else ""
            company = company_el.get_text(strip=True) if company_el else ""
            loc     = loc_el.get_text(strip=True)     if loc_el     else location
            sal     = sal_el.get_text(strip=True)     if sal_el     else ""
            href    = link_el["href"]                  if link_el    else ""
            if href and not href.startswith("http"):
                href = "https://www.glassdoor.com" + href

            if not title or not company:
                continue

            job_id = make_id("glassdoor", title, company, href)
            if job_exists(job_id):
                continue

            jobs.append({
                "job_id":    job_id,
                "source":    "Glassdoor",
                "title":     title,
                "company":   company,
                "location":  loc,
                "salary":    sal,
                "url":       href,
                "jd":        "",
                "posted_at": "",
            })
        except Exception:
            continue
    return jobs

# ── Main run ─────────────────────────────────────────────────────────────────
def run_all(source_filter=None):
    init_db()
    print(f"\n[{datetime.now().strftime('%Y-%m-%d %H:%M')}] JobAgent Scraper starting...")

    total_new = 0

    for keyword in SEARCH_KEYWORDS:
        print(f"\n  Keyword: '{keyword}'")

        if not source_filter or source_filter == "usajobs":
            print("    → USAJobs...")
            for loc in ["", "Remote"]:
                jobs = scrape_usajobs(keyword, loc)
                for job in jobs:
                    save_job(job)
                    total_new += 1
                    print(f"      + {job['title']} @ {job['company']} [{job['location']}]")
                time.sleep(1)

        if not source_filter or source_filter == "indeed":
            print("    → Indeed RSS...")
            for loc in ["remote", "Maryland", "Virginia"]:
                jobs = scrape_indeed(keyword, loc)
                for job in jobs:
                    save_job(job)
                    total_new += 1
                    print(f"      + {job['title']} @ {job['company']}")
                time.sleep(2)

        if not source_filter or source_filter == "glassdoor":
            print("    → Glassdoor...")
            jobs = scrape_glassdoor(keyword, "remote")
            for job in jobs:
                save_job(job)
                total_new += 1
                print(f"      + {job['title']} @ {job['company']}")
            time.sleep(3)

    print(f"\n✓ Done. {total_new} new jobs saved to DB.")

    if total_new > 0:
        print("  → Handing off to scorer...")
        score_new_jobs()

def score_new_jobs():
    """Score all raw_jobs not yet scored."""
    try:
        from job_scorer import score_job
    except ImportError:
        print("  [scorer] job_scorer.py not found — skipping auto-score")
        return

    conn = sqlite3.connect(DB_PATH)
    c    = conn.cursor()
    c.execute("SELECT job_id, title, company, location, salary, url, jd, source FROM raw_jobs WHERE scored=0")
    rows = c.fetchall()
    conn.close()

    for row in rows:
        job_id, title, company, location, salary, url, jd, source = row
        job = {"title": title, "company": company, "location": location,
               "salary": salary, "url": url, "jd": jd, "source": source}
        try:
            result = score_job(job)
            print(f"  Scored: {result.get('final_score','?')}/100 — {title} @ {company}")
        except Exception as e:
            print(f"  Score error for {title}: {e}")

        conn = sqlite3.connect(DB_PATH)
        conn.execute("UPDATE raw_jobs SET scored=1 WHERE job_id=?", (job_id,))
        conn.commit()
        conn.close()
        time.sleep(0.5)

# ── CLI ───────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="JobAgent Scraper")
    parser.add_argument("--source", choices=["usajobs","indeed","glassdoor"],
                        help="Run only one source")
    parser.add_argument("--daemon", action="store_true",
                        help=f"Run every {SCRAPE_INTERVAL_H}h continuously")
    parser.add_argument("--score-only", action="store_true",
                        help="Skip scraping, just score unscored jobs")
    args = parser.parse_args()

    if args.score_only:
        init_db()
        score_new_jobs()
    elif args.daemon:
        print(f"Daemon mode — running every {SCRAPE_INTERVAL_H} hours. Ctrl+C to stop.")
        while True:
            run_all(args.source)
            print(f"  Sleeping {SCRAPE_INTERVAL_H}h...")
            time.sleep(SCRAPE_INTERVAL_H * 3600)
    else:
        run_all(args.source)
