#!/usr/bin/env python3
"""
moodle_assignments.py - create an assignment in a Moodle course.

Without --apply this is a dry run: it prints what would be submitted and changes
nothing in Moodle.

    python moodle_assignments.py create --section 10 --name "Task 08" \
        --description "Exercise 20 from the exercise file" --due 2027-01-12        # dry run
    ... --apply                                                                   # create it

The course is --course ID, or course_id in ./moodle-course.json. --section is the
section number, as listed by moodle_recordings.py.

Dates are "YYYY-MM-DD" or "YYYY-MM-DD HH:MM", in Moodle's time (Israel). Without a
time, --open means 00:00 and --due / --cutoff mean 23:00. --open defaults to today.
There is a cut-off date (after which nothing can be submitted) only with --cutoff.

The assignment is created HIDDEN from students unless --show is given.

The description is plain text: each non-empty line is a paragraph and web addresses
become links. A --description-file ending in .html is sent as it is.

Submissions: files (up to 20, any type, the course's size limit) unless changed with
--max-files, --max-size, --types, --no-files and --online-text. Every other setting
(grade of 100, submission statement, notifications, ...) is whatever Moodle's own
"add assignment" form has.

Moodle's own page is used (course/modedit.php?add=assign), the same form a teacher
fills in. After saving, the new assignment's settings are read back and compared with
what was sent. To delete an assignment, use the course page in Moodle.

Credentials: MOODLE_USERNAME / MOODLE_PASSWORD, from the environment or
MoodleScrape/.env (same as moodle_snapshot.py).
"""

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path

import requests
from bs4 import BeautifulSoup

import moodle_recordings as rec  # sections of a course, settings form of an activity, text -> HTML
import moodle_snapshot as snap
from moodle_quiz_tools import connect

DATE_FIELDS = {"open": "allowsubmissionsfromdate", "due": "duedate", "cutoff": "cutoffdate"}


class AssignError(Exception):
    pass


def parse_when(text, default_time):
    for fmt, value in (("%Y-%m-%d %H:%M", text), ("%Y-%m-%d %H:%M", f"{text} {default_time}")):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            pass
    raise argparse.ArgumentTypeError(f'"{text}" is not "YYYY-MM-DD" or "YYYY-MM-DD HH:MM"')


def description_html(text):
    """rec.text_to_html (one <p> per line), with web addresses made into links."""
    return re.sub(r"https?://[^\s<>\"]*[^\s<>\".,;:!?)\]]",
                  lambda m: f'<a href="{m.group()}" target="_blank" rel="noopener">{m.group()}</a>',
                  rec.text_to_html(text))


def add_form(moodle, course_id, section):
    """(fields, form element, post URL) of the empty "add assignment" form, as the browser would send it."""
    url = f"{snap.BASE_URL}/course/modedit.php?add=assign&type=&course={course_id}&section={section}&return=0&sr=0"
    soup = moodle.soup(url, "add_assign")
    forms = [f for f in soup.find_all("form") if (f.get("action") or "").endswith("modedit.php")]
    if len(forms) != 1:
        raise AssignError("The form for adding an assignment was not found (no permission, or the page changed).")
    fields = []
    for e in forms[0].select("input,select,textarea"):
        name = e.get("name")
        if not name or e.get("type") in ("submit", "button", "image", "file"):
            continue
        if e.name == "select":
            chosen = e.select("option[selected]") or ([] if e.has_attr("multiple") else e.select("option")[:1])
            fields += [(name, o.get("value", "")) for o in chosen]
        elif e.name == "textarea":
            fields.append((name, e.get_text()))
        elif e.get("type") in ("checkbox", "radio"):
            if e.has_attr("checked"):
                fields.append((name, e.get("value", "1")))
        else:
            fields.append((name, e.get("value", "")))
    return fields, forms[0], requests.compat.urljoin(url, forms[0]["action"])


def options(form, name):
    """{value: label} of a drop-down list in the form."""
    select = form.find("select", attrs={"name": name})
    if not select:
        raise AssignError(f"The form has no list called {name}; the page may have changed.")
    return {o.get("value", ""): snap.txt(o).replace("\xa0", " ") for o in select.find_all("option")}


def check_types(moodle, sesskey, types):
    """Stop on a file type Moodle does not know (it would refuse the whole form, e.g. for .py)."""
    method = "core_form_get_filetypes_browser_data"
    call = [{"index": 0, "methodname": method, "args": {"onlytypes": "", "allowall": False, "current": ""}}]
    try:
        reply = moodle.session.post(f"{snap.BASE_URL}/lib/ajax/service.php", params={"sesskey": sesskey, "info": method},
                                    json=call, timeout=60).json()
        groups = reply[0]["data"]["groups"]
        known = {g["key"] for g in groups} | {t["key"] for g in groups for t in g["types"]}
    except (requests.RequestException, ValueError, KeyError, IndexError, TypeError) as e:
        raise AssignError(f"Could not get Moodle's list of file types ({type(e).__name__}).") from None
    unknown = [t for t in re.split(r"[\s,;:]+", types)
               if t and "/" not in t and t not in known and f".{t}" not in known]
    if unknown:
        raise AssignError(f"--types: Moodle does not know {', '.join(unknown)}. "
                          "Leave --types out to accept any file.")


def wanted_fields(args, form):
    """{field: value} this tool sets in the form; None means an unticked box (not sent)."""
    want = {"name": args.name,
            "introeditor[text]": args.html,
            "showdescription": "1" if args.html else "0",
            "visible": "1" if args.show else "0"}
    for key, field in DATE_FIELDS.items():
        when = getattr(args, key)
        want[f"{field}[enabled]"] = "1" if when else None
        if when:
            want.update({f"{field}[{part}]": str(getattr(when, part))
                         for part in ("day", "month", "year", "hour", "minute")})
    for part in ("day", "month", "year", "hour", "minute"):
        for key, field in DATE_FIELDS.items():
            name = f"{field}[{part}]"
            if name in want and want[name] not in options(form, name):
                raise AssignError(f"--{key}: Moodle's form does not accept {part} {want[name]}.")

    want["assignsubmission_onlinetext_enabled"] = "1" if args.online_text else None
    want["assignsubmission_file_enabled"] = None if args.no_files else "1"
    if not args.no_files:
        files = options(form, "assignsubmission_file_maxfiles")
        if str(args.max_files) not in files:
            raise AssignError(f"--max-files must be one of: {', '.join(files)}.")
        sizes = options(form, "assignsubmission_file_maxsizebytes")
        size = str(args.max_size * 1024 * 1024)
        if size not in sizes:
            raise AssignError("--max-size (in MB, 0 = the course's limit) must be one of: "
                              + ", ".join(str(int(v) // (1024 * 1024)) for v in sizes
                                          if v == "0" or int(v) >= 1024 * 1024) + ".")
        want.update({"assignsubmission_file_maxfiles": str(args.max_files),
                     "assignsubmission_file_maxsizebytes": size,
                     "assignsubmission_file_filetypes[filetypes]": args.types})
    return want


def merge(fields, want):
    """The form's fields with the wanted values put in (the last value of a name is the one Moodle takes)."""
    out = [(n, v) for n, v in fields if n not in want]
    out += [(n, v) for n, v in want.items() if v is not None]
    if want["showdescription"] == "1":  # the form has a hidden 0 before the ticked box
        out.insert(out.index(("showdescription", "1")), ("showdescription", "0"))
    return out


def summary(args, course_title, course_id, section):
    def when(d):
        return d.strftime("%a %Y-%m-%d %H:%M") if d else "none"

    if args.no_files:
        files = "no"
    else:
        files = (f"yes, up to {args.max_files}, "
                 + (f"{args.max_size} MB each" if args.max_size else "course size limit")
                 + f", types: {args.types or 'any'}")
    lines = [f"Course:      {course_title} ({course_id})",
             f"Section:     {section['number']}  {section['name']}" + ("  (section is HIDDEN)" if section["hidden"] else ""),
             f"Name:        {args.name}",
             f"Visibility:  {'VISIBLE TO STUDENTS' if args.show else 'hidden from students'}",
             f"Opens:       {when(args.open)}",
             f"Due:         {when(args.due)}",
             f"Cut-off:     {when(args.cutoff)}",
             f"Files:       {files}",
             f"Online text: {'yes' if args.online_text else 'no'}",
             "Description: " + ("" if args.html else "none")]
    return "\n".join(lines + [f"    {line}" for line in args.html.splitlines()])


def shown(name, value):
    return f"  {name} = {'***' if name == 'sesskey' else repr(value)}"


def assign_cmids(sections):
    return {a["cmid"] for s in sections for a in s["activities"] if a["type"] == "assign"}


def mismatches(moodle, cmid, want):
    """Read the saved settings back; the names of the fields that are not as sent."""
    saved = dict(rec.edit_form(moodle, cmid)[0])
    bad = []
    for name, value in want.items():
        found = saved.get(name)
        if name.startswith("introeditor"):
            found = (found or "").replace("\r\n", "\n").strip()
        if found != value:
            bad.append(f"{name}: sent {value!r}, Moodle has {found!r}")
    return bad


def create(moodle, args, course_id):
    title, sections = rec.course_sections(moodle, course_id)
    section = next((s for s in sections if s["number"] == args.section), None)
    if not section:
        raise AssignError(f"There is no section number {args.section}.")
    same = [a["cmid"] for s in sections for a in s["activities"]
            if a["type"] == "assign" and " ".join(a["name"].split()) == args.name]
    if same and not args.allow_same_name:
        raise AssignError(f"The course already has an assignment called \"{args.name}\" (cmid {', '.join(same)}). "
                          "Add --allow-same-name if you really want another one.")

    fields, form, url = add_form(moodle, course_id, args.section)
    want = wanted_fields(args, form)
    if args.types and not args.no_files:
        check_types(moodle, dict(fields)["sesskey"], args.types)
    data = merge(fields, want)
    button = form.select_one('input[name="submitbutton2"]')  # "save and return to course"
    data.append(("submitbutton2", button.get("value", "") if button else "Save and return to course"))

    print(summary(args, title, course_id, section))
    if args.all_fields:
        print(f"\nPOST {url}, all {len(data)} fields:")
        print("\n".join(shown(n, v) for n, v in data))
    else:
        print(f"\nPOST {url}\nFields set by this tool (the other {len(data) - len(want)} are the form's "
              "own; see them with --all-fields):")
        print("\n".join(shown(n, v) if v is not None else f"  {n}: not ticked" for n, v in want.items()))
    if not args.apply:
        print("\nDry run: nothing was changed. Add --apply to create the assignment.")
        return True

    before = assign_cmids(sections)
    try:
        reply = moodle.session.post(url, data=data, timeout=60)
        reply.raise_for_status()
        new = assign_cmids(rec.course_sections(moodle, course_id)[1]) - before
    except requests.RequestException as e:
        # str() of a requests error may hold a URL, so print only its type
        raise AssignError(f"No valid reply ({type(e).__name__}). The assignment may or may not have been "
                          "created: check the course page before running again.") from None
    if not new:
        errors = [snap.txt(e) for e in BeautifulSoup(reply.text, "html.parser").select(".invalid-feedback, span.error")]
        raise AssignError("No new assignment is on the course page. " + "; ".join(e for e in errors if e))
    if len(new) > 1:
        raise AssignError(f"Several new assignments appeared (cmid {', '.join(sorted(new))}); check the course page.")
    cmid = new.pop()
    print(f"\nCreated: cmid {cmid}  {snap.BASE_URL}/mod/assign/view.php?id={cmid}")
    bad = mismatches(moodle, cmid, {**want, "section": str(args.section)})
    if bad:
        print("But these settings are not as sent; check them in Moodle:\n  " + "\n  ".join(bad))
        return False
    print("Settings read back from Moodle and verified.")
    return True


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except AttributeError:
        pass
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    c.add_argument("--course", help="Moodle course id (default: course_id in --config)")
    c.add_argument("--config", default="moodle-course.json", help="config file in the current folder")
    c.add_argument("--section", type=int, required=True, metavar="N", help="section number")
    c.add_argument("--name", required=True, help="the assignment's title")
    d = c.add_mutually_exclusive_group()
    d.add_argument("--description", metavar="TEXT", help="lines (or \\n) are paragraphs")
    d.add_argument("--description-file", metavar="FILE", help="UTF-8 text file; .html is sent as is")
    c.add_argument("--open", type=lambda t: parse_when(t, "00:00"), help="submissions from (default: today)")
    c.add_argument("--due", type=lambda t: parse_when(t, "23:00"), required=True, help="due date")
    c.add_argument("--cutoff", type=lambda t: parse_when(t, "23:00"), help="no submissions after this (default: none)")
    c.add_argument("--max-files", type=int, default=20, metavar="N", help="default: 20")
    c.add_argument("--max-size", type=int, default=0, metavar="MB", help="per file; default 0 = the course's limit")
    c.add_argument("--types", default="", help='accepted file types, e.g. ".txt,.zip" (default: any)')
    c.add_argument("--no-files", action="store_true", help="no file submission (needs --online-text)")
    c.add_argument("--online-text", action="store_true", help="also let students type text")
    c.add_argument("--show", action="store_true", help="visible to students at once (default: hidden)")
    c.add_argument("--allow-same-name", action="store_true", help="create it even if the name is taken")
    c.add_argument("--all-fields", action="store_true", help="print every form field that would be sent")
    c.add_argument("--apply", action="store_true", help="really create it in Moodle")
    args = p.parse_args()

    args.name = " ".join(args.name.split())
    if not args.name:
        p.error("--name is empty")
    args.open = args.open or datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    if args.due <= args.open:
        p.error("--due must be after --open")
    if args.cutoff and args.cutoff < args.due:
        p.error("--cutoff cannot be before --due")
    if args.no_files and not args.online_text:
        p.error("--no-files needs --online-text, or students cannot submit anything")
    try:
        if args.description_file:
            path = Path(args.description_file)
            text = path.read_text(encoding="utf-8-sig")
            args.html = text.strip() if path.suffix.lower() in (".html", ".htm") else description_html(text)
        else:
            args.html = description_html((args.description or "").replace("\\n", "\n"))
    except OSError as e:
        p.error(f"cannot read {e.filename}: {e.strerror}")

    course_id = args.course
    if not course_id:
        cfg = Path.cwd() / args.config
        if not cfg.exists():
            sys.exit(f"Give --course <id> (see moodle_recordings.py --list-courses), or run from a folder with {args.config}.")
        course_id = str(json.loads(cfg.read_text(encoding="utf-8"))["course_id"])

    try:
        sys.exit(0 if create(connect(), args, course_id) else 1)
    except AssignError as e:
        sys.exit(f"STOPPED: {e}")


if __name__ == "__main__":
    main()
