#!/usr/bin/env python3
"""
moodle_snapshot.py
==================

Take a read-only snapshot of one Moodle course and write it as

  1. ``moodle-snapshot.md`` in the current folder (the private course repo):
     course structure plus AGGREGATE numbers only. No student names or emails
     (the script refuses to write the file if it finds one). Safe to commit to
     a private repo and handy for Claude to read at the start of a session.
  2. ``moodle-students.json`` and ``moodle-students.csv`` in ``student_data_dir``
     (the OneDrive course folder): per-student statuses, grades, attendance.
     Never written inside the current folder, so they cannot be committed.

What it reads (all pages a teacher sees; nothing is changed in Moodle):
  course page            -> sections and activities
  assign view + grading  -> dates, submission status per student
  grader report          -> all grades, course total
  quiz overview report   -> attempts
  attendance report      -> status per student per session

Configuration: ``moodle-course.json`` in the current folder, e.g.

    {
      "course_id": "14066",
      "student_data_dir": "C:\\\\Users\\\\me\\\\OneDrive\\\\...\\\\81005.1.1-Intro-CS-with-PYTHON"
    }

Credentials: MOODLE_USERNAME / MOODLE_PASSWORD from the environment or from the
``.env`` next to this script (not from the current folder).

Usage, from the private course repo:

    python ../MoodleScrape/moodle_snapshot.py
    python ../MoodleScrape/moodle_snapshot.py --aggregates-only
    python ../MoodleScrape/moodle_snapshot.py --dump "<folder outside the repo>"

``--dump`` saves every fetched page as raw HTML (it contains names) so selectors
can be fixed offline; the folder must be outside the current repo.
"""

import argparse
import csv
import json
import os
import re
import statistics
import sys
from datetime import datetime
from pathlib import Path

import moodle_submissions as ms  # reuse make_session() / login() / classify()
from bs4 import BeautifulSoup

BASE_URL = "https://moodle4.michlala.edu"
SCRIPT_DIR = Path(__file__).resolve().parent

HEBREW_MONTHS = {
    "ינואר": 1, "פברואר": 2, "מרץ": 3, "אפריל": 4, "מאי": 5, "יוני": 6,
    "יולי": 7, "אוגוסט": 8, "ספטמבר": 9, "אוקטובר": 10, "נובמבר": 11, "דצמבר": 12,
}

# Used only if the attendance "status set" page cannot be read.
DEFAULT_ATTENDANCE_LEGEND = {"נ": "נוכח", "א": "איחר", "מ": "מוצדק / מאושר", "ח": "חסר"}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def load_env(path):
    """Read KEY=VALUE lines literally (like get_submissions.sh); never overrides
    variables that are already set."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def txt(el):
    return el.get_text(" ", strip=True) if el else ""


def cells(tr):
    return tr.find_all(["th", "td"])


def num(s):
    """First number in a string ('10.00 / 100.00' -> 10.0, '-' -> None)."""
    m = re.search(r"\d+(?:\.\d+)?", (s or "").replace(",", ""))
    return float(m.group()) if m else None


def nums(s):
    return [float(x) for x in re.findall(r"\d+(?:\.\d+)?", (s or "").replace(",", ""))]


def parse_dt(s):
    """Hebrew Moodle date strings -> 'YYYY-MM-DD HH:MM'; the raw text if unknown."""
    s = (s or "").replace("\xa0", " ").strip()
    if not s:
        return None
    m = re.search(r"(\d{1,2})\s+(\S+)\s+(\d{4}),?\s+(\d{1,2}):(\d{2})\s*(AM|PM)?", s)
    if m and m.group(2) in HEBREW_MONTHS:
        d, mon, y, hh, mm, ap = m.groups()
        hh = int(hh)
        if ap == "PM" and hh < 12:
            hh += 12
        if ap == "AM" and hh == 12:
            hh = 0
        return f"{int(y):04d}-{HEBREW_MONTHS[mon]:02d}-{int(d):02d} {hh:02d}:{mm}"
    m = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})\s+(\d{1,2}):(\d{2})", s)  # 6/12/2026  12:43
    if m:
        d, mon, y, hh, mm = m.groups()
        return f"{int(y):04d}-{int(mon):02d}-{int(d):02d} {int(hh):02d}:{mm}"
    m = re.search(r"(\d{1,2})\.(\d{1,2})\.(\d{2})\b", s)  # 25.10.26
    if m:
        d, mon, y = m.groups()
        return f"20{y}-{int(mon):02d}-{int(d):02d}"
    return s


def duration_seconds(s):
    sec = 0
    for pat, mult in ((r"(\d+)\s*שעות?", 3600), (r"(\d+)\s*דקות?", 60), (r"(\d+)\s*שניות?", 1)):
        m = re.search(pat, s or "")
        if m:
            sec += int(m.group(1)) * mult
    return sec or None


def mean(xs):
    xs = [x for x in xs if x is not None]
    return round(sum(xs) / len(xs), 1) if xs else None


def median(xs):
    xs = [x for x in xs if x is not None]
    return round(statistics.median(xs), 1) if xs else None


def fmt(x, suffix=""):
    return "-" if x is None else f"{x:g}{suffix}"


def md_cell(s):
    return str(s if s is not None else "").replace("|", "/").replace("\n", " ")


def outside(path, repo):
    path, repo = Path(path).resolve(), Path(repo).resolve()
    return repo != path and repo not in path.parents


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------
class Moodle:
    def __init__(self, username, password, dump_dir=None):
        self.session = ms.make_session()
        ms.login(self.session, BASE_URL, username, password)
        self.dump_dir = dump_dir
        if dump_dir:
            Path(dump_dir).mkdir(parents=True, exist_ok=True)

    def soup(self, path, label):
        url = path if path.startswith("http") else BASE_URL + path
        r = self.session.get(url, timeout=60)
        r.raise_for_status()
        if "/login/" in r.url:
            sys.exit(f"Bounced to the login page while reading {label}.")
        if self.dump_dir:
            (Path(self.dump_dir) / f"{label}.html").write_text(r.text, encoding="utf-8")
        return BeautifulSoup(r.text, "html.parser")


# ---------------------------------------------------------------------------
# Parsers (one per Moodle page)
# ---------------------------------------------------------------------------
def parse_course(soup):
    title = txt(soup.find("h1")) or txt(soup.find("title"))
    sections = []
    for li in soup.select("li.section"):
        name = txt(li.select_one(".sectionname, h3"))
        name = re.sub(r"\s*-\s*הקליקו\s*$", "", name).strip()
        acts = []
        for act in li.select("li.activity"):
            mod = next((c[8:] for c in act.get("class", []) if c.startswith("modtype_")), "?")
            span = act.select_one(".instancename")
            if span:
                for hint in span.select(".accesshide"):
                    hint.extract()
            name_a = txt(span) or txt(act)[:60]
            cmid = act.get("data-id") or (act.get("id") or "").replace("module-", "")
            link = act.find("a", href=True)
            hidden = bool(re.search(r"מוסתר מ(?:התלמידים|סטודנטים)|Hidden from students", txt(act)))
            acts.append({"cmid": cmid, "type": mod, "name": name_a, "hidden": hidden,
                         "url": link["href"] if link else ""})
        sections.append({"name": name, "activities": acts})
    return title, sections


def parse_activity_dates(soup):
    """{'opens': ..., 'due': ...} from the activity-dates block (raw labels kept too)."""
    out = {"opens": None, "due": None}
    for div in soup.select('[data-region="activity-dates"] > div'):
        label = txt(div.find("strong")).rstrip(":")
        value = parse_dt(txt(div).replace(txt(div.find("strong")), "", 1))
        if label.startswith("נפתח"):
            out["opens"] = value
        elif label.startswith(("מסתיים", "נסגר", "הגשה")):
            out["due"] = value
    return out


def parse_assign_summary(soup):
    """Rows of the teacher's grading summary table -> {label: value}."""
    rows = {}
    for tr in soup.select("table.generaltable tr"):
        c = cells(tr)
        if len(c) == 2:
            rows[txt(c[0])] = txt(c[1])
    return {
        "hidden_from_students": rows.get("מוסתר מסטודנטים"),
        "participants": int(num(rows.get("משתתפים")) or 0) or None,
        "submitted": int(num(rows.get("הוגש")) or 0) if "הוגש" in rows else None,
        "needs_grading": int(num(rows.get("דורש מתן ציון")) or 0) if "דורש מתן ציון" in rows else None,
    }


def parse_grading_table(soup):
    """{email: {status, graded, grade, max, submitted_at}} from the grading page."""
    out = {}
    for table in soup.find_all("table"):
        head = table.find("tr")
        if not head:
            continue
        cols = {}
        for i, th in enumerate(cells(head)):
            cls = th.get("class") or []
            t = txt(th)
            for key in ("username", "email", "status", "grade"):
                if key in cls and key not in cols:
                    cols[key] = i
            if "עדכון אחרון (הגשה)" in t:
                cols["submitted_at"] = i
        if not {"email", "status"} <= cols.keys():
            continue
        for tr in table.find_all("tr")[1:]:
            c = cells(tr)
            if len(c) <= max(cols.values()):
                continue
            email = txt(c[cols["email"]]).lower()
            if "@" not in email:
                continue
            status_text = txt(c[cols["status"]])
            grade_nums = nums(txt(c[cols["grade"]])) if "grade" in cols else []
            out[email] = {
                "status": ms.classify(status_text),
                "graded": "נבדק" in status_text,
                "grade": grade_nums[0] if grade_nums else None,
                "max": grade_nums[1] if len(grade_nums) > 1 else None,
                "submitted_at": parse_dt(txt(c[cols["submitted_at"]])) if "submitted_at" in cols else None,
            }
        if out:
            break
    return out


def parse_grader(soup):
    """-> (items, students). items: {itemid: {name, cmid}}; students: {email: {...}}."""
    table = soup.find("table", class_="gradereport-grader-table")
    if table is None:
        sys.exit("Grader report table not found (page layout changed?).")
    items = {}
    for th in table.find_all("th", attrs={"data-itemid": True}):
        a = th.find("a", class_="gradeitemheader")
        item = {"name": txt(a) if a else txt(th)[:40], "cmid": None}
        if a and "href" in a.attrs:
            m = re.search(r"[?&]id=(\d+)", a["href"])
            item["cmid"] = m.group(1) if m else None
        if "courseitem" in (th.get("class") or []):
            item["name"] = "COURSE_TOTAL"
        items[th["data-itemid"]] = item
    students = {}
    for tr in table.select("tr.userrow"):
        link = tr.find("a", href=re.compile(r"/user/view\.php"))
        email_td = tr.find("td", class_="useremail")
        if not link or not email_td:
            continue
        email = txt(email_td).lower()
        uid = re.search(r"id=(\d+)", link["href"])
        grades = {}
        for td in tr.find_all("td", class_="gradecell"):
            itemid = next((c[1:] for c in td.get("class", []) if re.fullmatch(r"i\d+", c)), None)
            if itemid:
                grades[itemid] = num(txt(td).split("פעולות")[0])
        students[email] = {"user_id": uid.group(1) if uid else None, "name": txt(link), "grades": grades}
    return items, students


def parse_quiz_report(soup):
    """-> (max_grade, [attempt dicts]) from the 'overview' report."""
    table = soup.find("table", class_="grades") or (soup.find_all("table") or [None])[0]
    if table is None:
        return None, []
    head = cells(table.find("tr"))
    idx, max_grade = {}, None
    for i, th in enumerate(head):
        t = txt(th)
        for key, needle in (("email", 'דוא"ל'), ("state", "מצב"), ("started", "התחיל"),
                            ("finished", "הושלם"), ("duration", "משך"), ("grade", "ציונים/")):
            if needle in t and key not in idx:
                idx[key] = i
        if t.startswith("ציונים/"):
            max_grade = num(t)
    attempts = []
    for tr in table.find_all("tr")[1:]:
        c = cells(tr)
        if len(c) <= max(idx.values(), default=0) or "@" not in txt(c[idx["email"]]):
            continue
        attempts.append({
            "email": txt(c[idx["email"]]).lower(),
            "state": txt(c[idx["state"]]),
            "started": parse_dt(txt(c[idx["started"]])),
            "finished": parse_dt(txt(c[idx["finished"]])),
            "seconds": duration_seconds(txt(c[idx["duration"]])),
            "grade": num(txt(c[idx["grade"]])),
        })
    return max_grade, attempts


def parse_attendance_legend(soup):
    def value(cell):  # the editable table keeps its values inside <input> elements
        inp = cell.find("input")
        return (inp.get("value") if inp and inp.get("value") else txt(cell)).strip()

    legend = {}
    for tr in soup.select("table.generaltable tr"):
        c = cells(tr)
        if len(c) >= 4 and re.fullmatch(r"\d+", txt(c[0])) and value(c[1]):
            legend[value(c[1])] = {"label": value(c[2]), "points": num(value(c[3]))}
    return legend


def parse_attendance_sessions(soup):
    """Rows of the sessions list: [{'date': ISO, 'time': .., 'kind': .., 'description': ..}]."""
    out = []
    table = soup.find("table", class_="generaltable")
    for tr in (table.find_all("tr")[1:] if table else []):
        c = cells(tr)
        if len(c) >= 5 and re.search(r"\d+\.\d+\.\d+", txt(c[1])):
            out.append({"date": parse_dt(txt(c[1])), "time": txt(c[2]), "kind": txt(c[3]),
                        "description": txt(c[4])})
    return out


def parse_attendance_report(soup):
    """-> (session_labels, {email: {name, sessions: [code|None], percent, points}})."""
    table = soup.find("table", class_="attreport") or soup.find("table", class_="generaltable")
    rows = table.find_all("tr")
    header_i = next(i for i, tr in enumerate(rows) if txt(cells(tr)[0]) == "שם פרטי / שם משפחה")
    head = cells(rows[header_i])
    session_cols = [i for i, th in enumerate(head) if re.match(r"\d+\.\d+", txt(th))]
    labels = [txt(head[i]) for i in session_cols]
    pct_col = next((i for i, th in enumerate(head) if txt(th) == "אחוז"), None)
    pts_col = next((i for i, th in enumerate(head) if txt(th) == "נקודות"), None)
    students = {}
    for tr in rows[header_i + 1:]:
        c = cells(tr)
        if len(c) != len(head) or "@" not in txt(c[1]):
            continue
        codes = []
        for i in session_cols:
            t = txt(c[i])
            codes.append(None if t in ("?", "") else t.split()[0])
        students[txt(c[1]).lower()] = {
            "name": txt(c[0]),
            "sessions": codes,
            "percent": num(txt(c[pct_col])) if pct_col is not None else None,
            "points": txt(c[pts_col]) if pts_col is not None else None,
        }
    return labels, students


# ---------------------------------------------------------------------------
# Collection
# ---------------------------------------------------------------------------
def collect(moodle, course_id):
    course_soup = moodle.soup(f"/course/view.php?id={course_id}", "course")
    title, sections = parse_course(course_soup)
    activities = [dict(a, section=s["name"]) for s in sections for a in s["activities"]]
    by_type = lambda t: [a for a in activities if a["type"] == t]

    # Grader report: every grade in one table.
    items, gstudents = parse_grader(
        moodle.soup(f"/grade/report/grader/index.php?id={course_id}", "grader"))
    cmid_to_item = {v["cmid"]: k for k, v in items.items() if v["cmid"]}
    total_item = next((k for k, v in items.items() if v["name"] == "COURSE_TOTAL"), None)

    # Assignments.
    assignments = []
    for a in by_type("assign"):
        view = moodle.soup(f"/mod/assign/view.php?id={a['cmid']}", f"assign_{a['cmid']}_view")
        info = dict(a, **parse_activity_dates(view), **parse_assign_summary(view))
        start = f"/mod/assign/view.php?id={a['cmid']}&action=grading"
        statuses, queue, seen = {}, [start], {BASE_URL + start}
        while queue:
            page = moodle.soup(queue.pop(0), f"assign_{a['cmid']}_grading")
            statuses.update(parse_grading_table(page))
            for u in ms.follow_pagination(moodle.session, BASE_URL, page, seen):
                if u not in seen:
                    seen.add(u)
                    queue.append(u)
        info["per_student"] = statuses
        info["item_id"] = cmid_to_item.get(a["cmid"])
        assignments.append(info)

    # Quizzes.
    quizzes = []
    for q in by_type("quiz"):
        view = moodle.soup(f"/mod/quiz/view.php?id={q['cmid']}", f"quiz_{q['cmid']}_view")
        rep = moodle.soup(f"/mod/quiz/report.php?id={q['cmid']}&mode=overview", f"quiz_{q['cmid']}_report")
        max_grade, attempts = parse_quiz_report(rep)
        quizzes.append(dict(q, **parse_activity_dates(view), max_grade=max_grade, attempts=attempts,
                            item_id=cmid_to_item.get(q["cmid"])))

    # Attendance (first attendance module).
    attendance = None
    att = by_type("attendance")
    if att:
        cm = att[0]["cmid"]
        legend = parse_attendance_legend(moodle.soup(f"/mod/attendance/preferences.php?id={cm}", "att_prefs"))
        sessions_meta = parse_attendance_sessions(moodle.soup(f"/mod/attendance/manage.php?id={cm}", "att_sessions"))
        labels, astudents = parse_attendance_report(moodle.soup(f"/mod/attendance/report.php?id={cm}", "att_report"))
        if len(sessions_meta) != len(labels):
            sessions_meta = [{"date": None, "time": "", "kind": "", "description": ""} for _ in labels]
        attendance = {"cmid": cm, "legend": legend or {k: {"label": v, "points": None}
                                                        for k, v in DEFAULT_ATTENDANCE_LEGEND.items()},
                      "labels": labels, "sessions_meta": sessions_meta, "students": astudents,
                      "item_id": cmid_to_item.get(cm)}

    return {"title": title, "sections": sections, "activities": activities, "items": items,
            "grader_students": gstudents, "total_item": total_item, "assignments": assignments,
            "quizzes": quizzes, "attendance": attendance}


# ---------------------------------------------------------------------------
# Per-student view (OneDrive only)
# ---------------------------------------------------------------------------
def build_students(data):
    students = {}
    names = {e: s["name"] for e, s in data["grader_students"].items()}
    if data["attendance"]:
        names.update({e: s["name"] for e, s in data["attendance"]["students"].items()})
    for email, g in data["grader_students"].items():
        rec = {"name": names.get(email, g["name"]), "email": email, "user_id": g["user_id"],
               "course_total": g["grades"].get(data["total_item"]), "assignments": {}, "quizzes": {},
               "attendance": None}
        for a in data["assignments"]:
            sub = a["per_student"].get(email, {})
            rec["assignments"][a["cmid"]] = {
                "name": a["name"], "status": sub.get("status", "missing"), "graded": sub.get("graded", False),
                "grade": g["grades"].get(a["item_id"]), "submitted_at": sub.get("submitted_at"),
            }
        for q in data["quizzes"]:
            mine = [x for x in q["attempts"] if x["email"] == email]
            grades = [x["grade"] for x in mine if x["grade"] is not None]
            rec["quizzes"][q["cmid"]] = {"name": q["name"], "attempts": mine,
                                         "best": max(grades) if grades else None,
                                         "grade": g["grades"].get(q["item_id"])}
        if data["attendance"]:
            a = data["attendance"]["students"].get(email)
            if a:
                counts = {}
                for code in a["sessions"]:
                    if code:
                        counts[code] = counts.get(code, 0) + 1
                rec["attendance"] = {"percent": a["percent"], "points": a["points"], "counts": counts,
                                     "sessions": dict(zip(data["attendance"]["labels"], a["sessions"]))}
        students[email] = rec
    return students


def write_student_files(out_dir, data, students, stamp):
    out_dir = Path(out_dir)
    structure = {
        "generated": stamp, "course": data["title"],
        "assignments": [{k: v for k, v in a.items() if k != "per_student"} for a in data["assignments"]],
        "quizzes": [{k: v for k, v in q.items() if k != "attempts"} for q in data["quizzes"]],
    }
    (out_dir / "moodle-students.json").write_text(
        json.dumps({"structure": structure, "students": list(students.values())},
                   ensure_ascii=False, indent=2), encoding="utf-8")

    codes = list((data["attendance"] or {"legend": {}})["legend"].keys())
    header = ["name", "email"]
    for a in data["assignments"]:
        header += [f"{a['name']} status", f"{a['name']} grade"]
    for q in data["quizzes"]:
        header += [f"{q['name']} attempts", f"{q['name']} best"]
    header += ["attendance %"] + [f"attendance {c}" for c in codes] + ["course total"]
    with open(out_dir / "moodle-students.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(header)
        for s in sorted(students.values(), key=lambda r: r["name"]):
            row = [s["name"], s["email"]]
            for a in data["assignments"]:
                x = s["assignments"][a["cmid"]]
                row += [x["status"], x["grade"]]
            for q in data["quizzes"]:
                x = s["quizzes"][q["cmid"]]
                row += [len(x["attempts"]), x["best"]]
            att = s["attendance"] or {"percent": None, "counts": {}}
            row += [att["percent"]] + [att["counts"].get(c, 0) for c in codes] + [s["course_total"]]
            w.writerow(row)


# ---------------------------------------------------------------------------
# The committed Markdown: aggregates only
# ---------------------------------------------------------------------------
def build_markdown(data, students, course_id, stamp):
    n = len(students)
    L = []
    L.append(f"# Moodle snapshot: {data['title']}")
    L.append("")
    L.append(f"Generated {stamp} by `MoodleScrape/moodle_snapshot.py` (course id {course_id}, "
             f"{BASE_URL}/course/view.php?id={course_id}). Overwritten on every run; git history is the timeline. "
             f"Aggregates only: no student names, emails or per-student data (those are in the OneDrive folder).")
    L.append("")
    L.append(f"Enrolled students (in the grader report): **{n}**.")
    ctotals = [s["course_total"] for s in students.values()]
    L.append(f"Course total (Moodle gradebook): average {fmt(mean(ctotals))}, median {fmt(median(ctotals))}, "
             f"{sum(1 for x in ctotals if x is not None)} students have one.")
    L.append("")

    L.append("## Assignments")
    L.append("")
    L.append("| Moodle name | Section | Opens | Due | Hidden | Submitted | Draft | Needs grading | Graded | Avg grade |")
    L.append("|---|---|---|---|---|---|---|---|---|---|")
    for a in data["assignments"]:
        per = a["per_student"]
        submitted = sum(1 for s in per.values() if s["status"] == "submitted")
        drafts = sum(1 for s in per.values() if s["status"] == "draft")
        grades = [students[e]["assignments"][a["cmid"]]["grade"] for e in students]
        grades = [g for g in grades if g is not None]
        hidden = "yes" if a["hidden"] or a.get("hidden_from_students") == "כן" else "no"
        L.append(f"| {md_cell(a['name'])} | {md_cell(a['section'])} | {a['opens'] or '-'} | {a['due'] or '-'} | "
                 f"{hidden} | {submitted}/{n} | {drafts} | {fmt(a.get('needs_grading'))} | "
                 f"{len(grades)}/{n} | {fmt(mean(grades))} |")
    L.append("")
    L.append("Submitted = status 'submitted for grading'. Needs grading = Moodle's own count of submissions "
             "not yet graded. Graded = has a grade in the gradebook; the average is over graded students only.")
    L.append("")

    L.append("## Quizzes")
    L.append("")
    if data["quizzes"]:
        L.append("| Moodle name | Section | Opens | Closes | Students who attempted | Finished attempts | "
                 "Avg best grade | Median minutes |")
        L.append("|---|---|---|---|---|---|---|---|")
        for q in data["quizzes"]:
            att = q["attempts"]
            finished = [x for x in att if x["state"] == "הסתיים"]
            who = {x["email"] for x in att}
            best = []
            for e in who:
                gs = [x["grade"] for x in att if x["email"] == e and x["grade"] is not None]
                if gs:
                    best.append(max(gs))
            minutes = [x["seconds"] / 60 for x in finished if x["seconds"]]
            L.append(f"| {md_cell(q['name'])} | {md_cell(q['section'])} | {q['opens'] or '-'} | {q['due'] or '-'} | "
                     f"{len(who)}/{n} | {len(finished)} | {fmt(mean(best))} / {fmt(q['max_grade'])} | "
                     f"{fmt(median(minutes))} |")
    else:
        L.append("No quizzes.")
    L.append("")

    L.append("## Attendance")
    L.append("")
    att = data["attendance"]
    if att:
        legend = att["legend"]
        codes = list(legend.keys())
        L.append("Status codes: " + ", ".join(f"{c} = {legend[c]['label']} ({fmt(legend[c]['points'])} pts)"
                                              for c in codes) + ". 'Not recorded' = no status entered yet.")
        L.append("")
        L.append("| Session | Date | Time | " + " | ".join(codes) + " | Not recorded |")
        L.append("|---|---|---|" + "---|" * (len(codes) + 1))
        for i, label in enumerate(att["labels"]):
            meta = att["sessions_meta"][i]
            col = [s["sessions"][i] for s in att["students"].values()]
            counts = [sum(1 for x in col if x == c) for c in codes]
            L.append(f"| {md_cell(label)} | {meta['date'] or '-'} | {md_cell(meta['time']) or '-'} | "
                     + " | ".join(str(c) for c in counts) + f" | {sum(1 for x in col if x is None)} |")
        pcts = [s["percent"] for s in att["students"].values()]
        L.append("")
        L.append(f"Attendance percentage over recorded sessions: average {fmt(mean(pcts), '%')}, "
                 f"median {fmt(median(pcts), '%')}, lowest {fmt(min([p for p in pcts if p is not None], default=None), '%')}, "
                 f"highest {fmt(max([p for p in pcts if p is not None], default=None), '%')} "
                 f"({sum(1 for p in pcts if p is not None)} students).")
    else:
        L.append("No attendance module.")
    L.append("")

    L.append("## Course page")
    L.append("")
    for sec in data["sections"]:
        if not sec["activities"]:
            continue
        L.append(f"- **{md_cell(sec['name'])}**")
        for a in sec["activities"]:
            flag = " (hidden)" if a["hidden"] else ""
            L.append(f"  - {a['type']}: {md_cell(a['name'])}{flag}")
    empty = [s["name"] for s in data["sections"] if not s["activities"]]
    L.append("")
    L.append(f"Sections without any activity: {len(empty)} of {len(data['sections'])}.")
    L.append("")
    return "\n".join(L)


def assert_no_personal_data(markdown, students):
    low = markdown.lower()
    for s in students.values():
        for secret in (s["email"], s["name"]):
            if secret and len(secret) > 3 and secret.lower() in low:
                sys.exit("Refusing to write the Markdown: it contains a student's name or email. "
                         "This is a bug in moodle_snapshot.py.")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except AttributeError:
        pass
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", default="moodle-course.json", help="config file in the current folder")
    p.add_argument("--out", default=None, help="Markdown output (default: moodle-snapshot.md)")
    p.add_argument("--aggregates-only", action="store_true", help="skip the per-student files")
    p.add_argument("--dump", default=None, help="save raw HTML pages here (folder outside the repo)")
    args = p.parse_args()

    repo = Path.cwd()
    cfg_path = repo / args.config
    if not cfg_path.exists():
        sys.exit(f"{cfg_path} not found. Create it with at least {{\"course_id\": \"...\"}}; see --help.")
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    course_id = str(cfg["course_id"])
    student_dir = cfg.get("student_data_dir")
    md_path = repo / (args.out or cfg.get("snapshot_md", "moodle-snapshot.md"))

    if student_dir and not outside(student_dir, repo):
        sys.exit(f"student_data_dir {student_dir} is inside this repo; per-student files must stay outside it.")
    if args.dump and not outside(args.dump, repo):
        sys.exit("--dump folder is inside this repo; raw pages contain student names. Use a folder outside it.")

    load_env(SCRIPT_DIR / ".env")
    user, pw = os.environ.get("MOODLE_USERNAME"), os.environ.get("MOODLE_PASSWORD")
    if not (user and pw):
        sys.exit("MOODLE_USERNAME / MOODLE_PASSWORD missing (set them or put them in MoodleScrape/.env).")

    moodle = Moodle(user, pw, args.dump)
    data = collect(moodle, course_id)
    students = build_students(data)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")

    markdown = build_markdown(data, students, course_id, stamp)
    assert_no_personal_data(markdown, students)
    md_path.write_text(markdown, encoding="utf-8")
    print(f"Wrote {md_path}")

    if args.aggregates_only:
        return
    if not student_dir:
        print("No student_data_dir in the config: per-student files skipped.", file=sys.stderr)
    elif not Path(student_dir).is_dir():
        print(f"student_data_dir does not exist ({student_dir}): per-student files skipped.", file=sys.stderr)
    else:
        write_student_files(student_dir, data, students, stamp)
        print(f"Wrote moodle-students.json and moodle-students.csv in {student_dir}")


if __name__ == "__main__":
    main()
