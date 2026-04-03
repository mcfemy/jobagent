"""
approve_queue.py — FastAPI backend for the 30-second approve queue dashboard
Serves scored jobs, triggers CV + CL generation on approval, launches Playwright filler.

Usage:
    python approve_queue.py
    # Then open http://localhost:8765 in your browser
"""

import os, sys, json, sqlite3, subprocess
from datetime import datetime
from pathlib import Path

try:
    from fastapi import FastAPI, HTTPException
    from fastapi.responses import HTMLResponse, FileResponse
    from fastapi.staticfiles import StaticFiles
    from fastapi.middleware.cors import CORSMiddleware
    import uvicorn
    from pydantic import BaseModel
except ImportError:
    sys.exit("pip install fastapi uvicorn pydantic")

DB_PATH      = os.path.join(os.path.dirname(__file__), "jobagent.db")
PROFILE_PATH = os.path.join(os.path.dirname(__file__), "master-profile.json")
OUTPUT_DIR   = os.path.join(os.path.dirname(__file__), "output")

app = FastAPI(title="JobAgent Approve Queue")
app.add_middleware(CORSMiddleware, allow_origins=["*"],
                   allow_methods=["*"], allow_headers=["*"])

# ── DB helpers ────────────────────────────────────────────────────────────────
def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = get_conn()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS raw_jobs (
            job_id TEXT PRIMARY KEY, source TEXT, title TEXT,
            company TEXT, location TEXT, salary TEXT, url TEXT,
            jd TEXT, posted_at TEXT, scraped_at TEXT, scored INTEGER DEFAULT 0
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS scored_jobs (
            job_id TEXT PRIMARY KEY, title TEXT, company TEXT,
            url TEXT, source TEXT, salary TEXT, location TEXT,
            jd_snippet TEXT, keyword_score INTEGER, claude_score INTEGER,
            final_score INTEGER, score_reason TEXT,
            decision TEXT DEFAULT 'pending', outcome TEXT DEFAULT NULL,
            scored_at TEXT, decided_at TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS application_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id TEXT, title TEXT, company TEXT, url TEXT,
            cv_path TEXT, cl_path TEXT, action TEXT,
            submitted_at TEXT, outcome TEXT DEFAULT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS generated_docs
        (job_id TEXT, doc_type TEXT, path TEXT, created_at TEXT)
    """)
    conn.commit()
    conn.close()
# ── API models ────────────────────────────────────────────────────────────────
class DecisionPayload(BaseModel):
    job_id:   str
    action:   str   # 'approve' | 'skip' | 'save_later'
    outcome:  str = None

class OutcomePayload(BaseModel):
    job_id:  str
    outcome: str  # 'interview' | 'rejection' | 'no_response'

# ── Endpoints ─────────────────────────────────────────────────────────────────
@app.get("/api/queue")
def get_queue(limit: int = 20):
    """Return pending scored jobs, highest score first."""
    conn = get_conn()
    rows = conn.execute("""
        SELECT s.job_id, s.title, s.company, s.location, s.salary,
               s.final_score, s.keyword_score, s.claude_score,
               s.score_reason, s.decision, s.scored_at,
               r.url, r.source, r.jd
        FROM scored_jobs s
        LEFT JOIN raw_jobs r ON s.job_id = r.job_id
        WHERE s.decision = 'pending' AND s.final_score >= 45
        ORDER BY s.final_score DESC
        LIMIT ?
    """, (limit,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]

@app.get("/api/stats")
def get_stats():
    conn = get_conn()
    total    = conn.execute("SELECT COUNT(*) FROM scored_jobs").fetchone()[0]
    pending  = conn.execute("SELECT COUNT(*) FROM scored_jobs WHERE decision='pending'").fetchone()[0]
    approved = conn.execute("SELECT COUNT(*) FROM scored_jobs WHERE decision='approved'").fetchone()[0]
    applied  = conn.execute("SELECT COUNT(*) FROM application_log").fetchone()[0]
    interviews = conn.execute("SELECT COUNT(*) FROM application_log WHERE outcome='interview'").fetchone()[0]
    avg_row  = conn.execute("SELECT AVG(final_score) FROM scored_jobs").fetchone()[0]
    conn.close()
    return {
        "total_scored": total,
        "pending":      pending,
        "approved":     approved,
        "applied":      applied,
        "interviews":   interviews,
        "avg_score":    round(avg_row, 1) if avg_row else 0,
    }

@app.get("/api/docs/{job_id}")
def get_docs(job_id: str):
    """Check if CV and cover letter are ready for a job."""
    conn = get_conn()
    rows = conn.execute(
        "SELECT doc_type, path FROM generated_docs WHERE job_id=?", (job_id,)
    ).fetchall()
    conn.close()
    result = {}
    for row in rows:
        result[row["doc_type"]] = row["path"]
    return result

@app.post("/api/prepare/{job_id}")
def prepare_docs(job_id: str):
    """Generate CV + cover letter for a job (called when user previews)."""
    try:
        from cv_generator    import generate_cv
        from cover_letter    import generate_cover_letter
        cv_path = generate_cv(job_id=job_id)
        cl_path = generate_cover_letter(job_id=job_id)
        return {"cv": cv_path, "cover_letter": cl_path, "status": "ready"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/decide")
def decide(payload: DecisionPayload):
    """Record approve/skip decision. On approve, trigger form filler."""
    conn = get_conn()

    # Update scorer decision
    conn.execute(
        "UPDATE scored_jobs SET decision=?, decided_at=? WHERE job_id=?",
        (payload.action, datetime.now().isoformat(), payload.job_id)
    )

    if payload.action == "approve":
        # Get job details
        row = conn.execute("""
            SELECT s.title, s.company, r.url
            FROM scored_jobs s
            LEFT JOIN raw_jobs r ON s.job_id = r.job_id
            WHERE s.job_id=?
        """, (payload.job_id,)).fetchone()

        if row:
            # Log application
            docs = conn.execute(
                "SELECT doc_type, path FROM generated_docs WHERE job_id=?",
                (payload.job_id,)
            ).fetchall()
            doc_map = {d["doc_type"]: d["path"] for d in docs}

            conn.execute("""
                INSERT INTO application_log
                (job_id, title, company, url, cv_path, cl_path, action, submitted_at)
                VALUES (?,?,?,?,?,?,?,?)
            """, (
                payload.job_id, row["title"], row["company"], row["url"],
                doc_map.get("cv",""), doc_map.get("cover_letter",""),
                "approved", datetime.now().isoformat()
            ))

            # Launch form filler in background
            url = row["url"] or ""
            if url:
                subprocess.Popen([
                    sys.executable, "form_filler.py",
                    "--job-id", payload.job_id,
                    "--url", url
                ], cwd=os.path.dirname(__file__))

    conn.commit()
    conn.close()

    # Update scorer weights
    try:
        from job_scorer import record_decision
        record_decision(payload.job_id, payload.action)
    except Exception:
        pass

    return {"status": "ok", "action": payload.action}

@app.post("/api/outcome")
def record_outcome(payload: OutcomePayload):
    conn = get_conn()
    conn.execute(
        "UPDATE application_log SET outcome=? WHERE job_id=?",
        (payload.outcome, payload.job_id)
    )
    conn.commit()
    conn.close()
    try:
        from job_scorer import record_outcome as rs_outcome
        rs_outcome(payload.job_id, payload.outcome)
    except Exception:
        pass
    return {"status": "ok"}

@app.get("/api/applied")
def get_applied():
    conn = get_conn()
    rows = conn.execute("""
        SELECT * FROM application_log ORDER BY submitted_at DESC LIMIT 50
    """).fetchall()
    conn.close()
    return [dict(r) for r in rows]

@app.get("/file/{path:path}")
def serve_file(path: str):
    full = "/" + path
    if os.path.exists(full):
        return FileResponse(full)
    raise HTTPException(status_code=404)

@app.get("/", response_class=HTMLResponse)
def serve_ui():
    ui_path = os.path.join(os.path.dirname(__file__), "approve_ui.html")
    if os.path.exists(ui_path):
        return open(ui_path).read()
    return "<h1>approve_ui.html not found</h1>"

if __name__ == "__main__":
    init_db()
    print("\nJobAgent Approve Queue running at http://localhost:8765")
    print("Press Ctrl+C to stop.\n")
    uvicorn.run(app, host="0.0.0.0", port=8765, log_level="warning")
