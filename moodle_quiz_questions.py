#!/usr/bin/env python3
"""
moodle_quiz_questions.py - list the questions of every quiz in a Moodle course,
and say which local Moodle-XML file each question came from.

Read-only: it only GETs the quiz "edit" page and each question's edit form
(the form is never submitted). No student data is read.

Run from the course repo (the folder that has moodle-course.json), e.g.:
    python ../MoodleScrape/moodle_quiz_questions.py --compare quizzes
    python ../MoodleScrape/moodle_quiz_questions.py --out quizzes/moodle-live.md

For each quiz it prints the questions in the order Moodle shows them, with the
correct answer marked. With --compare <folder>, every question is matched by
name against the <question> elements of the .xml files in that folder, and the
question text, answers, which answer is correct and the feedback are compared
as visible text (HTML tags and entities ignored).

Credentials: MOODLE_USERNAME / MOODLE_PASSWORD, from the environment or
MoodleScrape/.env (same as moodle_snapshot.py).
"""

import argparse
import html
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from bs4 import BeautifulSoup

import moodle_snapshot as snap  # Moodle session, login, course-page parser, .env loader


def visible(html):
    """Visible text of an HTML fragment, whitespace collapsed."""
    return re.sub(r"\s+", " ", BeautifulSoup(html or "", "html.parser").get_text()).strip()


def code_text(html):
    """Text of an HTML fragment, keeping line breaks (for printing code)."""
    text = BeautifulSoup(html or "", "html.parser").get_text("\n")
    return re.sub(r"\n{2,}", "\n", text).strip()


def quiz_slots(moodle, cmid):
    """[(question name, question id)] in the order of the quiz edit page."""
    soup = moodle.soup(f"/mod/quiz/edit.php?cmid={cmid}", f"quiz_{cmid}_edit")
    out = []
    for li in soup.select("li.slot"):
        name = snap.txt(li.select_one(".questionname"))
        qid = None
        for a in li.find_all("a", href=True):
            if "editquestion/question.php" in a["href"]:
                qid = parse_qs(urlparse(a["href"]).query).get("id", [None])[0]
                break
        out.append((name, qid))
    return out


def question_form(moodle, cmid, qid):
    """Question text, answers (text, fraction) and general feedback from the edit form."""
    soup = moodle.soup(f"/question/bank/editquestion/question.php?cmid={cmid}&id={qid}", f"question_{qid}")

    def area(name):
        t = soup.find("textarea", attrs={"name": name})
        return t.get_text() if t else ""

    answers = []
    i = 0
    while soup.find("textarea", attrs={"name": f"answer[{i}][text]"}):
        sel = soup.find("select", attrs={"name": f"fraction[{i}]"})
        opt = sel.find("option", selected=True) if sel else None
        text = area(f"answer[{i}][text]")
        if visible(text):
            answers.append({"text": text, "fraction": float(opt["value"]) if opt else 0.0})
        i += 1
    qtype = soup.find("input", attrs={"name": "qtype"})
    return {"qtype": qtype["value"] if qtype else "?", "text": area("questiontext[text]"),
            "feedback": area("generalfeedback[text]"), "answers": answers}


def load_local(folder):
    """{question name: (file name, question dict)} from every .xml file in folder."""
    out = {}
    for path in sorted(Path(folder).glob("*.xml")):
        try:
            root = ET.parse(path).getroot()
        except ET.ParseError:
            continue
        for q in root.findall("question"):
            if q.get("type") == "category":
                continue
            name = (q.findtext("name/text") or "").strip()
            answers = [{"text": a.findtext("text") or "", "fraction": float(a.get("fraction", "0")) / 100}
                       for a in q.findall("answer")]
            out[name] = (path.name, {"text": q.findtext("questiontext/text") or "",
                                     "feedback": q.findtext("generalfeedback/text") or "",
                                     "answers": answers})
    return out


def markup(html_text):
    """HTML with entities decoded and whitespace collapsed, to compare formatting."""
    return re.sub(r"\s+", " ", html.unescape(html_text or "")).strip()


def differences(live, local):
    diffs = []
    same_html = (markup(live["text"]) == markup(local["text"])
                 and markup(live["feedback"]) == markup(local["feedback"])
                 and sorted(markup(a["text"]) for a in live["answers"])
                 == sorted(markup(a["text"]) for a in local["answers"]))
    if visible(live["text"]) != visible(local["text"]):
        diffs.append("question text")
    if visible(live["feedback"]) != visible(local["feedback"]):
        diffs.append("feedback")
    la = sorted((visible(a["text"]), a["fraction"] > 0) for a in live["answers"])
    lo = sorted((visible(a["text"]), a["fraction"] > 0) for a in local["answers"])
    if [t for t, _ in la] != [t for t, _ in lo]:
        diffs.append("answers")
    elif la != lo:
        diffs.append("which answer is correct")
    if not diffs and not same_html:
        diffs.append("formatting only (same visible text, different HTML)")
    return diffs


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", default="moodle-course.json", help="config file in the current folder")
    p.add_argument("--compare", default=None, help="folder with the local Moodle-XML quiz files")
    p.add_argument("--out", default=None, help="also write the listing to this Markdown file")
    args = p.parse_args()

    cfg_path = Path.cwd() / args.config
    if not cfg_path.exists():
        sys.exit(f"{cfg_path} not found (needs at least {{\"course_id\": \"...\"}}).")
    course_id = str(json.loads(cfg_path.read_text(encoding="utf-8"))["course_id"])

    snap.load_env(snap.SCRIPT_DIR / ".env")
    user, pw = os.environ.get("MOODLE_USERNAME"), os.environ.get("MOODLE_PASSWORD")
    if not (user and pw):
        sys.exit("MOODLE_USERNAME / MOODLE_PASSWORD missing (set them or put them in MoodleScrape/.env).")
    moodle = snap.Moodle(user, pw)
    local = load_local(args.compare) if args.compare else {}

    _, sections = snap.parse_course(moodle.soup(f"/course/view.php?id={course_id}", "course"))
    quizzes = [a for s in sections for a in s["activities"] if a["type"] == "quiz"]
    L = []
    if not quizzes:
        L.append("No quizzes in the course.")
    for quiz in quizzes:
        slots = quiz_slots(moodle, quiz["cmid"])
        L += [f"# {quiz['name']} (cmid {quiz['cmid']}, {len(slots)} questions)", ""]
        sources = {}
        for n, (name, qid) in enumerate(slots, 1):
            q = question_form(moodle, quiz["cmid"], qid)
            L += [f"## {n}. {name}", ""]
            if args.compare:
                if name in local:
                    fname, lq = local[name]
                    d = differences(q, lq)
                    sources[fname] = sources.get(fname, 0) + 1
                    L += [f"Source: `{fname}`, " + ("identical." if not d else "differs in: " + ", ".join(d) + "."), ""]
                else:
                    sources["(no match)"] = sources.get("(no match)", 0) + 1
                    L += ["Source: no question with this name in the local files.", ""]
            L += ["```", code_text(q["text"]), "```", ""]
            L += [f"- [{'x' if a['fraction'] > 0 else ' '}] {visible(a['text'])}" for a in q["answers"]]
            if visible(q["feedback"]):
                L += ["", f"> {visible(q['feedback'])}"]
            L.append("")
        if args.compare:
            L += ["Sources: " + ", ".join(f"{k}: {v}" for k, v in sources.items()), ""]
    text = "\n".join(L)
    print(text)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"Wrote {args.out}", file=sys.stderr)


if __name__ == "__main__":
    main()
