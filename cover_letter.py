"""
cover_letter.py — Personalized cover letter generator for JobAgent
Uses Claude API to write in Oluwafemi's voice, outputs PDF.

Usage:
    python cover_letter.py --job-id <job_id>
    python cover_letter.py --title "Security Engineer" --company "AWS" --jd "..."
"""

import os, sys, json, argparse, sqlite3, re
from datetime import datetime
from pathlib import Path

try:
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import inch
    from reportlab.lib import colors
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, HRFlowable
    from reportlab.lib.enums import TA_LEFT, TA_JUSTIFY
except ImportError:
    sys.exit("pip install reportlab")

try:
    import anthropic
except ImportError:
    sys.exit("pip install anthropic")

PROFILE_PATH = os.path.join(os.path.dirname(__file__), "master-profile.json")
DB_PATH      = os.path.join(os.path.dirname(__file__), "jobagent.db")
OUTPUT_DIR   = os.path.join(os.path.dirname(__file__), "output", "cover_letters")
os.makedirs(OUTPUT_DIR, exist_ok=True)

BLACK  = colors.HexColor("#0a0a0a")
DARK   = colors.HexColor("#1a365d")
MID    = colors.HexColor("#4a5568")
LIGHT  = colors.HexColor("#718096")
RULE   = colors.HexColor("#e2e8f0")

def make_styles():
    return {
        "name": ParagraphStyle("name", fontName="Helvetica-Bold", fontSize=14,
            textColor=DARK, spaceAfter=2),
        "contact": ParagraphStyle("contact", fontName="Helvetica", fontSize=8.5,
            textColor=MID, spaceAfter=10),
        "date": ParagraphStyle("date", fontName="Helvetica", fontSize=9,
            textColor=LIGHT, spaceAfter=14),
        "addressee": ParagraphStyle("addressee", fontName="Helvetica", fontSize=9.5,
            textColor=BLACK, spaceAfter=14, leading=15),
        "body": ParagraphStyle("body", fontName="Helvetica", fontSize=9.8,
            textColor=BLACK, spaceAfter=12, leading=16, alignment=TA_JUSTIFY),
        "sign": ParagraphStyle("sign", fontName="Helvetica", fontSize=9.5,
            textColor=BLACK, spaceAfter=4),
        "name_sign": ParagraphStyle("name_sign", fontName="Helvetica-Bold", fontSize=10,
            textColor=DARK),
    }

# ── Claude writes the letter ──────────────────────────────────────────────────
def write_letter(profile, job_title, company, jd):
    client = anthropic.Anthropic()

    ident   = profile["identity"]
    summary = profile.get("summary", {})
    exp     = profile.get("experience", [])
    certs   = [c["name"] for c in profile.get("certifications",[]) if c.get("status")=="Active"]

    # Build experience summary for Claude
    exp_summary = ""
    for e in exp[:3]:
        exp_summary += f"- {e['title']} at {e['company']} ({e['start']}–{e['end']})\n"

    prompt = f"""Write a cover letter for this candidate applying to a specific job.

CANDIDATE:
Name: {ident['firstName']} {ident['lastName']}
Background: {summary.get('text','')}
Unique value: {summary.get('unique','')}
Recent experience:
{exp_summary}
Active certifications: {', '.join(certs[:6])}
Visa: F1 / OPT eligible (mention this proactively and positively)

TARGET JOB:
Title: {job_title}
Company: {company}
JD excerpt: {jd[:1500]}

WRITING STYLE REQUIREMENTS:
- Write in first person, conversational but professional
- Sound like a real person, not a template
- DO NOT use: "I am writing to express my interest", "I am excited about the opportunity",
  "leverage", "utilize", "synergy", "passionate about", "team player"
- DO NOT use em dashes or bullet points
- 3 paragraphs: (1) who I am and why this specific company, (2) what I bring that matches the JD,
  (3) brief close mentioning OPT/visa and eagerness to interview
- Each paragraph 3-5 sentences
- Reference something specific about the company if possible
- Sound like someone who has been in the industry 10+ years and knows what they're doing

Return ONLY the 3 paragraphs as plain text, no salutation, no sign-off, no subject line.
Separate paragraphs with a blank line."""

    try:
        resp = client.messages.create(
            model="claude-sonnet-4-20250514",
            max_tokens=800,
            messages=[{"role": "user", "content": prompt}]
        )
        return resp.content[0].text.strip()
    except Exception as e:
        print(f"  [CL] Claude error: {e}")
        return f"I am applying for the {job_title} role at {company}. With over 10 years in enterprise networking and cybersecurity, I bring a rare combination of deep infrastructure knowledge and hands-on security skills. My work at AT&T Global Network Services and current M.Eng. studies at the University of Maryland have given me both the theoretical grounding and practical experience to contribute immediately.\n\nMy background in VoIP network engineering, combined with certifications including CompTIA Security+, CySA+, and AWS Cloud Practitioner, aligns directly with what your team needs. I have hands-on experience with the tools your JD references and I have applied them in production environments.\n\nI hold an F1 visa and am eligible for OPT, requiring no sponsorship at this stage. I would welcome the chance to discuss how my background fits your team."

# ── PDF builder ───────────────────────────────────────────────────────────────
def build_cl_pdf(profile, body_text, job_title, company, job_id):
    safe_co   = re.sub(r'[^a-zA-Z0-9]', '_', company)[:20]
    filename  = f"CL_{safe_co}_{job_id[:8]}.pdf"
    filepath  = os.path.join(OUTPUT_DIR, filename)

    doc = SimpleDocTemplate(
        filepath, pagesize=letter,
        leftMargin=1.0*inch, rightMargin=1.0*inch,
        topMargin=0.8*inch, bottomMargin=0.8*inch
    )
    S = make_styles()
    story = []
    ident = profile["identity"]

    # Header
    story.append(Paragraph(f"{ident['firstName']} {ident['lastName']}", S["name"]))
    contact = " · ".join(filter(None,[
        ident.get("email",""), ident.get("phone",""),
        ident.get("linkedin",""), ident.get("location","")
    ]))
    story.append(Paragraph(contact, S["contact"]))
    story.append(HRFlowable(width="100%", thickness=0.8, color=RULE, spaceAfter=14))

    # Date
    story.append(Paragraph(datetime.now().strftime("%B %d, %Y"), S["date"]))

    # Addressee block
    story.append(Paragraph(f"Hiring Manager<br/>{company}", S["addressee"]))

    # Salutation
    story.append(Paragraph(f"Dear Hiring Team at {company},", S["body"]))

    # Body paragraphs
    for para in body_text.split("\n\n"):
        para = para.strip()
        if para:
            story.append(Paragraph(para, S["body"]))

    # Sign-off
    story.append(Spacer(1, 10))
    story.append(Paragraph("Sincerely,", S["sign"]))
    story.append(Spacer(1, 20))
    story.append(Paragraph(f"{ident['firstName']} {ident['lastName']}", S["name_sign"]))

    doc.build(story)
    return filepath

# ── Main ──────────────────────────────────────────────────────────────────────
def generate_cover_letter(job_id=None, jd=None, job_title=None, company=None):
    with open(PROFILE_PATH) as f:
        profile = json.load(f)

    if job_id:
        conn = sqlite3.connect(DB_PATH)
        c    = conn.cursor()
        c.execute("SELECT title, company, jd FROM raw_jobs WHERE job_id=?", (job_id,))
        row = c.fetchone()
        if not row:
            c.execute("SELECT title, company, jd_snippet FROM scored_jobs WHERE job_id=?", (job_id,))
            row = c.fetchone()
        conn.close()
        if not row:
            print(f"Job {job_id} not found.")
            return None
        job_title, company, jd = row

    print(f"Writing cover letter: {job_title} @ {company}")
    print("  → Calling Claude...")
    body = write_letter(profile, job_title, company, jd or "")

    uid  = job_id or f"manual_{datetime.now().strftime('%Y%m%d%H%M%S')}"
    path = build_cl_pdf(profile, body, job_title, company, uid)
    print(f"  ✓ Cover letter saved: {path}")

    if job_id:
        conn = sqlite3.connect(DB_PATH)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS generated_docs
            (job_id TEXT, doc_type TEXT, path TEXT, created_at TEXT)
        """)
        conn.execute("INSERT INTO generated_docs VALUES (?,?,?,?)",
                     (job_id, "cover_letter", path, datetime.now().isoformat()))
        conn.commit()
        conn.close()

    return path

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--job-id",  help="Job ID from DB")
    parser.add_argument("--jd",      help="Raw JD text")
    parser.add_argument("--title",   help="Job title")
    parser.add_argument("--company", help="Company name")
    args = parser.parse_args()

    if args.job_id:
        generate_cover_letter(job_id=args.job_id)
    elif args.jd and args.title and args.company:
        generate_cover_letter(jd=args.jd, job_title=args.title, company=args.company)
    else:
        parser.print_help()
