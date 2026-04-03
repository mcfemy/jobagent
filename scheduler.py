"""
scheduler.py — Windows Task Scheduler setup for JobAgent 24/7 automation
Creates scheduled tasks for scraper (every 6h) and scorer (every 30min).

Usage:
    python scheduler.py --install    # Register all tasks in Windows Task Scheduler
    python scheduler.py --remove     # Remove all tasks
    python scheduler.py --status     # Show task status
    python scheduler.py --run-now    # Trigger a manual scrape + score cycle
"""

import os, sys, subprocess, argparse
from datetime import datetime

SCRIPT_DIR   = os.path.dirname(os.path.abspath(__file__))
PYTHON_EXE   = sys.executable   # Anaconda python path
TASK_PREFIX  = "JobAgent"

TASKS = [
    {
        "name":     f"{TASK_PREFIX}_Scraper",
        "script":   os.path.join(SCRIPT_DIR, "job_scraper.py"),
        "schedule": "HOURLY",
        "modifier": "6",   # every 6 hours
        "desc":     "JobAgent — scrape new jobs from USAJobs, Indeed, Glassdoor",
    },
    {
        "name":     f"{TASK_PREFIX}_ScoreUnscored",
        "script":   os.path.join(SCRIPT_DIR, "job_scraper.py"),
        "args":     "--score-only",
        "schedule": "MINUTE",
        "modifier": "30",  # every 30 min, score any new unscored jobs
        "desc":     "JobAgent — score any unscored jobs in DB",
    },
    {
        "name":     f"{TASK_PREFIX}_QueueServer",
        "script":   os.path.join(SCRIPT_DIR, "approve_queue.py"),
        "schedule": "ONLOGON",
        "modifier": None,
        "desc":     "JobAgent — start approve queue dashboard on login",
    },
]

def build_schtasks_cmd(task: dict, action: str = "CREATE") -> list:
    name   = task["name"]
    script = task["script"]
    args   = task.get("args", "")
    cmd_str = f'"{PYTHON_EXE}" "{script}"'
    if args:
        cmd_str += f" {args}"

    if action == "DELETE":
        return ["schtasks", "/Delete", "/TN", name, "/F"]

    if action == "QUERY":
        return ["schtasks", "/Query", "/TN", name, "/FO", "LIST"]

    # CREATE
    base = [
        "schtasks", "/Create",
        "/TN", name,
        "/TR", cmd_str,
        "/SC", task["schedule"],
        "/RL", "HIGHEST",
        "/F",
    ]
    if task.get("modifier"):
        base += ["/MO", task["modifier"]]
    if task["schedule"] == "HOURLY":
        base += ["/ST", "00:00"]
    return base

def install_tasks():
    print(f"\nInstalling {len(TASKS)} JobAgent tasks in Windows Task Scheduler...\n")
    for task in TASKS:
        cmd = build_schtasks_cmd(task, "CREATE")
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode == 0:
            print(f"  ✓ {task['name']}")
        else:
            print(f"  ✗ {task['name']}: {result.stderr.strip()}")
    print("\nDone. Open Task Scheduler to verify (taskschd.msc)")
    print("Approve queue will start automatically on next login.")
    print("To start it now: python approve_queue.py")

def remove_tasks():
    print(f"\nRemoving {len(TASKS)} JobAgent tasks...")
    for task in TASKS:
        cmd = build_schtasks_cmd(task, "DELETE")
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode == 0:
            print(f"  ✓ Removed: {task['name']}")
        else:
            print(f"  ✗ {task['name']}: {result.stderr.strip()}")

def show_status():
    print(f"\nJobAgent Task Status [{datetime.now().strftime('%Y-%m-%d %H:%M')}]")
    print("─" * 60)
    for task in TASKS:
        cmd = build_schtasks_cmd(task, "QUERY")
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode == 0:
            # Parse status from output
            lines  = result.stdout.strip().split("\n")
            status = next((l for l in lines if "Status" in l), "Unknown")
            last   = next((l for l in lines if "Last Run" in l), "")
            next_r = next((l for l in lines if "Next Run" in l), "")
            print(f"  {task['name']}")
            print(f"    {status.strip()}")
            if last:  print(f"    {last.strip()}")
            if next_r:print(f"    {next_r.strip()}")
        else:
            print(f"  {task['name']}: NOT FOUND (not installed?)")
        print()

def run_now():
    print("\nRunning full scrape + score cycle now...\n")
    import importlib.util

    # Run scraper
    print("Step 1/2: Scraping jobs...")
    spec = importlib.util.spec_from_file_location("scraper",
           os.path.join(SCRIPT_DIR, "job_scraper.py"))
    scraper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(scraper)
    scraper.run_all()

    print("\nStep 2/2: Scoring unscored jobs...")
    scraper.score_new_jobs()

    print("\n✓ Cycle complete. Open http://localhost:8765 to review queue.")
    print("  (Start the queue server first: python approve_queue.py)")

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="JobAgent Scheduler")
    parser.add_argument("--install",  action="store_true", help="Install all scheduled tasks")
    parser.add_argument("--remove",   action="store_true", help="Remove all scheduled tasks")
    parser.add_argument("--status",   action="store_true", help="Show task status")
    parser.add_argument("--run-now",  action="store_true", help="Run one scrape+score cycle now")
    args = parser.parse_args()

    if args.install:   install_tasks()
    elif args.remove:  remove_tasks()
    elif args.status:  show_status()
    elif args.run_now: run_now()
    else:              parser.print_help()
