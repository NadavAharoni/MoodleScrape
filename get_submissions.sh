#!/usr/bin/env bash
# Fetch the submission matrix for one course.
#
# Credentials and the course id come from environment variables, normally
# supplied by an uncommitted .env next to this script:
#
#     MOODLE_USERNAME=you@example.com
#     MOODLE_PASSWORD=your-password
#     MOODLE_COURSE_ID=10796
#
# Usage:
#     ./get_submissions.sh                 # course id from .env
#     ./get_submissions.sh 10796           # override the course id
#     ./get_submissions.sh 10796 --list    # extra args pass through to the script
set -euo pipefail

cd "$(dirname "$0")"

# Read .env literally rather than sourcing it, so values containing $, `,
# quotes or spaces (passwords, typically) are taken exactly as written.
if [ -f .env ]; then
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in
      ''|'#'*) continue ;;
      *=*) ;;
      *) continue ;;
    esac
    key=${line%%=*}
    value=${line#*=}
    key=${key#export }
    key=${key//[[:space:]]/}
    value=${value%$'\r'}                       # tolerate CRLF line endings
    [[ "$value" == \"*\" || "$value" == \'*\' ]] && value=${value:1:${#value}-2}
    [ -n "$key" ] && export "$key=$value"
  done < .env
fi

# A leading positional arg, if given, overrides MOODLE_COURSE_ID.
if [ $# -gt 0 ] && [[ "$1" != -* ]]; then
  MOODLE_COURSE_ID="$1"
  shift
fi

for var in MOODLE_USERNAME MOODLE_PASSWORD MOODLE_COURSE_ID; do
  if [ -z "${!var:-}" ]; then
    echo "$var is not set. Put it in .env or export it before running." >&2
    exit 1
  fi
done

# On Windows the console defaults to cp1252, which cannot encode the Hebrew
# assignment names the script prints. Force UTF-8 I/O.
export PYTHONUTF8=1
export PYTHONIOENCODING=utf-8

# moodle_submissions.py picks up MOODLE_USERNAME / MOODLE_PASSWORD from the
# environment, so only the course id has to be passed explicitly.
exec python moodle_submissions.py --course-id "$MOODLE_COURSE_ID" "$@"
