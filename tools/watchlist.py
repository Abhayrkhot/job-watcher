#!/usr/bin/env python3
"""Check that the companies on the watchlist (bootstrap/watchlist.json: big tech, AI
labs, inference companies, startups) each have a job board in the registry, and look up the missing ones.

    python3 tools/watchlist.py                 # coverage by kind, and who is missing
    python3 tools/watchlist.py find            # look up boards for missing companies
    python3 tools/watchlist.py find --add      # ...and add the verified ones
    python3 tools/watchlist.py find Stripe Box # only these companies

A lookup tries the Jibe search API on careers.<domain>, then a Phenom careers site's
search (whose apply links name the ATS behind it), then the company's careers pages for
links or embeds of a board the watcher can read (Greenhouse, Ashby, Lever, Gem, Workday,
iCIMS, ...), then guesses the board name on Greenhouse, Ashby, Lever and Gem. A guessed
board counts only when the board's own name (or website) matches the company, so a
namesake is not added. Same honest User-Agent, timeouts and size caps as the watcher.
"""

from __future__ import annotations

import json
import re
import shutil
import sys
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import job_watcher as jw  # noqa: E402

WATCHLIST_PATH = jw.BASE_DIR / "bootstrap" / "watchlist.json"
CAREERS_PAGES = ("https://{d}/careers", "https://www.{d}/careers", "https://careers.{d}",
                 "https://jobs.{d}", "https://{d}/jobs", "https://www.{d}/")
EMBED_RES = [
    (re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/embed/job_board(?:/js)?\?for=([A-Za-z0-9_-]+)"), "greenhouse"),
    (re.compile(r"boards-api\.greenhouse\.io/v1/boards/([A-Za-z0-9_-]+)"), "greenhouse"),
    (re.compile(r"api\.ashbyhq\.com/posting-api/job-board/([A-Za-z0-9_.%-]+)"), "ashby"),
    (re.compile(r"jobs\.ashbyhq\.com/([A-Za-z0-9_.%-]+)/embed"), "ashby"),
    (re.compile(r"api\.lever\.co/v0/postings/([A-Za-z0-9_-]+)"), "lever"),
]
ASHBY_NAME_RE = re.compile(r'"organization":\{[^}]*?"name":"([^"]+)"')
ASHBY_SITE_RE = re.compile(r'"publicWebsite":"([^"]*)"')
TITLE_RE = re.compile(r"<title>([^<]+)</title>", re.I)


def load_watchlist() -> list[dict]:
    return json.loads(WATCHLIST_PATH.read_text())


def label(entry: dict) -> str:
    return re.sub(r"[^a-z0-9]", "", entry["domain"].split(".")[0].lower())


def board_index(boards: list[dict]) -> tuple[dict, dict]:
    by_company: dict[str, list[dict]] = {}
    by_slug: dict[str, list[dict]] = {}
    for board in boards:
        by_company.setdefault(jw.company_key(jw.board_company(board)), []).append(board)
        slug = str(board["slug"]).lower()
        first = slug.split(".")[0] if board["provider"] == "workday" else slug.split("/")[0].split(".")[0]
        by_slug.setdefault(re.sub(r"[^a-z0-9]", "", first), []).append(board)
    return by_company, by_slug


def boards_for(entry: dict, index: tuple[dict, dict]) -> list[dict]:
    by_company, by_slug = index
    key = jw.company_key(entry["company"])
    hits = by_company.get(key, []) + by_slug.get(key, []) + by_slug.get(label(entry), [])
    return list({jw.registry_key(board): board for board in hits}.values())


def coverage(watchlist: list[dict], boards: list[dict]) -> tuple[list, list]:
    index = board_index(boards)
    covered, missing = [], []
    for entry in watchlist:
        if jw.normalize_company(entry["company"]) in jw.EXCLUDED_COMPANIES:
            continue
        (covered if boards_for(entry, index) else missing).append(entry)
    return covered, missing


# Words a board's name may add to the company's ("Hebbia AI", "Wiz, Inc.",
# "Bridgewater Associates"), unlike "LinkedIn Partner Sandbox" or "Neon Pagamentos".
NAME_FILLER = {
    "inc", "llc", "ltd", "corp", "co", "company", "the", "technologies", "technology", "labs", "lab",
    "ai", "hq", "group", "software", "interactive", "associates", "systems", "holdings", "team",
    "jobs", "job", "careers", "career", "at", "hiring", "openings", "current",
}


def name_matches(entry: dict, name: str) -> bool:
    """Whether a board's own name (and website, after "|") is this company's."""
    text = name.lower()
    if entry["domain"].lower() in text:
        return True
    head, _, site = text.partition("|")
    if site.strip():  # the board names its company's website: that decides it
        host = urllib.parse.urlsplit(site.strip() if "//" in site else "https://" + site.strip()).netloc
        host = re.sub(r"^(?:www|jobs|careers)\.", "", host.lower())
        # The whole domain: nomic.bio is not nomic.ai, arcade.software is not arcade.dev.
        return host == entry["domain"].lower() or host.endswith("." + entry["domain"].lower())
    words = [word for word in re.findall(r"[a-z0-9]+", head) if word not in NAME_FILLER]
    wanted = [word for word in re.findall(r"[a-z0-9]+", entry["company"].lower()) if word not in NAME_FILLER]
    joined = "".join(words)
    return bool(words) and (words == wanted or joined in (jw.company_key(entry["company"]), label(entry)))


def board_name(board: dict) -> tuple[str, int] | None:
    """(the board's own name and website, its job count), or None if there is no board."""
    slug = jw.quoted_slug(board)
    try:
        if board["provider"] == "greenhouse":
            meta = jw.fetch_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}")
            jobs = jw.fetch_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs").get("jobs") or []
            return str(meta.get("name") or ""), len(jobs)
        if board["provider"] == "ashby":
            jobs = jw.fetch_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}").get("jobs") or []
            page = jw.fetch_html(f"https://jobs.ashbyhq.com/{slug}")
            name, site = ASHBY_NAME_RE.search(page), ASHBY_SITE_RE.search(page)
            return f'{name.group(1) if name else ""} | {site.group(1) if site else ""}', len(jobs)
        if board["provider"] == "lever":
            jobs = jw.fetch_json(f"https://api.lever.co/v0/postings/{slug}?mode=json") or []
            title = TITLE_RE.search(jw.fetch_html(f"https://jobs.lever.co/{slug}"))
            return (title.group(1).strip() if title else ""), len(jobs)
        if board["provider"] == "gem":
            jobs = jw.fetch_json(jw.GEM_JOBS_URL.format(slug=slug)) or []
            title = TITLE_RE.search(jw.fetch_html(f"https://jobs.gem.com/{slug}"))  # "Groq Careers"
            return (title.group(1).strip() if title else ""), len(jobs)
    except Exception:
        return None
    return None


def jibe_board(entry: dict) -> dict | None:
    for host in (f"careers.{entry['domain']}", f"jobs.{entry['domain']}"):
        try:
            payload = jw.fetch_json(f"https://{host}/api/jobs?page=1&limit=1&location=United%20States")
        except Exception:
            continue
        if isinstance(payload, dict) and payload.get("jobs"):
            return {"provider": "jibe", "slug": host}
    return None


PHENOM_SEARCH = {
    "lang": "en_us", "deviceType": "desktop", "country": "us", "pageName": "search-results",
    "ddoKey": "refineSearch", "sortBy": "Most recent", "subsearch": "", "from": 0, "jobs": True,
    "counts": False, "all_fields": [], "size": 50, "clearAll": False, "jdsource": "facets",
    "isSliderEnable": False, "pageId": "page20", "siteType": "external", "keywords": "",
    "global": True, "selected_fields": {}, "locationData": {},
}


def phenom_boards(entry: dict) -> list[dict]:
    """Boards behind a Phenom careers site (Yelp, Warner Bros. Discovery). Phenom's own
    search ignores its date sort, but each job's apply link names the ATS that holds
    it (iCIMS, Workday, ...), which the watcher reads with real posting dates. The
    site is the company's own, so the boards its jobs link to are the company's."""
    hosts = (f"careers.{entry['domain']}", f"jobs.{entry['domain']}", f"www.{label(entry)}.careers",
             f"{label(entry)}.careers")
    for host in hosts:
        try:
            payload = jw.fetch_json(f"https://{host}/widgets", json.dumps(PHENOM_SEARCH).encode())
        except Exception:
            continue
        jobs = (((payload or {}).get("refineSearch") or {}).get("data") or {}).get("jobs") or []
        found = {}
        for job in jobs:
            board = jw.board_from_url(str(job.get("applyUrl") or ""))
            if board and board["provider"] in jw.SUPPORTED_PROVIDERS:
                found.setdefault(jw.registry_key(board), board)
        if found:
            return list(found.values())
    return []


def names_company(entry: dict, board: dict) -> bool:
    """A board linked from a careers page whose own name we cannot read (Workday,
    iCIMS, ...) counts only if its slug names the company: a careers page can link a
    partner's or parent's board (World Labs' page links AMD's iCIMS portal)."""
    slug = re.sub(r"[^a-z0-9]", "", str(board["slug"]).lower())
    return jw.company_key(entry["company"]) in slug or label(entry) in slug


def icims_lists_jobs(board: dict) -> bool:
    """Portals behind a Jibe site (AMD, Arm, GitHub) list nothing on their own."""
    try:
        return bool(jw.icims_listing(jw.fetch_html(f'https://{board["slug"]}/jobs/search?ss=1&in_iframe=1&pr=0')))
    except Exception:
        return False


def find(entry: dict) -> dict:
    """Candidate boards for one company, each with how it was found and whether it is
    verified (found on the company's own pages, or named like the company)."""
    candidates = []
    if board := jibe_board(entry):
        candidates.append({"board": board, "name": "", "jobs": None, "how": "jibe api", "verified": True})
        return {**entry, "candidates": candidates}
    for board in phenom_boards(entry):
        if board["provider"] != "icims" or icims_lists_jobs(board):
            candidates.append({"board": board, "name": "", "jobs": None, "how": "phenom site", "verified": True})
    if candidates:
        return {**entry, "candidates": candidates}
    linked: dict[str, dict] = {}
    for template in CAREERS_PAGES:
        try:
            links = jw.page_links(template.format(d=entry["domain"]))
        except Exception:
            continue
        for board in jw.boards_in_links(links):
            linked.setdefault(jw.registry_key(board), board)
        if linked:
            break
    for board in linked.values():
        if board["provider"] in ("greenhouse", "ashby", "lever", "gem"):
            info = board_name(board)
            if info is None or not info[1] or jw.normalize_company(info[0].split("|")[0]) in jw.EXCLUDED_COMPANIES:
                continue  # gone, empty, or a sister company we never poll (x.com links SpaceX)
            candidates.append({"board": board, "name": info[0], "jobs": info[1], "how": "careers page",
                               "verified": name_matches(entry, info[0]) or names_company(entry, board)})
        elif names_company(entry, board) and (board["provider"] != "icims" or icims_lists_jobs(board)):
            candidates.append({"board": board, "name": "", "jobs": None, "how": "careers page", "verified": True})
    if not candidates:
        for slug in jw.slug_guesses(entry["company"], "https://" + entry["domain"]):
            for provider in ("greenhouse", "ashby", "lever", "gem"):
                board = {"provider": provider, "slug": slug}
                info = board_name(board)
                if info and info[1]:
                    candidates.append({"board": board, "name": info[0], "jobs": info[1], "how": "name guess",
                                       "verified": name_matches(entry, info[0])})
    return {**entry, "candidates": candidates}


def main() -> int:
    args = sys.argv[1:]
    watchlist = load_watchlist()
    boards = jw.load_boards()
    covered, missing = coverage(watchlist, boards)
    if not args:
        for kind in ("big-tech", "ai-lab", "inference", "small-lab", "startup"):
            total = sum(1 for entry in covered + missing if entry["kind"] == kind)
            have = sum(1 for entry in covered if entry["kind"] == kind)
            print(f"{kind:9} {have:4} of {total:4} have a board")
        print("missing:", ", ".join(entry["company"] for entry in missing) or "none")
        return 0
    if args[0] != "find":
        print(__doc__)
        return 2
    add = "--add" in args
    names = {jw.company_key(name) for name in args[1:] if not name.startswith("--")}
    todo = [entry for entry in (watchlist if names else missing)
            if not names or jw.company_key(entry["company"]) in names]
    with ThreadPoolExecutor(8) as executor:
        results = list(executor.map(find, todo))
    known = {jw.registry_key(board) for board in boards} | jw.load_board_denylist()
    unnamed = {jw.registry_key(board) for board in boards if not board.get("company")}
    additions, labels = [], {}
    for result in results:
        good = [c for c in result["candidates"] if c["verified"]]
        for candidate in result["candidates"]:
            mark = "+" if candidate["verified"] else "?"
            print(f'{mark} {result["company"]:28} {jw.registry_key(candidate["board"]):55} '
                  f'{candidate["jobs"]} jobs, {candidate["how"]}, {candidate["name"][:40]}')
        if not result["candidates"]:
            print(f'- {result["company"]:28} no readable board found')
        for candidate in good:
            key = jw.registry_key(candidate["board"])
            if key in unnamed:
                # Polled already, but under its slug ("Gleanwork"): alerts and coverage
                # should use the company's name.
                labels[key] = result["company"]
            elif key not in known:
                known.add(key)
                additions.append({**candidate["board"], "company": result["company"], "source": "watchlist"})
    print(f"{len(additions)} verified boards not yet in the registry; "
          f"{len(labels)} polled boards to name ({', '.join(sorted(labels.values()))})")
    if add and (additions or labels):
        path = jw.BOARDS_PATH if jw.BOARDS_PATH.exists() else jw.BOOTSTRAP_BOARDS_PATH
        current = json.loads(path.read_text())
        backup = path.with_name(f"{path.name}.bak-{time.strftime('%Y-%m-%d-%H%M%S')}-watchlist")
        shutil.copyfile(path, backup)
        for board in current:
            if not board.get("company") and jw.registry_key(board) in labels:
                board["company"] = labels[jw.registry_key(board)]
        # The watcher may have added some of these while the lookups ran.
        present = {jw.registry_key(board) for board in current}
        additions = [board for board in additions if jw.registry_key(board) not in present]
        jw.write_registry(current + additions, jw.BOARDS_PATH)
        print(f"added {len(additions)} boards and named {len(labels)} in {jw.BOARDS_PATH} (backup {backup.name})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
