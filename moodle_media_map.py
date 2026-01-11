import argparse
import json
from pathlib import Path
import requests
import re
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlparse
import unicodedata


MEDIA_RE = re.compile(
    r"https://zoodle\.macam\.ac\.il/jercol/media/([A-Za-z0-9]+)"
)


def slugify(text):
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = text.replace(" ", "_")
    return "".join(c for c in text if c.isalnum() or c in "_-").strip("_")


def login(session, username, password):
    login_url = "https://moodle4.michlala.edu/login/index.php"

    # Step 1: GET login page
    r = session.get(login_url)
    r.raise_for_status()

    soup = BeautifulSoup(r.text, "html.parser")

    token_input = soup.find("input", {"name": "logintoken"})
    if not token_input:
        raise RuntimeError("Could not find logintoken — login page structure unexpected")

    token = token_input["value"]

    payload = {
        "username": username,
        "password": password,
        "logintoken": token,
    }

    # Step 2: POST credentials
    r = session.post(login_url, data=payload, allow_redirects=True)
    r.raise_for_status()

    # Step 3: verify login success
    if "loginerrors" in r.text.lower():
        raise RuntimeError("Login failed: invalid credentials")

    # Moodle usually redirects to /my/ or the originally requested page
    print("Logged in, final URL:", r.url)


def extract_section_name(section):
    # 1. Best case: data attribute
    name = section.get("data-sectionname")
    if name:
        return name.strip()

    # 2. Visible section name (remove "הקליקו" etc.)
    header = section.select_one(".sectionname")
    if header:
        text = header.get_text(" ", strip=True)
        # remove common UI suffixes
        for suffix in ["הקליקו", "click", "לחצו"]:
            text = text.replace(suffix, "").strip(" -–")
        return text

    # 3. Fallback
    secnum = section.get("data-sectionid", "unknown")
    return f"section_{secnum}"



def extract_sections(course_html, course_url):
    soup = BeautifulSoup(course_html, "html.parser")
    sections = []

    for section in soup.select("li.section"):
        section_name = extract_section_name(section)
        section_slug = slugify(section_name)

        print(f"\nDEBUG — section: {section_slug}")
        for a in section.select("a[href]"):
            print("   ", a["href"])

        page_links = [
            urljoin(course_url, a["href"])
            for a in section.select("a[href*='mod/page/view.php']")
        ]

        sections.append((section_name, section_slug, page_links))

    return sections


def extract_media_ids(page_html):
    soup = BeautifulSoup(page_html, "html.parser")
    media_ids = []

    for iframe in soup.find_all("iframe", src=True):
        src = iframe["src"].replace("//jercol", "/jercol")
        parsed = urlparse(src)

        if "/jercol/media/" in parsed.path:
            media_id = parsed.path.rstrip("/").split("/")[-1]
            media_ids.append(media_id)

    return media_ids

def jercol_id_to_mp4(media_id):
    return f"https://zoodle.macam.ac.il/jercol/files/{media_id}.mp4"


import re

def unit_slug_to_en(section_slug):
    """
    Converts 'יחידתהוראה_4' → 'unit_4'
    Falls back to 'unit_unknown' if no number is found.
    """
    m = re.search(r"(\d+)", section_slug)
    if m:
        return f"unit_{m.group(1)}"
    return "unit_unknown"


def download_from_map(map_path, output_dir, max_new):
    with open(map_path, "r", encoding="utf-8") as f:
        course_map = json.load(f)

    output_dir = Path(output_dir)
    downloaded = 0

    for unit in course_map["units"]:
        unit_dir = output_dir / unit["directory"]
        unit_dir.mkdir(exist_ok=True)

        for video in unit["videos"]:
            target = unit_dir / video["filename"]

            if target.exists():
                continue

            if max_new != -1 and downloaded >= max_new:
                print(f"Download limit reached ({downloaded})")
                return

            print(f"Downloading {unit['directory']}/{video['filename']}")

            with requests.get(video["url"], stream=True) as r:
                r.raise_for_status()
                with open(target, "wb") as f:
                    for chunk in r.iter_content(chunk_size=8192):
                        if chunk:
                            f.write(chunk)

            downloaded += 1

    print(f"Downloaded {downloaded} new file(s)")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--course-url", required=True)
    parser.add_argument("--username", required=True)
    parser.add_argument("--password", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument(
        "--download",
        nargs="?",
        const=-1,
        type=int,
        help="Download up to N new files (omit N to download all)"
    )
    args = parser.parse_args()

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    session = requests.Session()
    login(session, args.username, args.password)

    course_html = session.get(args.course_url).text
    sections = extract_sections(course_html, args.course_url)

    course_map = {
        "course_url": args.course_url,
        "units": []
    }

    for section_name, section_slug, page_links in sections:
        unit_en = unit_slug_to_en(section_slug)

        unit_entry = {
            "unit_name_he": section_slug,
            "unit_name_en": unit_en,
            "directory": unit_en,
            "videos": []
        }

        video_counter = 1

        for page_url in page_links:
            r = session.get(page_url)
            r.raise_for_status()
            page_html = r.text

            media_ids = extract_media_ids(page_html)

            for media_id in media_ids:
                filename = f"{unit_en}_{video_counter:02d}.mp4"
                url = jercol_id_to_mp4(media_id)

                unit_entry["videos"].append({
                    "index": video_counter,
                    "filename": filename,
                    "url": url
                })

                video_counter += 1

        if unit_entry["videos"]:
            course_map["units"].append(unit_entry)

    map_path = output_dir / "course_map.json"
    with map_path.open("w", encoding="utf-8") as f:
        json.dump(course_map, f, ensure_ascii=False, indent=2)

    print(f"Wrote map file to: {map_path}")

    # ---- Phase 2 (optional) ----
    if args.download is not None:
        download_from_map(map_path, output_dir, max_new=args.download)


if __name__ == "__main__":
    main()
