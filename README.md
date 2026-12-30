# MoodleScrape

Command-line scripts for a teacher's courses in the Michlala Moodle
(`https://moodle4.michlala.edu`). They log in with a normal username and password
and read the same pages a teacher sees in the browser; no Moodle API token is needed.

| I want to... | Script | Changes Moodle? |
|---|---|---|
| list lesson recordings, or move / rename / show one | `moodle_recordings.py` | only with `--apply` |
| create an assignment | `moodle_assignments.py` | only with `--apply` |
| find a student's quizzes, or give her more time or attempts | `moodle_quiz_tools.py` | only `extend --apply` |
| see or fix one student's attendance in a lesson, or enter approved absences | `moodle_attendance.py` | only `set` / `approved --apply` |
| get an overview of a whole course (grades, submissions, attendance) | `moodle_snapshot.py` | no |
| list quiz questions, or compare them with local XML files | `moodle_quiz_questions.py` | no |
| get a table of who submitted which assignment | `get_submissions.sh` / `moodle_submissions.py` | no |
| download the recordings as MP4 files | `moodle_media_map.py` | no |

Only `moodle_recordings.py`, `moodle_assignments.py`, `moodle_quiz_tools.py` and `moodle_attendance.py` can change anything
in Moodle, and only with `--apply`.

## Setup

- Python 3.9 or later, and `pip install requests beautifulsoup4`.
- A file named `.env` next to the scripts (gitignored; never commit or print it):

  ```
  MOODLE_USERNAME=...
  MOODLE_PASSWORD=...
  MOODLE_COURSE_ID=...    # optional, used only by get_submissions.sh
  ```

  `moodle_media_map.py` does not read `.env`.
- To find a course id: `python moodle_recordings.py --list-courses`.
- `moodle_snapshot.py` and `moodle_quiz_questions.py` are run from a course's own
  repo (`moodle_recordings.py` and `moodle_assignments.py` can be too), which holds a `moodle-course.json`:

  ```json
  { "course_id": "12345", "student_data_dir": "C:\\...\\a folder outside the repo" }
  ```

All scripts except `moodle_media_map.py` explain themselves at the top of the file.
The full list of options is in `--help`.

## moodle_recordings.py

When a Zoom lesson is recorded, the college's "Zoodle" integration adds it to the
course by itself: a *page* activity named `Zoodle: <meeting> (15/12/2026 16:15)`,
hidden, in section 0 (מבוא). It then has to be moved to its section and shown.
A lesson recorded in several parts gives several activities, often with the same
name and not always in the right order on the page.

```
python moodle_recordings.py --course ID              # sections and recordings
python moodle_recordings.py --course ID --hidden     # only the hidden recordings
python moodle_recordings.py --course ID --item CMID CMID --to 9 --show           # dry run
python moodle_recordings.py --course ID --item CMID CMID --to 9 --show --apply   # do it
```

- The listing gives each recording's cmid, date, length, part number (by the time the
  file was created), visibility and section, and the section that has the lesson's
  date in its name, if there is one.
- `--item` takes cmids and can be combined with `--to N` (section number), `--name`
  (one per item), and `--show` or `--hide`. `--before CMID` and `--end` choose an exact
  place; by default a recording goes after the recordings already in the section, or to
  its top.
- It refuses to touch anything that is not a lesson recording.
- After each change it reads the course page again and compares the whole course with
  what was expected. It stops at the first difference.
- At the end it prints the commands that undo what it did.

`--show` makes the recording visible to students. When an assistant runs this script
for Nadav: show him the dry run first, and use `--apply` only after he says yes to
those specific recordings.

## moodle_assignments.py

Creates one assignment. `--section` is the section number that `moodle_recordings.py` lists.

```
python moodle_assignments.py create --course ID --section 10 --name "TITLE" --description "TEXT" --due 2027-01-12           # dry run
python moodle_assignments.py create --course ID --section 10 --name "TITLE" --description "TEXT" --due 2027-01-12 --apply   # create it
```

- Dates are `YYYY-MM-DD` or `"YYYY-MM-DD HH:MM"`. `--open` defaults to today at 00:00, `--due` to
  23:00 on its day. There is a cut-off date only with `--cutoff`.
- The assignment is **hidden** from students unless `--show` is given.
- `--description` lines (or `\n`) are paragraphs and web addresses become links;
  `--description-file` takes a text file, or an `.html` file sent as it is.
- Students submit files: up to 20, any type, within the course's size limit. Change with
  `--max-files`, `--max-size MB`, `--types ".txt,.zip"`, `--online-text` and `--no-files`.
  Moodle accepts only file types it knows, and `.py` and `.ipynb` are not among them; to
  accept those, leave `--types` out.
- All other settings (grade of 100, submission statement, notifications) are those of
  Moodle's "add assignment" form, which the script fills in and sends.
- It refuses a title that another assignment already has (unless `--allow-same-name`). After
  creating, it reads the settings back and compares them. Delete an assignment in Moodle itself.

When an assistant runs this for Nadav: dry run first, and `--apply` only after he says yes.

## moodle_snapshot.py

Run from the course repo. Writes two kinds of output:

- `moodle-snapshot.md` in the current folder: course structure and totals only, with no
  student names or emails, so it can be committed to a private repo.
- `moodle-students.json` and `moodle-students.csv` in `student_data_dir`: statuses, grades
  and attendance for each student. The script refuses to write them inside the repo.

`--aggregates-only` skips the per-student files. `--dump FOLDER` saves the raw pages,
for fixing the parsers when Moodle's layout changes; they contain names, so the folder
must be outside the repo.

Its login (`Moodle`), course-page parser (`parse_course`) and `.env` loader are reused
by `moodle_quiz_questions.py` and `moodle_recordings.py`; `moodle_quiz_tools.py` reuses the login
and the `.env` loader, and `moodle_attendance.py` also the course-page parser.

## moodle_quiz_questions.py

Run from the course repo. Prints every quiz's questions in order, with the correct
answers marked. `--compare FOLDER` matches them by name with the Moodle-XML files in that
folder and reports differences. `--out FILE` also saves the listing.

## moodle_quiz_tools.py

`find` looks for a student by name in this year's courses that you teach, and lists the
quizzes of each course where she is enrolled, with their cmids and dates:

```
python moodle_quiz_tools.py find "STUDENT NAME" [--quiz "QUIZ NAME"] [--course-id ID]
```

`extend` gives one student her own close time, time limit (in minutes) or number of
attempts in one quiz. Take the cmid and the user id from `find`; give at least one of the
three options:

```
python moodle_quiz_tools.py extend --cmid CMID --user-id ID --close "2026-12-27 23:55"           # dry run
python moodle_quiz_tools.py extend --cmid CMID --user-id ID --close "2026-12-27 23:55" --apply   # do it
python moodle_quiz_tools.py extend --cmid CMID --user-id ID --time-limit 30 --attempts 2         # dry run
```

- It fills in Moodle's own "user override" form, so other students are not affected. The
  change appears under "Overrides" in the quiz and can be deleted there.
- `find` prints student names on the screen; nothing is written to disk.
- "This year" is the ending `פז` of the course title, written in `my_courses`: update it
  every year, or use `--course-id`.

When an assistant runs `extend` for Nadav: the same rule as above, dry run first, and
`--apply` only after he says yes.

## moodle_attendance.py

`find` looks for a student by name in this year's courses that have an attendance activity. With
`--date` it also lists that day's sessions and what is recorded for her in each:

```
python moodle_attendance.py find "STUDENT NAME" [--date 27/12] [--course-id ID]
```

`set` changes her status in one or more sessions. Take the cmid, user id and session ids from
`find`:

```
python moodle_attendance.py set --cmid CMID --user-id ID --session SID [SID ...] --status מ           # dry run
python moodle_attendance.py set --cmid CMID --user-id ID --session SID [SID ...] --status מ --apply   # do it
```

- `--status` is the letter or full name that Moodle shows. Their meaning and points differ between
  courses, and the dry run lists them. The existing remark is kept unless `--remark` is given.
- It submits Moodle's "take attendance" form with this student's fields only, so the others are not
  sent. After saving it reads the session again and stops if any other student differs.
- Saving records the whole session as taken by you, now.

`approved` enters the approvals collected in a course folder's `נוכחות מאושרת.xlsx` (needs
`pip install openpyxl`; columns שם, תאריך, סיבה, מקור, הוזן במודל):

```
python moodle_attendance.py approved "PATH\נוכחות מאושרת.xlsx"           # dry run
python moodle_attendance.py approved "PATH\נוכחות מאושרת.xlsx" --apply   # do it, then mark the rows כן
```

- It takes the rows not marked כן and every session of that date. The course is found by the course
  number in the folder name (or `--course-id`).
- `--only NAME` takes one row, for example `--only "NAME" --status א` for a late arrival. With it,
  `--user-id ID` picks the student when the name in the file differs from the one in Moodle.
- Only a student who is not recorded or absent (ח) is changed, to מ (`--status`). נ and מ already
  count and are left. Any other status is left for you to decide, and the row stays unmarked.

When an assistant runs `set` or `approved` for Nadav: the same rule as above, dry run first, and
`--apply` only after he says yes.

## get_submissions.sh and moodle_submissions.py

`moodle_submissions.py` writes a student x assignment table to
`submissions_<course number>.csv`. `get_submissions.sh` is the easy way to run it: it
takes the credentials from `.env` and runs in Git Bash.

```
./get_submissions.sh                  # course id from .env
./get_submissions.sh COURSE_ID --list # only list the assignments found
```

The CSV has student names. It is written to this folder by default and is gitignored
under its default name; with `--out`, choose a place outside the repo.

## moodle_media_map.py

The oldest script. Finds the recordings in a course, writes `course_map.json` with
their MP4 addresses, and with `--download [N]` downloads them (at most N new files)
into a folder for each section. The username and password are given on the command line:

```
python moodle_media_map.py --course-url URL --username U --password P --output-dir FOLDER [--download [N]]
```
