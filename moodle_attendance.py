#!/usr/bin/env python3
r"""
moodle_attendance.py - see and change ONE student's attendance status (Moodle "attendance" activity).

Commands:

  find      READ-ONLY. Looks for a student by name in the courses you teach that have an attendance
            activity. With --date, also lists that day's sessions (with their ids) and what is
            recorded for the student in each.
              python moodle_attendance.py find "STUDENT NAME" [--date 27/12] [--course-id N]

  set       Sets ONE student's status in one or more sessions of one attendance activity.
            Dry run unless --apply is passed; nothing is changed in Moodle without it.
              python moodle_attendance.py set --cmid M --user-id U --session S [S ...] --status מ
              ... [--remark "text"] [--apply]
            --status is the letter or the full name Moodle shows (the letters and their meaning
            differ between courses; `set` prints them). The existing remark is kept unless --remark
            is given.

  approved  Enters the approvals of a course's "נוכחות מאושרת.xlsx" (columns שם, תאריך, סיבה, מקור,
            הוזן במודל). Takes the rows where הוזן במודל is not כן, and every session of that date.
            Only a student who is not recorded or is absent (ח) is changed, to --status (default מ);
            נ and מ already count. Dry run unless --apply; with --apply the row is then marked כן.
              python moodle_attendance.py approved "PATH\נוכחות מאושרת.xlsx" [--course-id N] [--apply]
            The course is found by the course number in the folder name, unless --course-id is given.
            --only NAME takes just that row (for example one that needs another --status); with it,
            --user-id picks the student when the file's name differs from the one in Moodle.

It submits Moodle's own "take attendance" form with the fields of this student only. Moodle saves
only the students whose fields are in the form, so other students' statuses and remarks are not
sent at all. After saving, the whole session is read again and compared with what it was before.
Saving also records the session as taken by you, now.
No student data is written to disk. Credentials: MOODLE_USERNAME / MOODLE_PASSWORD (env or .env).
"""

import argparse
import re
import sys
from datetime import date, datetime
from pathlib import Path

import moodle_snapshot as snap
import moodle_quiz_tools as qt

BASE = snap.BASE_URL


def attendance_activities(m, cid):
    """[(cmid, name)] of the attendance activities of a course."""
    _, sections = snap.parse_course(m.soup(f"/course/view.php?id={cid}", f"course_{cid}"))
    return [(a["cmid"], a["name"]) for s in sections for a in s["activities"] if a["type"] == "attendance"]


def sessions(m, cmid):
    """{session id: {'date': 'YYYY-MM-DD', 'time': ...}} - all sessions of the activity."""
    s = m.soup(f"/mod/attendance/manage.php?id={cmid}&view=5", f"att_sessions_{cmid}")
    table = s.find("table", class_="generaltable")
    out = {}
    for tr in (table.find_all("tr")[1:] if table else []):
        link = tr.find("a", href=re.compile(r"take\.php\?.*sessionid=\d+"))
        c = snap.cells(tr)
        day = re.search(r"(\d{1,2})\.(\d{1,2})\.(\d{2})\b", snap.txt(c[1]) if len(c) > 2 else "")
        if link and day:
            d, mon, y = day.groups()
            out[re.search(r"sessionid=(\d+)", link["href"]).group(1)] = {
                "date": f"20{y}-{int(mon):02d}-{int(d):02d}", "time": snap.txt(c[2])}
    return out


def take_form(m, cmid, sid):
    """Read the "take attendance" form of one session.
    -> (action url, hidden fields, {status id: (letter, label)}, {user id: (name, status id, remark)})"""
    s = m.soup(f"/mod/attendance/take.php?id={cmid}&sessionid={sid}&grouptype=0&perpage=1000&page=1",
               f"att_take_{sid}")
    form = s.find("form", id="attendancetakeform")
    if not form:
        sys.exit(f"Session {sid}: attendance form not found (maybe no permission, or the page changed).")
    hidden = {i["name"]: i.get("value", "") for i in form.find_all("input", type="hidden") if i.get("name")}
    if hidden.get("sessionid") != str(sid) or hidden.get("id") != str(cmid):
        sys.exit(f"Session {sid}: the form is not for this session and activity.")
    statuses = {}
    for a in form.find_all("a", id=re.compile(r"^checkstatus\d+$")):
        label = re.search(r"«(.+?)»", a.get("title", ""))
        statuses[a["id"][len("checkstatus"):]] = (snap.txt(a), label.group(1) if label else snap.txt(a))
    users = {}
    for inp in form.find_all("input", attrs={"name": re.compile(r"^remarks\d+$")}):
        uid = inp["name"][len("remarks"):]
        row = inp.find_parent("tr")
        link = row.find("a", href=re.compile(r"studentid=" + uid + r"\b"))
        checked = row.find("input", attrs={"name": f"user{uid}", "checked": True})
        users[uid] = (snap.txt(link), checked["value"] if checked else None, inp.get("value", ""))
    if not statuses or not users:
        sys.exit(f"Session {sid}: no statuses or no students in the form (grid view? page changed?).")
    return form.get("action"), hidden, statuses, users


def show(statuses, status_id):
    return "(not recorded)" if status_id is None else "{} {}".format(*statuses.get(status_id, ("?", status_id)))


def parse_date(text):
    """'27/12', '27.12.26' or '2026-12-27' -> (month, day)."""
    m = re.fullmatch(r"\d{4}-(\d{1,2})-(\d{1,2})", text)
    if m:
        return int(m.group(1)), int(m.group(2))
    m = re.fullmatch(r"(\d{1,2})[./](\d{1,2})(?:[./]\d{2,4})?", text)
    if not m:
        sys.exit(f"Cannot read the date {text!r}; use 27/12 or 2026-12-27.")
    return int(m.group(2)), int(m.group(1))


def cmd_find(a):
    m = qt.connect()
    courses = {a.course_id: "?"} if a.course_id else qt.my_courses(m)
    found = False
    for cid, title in courses.items():
        activities = attendance_activities(m, cid)
        if not activities:
            continue
        # One row per user id: a name can be linked twice (with and without the avatar initials).
        users = {}
        for uid, uname in qt.find_user(m, cid, a.name):
            users[uid] = min(uname, users.get(uid, uname), key=len)
        users = list(users.items())
        if not users:
            continue
        found = True
        print(f"\nCOURSE {cid}: {title}")
        for uid, uname in users:
            print(f"  student: user-id {uid}  {uname}")
        for cmid, aname in activities:
            print(f"  attendance: cmid {cmid}  {aname}")
            if not a.date:
                continue
            month, day = parse_date(a.date)
            today = [(sid, x) for sid, x in sessions(m, cmid).items()
                     if date.fromisoformat(x["date"]).timetuple()[1:3] == (month, day)]
            if not today:
                print("    no session on that date")
            for sid, x in today:
                _, _, statuses, rows = take_form(m, cmid, sid)
                for uid, uname in users:
                    if uid in rows:
                        _, status, remark = rows[uid]
                        print(f"    session {sid}  {x['date']} {x['time']}  user {uid}: {show(statuses, status)}"
                              + (f"  remark: {remark}" if remark else ""))
                    else:
                        print(f"    session {sid}  {x['date']} {x['time']}  user {uid}: not in this session")
    if not found:
        sys.exit("No such student in a course with attendance.")


def cmd_set(a):
    m = qt.connect()
    meta = sessions(m, a.cmid)
    unknown = [s for s in a.session if s not in meta]
    if unknown:
        sys.exit(f"Not sessions of attendance {a.cmid}: {', '.join(unknown)}")
    uid = a.user_id

    # Read and check every session before changing any.
    plan = []
    for sid in dict.fromkeys(a.session):
        action, hidden, statuses, users = take_form(m, a.cmid, sid)
        if uid not in users:
            sys.exit(f"Session {sid}: user {uid} is not in this session.")
        match = [k for k, v in statuses.items() if a.status in v]
        if len(match) != 1:
            sys.exit(f"Unknown status {a.status!r}. Available: "
                     + ", ".join(f"{letter} = {label}" for letter, label in statuses.values()))
        name, old, old_remark = users[uid]
        new_remark = old_remark if a.remark is None else a.remark
        x = meta[sid]
        print(f"\nSession {sid}  {x['date']} {x['time']}")
        print("  statuses:", ", ".join(f"{letter} = {label}" for letter, label in statuses.values()))
        print(f"  student:  {name} (user {uid})")
        print(f"  status:   {show(statuses, old)}  ->  {show(statuses, match[0])}")
        print(f"  remark:   {old_remark!r}" + (f"  ->  {new_remark!r}" if new_remark != old_remark else "  (kept)"))
        others = [u for u in users if u != uid]
        print(f"  others:   {len(others)} students, not sent, stay as they are")
        if not any(v[1] for v in users.values()):
            print("  NOTE: nobody is recorded in this session yet; saving will mark it as taken.")
        if old == match[0] and new_remark == old_remark:
            print("  already like that; nothing to do.")
        else:
            plan.append((sid, match[0], new_remark))

    if not a.apply:
        print("\nDRY RUN: nothing changed. Add --apply to save.")
        return

    for sid, status, remark in plan:
        save(m, a.cmid, sid, uid, status, remark)


def save(m, cmid, sid, uid, status, remark):
    """Submit one student's fields, read the session again and stop on any surprise."""
    action, hidden, statuses, before = take_form(m, cmid, sid)  # fresh, right before saving
    data = dict(hidden, **{f"user{uid}": status, f"remarks{uid}": remark})
    r = m.session.post(action, data=data, timeout=60, allow_redirects=True)
    r.raise_for_status()
    after = take_form(m, cmid, sid)[3]
    if after.get(uid, (None, None, None))[1:] != (status, remark):
        sys.exit(f"Session {sid}: NOT saved as requested. Now: {after.get(uid)}. Stopping.")
    changed = sorted(u for u in set(before) | set(after) if u != uid and before.get(u) != after.get(u))
    if changed:
        sys.exit(f"Session {sid}: saved, but other students also differ (user ids {', '.join(changed)}). "
                 "Check the session in Moodle. Stopping.")
    print(f"Session {sid}: saved and read back: {show(statuses, status)}. "
          f"The other {len(after) - 1} students are unchanged.")


def cell_date(value):
    if isinstance(value, (date, datetime)):
        return f"{value:%Y-%m-%d}"
    m = re.fullmatch(r"\s*(\d{1,2})[./](\d{1,2})[./](\d{4})\s*", str(value))
    return f"{m.group(3)}-{int(m.group(2)):02d}-{int(m.group(1)):02d}" if m else None


def cmd_approved(a):
    import openpyxl

    path = Path(a.file).resolve()
    book = openpyxl.load_workbook(path)
    sheet = book.active
    head = {str(c.value).strip(): c.column for c in sheet[1] if c.value}
    missing = [h for h in ("שם", "תאריך", "הוזן במודל") if h not in head]
    if missing:
        sys.exit(f"Column(s) missing in the file: {', '.join(missing)}")
    todo = [r for r in range(2, sheet.max_row + 1)
            if sheet.cell(r, head["שם"]).value and str(sheet.cell(r, head["הוזן במודל"]).value).strip() != "כן"]
    if a.only:
        todo = [r for r in todo if str(sheet.cell(r, head["שם"]).value).strip() == a.only]
    elif a.user_id:
        sys.exit("--user-id needs --only.")
    if not todo:
        print("Nothing to enter: no matching row that is not marked כן.")
        return
    if a.apply:
        try:
            with open(path, "r+b"):
                pass
        except PermissionError:
            sys.exit("The file is locked (open in Excel?). Close it first; nothing was changed.")

    m = qt.connect()
    cid = a.course_id
    if not cid:
        number = re.match(r"\d{5}\.\d+\.\d+", path.parent.name)
        ids = [k for k, title in qt.my_courses(m).items() if number and number.group() in title]
        if len(ids) != 1:
            sys.exit("Cannot tell the course from the folder name; give --course-id.")
        cid = ids[0]
    activities = attendance_activities(m, cid)
    if len(activities) != 1:
        sys.exit(f"Course {cid} has {len(activities)} attendance activities; expected one.")
    cmid = activities[0][0]
    meta = sessions(m, cmid)

    for r in todo:
        name = str(sheet.cell(r, head["שם"]).value).strip()
        day = cell_date(sheet.cell(r, head["תאריך"]).value)
        print(f"\nRow {r}: {name}, {day}")
        uids = [a.user_id] if a.user_id else sorted({uid for uid, _ in qt.find_user(m, cid, name)})
        sids = [sid for sid, x in meta.items() if x["date"] == day]
        if len(uids) != 1 or not sids:
            print(f"  SKIPPED: {len(uids)} students match the name, {len(sids)} sessions on that date.")
            continue
        uid, plan, complete = uids[0], [], True
        for sid in sids:
            _, _, statuses, users = take_form(m, cmid, sid)
            target = [k for k, v in statuses.items() if a.status in v]
            if len(target) != 1 or uid not in users:
                sys.exit(f"Session {sid}: unknown status {a.status!r}, or the student is not in the session.")
            student, old, remark = users[uid]
            if sid == sids[0]:
                print(f"  student: {student} (user {uid})")
            letter = statuses.get(old, (None,))[0]
            line = f"  session {sid} {meta[sid]['time']}: {show(statuses, old)}"
            if old is None or letter == "ח":
                print(f"{line}  ->  {show(statuses, target[0])}")
                plan.append((sid, target[0], remark))
            elif letter in ("נ", "מ"):
                print(f"{line}  (already counts, not changed)")
            else:
                print(f"{line}  (NOT changed: decide yourself, use `set`)")
                complete = False
        if not a.apply:
            continue
        for sid, status, remark in plan:
            save(m, cmid, sid, uid, status, remark)
        if complete:
            sheet.cell(r, head["הוזן במודל"]).value = "כן"
            book.save(path)
            print("  marked כן in the file.")

    if not a.apply:
        print("\nDRY RUN: nothing changed in Moodle or in the file. Add --apply to save.")


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except AttributeError:
        pass
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("find")
    f.add_argument("name")
    f.add_argument("--date", help="27/12 or 2026-12-27")
    f.add_argument("--course-id")
    s = sub.add_parser("set")
    s.add_argument("--cmid", required=True)
    s.add_argument("--user-id", required=True)
    s.add_argument("--session", required=True, nargs="+")
    s.add_argument("--status", required=True)
    s.add_argument("--remark")
    s.add_argument("--apply", action="store_true")
    x = sub.add_parser("approved")
    x.add_argument("file")
    x.add_argument("--course-id")
    x.add_argument("--status", default="מ")
    x.add_argument("--only", help="only the row with exactly this name")
    x.add_argument("--user-id", help="with --only: the Moodle user id of that row")
    x.add_argument("--apply", action="store_true")
    a = p.parse_args()
    {"find": cmd_find, "set": cmd_set, "approved": cmd_approved}[a.cmd](a)


if __name__ == "__main__":
    main()
