#!/usr/bin/env python3
"""
moodle_recordings.py - list the lesson recordings of a Moodle course and its
sections; move a recording to its section, rename it, give it a description shown on
the course page, and show it to students.

Listing is read-only. With --item it prints what would change (a dry run);
only --apply changes anything in Moodle.

How recordings look in this Moodle: the college's Zoom integration ("Zoodle")
adds each recording as a "page" activity named
"Zoodle: <meeting name> (15/12/2026 16:15)", hidden, in section 0. The page holds
an iframe to https://zoodle.macam.ac.il/.../<key>, which plays an MP4. A lesson
whose recording was stopped and restarted becomes several activities with the
SAME name; section 0 may show them in reverse order. A page counts as a recording
if it has such an iframe, so renamed recordings are found too.

Usage:
    python moodle_recordings.py --list-courses        # find the course id
    python moodle_recordings.py --course 14079
    python moodle_recordings.py --course 14079 --hidden
    python ../MoodleScrape/moodle_recordings.py       # course_id from ./moodle-course.json

    # dry run; add --apply to do it
    python moodle_recordings.py --course 14079 --item 330300 330301 --to 9 --show
    python moodle_recordings.py --course 14079 --item 330300 330301 --name "Part A" "Part B"
    python moodle_recordings.py --course 14079 --item 330300 --hide

    # description (shown under the recording on the course page); several lines are
    # several paragraphs. One text or file per --item, in the same order.
    python moodle_recordings.py --course 14079 --item 330300 --describe "Part A: heaps"
    python moodle_recordings.py --course 14079 --item 330300 330301 --describe-file a.txt b.txt --apply
    python moodle_recordings.py --course 14079 --item 330300 --describe ""       # remove the description

--item takes cmids from the listing, and only recordings are accepted. --to is a
section number: the recording goes after the recordings already in that section,
or to its top if there are none (--before CMID or --end choose another place).
For each item the order is: move, rename, show, describe. After every change the course page
is read again and the WHOLE course (order, names, visibility) is compared with
what was expected; the script stops at the first difference. The commands that
undo what was done are printed at the end, in the order to run them.

The changes use the same calls as the course page in edit mode
(core_courseformat_update_course, core_update_inplace_editable), so the other
settings of the activity are never sent. The one exception is the description: it
is only in the activity's settings form, so the script reads that form, changes the
description and "show description on the course page", and sends the form back as
the browser would. It then reads the form again and stops if any other field
differs. An activity that already has a description is skipped unless --overwrite.

Columns: "part" is the order within one lesson, by the time each file was created
on the Zoodle server (not by the order on the course page). "fits" is a section
whose name contains the lesson's date, when there is one.

Credentials: MOODLE_USERNAME / MOODLE_PASSWORD, from the environment or
MoodleScrape/.env (same as moodle_snapshot.py).
"""

import argparse
import copy
import html
import json
import os
import re
import struct
import sys
from datetime import date
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlparse

import requests

import moodle_snapshot as snap  # Moodle session, login, course-page parser, .env loader

ZOODLE_HOST = "zoodle.macam.ac.il"


# ---------------------------------------------------------------------------
# Course page
# ---------------------------------------------------------------------------
def course_sections(moodle, course_id):
    """snap.parse_course() plus each section's number and database id."""
    soup = moodle.soup(f"/course/view.php?id={course_id}", "course")
    title, sections = snap.parse_course(soup)
    for li, sec in zip(soup.select("li.section"), sections):
        sec["number"] = int(li.get("data-number") or li.get("data-sectionid") or -1)
        sec["id"] = li.get("data-id")
        sec["hidden"] = "hidden" in (li.get("class") or [])
    return title, sections


def dates_in(text):
    """Dates written in a name: 2026-12-15, 15/12/2026, 15.12.26."""
    out = []
    for y, m, d in re.findall(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", text):
        out.append((y, m, d))
    for d, m, y in re.findall(r"\b(\d{1,2})[/.](\d{1,2})[/.](\d{4}|\d{2})\b", text):
        out.append((y if len(y) == 4 else "20" + y, m, d))
    good = []
    for y, m, d in out:
        try:
            good.append(date(int(y), int(m), int(d)))
        except ValueError:
            pass
    return good


# ---------------------------------------------------------------------------
# Zoodle
# ---------------------------------------------------------------------------
def media_key(page_soup):
    """The Zoodle key of the recording embedded in a Moodle page, or None."""
    for frame in page_soup.select("[role=main] iframe[src]"):
        url = urlparse(frame["src"])
        key = url.path.rstrip("/").split("/")[-1]
        if url.hostname == ZOODLE_HOST and re.fullmatch(r"\w+", key):
            return key
    return None


def media_info(session, key):
    """(length in seconds, time the file was created on the server) from the MP4
    header. Reads a few hundred bytes with Range requests, never the video."""
    url = f"https://{ZOODLE_HOST}/jercol/files/{key}.mp4"
    modified = None

    def read(pos, n):
        with session.get(url, headers={"Range": f"bytes={pos}-{pos + n - 1}"}, timeout=60, stream=True) as r:
            if r.status_code != 206:
                raise ValueError(f"status {r.status_code}")
            return r.content, int(r.headers["Content-Range"].split("/")[1]), r.headers.get("Last-Modified")

    try:
        pos, total = 0, None
        while total is None or pos < total:
            head, total, stamp = read(pos, 16)
            if stamp and modified is None:
                modified = parsedate_to_datetime(stamp).astimezone()
            size, kind = struct.unpack(">I4s", head[:8])
            if size == 1:
                size = struct.unpack(">Q", head[8:16])[0]
            if kind == b"moov":
                moov = read(pos, min(size, 512))[0]
                i = moov.index(b"mvhd") + 4
                if moov[i] == 0:
                    scale, length = struct.unpack(">II", moov[i + 12:i + 20])
                else:
                    scale, length = struct.unpack(">IQ", moov[i + 20:i + 32])
                return length / scale, modified
            if size < 8:
                break
            pos += size
    except (requests.RequestException, ValueError, KeyError, IndexError, struct.error, ZeroDivisionError) as e:
        print(f"Could not read the length of {key}: {e}", file=sys.stderr)
    return None, modified


# ---------------------------------------------------------------------------
# Recordings
# ---------------------------------------------------------------------------
def find_recordings(moodle, sections, only=None):
    """One dict per recording, sorted by lesson and part. only: limit to these cmids."""
    pages = {}
    for sec in sections:
        for act in sec["activities"]:
            if act["type"] == "page" and (only is None or act["cmid"] in only):
                pages[act["cmid"]] = (sec, act)  # a nested section comes later and wins
    web = requests.Session()  # separate session: Moodle cookies never go to Zoodle
    recs = []
    for cmid, (sec, act) in pages.items():
        key = media_key(moodle.soup(f"/mod/page/view.php?id={cmid}", f"page_{cmid}"))
        if not key:
            continue
        seconds, created = media_info(web, key)
        named = dates_in(act["name"])
        day = named[0] if named else (created.date() if created else None)
        clock = re.search(r"\b\d{1,2}:\d{2}\b", act["name"])
        recs.append({"cmid": cmid, "name": act["name"], "hidden": act["hidden"], "section": sec,
                     "key": key, "seconds": seconds, "created": created, "day": day,
                     "start": clock.group() if clock else "", "part": None, "parts": 1})
    recs.sort(key=lambda r: (str(r["day"]), r["created"].timestamp() if r["created"] else 0, int(r["cmid"])))
    lessons = {}
    for r in recs:
        lessons.setdefault(r["day"] or r["cmid"], []).append(r)
    for group in lessons.values():
        for n, r in enumerate(group, 1):
            r["part"], r["parts"] = n, len(group)
        for r in group:
            r["fits"] = [s for s in sections if s["number"] != 0 and r["day"] and r["day"] in dates_in(s["name"])]
    return recs


def clock(seconds):
    if seconds is None:
        return "?"
    s = int(seconds)
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}"


# ---------------------------------------------------------------------------
# Changes
# ---------------------------------------------------------------------------
class ChangeError(Exception):
    pass


def course_state(sections):
    """[[{cmid, name, hidden}, ...] per section], in page order."""
    where = {a["cmid"]: i for i, s in enumerate(sections) for a in s["activities"]}
    return [[{k: a[k] for k in ("cmid", "name", "hidden")} for a in s["activities"] if where[a["cmid"]] == i]
            for i, s in enumerate(sections)]


def locate(state, cmid):
    for i, acts in enumerate(state):
        for j, act in enumerate(acts):
            if act["cmid"] == cmid:
                return i, j
    raise ChangeError(f"cmid {cmid} is not on the course page.")


def after_step(state, cmid, step):
    """The state expected after one step (the input is not changed)."""
    state = copy.deepcopy(state)
    i, j = locate(state, cmid)
    kind = step[0]
    if kind == "move":
        act = state[i].pop(j)
        _, target, before = step
        state[target].insert(locate(state, before)[1] if before else len(state[target]), act)
    elif kind == "name":
        state[i][j]["name"] = step[1]
    elif kind == "describe":
        pass  # the description is not part of the course state
    else:
        state[i][j]["hidden"] = kind == "hide"
    return state


def differences(expected, actual, sections):
    """Readable list of what differs between two states."""
    def index(state):
        return {a["cmid"]: (i, a["name"], a["hidden"]) for i, acts in enumerate(state) for a in acts}
    old, new, out = index(expected), index(actual), []
    for cmid in old.keys() | new.keys():
        if cmid not in new:
            out.append(f"cmid {cmid} is gone")
        elif cmid not in old:
            out.append(f"cmid {cmid} is new on the page ({new[cmid][1]})")
        elif old[cmid] != new[cmid]:
            show = [f"section {sections[s]['number']}, {'hidden' if h else 'visible'}, {n}" for s, n, h in (old[cmid], new[cmid])]
            out.append(f"cmid {cmid}: expected [{show[0]}], found [{show[1]}]")
    if not out:
        out = [f"different order in section {sections[i]['number']}"
               for i, (a, b) in enumerate(zip(expected, actual)) if a != b]
    return out


def ajax(moodle, sesskey, method, args):
    """One call to Moodle's AJAX service. Error texts never include the session key."""
    try:
        r = moodle.session.post(f"{snap.BASE_URL}/lib/ajax/service.php", params={"sesskey": sesskey, "info": method},
                                json=[{"index": 0, "methodname": method, "args": args}], timeout=60)
        reply = r.json()
    except (requests.RequestException, ValueError) as e:
        raise ChangeError(f"{method}: no valid reply ({type(e).__name__}). It may or may not have been done.") from None
    reply = reply[0] if isinstance(reply, list) and reply else reply
    if not isinstance(reply, dict) or reply.get("error") is not False:
        why = reply.get("exception") if isinstance(reply, dict) else None
        why = why.get("message") if isinstance(why, dict) else (reply.get("error") if isinstance(reply, dict) else reply)
        raise ChangeError(f"{method}: Moodle refused: {why}")


def send_step(moodle, sesskey, course_id, sections, cmid, step):
    kind = step[0]
    if kind == "describe":
        set_description(moodle, cmid, step[1])
        return
    if kind == "name":
        ajax(moodle, sesskey, "core_update_inplace_editable",
             {"component": "core_course", "itemtype": "activityname", "itemid": cmid, "value": step[1]})
        return
    args = {"action": f"cm_{kind}", "courseid": int(course_id), "ids": [int(cmid)]}
    if kind == "move":
        _, target, before = step
        args["targetcmid" if before else "targetsectionid"] = int(before or sections[target]["id"])
    ajax(moodle, sesskey, "core_courseformat_update_course", args)


def plan_steps(state, cmid, args, target, name, rec_cmids, description=None, old_description="", overwrite=False):
    """The steps this item still needs; empty if it is already as asked."""
    i, j = locate(state, cmid)
    act = state[i][j]
    steps = []
    if args.before or args.end:
        rest = [a["cmid"] for a in state[target] if a["cmid"] != cmid]
        before = args.before or None
        now = next((a["cmid"] for a in state[i][j + 1:]), None)
        if i != target or now != before:
            steps.append(("move", target, before if before in rest else None))
    elif target is not None and i != target:
        ids = [a["cmid"] for a in state[target]]
        last = max((n for n, c in enumerate(ids) if c in rec_cmids), default=-1)
        steps.append(("move", target, ids[last + 1] if last + 1 < len(ids) else None))
    if name is not None and name != act["name"]:
        steps.append(("name", name))
    if args.show and act["hidden"]:
        steps.append(("show",))
    if args.hide and not act["hidden"]:
        steps.append(("hide",))
    if description is not None and description != old_description:
        if old_description and not overwrite:
            print("    has a description already; use --overwrite to replace it")
        else:
            steps.append(("describe", description, old_description))
    return steps


def text_to_html(text):
    """Plain text -> HTML: one <p> per non-empty line. Empty text -> '' (no description)."""
    lines = [" ".join(l.split()) for l in text.splitlines()]
    return "\n".join(f"<p>{html.escape(l, quote=False)}</p>" for l in lines if l)


def html_to_text(markup):
    """The reverse, for text this script wrote (used to print the undo command)."""
    markup = re.sub(r"</p>\s*", "\n", markup)
    return html.unescape(re.sub(r"<[^>]+>", "", markup)).strip()


def edit_form(moodle, cmid):
    """(fields, url) of the activity's settings form: the fields as the browser would send them."""
    soup = moodle.soup(f"/course/modedit.php?update={cmid}", f"edit_{cmid}")
    forms = [f for f in soup.find_all("form") if (f.get("action") or "").endswith("modedit.php")]
    if len(forms) != 1:
        raise ChangeError(f"cmid {cmid}: the settings form was not found.")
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
    button = forms[0].select_one('input[name="submitbutton"]')
    return fields, (button.get("value") if button else "Save and return to course")


def current_description(moodle, cmid):
    fields = dict(edit_form(moodle, cmid)[0])
    return fields.get("introeditor[text]", "").strip()


def set_description(moodle, cmid, new_html):
    """Send the settings form with a new description. Raises if any other field changed."""
    before, button = edit_form(moodle, cmid)
    sent = []
    for name, value in before:
        if name == "introeditor[text]":
            value = new_html
        if name == "showdescription":
            continue  # the hidden 0 and the checkbox 1 are re-added below
        sent.append((name, value))
    sent.append(("showdescription", "0"))
    if new_html:
        sent.append(("showdescription", "1"))
    sent.append(("submitbutton", button))
    try:
        moodle.session.post(f"{snap.BASE_URL}/course/modedit.php", data=sent, timeout=60)
    except requests.RequestException as e:
        raise ChangeError(f"description: no valid reply ({type(e).__name__}). It may or may not have been done.") from None
    after = dict(edit_form(moodle, cmid)[0])
    expected = dict(before)
    expected["introeditor[text]"] = new_html
    expected["showdescription"] = "1" if new_html else "0"
    ignore = {"sesskey", "introeditor[itemid]", "page[itemid]", "revision"}
    bad = [k for k in sorted((expected.keys() | after.keys()) - ignore)
           if k != "introeditor[text]" and expected.get(k) != after.get(k)]
    if after.get("introeditor[text]", "").strip().replace("\r\n", "\n") != new_html:
        bad.append("introeditor[text]")
    if bad:
        raise ChangeError("the settings are not as expected after saving: " + ", ".join(bad))


def describe(state, sections, cmid, step):
    i, j = locate(state, cmid)
    kind = step[0]
    if kind == "move":
        _, target, before = step
        label = [f"{sections[n]['number']} ({sections[n]['name']})" for n in (i, target)]
        if before:
            b = locate(state, before)
            place = f"before \"{state[b[0]][b[1]]['name']}\" (cmid {before})"
        else:
            place = "at the end"
        return f"move    section {label[0]} -> section {label[1]}, {place}"
    if kind == "describe":
        return "describe " + (f"\"{html_to_text(step[1])}\"" if step[1] else "(remove the description)") \
            + (f"  [replaces: \"{html_to_text(step[2])}\"]" if step[2] else "")
    if kind == "name":
        return f"rename  \"{state[i][j]['name']}\" -> \"{step[1]}\""
    return "show    hidden -> VISIBLE TO STUDENTS" if kind == "show" else "hide    visible -> hidden from students"


def undo_flags(state, sections, cmid, step):
    """Command-line flags that undo a step; state is the one BEFORE the step."""
    i, j = locate(state, cmid)
    kind = step[0]
    if kind == "move":
        if j + 1 < len(state[i]):
            return f"--before {state[i][j + 1]['cmid']}"
        return f"--to {sections[i]['number']} --end"
    if kind == "describe":
        old = html_to_text(step[2])
        return "--overwrite --describe '" + old.replace("'", "''") + "'"
    if kind == "name":
        return "--name '" + state[i][j]["name"].replace("'", "''") + "'"
    return "--hide" if kind == "show" else "--show"


def change(moodle, course_id, sections, args):
    """Dry run, or with --apply the real changes. Returns True if all went as expected."""
    state = course_state(sections)
    numbers = {s["number"]: i for i, s in enumerate(sections)}
    target = None
    if args.before:
        target = locate(state, args.before)[0]
        if args.to is not None and numbers.get(args.to) != target:
            raise ChangeError(f"cmid {args.before} (--before) is not in section {args.to}.")
    elif args.to is not None:
        if args.to not in numbers:
            raise ChangeError(f"There is no section number {args.to}.")
        target = numbers[args.to]
    for cmid in args.item:
        locate(state, cmid)

    near = {a["cmid"] for a in state[target]} if target is not None else set()
    recs = find_recordings(moodle, sections, only=near | set(args.item))
    rec_cmids = {r["cmid"] for r in recs}
    for cmid in args.item:
        if cmid not in rec_cmids:
            raise ChangeError(f"cmid {cmid} is not a lesson recording; this script changes only recordings.")
    names = dict(zip(args.item, args.name or []))
    texts = dict(zip(args.item, args.describe_html or []))
    items = [r for r in recs if r["cmid"] in args.item]  # in lesson order, whatever order was typed
    if target is not None and sections[target]["hidden"]:
        print(f"Note: section {sections[target]['number']} itself is hidden from students.\n")

    sesskey = None
    if args.apply:
        m = re.search(r'"sesskey":"(\w+)"', str(moodle.soup(f"/course/view.php?id={course_id}", "course")))
        if not m:
            raise ChangeError("No session key found on the course page.")
        sesskey = m.group(1)

    undo, ok = [], True
    try:
        for r in items:
            cmid = r["cmid"]
            print(f"cmid {cmid}  {r['day'] or '?'} {r['start']}  {clock(r['seconds'])}  {r['name']}")
            old = current_description(moodle, cmid) if cmid in texts else ""
            steps = plan_steps(state, cmid, args, target, names.get(cmid), rec_cmids,
                               texts.get(cmid), old, args.overwrite)
            if not steps:
                print("    nothing to change")
            for step in steps:
                print("    " + describe(state, sections, cmid, step), end="", flush=True)
                expected = after_step(state, cmid, step)
                if args.apply:
                    # Recorded first: if the reply is lost, the change may still have been made.
                    undo.append((cmid, undo_flags(state, sections, cmid, step)))
                    send_step(moodle, sesskey, course_id, sections, cmid, step)
                    actual = course_state(course_sections(moodle, course_id)[1])
                    if step[0] == "move":
                        # Moodle can restore an older "visible" state when a hidden activity changes section.
                        i, j = locate(actual, cmid)
                        a, b = locate(expected, cmid)
                        if actual[i][j]["hidden"] != expected[a][b]["hidden"]:
                            back = ("hide",) if expected[a][b]["hidden"] else ("show",)
                            send_step(moodle, sesskey, course_id, sections, cmid, back)
                            actual = course_state(course_sections(moodle, course_id)[1])
                            print("  [the move changed its visibility; set back]", end="")
                    diff = differences(expected, actual, sections) if actual != expected else []
                    if diff:
                        raise ChangeError("the course page is not as expected after this step:\n      " + "\n      ".join(diff))
                    print("  OK, verified", end="")
                print()
                state = expected
    except (ChangeError, requests.RequestException) as e:
        # str() of a requests error may hold a URL, so print only its type
        print(f"\n\nSTOPPED: {e if isinstance(e, ChangeError) else type(e).__name__}")
        ok = False

    if undo:
        print("\nTo undo" + ("" if ok else " (check the course page first; the last step may not have been done)")
              + ", run in this order:")
        for cmid, flags in reversed(undo):
            print(f"  python \"{Path(__file__).resolve()}\" --course {course_id} --item {cmid} {flags} --apply")
    elif not args.apply:
        print("\nDry run: nothing was changed. Add --apply to do it.")
    return ok


def list_courses(moodle):
    soup = moodle.soup("/user/profile.php?showallcourses=1", "profile")
    seen = {}
    for a in soup.find_all("a", href=True):
        m = re.search(r"[?&]course=(\d+)|/course/view\.php\?id=(\d+)", a["href"])
        if m and snap.txt(a):
            seen.setdefault(m.group(1) or m.group(2), snap.txt(a))
    for cid, name in seen.items():
        print(f"{cid:>6}  {name}")


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except AttributeError:
        pass
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--course", default=None, help="Moodle course id (default: course_id in --config)")
    p.add_argument("--config", default="moodle-course.json", help="config file in the current folder")
    p.add_argument("--hidden", action="store_true", help="list only recordings hidden from students")
    p.add_argument("--list-courses", action="store_true", help="list your courses and their ids, then stop")
    g = p.add_argument_group("changes (dry run unless --apply)")
    g.add_argument("--item", nargs="+", metavar="CMID", help="the recordings to change")
    g.add_argument("--to", type=int, metavar="N", help="move to section number N")
    g.add_argument("--before", metavar="CMID", help="move to just before this activity")
    g.add_argument("--end", action="store_true", help="with --to: place at the end of the section")
    g.add_argument("--name", nargs="+", metavar="NAME", help="new names, one per --item and in the same order")
    v = g.add_mutually_exclusive_group()
    v.add_argument("--show", action="store_true", help="make visible to students")
    v.add_argument("--hide", action="store_true", help="hide from students")
    g.add_argument("--describe", nargs="+", metavar="TEXT", help="descriptions, one per --item (lines = paragraphs; \"\" removes it)")
    g.add_argument("--describe-file", nargs="+", metavar="FILE", help="UTF-8 text files with the descriptions, one per --item")
    g.add_argument("--overwrite", action="store_true", help="replace a description that is already there")
    g.add_argument("--apply", action="store_true", help="really make the changes in Moodle")
    args = p.parse_args()

    if args.describe and args.describe_file:
        p.error("use --describe or --describe-file, not both")
    args.describe_html = None
    if args.describe_file:
        try:
            args.describe = [Path(f).read_text(encoding="utf-8-sig") for f in args.describe_file]
        except OSError as e:
            p.error(f"cannot read {e.filename}: {e.strerror}")
    if args.describe is not None:
        if len(args.describe) != len(args.item or []):
            p.error("give exactly one --describe / --describe-file for each --item")
        args.describe = [d.replace("\\n", "\n") for d in args.describe]
        args.describe_html = [text_to_html(d) for d in args.describe]

    wants = args.to is not None or args.before or args.name or args.show or args.hide or args.describe is not None
    if bool(args.item) != bool(wants):
        p.error("give --item together with at least one of --to, --before, --name, --show, --hide, --describe")
    if args.item and len(set(args.item)) != len(args.item):
        p.error("the same --item is given twice")
    if args.end and (args.to is None or args.before):
        p.error("--end goes with --to, and not with --before")
    if args.before and args.before in args.item:
        p.error("--before cannot be one of the --item recordings")
    if args.apply and not args.item:
        p.error("--apply needs --item")
    if args.name:
        args.name = [" ".join(n.split()) for n in args.name]
        if len(args.name) != len(args.item) or not all(args.name):
            p.error("give exactly one non-empty --name for each --item")

    course_id = args.course
    if not course_id and not args.list_courses:
        cfg = Path.cwd() / args.config
        if not cfg.exists():
            sys.exit(f"Give --course <id> (see --list-courses), or run from a folder with {args.config}.")
        course_id = str(json.loads(cfg.read_text(encoding="utf-8"))["course_id"])

    snap.load_env(snap.SCRIPT_DIR / ".env")
    user, pw = os.environ.get("MOODLE_USERNAME"), os.environ.get("MOODLE_PASSWORD")
    if not (user and pw):
        sys.exit("MOODLE_USERNAME / MOODLE_PASSWORD missing (set them or put them in MoodleScrape/.env).")
    moodle = snap.Moodle(user, pw)
    if args.list_courses:
        list_courses(moodle)
        return

    title, sections = course_sections(moodle, course_id)
    if args.item:
        print(f"# {title} (course {course_id})\n")
        try:
            sys.exit(0 if change(moodle, course_id, sections, args) else 1)
        except ChangeError as e:
            sys.exit(f"Nothing was changed: {e}")
    recs = find_recordings(moodle, sections)
    print(f"# {title} (course {course_id})\n\n## Sections\n")
    for s in sections:
        n = sum(r["section"] is s for r in recs)
        print(f"{s['number']:>3}  {s['name']}" + (f"  [{n} recording{'s' if n > 1 else ''}]" if n else ""))

    shown = [r for r in recs if r["hidden"] or not args.hidden]
    print(f"\n## Recordings ({len(shown)}{' hidden' if args.hidden else ''})\n")
    for r in shown:
        part = f"part {r['part']}/{r['parts']}" if r["parts"] > 1 else "whole"
        fits = ", ".join(f"{s['number']} ({s['name']})" for s in r["fits"] if s is not r["section"])
        print(f"cmid {r['cmid']}  {r['day'] or '?'} {r['start']:>5}  {clock(r['seconds'])}  {part:<8}  "
              f"{'HIDDEN ' if r['hidden'] else 'visible'}  section {r['section']['number']}  {r['name']}"
              + (f"\n      fits section {fits}" if fits else ""))


if __name__ == "__main__":
    main()
