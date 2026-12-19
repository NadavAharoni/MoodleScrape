#!/usr/bin/env python3
"""
moodle_quiz_tools.py - tools for Moodle quizzes. For now: find a student/quizzes, and give one student more time (extend). Meant to grow (quiz setup) as subcommands.

Commands:

  find      READ-ONLY. Looks for a student by name in the courses you teach and lists the quizzes
            of the courses where she is enrolled (name, cmid, open/close dates).
              python moodle_quiz_tools.py find "STUDENT NAME" [--quiz "בוחן 01"] [--course-id N]

  extend    Gives ONE student her own close time and/or time limit and/or attempts for one quiz
            (Moodle calls this a "user override"; everyone else is unaffected). Dry run unless
            --apply is passed; nothing is changed in Moodle without it.
              python moodle_quiz_tools.py extend --cmid M --user-id U --close "2026-12-27 23:55" \
                     [--time-limit MINUTES] [--attempts N]                # dry run
              ... --apply                                                 # does it
            At least one of --close / --time-limit / --attempts is required.
Moodle's own page is used (mod/quiz/overrideedit.php?action=adduser), the same form a teacher
fills in, so the change shows under "Overrides" in the quiz and can be deleted there.
No student data is written to disk. Credentials: MOODLE_USERNAME / MOODLE_PASSWORD (env or .env).
"""

import argparse
import os
import re
import sys
from datetime import datetime
from pathlib import Path

from bs4 import BeautifulSoup

import moodle_snapshot as snap

BASE = snap.BASE_URL


def connect():
    snap.load_env(Path(__file__).parent / ".env")
    u, p = os.environ.get("MOODLE_USERNAME"), os.environ.get("MOODLE_PASSWORD")
    if not u or not p:
        sys.exit("MOODLE_USERNAME / MOODLE_PASSWORD missing (env or .env)")
    return snap.Moodle(u, p)


def my_courses(m, current_only=True):
    """{course id: title} from the profile page (the "my courses" page is built by JavaScript).
    current_only keeps the courses of the current year (title ends with 'פז')."""
    seen = {}
    s = m.soup("/user/profile.php?showallcourses=1", "profile")
    for a in s.find_all("a", href=re.compile(r"/user/view\.php\?id=\d+&course=\d+")):
        cid = re.search(r"course=(\d+)", a["href"]).group(1)
        title = snap.txt(a)
        if not current_only or title.rstrip().endswith("פז"):
            seen.setdefault(cid, title)
    return seen


def find_user(m, cid, name):
    s = m.soup(f"/user/index.php?id={cid}&perpage=5000", f"participants_{cid}")
    words = name.split()
    out = []
    for a in s.find_all("a", href=re.compile(r"/user/view\.php\?id=\d+")):
        t = snap.txt(a)
        if t and all(w in t for w in words):
            out.append((re.search(r"id=(\d+)", a["href"]).group(1), t))
    return sorted(set(out))


def quizzes(m, cid):
    """[(cmid, name, [open/close lines])] from the course page and each quiz's view page."""
    s = m.soup(f"/course/view.php?id={cid}", f"course_{cid}")
    rows, seen = [], set()
    for a in s.find_all("a", href=re.compile(r"/mod/quiz/view\.php\?id=\d+")):
        cmid = re.search(r"id=(\d+)", a["href"]).group(1)
        if cmid in seen:
            continue
        seen.add(cmid)
        v = m.soup(f"/mod/quiz/view.php?id={cmid}", f"quiz_{cmid}")
        dates = [snap.txt(d) for d in v.select(".quizinfo p, .activity-dates div, [data-region='activity-dates'] div")]
        rows.append((cmid, snap.txt(a), dates))
    return rows


def cmd_find(a):
    m = connect()
    courses = {a.course_id: "?"} if a.course_id else my_courses(m)
    print(f"{len(courses)} course(s) to check")
    for cid, title in courses.items():
        users = find_user(m, cid, a.name)
        if not users:
            continue
        print(f"\nCOURSE {cid}: {title}")
        for uid, uname in users:
            print(f"  student: user-id {uid}  {uname}")
        for cmid, qname, cols in quizzes(m, cid):
            if a.quiz and a.quiz not in qname:
                continue
            print(f"  quiz: cmid {cmid}  {qname}  | {' | '.join(cols)}")


def cmd_extend(a):
    if not (a.close or a.time_limit or a.attempts is not None):
        sys.exit("give at least one of --close, --time-limit, --attempts")
    m = connect()
    url = f"{BASE}/mod/quiz/overrideedit.php?action=adduser&cmid={a.cmid}"
    s = m.soup(url, "override_form")
    form = s.find("form", id=re.compile("override|mform")) or s.find("form", attrs={"action": re.compile("overrideedit")})
    if not form:
        sys.exit("override form not found (maybe no permission, or the page changed)")
    data = {}
    for inp in form.find_all(["input", "select", "textarea"]):
        n = inp.get("name")
        if not n or inp.get("type") in ("submit", "button"):
            continue
        if inp.get("type") == "checkbox":  # keep the ticked ones (the quiz's own open/close "enable")
            if inp.has_attr("checked"):
                data[n] = inp.get("value", "1")
            continue
        if inp.name == "select":
            o = inp.find("option", selected=True) or inp.find("option")
            data[n] = o.get("value", "") if o else ""
        elif inp.name == "textarea":
            data[n] = inp.get_text()
        else:
            data[n] = inp.get("value", "")
    data["userid[]" if "userid[]" in data else "userid"] = a.user_id
    if a.close:
        when = datetime.strptime(a.close, "%Y-%m-%d %H:%M")
        data.update({"timeclose[enabled]": "1", "timeclose[day]": str(when.day), "timeclose[month]": str(when.month),
                     "timeclose[year]": str(when.year), "timeclose[hour]": str(when.hour), "timeclose[minute]": str(when.minute)})
    if a.time_limit:
        data.update({"timelimit[enabled]": "1", "timelimit[number]": str(a.time_limit), "timelimit[timeunit]": "60"})
    if a.attempts is not None:
        data["attempts"] = str(a.attempts)
    data["submitbutton"] = "Save"
    shown = {k: v for k, v in data.items() if k.startswith(("time", "attempts", "userid", "action", "cmid"))}
    print("Quiz:", snap.txt(s.find("h1")), "| fields to submit:", shown)
    if not a.apply:
        print("DRY RUN: nothing changed. Add --apply to save the override.")
        return
    r = m.session.post(form.get("action") or url, data=data, timeout=60, allow_redirects=True)
    r.raise_for_status()
    ok = "overrideedit.php" not in r.url
    print("Saved." if ok else "Not saved: the form came back (validation error?).", r.url)
    if not ok:
        sys.exit(1)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("find")
    f.add_argument("name")
    f.add_argument("--quiz")
    f.add_argument("--course-id")
    o = sub.add_parser("extend")
    o.add_argument("--course-id")
    o.add_argument("--cmid", required=True)
    o.add_argument("--user-id", required=True)
    o.add_argument("--time-limit", type=int, help="minutes")
    o.add_argument("--close", help='"YYYY-MM-DD HH:MM"')
    o.add_argument("--attempts", type=int)
    o.add_argument("--apply", action="store_true")
    a = p.parse_args()
    cmd_find(a) if a.cmd == "find" else cmd_extend(a)


if __name__ == "__main__":
    main()
