"""
cv_generator.py — ATS-optimized CV generator for JobAgent
Reads master-profile.json + job JD, uses Claude API to rerank bullets,
outputs a clean single-page PDF tailored to each job.

Usage:
    python cv_generator.py --job-id <job_id>
    python cv_generator.py --jd "Cloud Security Engineer at AWS..." --title "Cloud Security Eng" --company "AWS"
"""

import os, sys, json, argparse, sqlite3, re
from datetime import datetime
from pathlib import Path

try:
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import inch
    from reportlab.lib import colors
    from reportlab.platypus import (SimpleDocTemplate, Paragraph, Spacer,
                                    HRFlowable, Table, TableStyle)
    from reportlab.lib.enums import TA_LEFT, TA_CENTER, TA_RIGHT, TA_JUSTIFY
except ImportError:
    sys.exit("pip install reportlab")

try:
    import anthropic
except ImportError:
    sys.exit("pip install anthropic")

PROFILE_PATH = os.path.join(os.path.dirname(__file__), "master-profile.json")
DB_PATH      = os.path.join(os.path.dirname(__file__), "jobagent.db")
OUTPUT_DIR   = os.path.join(os.path.dirname(__file__), "output", "cvs")
os.makedirs(OUTPUT_DIR, exist_ok=True)

# ── Colors ───────────────────────────────────────────────────────────────────
BLACK  = colors.HexColor("#0a0a0a")
DARK   = colors.HexColor("#1a1a2e")
MID    = colors.HexColor("#4a5568")
LIGHT  = colors.HexColor("#718096")
RULE   = colors.HexColor("#e2e8f0")
ACCENT = colors.HexColor("#1a365d")

# ── Styles ───────────────────────────────────────────────────────────────────
def make_styles():
    return {
        "name": ParagraphStyle("name",
            fontName="Helvetica-Bold", fontSize=18, textColor=DARK,
            spaceAfter=2, alignment=TA_CENTER),
        "contact": ParagraphStyle("contact",
            fontName="Helvetica", fontSize=8.5, textColor=MID,
            spaceAfter=4, alignment=TA_CENTER),
        "section_head": ParagraphStyle("section_head",
            fontName="Helvetica-Bold", fontSize=9.5, textColor=ACCENT,
            spaceBefore=8, spaceAfter=3, textTransform="uppercase",
            letterSpacing=1.2),
        "job_title": ParagraphStyle("job_title",
            fontName="Helvetica-Bold", fontSize=9.5, textColor=BLACK,
            spaceAfter=0),
        "job_meta": ParagraphStyle("job_meta",
            fontName="Helvetica-Oblique", fontSize=8.5, textColor=LIGHT,
            spaceAfter=3),
        "bullet": ParagraphStyle("bullet",
            fontName="Helvetica", fontSize=8.8, textColor=BLACK,
            spaceAfter=2, leftIndent=10, firstLineIndent=-8,
            leading=13),
        "edu_line": ParagraphStyle("edu_line",
            fontName="Helvetica", fontSize=8.8, textColor=BLACK,
            spaceAfter=2),
        "skill_cat": ParagraphStyle("skill_cat",
            fontName="Helvetica-Bold", fontSize=8.5, textColor=BLACK,
            spaceAfter=2),
        "skill_val": ParagraphStyle("skill_val",
            fontName="Helvetica", fontSize=8.5, textColor=MID,
            spaceAfter=2),
        "cert_line": ParagraphStyle("cert_line",
            fontName="Helvetica", fontSize=8.5, textColor=BLACK,
            spaceAfter=2),
        "summary": ParagraphStyle("summary",
            fontName="Helvetica", fontSize=8.8, textColor=BLACK,
            spaceAfter=4, leading=14, alignment=TA_JUSTIFY),
    }

# ── Claude: tailor bullets to JD ────────────────────────────────────────────
def tailor_with_claude(profile, job_title, company, jd):
    client = anthropic.Anthropic()

    exp_text = ""
    for e in profile.get("experience", []):
        exp_text += f"\n{e['title']} @ {e['company']} ({e['start']}–{e['end']}):\n"
        for line in e.get("description", "").split("\n"):
            if line.strip():
                exp_text += f"  - {line.strip()}\n"

    skills = [s["name"] for s in profile.get("skills", [])]
    certs  = [c["name"] for c in profile.get("certifications", []) if c.get("status") == "Active"]

    prompt = f"""You are an expert ATS-optimized CV writer. Tailor this candidate's experience to the job.

TARGET JOB: {job_title} at {company}
JOB DESCRIPTION: {jd[:2000]}

CANDIDATE EXPERIENCE:
{exp_text}

CANDIDATE SKILLS: {', '.join(skills[:25])}
CERTIFICATIONS: {', '.join(certs)}

Tasks:
1. Rewrite each bullet to use keywords from the JD (naturally, not keyword stuffing)
2. Reorder bullets within each role — most relevant to THIS job goes first
3. Add 1-2 new quantified bullets per role if missing metrics
4. Write a 2-sentence tailored summary for this specific job
5. Flag top 8 skills most relevant to this JD

Return ONLY valid JSON, no markdown:
{{
  "summary": "<2 sentence tailored summary>",
  "top_skills": ["skill1", "skill2", "skill3", "skill4", "skill5", "skill6", "skill7", "skill8"],
  "experience": [
    {{
      "title": "<role title>",
      "company": "<company>",
      "start": "<start>",
      "end": "<end>",
      "location": "<location>",
      "bullets": ["<bullet1>", "<bullet2>", "<bullet3>"]
    }}
  ]
}}"""

    try:
        resp = client.messages.create(
            model="claude-sonnet-4-20250514",
            max_tokens=2000,
            messages=[{"role": "user", "content": prompt}]
        )
        raw   = resp.content[0].text.strip()
        clean = raw.replace("```json","").replace("```","").strip()
        return json.loads(clean)
    except Exception as e:
        print(f"  [CV] Claude tailoring failed: {e} — using original bullets")
        return None

# ── PDF builder ───────────────────────────────────────────────────────────────
def build_cv_pdf(profile, tailored, job_title, company, job_id):
    safe_company = re.sub(r'[^a-zA-Z0-9]', '_', company)[:20]
    filename = f"CV_{safe_company}_{job_id[:8]}.pdf"
    filepath = os.path.join(OUTPUT_DIR, filename)

    doc = SimpleDocTemplate(
        filepath,
        pagesize=letter,
        leftMargin=0.6*inch, rightMargin=0.6*inch,
        topMargin=0.5*inch,  bottomMargin=0.5*inch,
    )
    S = make_styles()
    story = []

    ident = profile["identity"]

    # ── Name ──
    story.append(Paragraph(
        f"{ident['firstName']} {ident['lastName']}", S["name"]))

    # ── Contact line ──
    contact_parts = [
        ident.get("email",""), ident.get("phone",""),
        ident.get("linkedin",""), ident.get("github",""),
        ident.get("location",""),
    ]
    story.append(Paragraph(" · ".join(p for p in contact_parts if p), S["contact"]))
    story.append(Paragraph(f"Work Authorization: {ident.get('workAuth','F1 / OPT eligible')}", S["contact"]))
    story.append(HRFlowable(width="100%", thickness=1.2, color=ACCENT, spaceAfter=6))

    # ── Summary ──
    summary_text = (tailored or {}).get("summary") or profile.get("summary", {}).get("text","")
    if summary_text:
        story.append(Paragraph("Professional Summary", S["section_head"]))
        story.append(HRFlowable(width="100%", thickness=0.4, color=RULE, spaceAfter=4))
        story.append(Paragraph(summary_text, S["summary"]))

    # ── Skills ──
    story.append(Paragraph("Technical Skills", S["section_head"]))
    story.append(HRFlowable(width="100%", thickness=0.4, color=RULE, spaceAfter=4))

    top_skills = (tailored or {}).get("top_skills", [])
    all_skills = [s["name"] for s in profile.get("skills", [])]
    # Top 8 first, then rest
    ordered = top_skills + [s for s in all_skills if s not in top_skills]

    skill_groups = {
        "Security Tools":    [],
        "Security Practice": [],
        "Cloud & Systems":   [],
        "Network":           [],
        "Scripting":         [],
    }
    tool_kw    = ["wireshark","nmap","splunk","metasploit","burp","gdb","autopsy","volatility","nessus","tcpdump"]
    cloud_kw   = ["aws","azure","gcloud","microsoft","linux","windows","active","sharepoint"]
    net_kw     = ["tcp","voip","network","firewall","ids","ips","cisco","snort","suricata"]
    script_kw  = ["python","bash","powershell","sql"]

    for skill in ordered[:35]:
        sl = skill.lower()
        if any(k in sl for k in tool_kw):    skill_groups["Security Tools"].append(skill)
        elif any(k in sl for k in cloud_kw): skill_groups["Cloud & Systems"].append(skill)
        elif any(k in sl for k in net_kw):   skill_groups["Network"].append(skill)
        elif any(k in sl for k in script_kw):skill_groups["Scripting"].append(skill)
        else:                                 skill_groups["Security Practice"].append(skill)

    skill_data = []
    for cat, items in skill_groups.items():
        if items:
            skill_data.append([
                Paragraph(f"<b>{cat}:</b>", S["skill_cat"]),
                Paragraph(", ".join(items[:10]), S["skill_val"])
            ])

    if skill_data:
        t = Table(skill_data, colWidths=[1.4*inch, 5.7*inch])
        t.setStyle(TableStyle([("VALIGN","(-1,-1),(0,0)","TOP"),
                                ("LEFTPADDING",(0,0),(-1,-1),0),
                                ("RIGHTPADDING",(0,0),(-1,-1),4),
                                ("TOPPADDING",(0,0),(-1,-1),1),
                                ("BOTTOMPADDING",(0,0),(-1,-1),1)]))
        story.append(t)

    # ── Experience ──
    story.append(Spacer(1, 4))
    story.append(Paragraph("Professional Experience", S["section_head"]))
    story.append(HRFlowable(width="100%", thickness=0.4, color=RULE, spaceAfter=4))

    exp_list = (tailored or {}).get("experience") or profile.get("experience", [])
    for exp in exp_list:
        # Title + dates on same line
        title_str = f"<b>{exp.get('title','')}</b>"
        date_str  = f"{exp.get('start','')} – {exp.get('end','')}"
        row = Table([[Paragraph(title_str, S["job_title"]),
                      Paragraph(date_str,  ParagraphStyle("r", fontName="Helvetica",
                                fontSize=8.5, textColor=LIGHT, alignment=TA_RIGHT))]],
                    colWidths=[4.5*inch, 2.65*inch])
        row.setStyle(TableStyle([("VALIGN","(0,0)",(-1,-1),"MIDDLE"),
                                  ("LEFTPADDING",(0,0),(-1,-1),0),
                                  ("RIGHTPADDING",(0,0),(-1,-1),0),
                                  ("TOPPADDING",(0,0),(-1,-1),0),
                                  ("BOTTOMPADDING",(0,0),(-1,-1),0)]))
        story.append(row)

        co_loc = f"{exp.get('company','')}  ·  {exp.get('location','')}"
        story.append(Paragraph(co_loc, S["job_meta"]))

        bullets = exp.get("bullets") or exp.get("description","").split("\n")
        for b in bullets:
            b = b.strip().lstrip("-•").strip()
            if b:
                story.append(Paragraph(f"• {b}", S["bullet"]))
        story.append(Spacer(1, 4))

    # ── Education ──
    story.append(Paragraph("Education", S["section_head"]))
    story.append(HRFlowable(width="100%", thickness=0.4, color=RULE, spaceAfter=4))
    for edu in profile.get("education", []):
        gpa = f"  GPA: {edu['gpa']}" if edu.get("gpa") else ""
        story.append(Paragraph(
            f"<b>{edu.get('degree')} in {edu.get('field')}</b>  ·  {edu.get('institution')}  ·  {edu.get('end','')}{gpa}",
            S["edu_line"]))

    # ── Certifications ──
    active_certs = [c for c in profile.get("certifications",[]) if c.get("status")=="Active"]
    if active_certs:
        story.append(Spacer(1, 4))
        story.append(Paragraph("Certifications", S["section_head"]))
        story.append(HRFlowable(width="100%", thickness=0.4, color=RULE, spaceAfter=4))
        cert_pairs = []
        for i in range(0, len(active_certs), 2):
            left  = active_certs[i]
            right = active_certs[i+1] if i+1 < len(active_certs) else None
            l_txt = f"• {left['name']} ({left.get('issuer','')} · {left.get('date','')})"
            r_txt = f"• {right['name']} ({right.get('issuer','')} · {right.get('date','')})" if right else ""
            cert_pairs.append([Paragraph(l_txt, S["cert_line"]),
                               Paragraph(r_txt,  S["cert_line"])])
        ct = Table(cert_pairs, colWidths=[3.6*inch, 3.55*inch])
        ct.setStyle(TableStyle([("VALIGN","(0,0)",(-1,-1),"TOP"),
                                 ("LEFTPADDING",(0,0),(-1,-1),0),
                                 ("RIGHTPADDING",(0,0),(-1,-1),4),
                                 ("TOPPADDING",(0,0),(-1,-1),1),
                                 ("BOTTOMPADDING",(0,0),(-1,-1),1)]))
        story.append(ct)

    doc.build(story)
    return filepath

# ── Main ──────────────────────────────────────────────────────────────────────
def generate_cv(job_id=None, jd=None, job_title=None, company=None):
    with open(PROFILE_PATH) as f:
        profile = json.load(f)

    if job_id:
        conn = sqlite3.connect(DB_PATH)
        c    = conn.cursor()
        c.execute("SELECT title, company, jd FROM raw_jobs WHERE job_id=?", (job_id,))
        row = c.fetchone()
        if not row:
            # Try scored_jobs
            c.execute("SELECT title, company, jd_snippet FROM scored_jobs WHERE job_id=?", (job_id,))
            row = c.fetchone()
        conn.close()
        if not row:
            print(f"Job {job_id} not found in DB.")
            return None
        job_title, company, jd = row

    print(f"Generating CV for: {job_title} @ {company}")
    print("  → Calling Claude to tailor bullets...")
    tailored = tailor_with_claude(profile, job_title, company, jd or "")

    uid = job_id or f"manual_{datetime.now().strftime('%Y%m%d%H%M%S')}"
    print("  → Building PDF...")
    path = build_cv_pdf(profile, tailored, job_title, company, uid)
    print(f"  ✓ CV saved: {path}")

    # Log to DB
    if job_id:
        conn = sqlite3.connect(DB_PATH)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS generated_docs
            (job_id TEXT, doc_type TEXT, path TEXT, created_at TEXT)
        """)
        conn.execute("INSERT INTO generated_docs VALUES (?,?,?,?)",
                     (job_id, "cv", path, datetime.now().isoformat()))
        conn.commit()
        conn.close()

    return path

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="CV Generator")
    parser.add_argument("--job-id",  help="Score a job from DB by ID")
    parser.add_argument("--jd",      help="Raw JD text")
    parser.add_argument("--title",   help="Job title")
    parser.add_argument("--company", help="Company name")
    args = parser.parse_args()

    if args.job_id:
        generate_cv(job_id=args.job_id)
    elif args.jd and args.title and args.company:
        generate_cv(jd=args.jd, job_title=args.title, company=args.company)
    else:
        parser.print_help()
