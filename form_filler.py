"""
form_filler.py — Playwright-based job application form filler
Called automatically on approval. Fills every field, handles open-ended
questions via Claude API, flags CAPTCHAs for human review.

Usage:
    python form_filler.py --job-id <id> --url <url>
    python form_filler.py --url <url>  # one-off test
"""

import os, sys, json, re, sqlite3, argparse, time
from datetime import datetime

try:
    from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout
except ImportError:
    sys.exit("pip install playwright && playwright install chromium")

try:
    import anthropic
except ImportError:
    sys.exit("pip install anthropic")

PROFILE_PATH = os.path.join(os.path.dirname(__file__), "master-profile.json")
DB_PATH      = os.path.join(os.path.dirname(__file__), "jobagent.db")
OUTPUT_DIR   = os.path.join(os.path.dirname(__file__), "output")

def load_profile():
    with open(PROFILE_PATH) as f:
        return json.load(f)

# ── Claude answers open-ended questions ──────────────────────────────────────
def answer_question(question: str, profile: dict, job_context: str = "") -> str:
    client = anthropic.Anthropic()
    ident  = profile["identity"]
    prompt = f"""You are helping fill out a job application for {ident['firstName']} {ident['lastName']}.

CANDIDATE SUMMARY: {profile.get('summary',{}).get('text','')}
JOB CONTEXT: {job_context}

Answer this application question in first person, concisely (2-4 sentences max).
Sound natural and human. No bullet points. No em dashes.
DO NOT mention AI or that you're helping fill this out.

QUESTION: {question}

Answer:"""
    try:
        resp = client.messages.create(
            model="claude-sonnet-4-20250514",
            max_tokens=300,
            messages=[{"role": "user", "content": prompt}]
        )
        return resp.content[0].text.strip()
    except Exception:
        return ""

# ── Field mapping from profile ─────────────────────────────────────────────
def get_field_map(profile):
    ident = profile["identity"]
    prefs = profile.get("preferences", {})
    exp   = profile.get("experience", [{}])
    edu   = profile.get("education",  [{}])
    certs = profile.get("certifications", [])
    active_certs = [c["name"] for c in certs if c.get("status") == "Active"]

    name_parts = ident["lastName"].split(" ")
    last_name  = name_parts[-1] if name_parts else ident["lastName"]
    first_name = ident["firstName"]

    return {
        # Identity
        "first_name":       first_name,
        "last_name":        last_name,
        "full_name":        f"{first_name} {last_name}",
        "email":            ident.get("email",""),
        "phone":            ident.get("phone",""),
        "linkedin":         ident.get("linkedin",""),
        "github":           ident.get("github",""),
        "location":         ident.get("location",""),
        "city":             "Riverdale",
        "state":            "MD",
        "zip":              "20737",
        "country":          "United States",
        # Work auth
        "work_auth":        "Yes",
        "visa_type":        "F1 / OPT",
        "sponsorship":      "No",
        "sponsorship_now":  "No",
        "us_citizen":       "No",
        "authorized":       "Yes",
        # Experience
        "years_experience": "10",
        "current_employer": exp[0].get("company","AT&T Global Network Services") if exp else "",
        "current_title":    exp[0].get("title","VoIP Network Engineer") if exp else "",
        # Education
        "degree":           edu[0].get("degree","M.Eng.") if edu else "",
        "field":            edu[0].get("field","Cybersecurity") if edu else "",
        "university":       edu[0].get("institution","University of Maryland") if edu else "",
        "gpa":              edu[0].get("gpa","3.9") if edu else "",
        # Salary
        "salary_min":       prefs.get("salaryMin","90000"),
        "salary_target":    prefs.get("salaryTarget","120000"),
        # Misc
        "certifications":   ", ".join(active_certs[:4]),
        "website":          f"https://{ident.get('github','')}",
        "portfolio":        f"https://{ident.get('github','')}",
        "referral":         "No",
        "disability":       "I don't wish to answer",
        "veteran":          "I don't wish to answer",
        "gender":           "I don't wish to answer",
        "ethnicity":        "I don't wish to answer",
    }

# ── Label → field key matcher ─────────────────────────────────────────────
LABEL_PATTERNS = {
    r"first\s*name":              "first_name",
    r"last\s*name|surname":       "last_name",
    r"full\s*name|your\s*name":   "full_name",
    r"email":                     "email",
    r"phone|mobile|telephone":    "phone",
    r"linkedin":                  "linkedin",
    r"github|portfolio|website":  "github",
    r"city":                      "city",
    r"state":                     "state",
    r"zip|postal":                "zip",
    r"country":                   "country",
    r"current\s*(employer|company|organization)": "current_employer",
    r"current\s*title|current\s*role": "current_title",
    r"years.*experience|experience.*years": "years_experience",
    r"university|college|school":  "university",
    r"degree|education":           "degree",
    r"gpa":                        "gpa",
    r"salary|compensation|desired\s*pay": "salary_target",
    r"certif":                     "certifications",
    r"authorized|work\s*auth":     "work_auth",
    r"sponsor":                    "sponsorship",
    r"citizen":                    "us_citizen",
    r"visa":                       "visa_type",
    r"disability":                 "disability",
    r"veteran":                    "veteran",
    r"gender":                     "gender",
    r"race|ethnic":                "ethnicity",
    r"referr":                     "referral",
}

def match_label(label: str) -> str | None:
    label_lower = label.lower().strip()
    for pattern, key in LABEL_PATTERNS.items():
        if re.search(pattern, label_lower):
            return key
    return None

# ── Core filler ──────────────────────────────────────────────────────────────
def fill_form(url: str, job_id: str = None, headless: bool = False):
    profile   = load_profile()
    field_map = get_field_map(profile)

    # Get job context for Claude Q&A
    job_context = ""
    cv_path     = ""
    cl_path     = ""
    if job_id:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT title, company, jd FROM raw_jobs WHERE job_id=?", (job_id,)
        ).fetchone()
        if row:
            job_context = f"{row['title']} at {row['company']}: {(row['jd'] or '')[:500]}"
        docs = conn.execute(
            "SELECT doc_type, path FROM generated_docs WHERE job_id=?", (job_id,)
        ).fetchall()
        for d in docs:
            if d["doc_type"] == "cv":            cv_path = d["path"]
            if d["doc_type"] == "cover_letter":  cl_path = d["path"]
        conn.close()

    log = {"job_id": job_id, "url": url, "fields_filled": [], "flags": [], "status": "started"}

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless, slow_mo=80)
        ctx     = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        )
        page = ctx.new_page()

        try:
            print(f"  [Filler] Navigating to {url[:80]}...")
            page.goto(url, timeout=30000)
            page.wait_for_load_state("networkidle", timeout=15000)
        except PWTimeout:
            print("  [Filler] Page load timeout — flagging for manual review")
            log["status"] = "timeout"
            log["flags"].append("page_load_timeout")
            _save_log(log)
            browser.close()
            return log

        # ── CAPTCHA detection ──────────────────────────────────────────────
        page_text = page.content().lower()
        if any(kw in page_text for kw in ["recaptcha","hcaptcha","cf-challenge","turnstile"]):
            print("  [Filler] CAPTCHA detected — flagging for human completion")
            log["flags"].append("CAPTCHA_detected")
            log["status"] = "needs_human"
            # Keep browser open for human
            input("  >>> CAPTCHA detected. Please solve it manually, then press Enter to continue...")

        # ── Scan all input fields ──────────────────────────────────────────
        inputs = page.query_selector_all("input, textarea, select")
        for inp in inputs:
            try:
                tag   = inp.evaluate("el => el.tagName.toLowerCase()")
                itype = (inp.get_attribute("type") or "text").lower()

                if itype in ["hidden","submit","button","checkbox","radio","file"]:
                    continue

                # Get label
                inp_id  = inp.get_attribute("id") or ""
                name    = inp.get_attribute("name") or ""
                ph      = inp.get_attribute("placeholder") or ""
                aria    = inp.get_attribute("aria-label") or ""

                label_text = ""
                if inp_id:
                    lbl = page.query_selector(f"label[for='{inp_id}']")
                    if lbl:
                        label_text = lbl.inner_text()

                label_text = label_text or aria or ph or name

                # Match to profile field
                key = match_label(label_text)
                if key and key in field_map:
                    value = field_map[key]
                    if tag == "select":
                        try:
                            page.select_option(f"#{inp_id}" if inp_id else f"[name='{name}']", label=value)
                        except Exception:
                            pass
                    else:
                        inp.fill(value)
                    log["fields_filled"].append(f"{label_text} → {key}")
                    print(f"    Filled: {label_text[:40]} → {value[:30]}")
                    time.sleep(0.2)

            except Exception as e:
                continue

        # ── Open-ended textareas ───────────────────────────────────────────
        textareas = page.query_selector_all("textarea")
        for ta in textareas:
            try:
                current_val = ta.input_value()
                if current_val:
                    continue  # already filled

                aria  = ta.get_attribute("aria-label") or ""
                ph    = ta.get_attribute("placeholder") or ""
                ta_id = ta.get_attribute("id") or ""
                label_text = ""
                if ta_id:
                    lbl = page.query_selector(f"label[for='{ta_id}']")
                    if lbl:
                        label_text = lbl.inner_text()
                label_text = label_text or aria or ph

                if label_text and len(label_text) > 5:
                    # Check if it's a profile field first
                    key = match_label(label_text)
                    if key and key in field_map:
                        ta.fill(field_map[key])
                    else:
                        # Use Claude to answer the question
                        print(f"    → Claude answering: '{label_text[:60]}'")
                        answer = answer_question(label_text, profile, job_context)
                        if answer:
                            ta.fill(answer)
                            log["fields_filled"].append(f"CLAUDE: {label_text[:40]}")
                    time.sleep(0.3)
            except Exception:
                continue

        # ── File uploads (CV / cover letter) ──────────────────────────────
        if cv_path and os.path.exists(cv_path):
            file_inputs = page.query_selector_all("input[type='file']")
            for fi in file_inputs:
                try:
                    accept = fi.get_attribute("accept") or ""
                    if "pdf" in accept or not accept:
                        fi.set_input_files(cv_path)
                        log["fields_filled"].append("CV uploaded")
                        print(f"    Uploaded CV: {os.path.basename(cv_path)}")
                        break
                except Exception:
                    continue

        # ── Take screenshot before submit ──────────────────────────────────
        ss_path = os.path.join(OUTPUT_DIR, f"prefill_{job_id or 'manual'}_{int(time.time())}.png")
        page.screenshot(path=ss_path, full_page=True)
        log["screenshot"] = ss_path
        print(f"  Screenshot saved: {ss_path}")

        # ── Final: do NOT auto-click submit — that's the human's tap ──────
        log["status"] = "filled_awaiting_submit"
        print("  [Filler] Form filled. Browser is open — review and submit manually if needed.")
        print("  Press Enter to close browser...")
        input()

        browser.close()

    _save_log(log)
    return log

def _save_log(log):
    if not log.get("job_id"):
        return
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.execute("""
            UPDATE application_log SET action=? WHERE job_id=?
        """, (json.dumps(log), log["job_id"]))
        conn.commit()
        conn.close()
    except Exception:
        pass

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--job-id",   help="Job ID from DB")
    parser.add_argument("--url",      required=True, help="Application URL")
    parser.add_argument("--headless", action="store_true", help="Run headless (no browser window)")
    args = parser.parse_args()

    fill_form(args.url, args.job_id, headless=args.headless)
