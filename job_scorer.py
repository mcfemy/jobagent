"""
job_scorer.py — Adaptive Job Scorer for JobAgent
Scores jobs 0-100 using keyword matching + Claude API for borderline scores.
Stores all decisions in SQLite and learns from approvals/rejections.

Usage:
    python job_scorer.py --score '{"title":"Cloud Security Engineer","company":"AWS","jd":"..."}'
    python job_scorer.py --learn job_id approved
    python job_scorer.py --queue  # show pending queue
    python job_scorer.py --stats  # show scoring stats
"""

import json
import sqlite3
import argparse
import os
import re
import sys
import hashlib
from datetime import datetime
from groq import Groq

# ── Config ──────────────────────────────────────────────────────────────────
PROFILE_PATH   = os.path.join(os.path.dirname(__file__), "master-profile.json")
DB_PATH        = os.path.join(os.path.dirname(__file__), "jobagent.db")
BORDERLINE_LOW = 40   # below this → keyword score is final (likely bad match)
BORDERLINE_HIGH = 75  # above this → keyword score is final (clear match)
# Between 40-75 → call Claude API for semantic re-scoring

# ── Database setup ───────────────────────────────────────────────────────────
def init_db():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS scored_jobs (
            job_id      TEXT PRIMARY KEY,
            title       TEXT,
            company     TEXT,
            url         TEXT,
            source      TEXT,
            salary      TEXT,
            location    TEXT,
            jd_snippet  TEXT,
            keyword_score  INTEGER,
            claude_score   INTEGER,
            final_score    INTEGER,
            score_reason   TEXT,
            decision    TEXT DEFAULT 'pending',
            outcome     TEXT DEFAULT NULL,
            scored_at   TEXT,
            decided_at  TEXT
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS scorer_weights (
            feature     TEXT PRIMARY KEY,
            weight      REAL DEFAULT 1.0,
            updated_at  TEXT
        )
    """)
    # Seed default weights if empty
    defaults = [
        ("skill_match",      1.5),
        ("title_match",      1.8),
        ("location_match",   1.2),
        ("salary_match",     1.3),
        ("clearance_req",   -2.0),  # penalise clearance-required roles (F1 visa)
        ("remote",           1.1),
    ]
    for feature, w in defaults:
        c.execute("INSERT OR IGNORE INTO scorer_weights VALUES (?,?,?)",
                  (feature, w, datetime.now().isoformat()))
    conn.commit()
    conn.close()


def get_weights(conn):
    c = conn.cursor()
    c.execute("SELECT feature, weight FROM scorer_weights")
    return {row[0]: row[1] for row in c.fetchall()}


# ── Profile loader ───────────────────────────────────────────────────────────
def load_profile():
    with open(PROFILE_PATH, "r") as f:
        return json.load(f)


# ── Keyword scorer ───────────────────────────────────────────────────────────
def keyword_score(job: dict, profile: dict, weights: dict) -> tuple[int, str]:
    jd = (job.get("jd", "") + " " + job.get("title", "")).lower()
    reasons = []
    raw = 0.0

    # 1. Skill overlap
    skills = [s["name"].lower() for s in profile.get("skills", [])]
    matched_skills = [s for s in skills if s in jd]
    skill_ratio = len(matched_skills) / max(len(skills), 1)
    skill_pts = skill_ratio * 40 * weights.get("skill_match", 1.5)
    raw += skill_pts
    reasons.append(f"Skills: {len(matched_skills)}/{len(skills)} matched ({skill_ratio:.0%})")

    # 2. Title match
    target_titles = ["cloud security", "devsecops", "security engineer",
                     "security analyst", "network security", "soc analyst",
                     "information security", "cybersecurity"]
    title_lower = job.get("title", "").lower()
    title_hit = any(t in title_lower for t in target_titles)
    title_pts = 20 * weights.get("title_match", 1.8) if title_hit else 0
    raw += title_pts
    if title_hit:
        reasons.append(f"Title match: '{job.get('title')}'")

    # 3. Location / remote
    loc_pref = [l.lower() for l in profile.get("preferences", {}).get("locs", [])]
    job_loc  = job.get("location", "").lower()
    loc_hit  = any(p in job_loc for p in loc_pref) or "remote" in job_loc
    loc_pts  = 10 * weights.get("location_match", 1.2) if loc_hit else 0
    raw += loc_pts
    if loc_hit:
        reasons.append(f"Location ok: '{job.get('location')}'")
    if "remote" in job_loc:
        raw += 5 * weights.get("remote", 1.1)
        reasons.append("Remote bonus")

    # 4. Salary
    salary_str = str(job.get("salary", ""))
    salary_nums = re.findall(r'\d[\d,]+', salary_str)
    if salary_nums:
        top_sal = int(salary_nums[-1].replace(",", ""))
        min_sal = int(profile.get("preferences", {}).get("salaryMin", 90000))
        if top_sal >= min_sal:
            raw += 10 * weights.get("salary_match", 1.3)
            reasons.append(f"Salary ok: {salary_str}")
        else:
            raw -= 10
            reasons.append(f"Salary low: {salary_str}")

    # 5. Clearance penalty (F1 visa can't hold clearance)
    clearance_kw = ["ts/sci", "top secret", "secret clearance", "dod clearance",
                    "security clearance required", "clearance required"]
    if any(kw in jd for kw in clearance_kw):
        raw += -20 * abs(weights.get("clearance_req", 2.0))
        reasons.append("⚠ Clearance required — F1 visa conflict")

    # 6. Avoid keywords
    avoid_kw = ["helpdesk", "help desk", "tier 1", "tier-1", "customer service",
                "entry level", "junior", "staffing agency"]
    if any(kw in jd for kw in avoid_kw):
        raw -= 15
        reasons.append("⚠ Avoid keyword hit")

    score = max(0, min(100, int(raw)))
    return score, " | ".join(reasons)


# ── Claude semantic scorer ───────────────────────────────────────────────────
def claude_score(job: dict, profile: dict, keyword_score_val: int) -> tuple[int, str]:
    from groq import Groq
    client = Groq(api_key=os.environ.get("GROQ_API_KEY"))

    skills_list = ", ".join(s["name"] for s in profile.get("skills", [])[:20])
    certs_list  = ", ".join(c["name"] for c in profile.get("certifications", []))
    prefs       = profile.get("preferences", {})

    prompt = f"""You are a job-match scorer. Score this job 0-100 for this candidate.

CANDIDATE SNAPSHOT:
- Name: {profile['identity']['firstName']} {profile['identity']['lastName']}
- Target roles: {prefs.get('targetRole', 'Cloud Security / DevSecOps')}
- Top skills: {skills_list}
- Certifications: {certs_list}
- Location preference: {', '.join(prefs.get('locs', []))}
- Salary floor: ${prefs.get('salaryMin', '90000')}
- Visa: F1 / OPT eligible (CANNOT hold security clearance)
- Avoid: {prefs.get('avoid', 'helpdesk, junior, entry-level, staffing agencies')}

JOB LISTING:
Title: {job.get('title', 'N/A')}
Company: {job.get('company', 'N/A')}
Location: {job.get('location', 'N/A')}
Salary: {job.get('salary', 'Not listed')}
Description: {job.get('jd', '')[:1200]}

KEYWORD SCORE (already computed): {keyword_score_val}/100

Respond ONLY with JSON, no markdown:
{{"score": <0-100>, "reason": "<one sentence why>", "red_flags": ["<flag1>"]}}"""

    try:
        resp = client.chat.completions.create(
            model="llama-3.3-70b-versatile",
            messages=[{"role": "user", "content": prompt}],
            max_tokens=300,
            temperature=0.3,
        )
        raw  = resp.choices[0].message.content.strip()
        raw  = raw.replace("```json","").replace("```","").strip()
        data = json.loads(raw)
        score  = max(0, min(100, int(data.get("score", keyword_score_val))))
        reason = data.get("reason", "Groq semantic analysis")
        flags  = data.get("red_flags", [])
        if flags:
            reason += " | Red flags: " + ", ".join(flags)
        return score, reason
    except Exception as e:
        return keyword_score_val, f"Groq unavailable ({e}) — using keyword score"


# ── Main score function ──────────────────────────────────────────────────────
def score_job(job: dict) -> dict:
    init_db()
    profile = load_profile()
    conn    = sqlite3.connect(DB_PATH)
    weights = get_weights(conn)

    # Stable job ID
    id_str = f"{job.get('title','')}{job.get('company','')}{job.get('url','')}"
    job_id = hashlib.md5(id_str.encode()).hexdigest()[:12]

    # Check if already scored
    c = conn.cursor()
    c.execute("SELECT * FROM scored_jobs WHERE job_id=?", (job_id,))
    existing = c.fetchone()
    if existing:
        conn.close()
        print(f"[CACHED] {job_id} already scored")
        return {"job_id": job_id, "cached": True}

    # Keyword score
    kw_score, kw_reason = keyword_score(job, profile, weights)

    # Claude score only for borderline
    if BORDERLINE_LOW <= kw_score <= BORDERLINE_HIGH:
        print(f"  → Borderline ({kw_score}) — calling Claude API for semantic analysis...")
        cl_score, cl_reason = claude_score(job, profile, kw_score)
        final_score  = int((kw_score + cl_score) / 2)
        score_reason = f"KW:{kw_score} | Claude:{cl_score} | {cl_reason}"
    else:
        cl_score     = None
        final_score  = kw_score
        score_reason = kw_reason

    # Save
    c.execute("""
        INSERT OR REPLACE INTO scored_jobs
        (job_id, title, company, url, source, salary, location, jd_snippet,
         keyword_score, claude_score, final_score, score_reason, decision, scored_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'pending',?)
    """, (
        job_id,
        job.get("title", ""),
        job.get("company", ""),
        job.get("url", ""),
        job.get("source", ""),
        job.get("salary", ""),
        job.get("location", ""),
        job.get("jd", "")[:500],
        kw_score,
        cl_score,
        final_score,
        score_reason,
        datetime.now().isoformat()
    ))
    conn.commit()
    conn.close()

    result = {
        "job_id":        job_id,
        "title":         job.get("title"),
        "company":       job.get("company"),
        "keyword_score": kw_score,
        "claude_score":  cl_score,
        "final_score":   final_score,
        "reason":        score_reason,
        "decision":      "pending"
    }
    return result


# ── Learn from decision ──────────────────────────────────────────────────────
def record_decision(job_id: str, decision: str):
    """decision: 'approved' | 'skipped'"""
    init_db()
    conn = sqlite3.connect(DB_PATH)
    c    = conn.cursor()
    c.execute("""
        UPDATE scored_jobs SET decision=?, decided_at=? WHERE job_id=?
    """, (decision, datetime.now().isoformat(), job_id))

    # Simple weight reinforcement
    c.execute("SELECT final_score, score_reason FROM scored_jobs WHERE job_id=?", (job_id,))
    row = c.fetchone()
    if row:
        score, reason = row
        delta = 0.02 if decision == "approved" else -0.02
        # Nudge weights based on what was in reason
        updates = {
            "skill_match":   "Skills:" in reason,
            "title_match":   "Title match:" in reason,
            "location_match":"Location ok:" in reason,
            "remote":        "Remote" in reason,
        }
        for feature, hit in updates.items():
            if hit:
                c.execute("""
                    UPDATE scorer_weights
                    SET weight = MAX(0.1, MIN(3.0, weight + ?)), updated_at=?
                    WHERE feature=?
                """, (delta, datetime.now().isoformat(), feature))

    conn.commit()
    conn.close()
    print(f"✓ Recorded '{decision}' for {job_id} — weights updated")


def record_outcome(job_id: str, outcome: str):
    """outcome: 'interview' | 'rejection' | 'no_response'"""
    init_db()
    conn = sqlite3.connect(DB_PATH)
    c    = conn.cursor()
    c.execute("UPDATE scored_jobs SET outcome=? WHERE job_id=?", (outcome, job_id))
    conn.commit()
    conn.close()
    print(f"✓ Outcome '{outcome}' recorded for {job_id}")


# ── Queue / stats ────────────────────────────────────────────────────────────
def show_queue():
    init_db()
    conn = sqlite3.connect(DB_PATH)
    c    = conn.cursor()
    c.execute("""
        SELECT job_id, title, company, final_score, location, salary
        FROM scored_jobs WHERE decision='pending'
        ORDER BY final_score DESC
    """)
    rows = c.fetchall()
    conn.close()
    if not rows:
        print("No pending jobs.")
        return
    print(f"\n{'ID':<14} {'Score':>5}  {'Title':<35} {'Company':<22} {'Location'}")
    print("─" * 100)
    for r in rows:
        bar = "█" * (r[3] // 10) + "░" * (10 - r[3] // 10)
        print(f"{r[0]:<14} {r[3]:>4}  {bar}  {r[1][:33]:<35} {r[2][:20]:<22} {r[4]}")


def show_stats():
    init_db()
    conn = sqlite3.connect(DB_PATH)
    c    = conn.cursor()
    c.execute("SELECT COUNT(*), AVG(final_score) FROM scored_jobs")
    total, avg = c.fetchone()
    c.execute("SELECT COUNT(*) FROM scored_jobs WHERE decision='approved'")
    approved = c.fetchone()[0]
    c.execute("SELECT COUNT(*) FROM scored_jobs WHERE outcome='interview'")
    interviews = c.fetchone()[0]
    c.execute("SELECT feature, weight FROM scorer_weights ORDER BY weight DESC")
    weights = c.fetchall()
    conn.close()

    print(f"\n── JobAgent Scorer Stats ────────────────────")
    print(f"  Total scored:  {total}")
    print(f"  Avg score:     {avg:.1f}" if avg else "  Avg score:    n/a")
    print(f"  Approved:      {approved}")
    print(f"  Interviews:    {interviews}")
    print(f"\n── Current Weights ──────────────────────────")
    for feat, w in weights:
        print(f"  {feat:<20} {w:.3f}")


# ── CLI ──────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="JobAgent Scorer")
    parser.add_argument("--score",   type=str, help="JSON job listing to score")
    parser.add_argument("--learn",   nargs=2,  metavar=("JOB_ID", "DECISION"),
                        help="Record approve/skip decision")
    parser.add_argument("--outcome", nargs=2,  metavar=("JOB_ID", "OUTCOME"),
                        help="Record interview/rejection/no_response")
    parser.add_argument("--queue",   action="store_true", help="Show pending queue")
    parser.add_argument("--stats",   action="store_true", help="Show scoring stats")
    parser.add_argument("--demo",    action="store_true", help="Score 3 demo jobs")
    args = parser.parse_args()

    if args.score:
        job    = json.loads(args.score)
        result = score_job(job)
        print(json.dumps(result, indent=2))

    elif args.learn:
        record_decision(args.learn[0], args.learn[1])

    elif args.outcome:
        record_outcome(args.outcome[0], args.outcome[1])

    elif args.queue:
        show_queue()

    elif args.stats:
        show_stats()

    elif args.demo:
        demo_jobs = [
            {
                "title": "Cloud Security Engineer",
                "company": "Amazon Web Services",
                "location": "Remote — US",
                "salary": "$130,000 - $160,000",
                "source": "LinkedIn",
                "url": "https://amazon.jobs/demo1",
                "jd": "AWS seeks a Cloud Security Engineer. Requirements: AWS security services (GuardDuty, Security Hub, CloudTrail), IAM, VPC, incident response, SIEM, Splunk. CySA+ or Security+ preferred. Remote-first team."
            },
            {
                "title": "SOC Analyst Tier 1",
                "company": "Generic Staffing LLC",
                "location": "On-site, Dallas TX",
                "salary": "$45,000 - $55,000",
                "source": "Indeed",
                "url": "https://indeed.com/demo2",
                "jd": "Entry level SOC analyst. Monitor alerts, answer helpdesk tickets, basic network knowledge. No experience required. Staffing agency placement."
            },
            {
                "title": "DevSecOps Engineer",
                "company": "Palantir Technologies",
                "location": "Washington DC / Remote",
                "salary": "$115,000 - $145,000",
                "source": "LinkedIn",
                "url": "https://palantir.com/demo3",
                "jd": "DevSecOps engineer to integrate security into CI/CD pipelines. Skills: Kubernetes, Terraform, AWS, vulnerability assessment, penetration testing, SIEM. Clearance preferred but not required. Strong growth opportunity."
            }
        ]
        print("\n── Demo Scoring Run ─────────────────────────\n")
        for job in demo_jobs:
            print(f"Scoring: {job['title']} @ {job['company']} ...")
            result = score_job(job)
            score  = result.get("final_score", result.get("cached", 0))
            if result.get("cached"):
                print(f"  [cached — skipping]")
                continue
            bar    = "█" * (score // 10) + "░" * (10 - score // 10)
            print(f"  Score: {score}/100  [{bar}]")
            print(f"  Reason: {result['reason'][:120]}")
            print()
        show_queue()

    else:
        parser.print_help()
