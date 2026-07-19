#!/usr/bin/env python3
"""
moodle_submissions.py
=====================

Build a student x assignment "who handed in what" matrix for a Moodle
course by reusing your *already-logged-in browser session* (one cookie
header). No Web Services token, no admin, no browser extension.

It works by:
  1. Reading the course page to discover assignment (mod_assign) activities.
  2. Fetching each assignment's grading table (?action=grading) and reading
     the submission-status column for every student.
  3. Writing a student x assignment CSV (UTF-8 + BOM, so Hebrew opens in Excel).

A cell is filled only when the status means "submitted for grading".
"לא הוגש" / "אין הגשה" (no submission) and "טיוטה" (draft) count as missing.

--------------------------------------------------------------------
STEP 1 - sign in to Moodle
--------------------------------------------------------------------
You can use either:
  1) your Moodle username/password (recommended), or
  2) a pre-existing Moodle cookie header from a browser session.

Examples:
    python moodle_submissions.py --username YOUR_USER --password YOUR_PASS --course-id 10147
    python moodle_submissions.py --cookie "MoodleSession=...; othercookie=..." --course-id 10147

If you prefer the old cookie flow, you can also set an env var so it stays
out of your shell history (Git Bash):
    export MOODLE_COOKIE='paste the whole cookie header here'

To grab the cookie header in Chrome/Edge:
  1. Open Moodle in your browser while logged in.
  2. Press F12 -> Network.
  3. Click any request to moodle4.michlala.edu.
  4. In Request Headers, copy the entire value of the `cookie:` header.
     It contains MoodleSession...=...

This cookie is as powerful as your password and it expires/rotates, so
don't share it; just re-grab it if the script says you're logged out.

--------------------------------------------------------------------
STEP 2 - run
--------------------------------------------------------------------
    pip install requests beautifulsoup4

    # sanity check: what assignments did it find?
    python moodle_submissions.py --list --username YOUR_USER --password YOUR_PASS

    # full matrix
    python moodle_submissions.py --course-id 10147 --username YOUR_USER --password YOUR_PASS

Defaults: --url https://moodle4.michlala.edu
Output file defaults to submissions_<course-number-or-course-id>.csv

If --list finds zero assignments, your "exercises" may be quizzes
(mod_quiz) rather than assignments -- tell me and it's a small change.
If a grading table fails to parse, the script saves the raw HTML to
debug_grading_page.html; send me that and I'll fix the selectors.
"""

import argparse
import csv
import os
import re
import sys
from urllib.parse import urljoin

try:
    import requests
    from bs4 import BeautifulSoup
except ImportError:
    sys.exit("Missing deps. Run:  pip install requests beautifulsoup4")

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) submission-matrix-script"


def make_session(cookie_header=None):
    s = requests.Session()
    s.headers.update({"User-Agent": UA})
    if cookie_header:
        s.headers.update({"Cookie": cookie_header})
    return s


def login(session, base, username, password):
    login_url = f"{base}/login/index.php"
    r = session.get(login_url, timeout=60)
    r.raise_for_status()

    soup = BeautifulSoup(r.text, "html.parser")
    token_input = soup.find("input", {"name": "logintoken"})
    if not token_input:
        raise RuntimeError("Could not find logintoken — login page structure unexpected")

    payload = {
        "username": username,
        "password": password,
        "logintoken": token_input.get("value", ""),
    }

    r = session.post(login_url, data=payload, allow_redirects=True, timeout=60)
    r.raise_for_status()

    if "loginerrors" in r.text.lower() or "/login/" in r.url or 'name="username"' in r.text:
        raise RuntimeError("Login failed: invalid credentials")

    print("Logged in to Moodle")


def get(session, url):
    r = session.get(url, timeout=60, allow_redirects=True)
    r.raise_for_status()
    if "/login/" in r.url or 'name="username"' in r.text:
        sys.exit("Got bounced to the login page -> authentication failed or your session expired.")
    return r.text


# ---------------------------------------------------------------------------
# Discovery: find assignment activities on the course page
# ---------------------------------------------------------------------------
def find_course_number(html):
    """Return a dotted course code from the course page if one is visible."""
    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text(" ", strip=True)
    matches = re.findall(r"\b\d+(?:\.\d+)+\b", text)
    for value in matches:
        if value.count(".") >= 2:
            return value
    return matches[0] if matches else None


def discover_assignments(session, base, course_id, html=None):
    if html is None:
        html = get(session, f"{base}/course/view.php?id={course_id}")
    soup = BeautifulSoup(html, "html.parser")
    found = {}  # cmid -> name
    for a in soup.select('a[href*="/mod/assign/view.php"]'):
        m = re.search(r"/mod/assign/view\.php\?id=(\d+)", a["href"])
        if not m:
            continue
        cmid = m.group(1)
        # activity name lives in <span class="instancename">; fall back to text
        span = a.select_one(".instancename")
        name = (span.get_text(" ", strip=True) if span
                else a.get_text(" ", strip=True))
        # strip the trailing access-hint Moodle appends (e.g. " מטלה")
        name = re.sub(r"\s+(מטלה|Assignment)\s*$", "", name).strip()
        if cmid not in found and name:
            found[cmid] = name
    return [(cmid, found[cmid]) for cmid in found]


# ---------------------------------------------------------------------------
# Per-assignment: read the grading table
# ---------------------------------------------------------------------------
UNKNOWN_STATUSES = set()


def classify(status_text):
    t = status_text.strip()
    low = t.lower()
    # "no submission (yet)" forms MUST be tested first: "טרם הוגש"
    # (not yet submitted) and "לא הוגש" both contain the substring
    # "הוגש", so a bare "הוגש" test would mis-read them as submitted.
    if ("טרם הוגש" in t or "לא הוגש" in t or "אין הגשה" in t
            or "no submission" in low or "no attempt" in low
            or "not submitted" in low):
        return "missing"
    if "טיוטה" in t or "draft" in low:
        return "draft"
    if "הוגש" in t or "נשלח" in t or "submitted" in low:
        return "submitted"
    if t:
        UNKNOWN_STATUSES.add(t)  # surfaced at the end so nothing is silently miscounted
    return "other"


def _pick_columns(header_cells):
    """Return (name_idx, status_idx) by matching header text."""
    name_idx = status_idx = None
    for i, h in enumerate(header_cells):
        t = h.get_text(" ", strip=True)
        low = t.lower()
        if name_idx is None and ("שם" in t or "משתמש" in t
                                 or "name" in low or "user" in low):
            name_idx = i
        if status_idx is None and ("סטטוס" in t or "מצב" in t
                                   or "status" in low):
            status_idx = i
    return name_idx, status_idx


def parse_grading_page(html, debug_path=None):
    """Return dict {student_name: status_label} from one grading page,
    plus the soup so the caller can follow pagination."""
    soup = BeautifulSoup(html, "html.parser")
    best = {}
    for table in soup.find_all("table"):
        headers = table.find_all("th")
        if not headers:
            # header may be in first row of <td>
            first = table.find("tr")
            headers = first.find_all(["th", "td"]) if first else []
        name_idx, status_idx = _pick_columns(headers)
        if name_idx is None or status_idx is None:
            continue
        rows = {}
        for tr in table.find_all("tr"):
            cells = tr.find_all(["td", "th"])
            if len(cells) <= max(name_idx, status_idx):
                continue
            name_cell = cells[name_idx]
            link = name_cell.find("a", href=re.compile(r"/user/view\.php"))
            if link:
                name = link.get_text(" ", strip=True)
            else:
                for sp in name_cell.select(".userinitials"):
                    sp.extract()   # drop the avatar initials badge
                name = name_cell.get_text(" ", strip=True)
            status = cells[status_idx].get_text(" ", strip=True)
            if not name:
                continue
            if "שם" in name or "name" in name.lower():
                continue
            rows[name] = classify(status)
        if len(rows) > len(best):
            best = rows
    if not best and debug_path:
        with open(debug_path, "w", encoding="utf-8") as f:
            f.write(html)
    return best, soup


def follow_pagination(session, base, soup, seen_urls):
    """Yield additional grading-page URLs linked from the pager."""
    urls = []
    for a in soup.select("a[href]"):
        href = a["href"]
        if "action=grading" in href and ("page=" in href or "tifirst" in href):
            full = urljoin(base + "/", href)
            if full not in seen_urls:
                urls.append(full)
    return urls


def read_assignment(session, base, cmid, debug_path):
    start = f"{base}/mod/assign/view.php?id={cmid}&action=grading"
    seen = {start}
    statuses = {}
    queue = [start]
    while queue:
        url = queue.pop(0)
        html = get(session, url)
        page_rows, soup = parse_grading_page(html, debug_path)
        statuses.update(page_rows)
        for u in follow_pagination(session, base, soup, seen):
            seen.add(u)
            queue.append(u)
        debug_path = None  # only dump the first page
    return statuses


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", default="https://moodle4.michlala.edu")
    p.add_argument("--course-id", required=True)
    p.add_argument("--out", default=None)
    p.add_argument("--username", default=None,
                   help="Moodle username. Also accepts MOODLE_USERNAME env var.")
    p.add_argument("--password", default=None,
                   help="Moodle password. Also accepts MOODLE_PASSWORD env var.")
    p.add_argument("--cookie", default=None,
                   help="Moodle cookie header string. Also accepts MOODLE_COOKIE env var.")
    p.add_argument("--list", action="store_true",
                   help="Only list discovered assignments, then exit")
    p.add_argument("--raw-status", action="store_true",
                   help="Write the status label in each cell instead of just a tick")
    args = p.parse_args()

    args.username = args.username or os.environ.get("MOODLE_USERNAME")
    args.password = args.password or os.environ.get("MOODLE_PASSWORD")
    args.cookie = args.cookie or os.environ.get("MOODLE_COOKIE")

    base = args.url.rstrip("/")
    if args.cookie:
        session = make_session(args.cookie)
    elif args.username and args.password:
        session = make_session()
        login(session, base, args.username, args.password)
    elif args.username or args.password:
        sys.exit("Provide both --username and --password together, or use --cookie.")
    else:
        sys.exit("Provide --username/--password, --cookie, or set MOODLE_COOKIE first (see the header of this file).")

    course_page_html = get(session, f"{base}/course/view.php?id={args.course_id}")
    course_number = find_course_number(course_page_html)
    if args.out is None:
        course_label = course_number or args.course_id
        args.out = f"submissions_{course_label}.csv"

    assignments = discover_assignments(session, base, args.course_id, html=course_page_html)
    if not assignments:
        sys.exit("No assignment (mod_assign) activities found on the course "
                 "page. Your exercises may be quizzes instead -- tell Claude.")

    print(f"Found {len(assignments)} assignment(s):")
    for cmid, name in assignments:
        print(f"  [{cmid}] {name}")
    if args.list:
        return

    # gather statuses
    per_assign = {}   # name -> {student: label}
    all_students = set()
    for cmid, name in assignments:
        print(f"  reading: {name} ...", file=sys.stderr)
        statuses = read_assignment(session, base, cmid, "debug_grading_page.html")
        per_assign[name] = statuses
        all_students.update(statuses.keys())
        if not statuses:
            print(f"    (no rows parsed for {name!r}; "
                  f"see debug_grading_page.html)", file=sys.stderr)

    names = sorted(all_students)
    cols = [name for _, name in assignments]
    headers = ["Student"] + cols + ["# submitted", "# missing"]

    rows = []
    for student in names:
        row = [student]
        n_sub = 0
        for col in cols:
            label = per_assign.get(col, {}).get(student, "missing")
            if label == "submitted":
                n_sub += 1
                row.append(label if args.raw_status else "submitted")
            else:
                row.append(label if args.raw_status else "")
        row += [n_sub, len(cols) - n_sub]
        rows.append(row)

    with open(args.out, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(headers)
        w.writerows(rows)
    print(f"\nWrote {args.out}  ({len(rows)} students x {len(cols)} assignments)")

    if UNKNOWN_STATUSES:
        print("\nNOTE - status labels I didn't recognize (counted as NOT "
              "submitted; tell Claude if any of these actually mean submitted):",
              file=sys.stderr)
        for s in sorted(UNKNOWN_STATUSES):
            print(f"  - {s!r}", file=sys.stderr)


if __name__ == "__main__":
    main()
