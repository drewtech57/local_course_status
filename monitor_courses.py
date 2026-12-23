#!/usr/bin/env python3
"""
Berkhamsted Golf Club - Local Course Status Monitor
Reads local_clubs.csv, checks each club's website for course status,
saves CSV/JSON records, and generates a stylised HTML dashboard.
"""

import csv
import html
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Tuple
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

# ---------------------------------------------------------------------------
# CONFIGURATION
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent
LOCAL_CLUBS_CSV = BASE_DIR / "local_clubs.csv"

# Column headers accepted in local_clubs.csv (case-insensitive)
NAME_COL_CANDIDATES = ["course name", "club name", "name", "club", "course"]
URL_COL_CANDIDATES = ["status url", "course status url", "website", "url", "link"]

OUTPUT_DIR = BASE_DIR / "output"
CSV_FILE = OUTPUT_DIR / "course_status.csv"
JSON_FILE = OUTPUT_DIR / "course_status.json"
HTML_FILE = OUTPUT_DIR / "index.html"

REQUEST_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; CrOS x86_64 14541.0.0) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    )
}
REQUEST_TIMEOUT = 15

# Keywords used to locate status text dynamically if site layouts change
STATUS_KEYWORDS = [
    r"course\s+(?:is\s+)?(?:open|closed|partially\s+open)",
    r"trolleys?\s+(?:allowed|permitted|banned|not\s+allowed|prohibited|on\s+paths)",
    r"buggies?\s+(?:allowed|permitted|banned|not\s+allowed|prohibited|on\s+paths)",
    r"carry\s+only",
    r"hedgehogs?\s+(?:required|only|must\s+be\s+fitted)",
    r"temporary\s+greens?",
    r"frost\s+delay",
    r"waterlogged",
    r"inspection\s+(?:at|due)",
    r"holes?\s+open",
    r"course\s+status",
    r"winter\s+wheels?(?:\s+only)?",
    r"fairway\s+mats?(?:\s+compulsory|\s+only|\s+required)?",
]

TIMESTAMP_PATTERNS = [
    r"(?:last\s+)?updated(?:\s+at|\s+on)?[:\s-]+([A-Za-z0-9,:/\s-]{6,35})",
    r"\b(\d{1,2}[/-]\d{1,2}[/-]\d{2,4}(?:\s+(?:at\s+)?\d{1,2}[:.]\d{2}(?:\s*[ap]m)?)?)\b",
    r"\b(\d{1,2}(?:st|nd|rd|th)?\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s*(?:\d{4})?(?:\s+(?:at\s+)?\d{1,2}[:.]\d{2}(?:\s*[ap]m)?)?)\b",
    r"\b(\d{1,2}[:.]\d{2}\s*(?:am|pm)?\s+(?:on\s+)?\d{1,2}[/-]\d{1,2}[/-]\d{2,4})\b",
]

STATUS_REGEX = re.compile("|".join(STATUS_KEYWORDS), re.IGNORECASE)
TIMESTAMP_REGEXES = [re.compile(p, re.IGNORECASE) for p in TIMESTAMP_PATTERNS]


# ---------------------------------------------------------------------------
# LOCAL CSV LOADER
# ---------------------------------------------------------------------------
def load_clubs_from_csv() -> List[Dict[str, str]]:
    """Loads club names and URLs from ~/course_monitor/local_clubs.csv."""
    if not LOCAL_CLUBS_CSV.exists():
        raise FileNotFoundError(
            f"Local clubs file not found at {LOCAL_CLUBS_CSV}.\n"
            "Please create it with 'Course Name,URL' columns."
        )

    rows: List[Dict[str, str]] = []
    with open(LOCAL_CLUBS_CSV, mode="r", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            raise ValueError(f"{LOCAL_CLUBS_CSV} is empty.")

        headers_lower = {k.strip().lower(): k for k in reader.fieldnames}
        name_key = next((headers_lower[c] for c in NAME_COL_CANDIDATES if c in headers_lower), None)
        url_key = next((headers_lower[c] for c in URL_COL_CANDIDATES if c in headers_lower), None)

        if not name_key or not url_key:
            raise KeyError(
                f"Could not find name/URL columns in {LOCAL_CLUBS_CSV}. "
                f"Found headers: {reader.fieldnames}"
            )

        for rec in reader:
            name = str(rec.get(name_key, "")).strip()
            url = str(rec.get(url_key, "")).strip()
            if name and url:
                if not url.startswith(("http://", "https://")):
                    url = "https://" + url
                rows.append({"name": name, "url": url})

    return rows


# ---------------------------------------------------------------------------
# RESILIENT HTML SCRAPER
# ---------------------------------------------------------------------------
def clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def extract_timestamp(text: str) -> str:
    for rx in TIMESTAMP_REGEXES:
        match = rx.search(text)
        if match:
            return clean_text(match.group(1))
    return "Not specified"


def classify_status_badge(status_text: str) -> str:
    low = (status_text or "").lower()
    # Explicit full course closure always wins
    if any(w in low for w in ["course closed", "courses closed", "course is closed", "closed for play", "closed today", "closed all day", "waterlogged", "unplayable"]):
        return "closed"
    # If the course explicitly says it is open, classify as "open"
    # (ignoring "halfway house closed", "range closed", "1st tee closed", etc.)
    if any(w in low for w in ["course open", "courses open", "course is open"]):
        return "open"
    if "closed" in low:
        return "closed"
    if "open" in low:
        return "open"
    return "unknown"

def find_status_in_html(soup: BeautifulSoup) -> Tuple[str, str]:
    """
    Searches HTML semantically and heuristically so layout changes rarely break extraction.
    Returns (status_summary, last_updated).
    """
    for tag in soup(["script", "style", "noscript", "svg", "footer"]):
        tag.decompose()

    candidates: List[Tuple[int, str]] = []

    attr_pattern = re.compile(
        r"(course[-_ ]?status|status|condition|course[-_ ]?info|alert|notice|banner)",
        re.I,
    )
    for elem in soup.find_all(["div", "section", "article", "aside", "p", "li", "span", "h1", "h2", "h3"]):
        attrs_blob = " ".join(
            [
                " ".join(elem.get("class", [])),
                str(elem.get("id", "")),
                str(elem.get("aria-label", "")),
            ]
        )
        if attr_pattern.search(attrs_blob):
            txt = clean_text(elem.get_text(" ", strip=True))
            if 10 <= len(txt) <= 450 and STATUS_REGEX.search(txt):
                score = len(STATUS_REGEX.findall(txt)) * 10
                if "updated" in txt.lower():
                    score += 15
                candidates.append((score, txt))

    if not candidates:
        for elem in soup.find_all(["p", "div", "li", "tr", "h2", "h3", "h4"]):
            txt = clean_text(elem.get_text(" ", strip=True))
            if 10 <= len(txt) <= 350 and STATUS_REGEX.search(txt):
                score = len(STATUS_REGEX.findall(txt)) * 5
                candidates.append((score, txt))

    if not candidates:
        return "Status text not found — check website manually", "Not specified"

    candidates.sort(key=lambda item: (-item[0], len(item[1])))
    best_text = candidates[0][1]
    timestamp = extract_timestamp(best_text)

    if len(best_text) > 220:
        best_text = best_text[:217].rsplit(" ", 1)[0] + "..."

    return best_text, timestamp



def fetch_wp_course_status_ajax(url: str) -> Tuple[str, str]:
    """Fetches live course status from WordPress sites using the awsite /wp/wp-admin/admin-ajax.php handler."""
    ajax_url = urljoin(url, "/wp/wp-admin/admin-ajax.php")
    resp = requests.post(
        ajax_url,
        data={"action": "handler", "data[actionType]": "courseStatus"},
        headers=REQUEST_HEADERS,
        timeout=REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    payload = resp.json()
    raw_blob = json.dumps(payload)
    soup = BeautifulSoup(raw_blob, "html.parser")
    text = clean_text(soup.get_text(" ", strip=True))
    if isinstance(payload, dict):
        data = payload.get("data", payload) if isinstance(payload.get("data"), dict) else payload
        msg = data.get("content") or data.get("message") or data.get("text") or data.get("status") or ""
        upd = data.get("updateDate") or data.get("updated") or data.get("update_date") or data.get("last_updated") or data.get("date") or ""
        if msg:
            msg_clean = clean_text(BeautifulSoup(str(msg), "html.parser").get_text(" ", strip=True))
            upd_clean = clean_text(str(upd)) if upd else extract_timestamp(msg_clean)
            return msg_clean, upd_clean
    return text[:220], extract_timestamp(text)

def fetch_course_status(club: Dict[str, str]) -> Dict[str, str]:
    # Fast-path for Harpenden Golf Club (awsite WP admin-ajax courseStatus handler)
    # Fast-path for Moor Park Golf Club (specifically grab the High Course status, ignoring 'Range closed')
    if "moorparkgc.co.uk" in club["url"].lower():
        try:
            resp = requests.get("https://www.moorparkgc.co.uk/conditions", headers=REQUEST_HEADERS, timeout=REQUEST_TIMEOUT)
            resp.raise_for_status()
            soup = BeautifulSoup(resp.text, "html.parser")
            page_text = clean_text(soup.get_text(" ", strip=True))
            m = re.search(r"Course:\s*([^|]+)", page_text, flags=re.IGNORECASE)
            if m:
                status_text = clean_text(m.group(1))
                return {
                    "course_name": club["name"],
                    "url": "https://www.moorparkgc.co.uk/conditions",
                    "status": f"High Course: {status_text}",
                    "last_updated": extract_timestamp(page_text) or "Today",
                    "badge": classify_status_badge(status_text),
                }
        except Exception as exc:
            return {
                "course_name": club["name"],
                "url": club["url"],
                "status": f"Error checking Moor Park: {exc}",
                "last_updated": "Unavailable",
                "badge": "unknown",
            }

    if any(d in club["url"].lower() for d in ["harpendengolfclub.co.uk", "dunstabledownsgolf.co.uk"]):
        try:
            status_text, last_updated = fetch_wp_course_status_ajax(club["url"])
            return {
                "course_name": club["name"],
                "url": club["url"],
                "status": status_text,
                "last_updated": last_updated,
                "badge": classify_status_badge(status_text),
            }
        except Exception as exc:
            return {
                "course_name": club["name"],
                "url": club["url"],
                "status": f"Error checking AJAX endpoint: {exc}",
                "last_updated": "Unavailable",
                "badge": "unknown",
            }

    name = club["name"]
    url = club["url"]

    try:
        resp = requests.get(url, headers=REQUEST_HEADERS, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        status_text, last_updated = find_status_in_html(soup)

        if "not found" in status_text.lower():
            status_link = soup.find(
                "a",
                string=re.compile(r"course\s*status|course\s*info|course\s*conditions", re.I),
            )
            if status_link and status_link.get("href"):
                sub_url = urljoin(url, status_link["href"])
                sub_resp = requests.get(sub_url, headers=REQUEST_HEADERS, timeout=REQUEST_TIMEOUT)
                sub_resp.raise_for_status()
                sub_soup = BeautifulSoup(sub_resp.text, "html.parser")
                status_text, last_updated = find_status_in_html(sub_soup)
                url = sub_url

        return {
            "course_name": name,
            "url": url,
            "status": status_text,
            "last_updated": last_updated,
            "badge": classify_status_badge(status_text),
        }
    except Exception as exc:
        return {
            "course_name": name,
            "url": url,
            "status": f"Error checking site: {exc}",
            "last_updated": "Unavailable",
            "badge": "unknown",
        }


# ---------------------------------------------------------------------------
# OUTPUT GENERATORS (CSV, JSON, HTML)
# ---------------------------------------------------------------------------
def write_outputs(results: List[Dict[str, str]], run_timestamp: str) -> None:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    with open(CSV_FILE, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["course_name", "status", "last_updated", "url"])
        writer.writeheader()
        for r in results:
            writer.writerow({k: r[k] for k in ["course_name", "status", "last_updated", "url"]})

    with open(JSON_FILE, "w", encoding="utf-8") as f:
        json.dump({"last_run": run_timestamp, "courses": results}, f, indent=2)

    rows_html = ""
    for r in results:
        badge = r["badge"]
        badge_label = {
            "open": "OPEN",
            "restricted": "RESTRICTED",
            "closed": "CLOSED",
            "unknown": "CHECK",
        }.get(badge, "CHECK")
        rows_html += f"""
        <tr>
          <td class="club-name">
            <a href="{html.escape(r['url'])}" target="_blank" rel="noopener noreferrer">
              {html.escape(r['course_name'])}
            </a>
          </td>
          <td class="updated">{html.escape(r['last_updated'])}</td>
          <td class="status-cell">
            <span class="badge badge-{badge}">{badge_label}</span>
            <span class="status-text">{html.escape(r['status'])}</span>
          </td>
        </tr>
        """

    page_html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Local Course Status — Berkhamsted Golf Club</title>
  <style>
    :root {{
      --bg: #f4f6f4;
      --card: #ffffff;
      --primary: #1b4332;
      --primary-light: #2d6a4f;
      --text: #1f2933;
      --muted: #616e7c;
      --border: #e4e7eb;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
      padding: 24px 16px;
    }}
    .container {{ max-width: 1050px; margin: 0 auto; }}
    header {{
      background: var(--primary);
      color: #fff;
      padding: 24px 28px;
      border-radius: 12px 12px 0 0;
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
    }}
    header h1 {{ margin: 0; font-size: 1.5rem; font-weight: 700; }}
    header p {{ margin: 4px 0 0; font-size: 0.9rem; opacity: 0.88; }}
    .run-meta {{
      background: rgba(255, 255, 255, 0.14);
      padding: 8px 14px;
      border-radius: 8px;
      font-size: 0.88rem;
    }}
    .table-card {{
      background: var(--card);
      border-radius: 0 0 12px 12px;
      box-shadow: 0 4px 16px rgba(0, 0, 0, 0.06);
      overflow-x: auto;
    }}
    table {{ width: 100%; border-collapse: collapse; text-align: left; }}
    thead th {{
      background: #edf2ef;
      color: var(--primary);
      font-size: 0.82rem;
      text-transform: uppercase;
      letter-spacing: 0.04em;
      padding: 14px 18px;
      border-bottom: 2px solid var(--border);
    }}
    tbody tr {{ border-bottom: 1px solid var(--border); transition: background 0.15s ease; }}
    tbody tr:hover {{ background: #f9fbf9; }}
    tbody td {{ padding: 14px 18px; vertical-align: top; font-size: 0.94rem; }}
    .club-name a {{ color: var(--primary-light); font-weight: 600; text-decoration: none; }}
    .club-name a:hover {{ text-decoration: underline; }}
    .updated {{ color: var(--muted); white-space: nowrap; font-size: 0.88rem; }}
    .status-cell {{ line-height: 1.45; }}
    .badge {{
      display: inline-block;
      padding: 2px 8px;
      border-radius: 999px;
      font-size: 0.72rem;
      font-weight: 700;
      letter-spacing: 0.04em;
      margin-right: 8px;
      vertical-align: middle;
    }}
    .badge-open {{ background: #d8f3dc; color: #1b4332; }}
    .badge-restricted {{ background: #fff3cd; color: #7a4f01; }}
    .badge-closed {{ background: #fde2e2; color: #9b1c1c; }}
    .badge-unknown {{ background: #e5e7eb; color: #374151; }}
    footer {{ text-align: center; color: var(--muted); font-size: 0.82rem; margin-top: 16px; }}
  </style>
</head>
<body>
  <div class="container">
    <header>
      <div>
        <h1>Local Course Status Monitor</h1>
        <p>Berkhamsted Golf Club — Golf Operations Briefing</p>
      </div>
      <div class="run-meta">
        <strong>Last Run:</strong> {html.escape(run_timestamp)}
      </div>
    </header>
    <div class="table-card">
      <table>
        <thead>
          <tr>
            <th>Course Name</th>
            <th>Last Updated</th>
            <th>Course Status</th>
          </tr>
        </thead>
        <tbody>
          {rows_html}
        </tbody>
      </table>
    </div>
    <footer>
      Monitoring {len(results)} local club(s). Click any club name to verify directly on their website.
    </footer>
  </div>
</body>
</html>
"""
    with open(HTML_FILE, "w", encoding="utf-8") as f:
        f.write(page_html)


def main() -> None:
    run_timestamp = datetime.now().strftime("%A %d %B %Y, %H:%M")
    print(f"[{run_timestamp}] Reading local_clubs.csv...")
    clubs = load_clubs_from_csv()
    print(f"Found {len(clubs)} clubs. Checking websites...")

    results = []
    for club in clubs:
        print(f" -> Checking {club['name']}...")
        results.append(fetch_course_status(club))

    write_outputs(results, run_timestamp)
    print(f"\nDone! Outputs written to:\n  - {CSV_FILE}\n  - {JSON_FILE}\n  - {HTML_FILE}")

    # Append lightweight history log (no full status text)
    history_path = Path("output/status_history.csv")
    history_path.parent.mkdir(parents=True, exist_ok=True)
    now = datetime.now()
    date_str = now.strftime("%Y-%m-%d")
    time_str = now.strftime("%H:%M")
    write_header = not history_path.exists() or history_path.stat().st_size == 0
    with history_path.open("a", encoding="utf-8", newline="") as hf:
        import csv as _csv
        writer = _csv.writer(hf)
        if write_header:
            writer.writerow(["date", "time", "course_name", "badge"])
        for row in results:
            writer.writerow([date_str, time_str, row.get("course_name", ""), row.get("badge", "unknown")])



if __name__ == "__main__":
    main()
