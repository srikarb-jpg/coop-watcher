"""Co-op watcher (cloud edition). Runs hourly on GitHub Actions, so it works
even when your computer is off.

Every run it:
  1. Collects Fall 2027 software, data and ML co-ops and internships from several public sources.
  2. Sends an ntfy push to your phone for each listing it hasn't seen before.
  3. Rebuilds the dashboard data in docs/ (served by GitHub Pages).

Sources:
  - SimplifyJobs off-season list (GitHub)
  - vanshb03 Summer2027-Internships, Fall listings (GitHub)
  - Jobright / Intern-list daily lists: Software Engineering + Data Analysis (GitHub)
  - SpeedyApply 2027 SWE list (GitHub)
  - Company and startup career pages on Greenhouse, Lever and Ashby (public APIs)

Environment:
  NTFY_TOPIC   your ntfy topic (stored as a GitHub Actions secret)

Usage:
  python watcher.py            # normal check
  python watcher.py --test     # send a test push
  python watcher.py --dry-run  # check and rebuild data, send nothing
"""
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG = json.loads((HERE / "config.json").read_text(encoding="utf-8"))
STATE_DIR = HERE / "state"
DOCS = HERE / "docs"
STATE_FILE = STATE_DIR / "seen.json"
LOG_FILE = STATE_DIR / "log.txt"
DATA_FILE = DOCS / "data.json"      # listings (rewritten only when they change)
STATUS_FILE = DOCS / "status.json"  # last-check time, errors, recent log (every run)

UA = {"User-Agent": "coop-watch/2.0"}
TOPIC = os.environ.get("NTFY_TOPIC", "").strip()

TERMS = set(CONFIG["terms"])
CATEGORIES = set(CONFIG["simplify_categories"])
ROLE_RE = re.compile(CONFIG["role_keywords"], re.I)
EXCLUDE_RE = re.compile(CONFIG["exclude_keywords"], re.I)
COOP_RE = re.compile(r"\bco-?op\b|\bintern(s|ship|ships)?\b", re.I)
WRONG_TERM_RE = re.compile(r"\b(summer|spring|winter)\b", re.I)
TITLE_TERM_RE = re.compile(r"\b(fall|autumn)\b[^0-9]{0,15}(?:20)?'?27\b", re.I)
VANSH_FALL_SINCE = 1790812800  # 2026-10-01: vansh's Fall tag has no year; earlier = Fall 2026
GRAD_YEAR_RE = re.compile(r"grad(uation)?\s*(year|date)", re.I)
REMOTE_RE = re.compile(r"\bremote\b", re.I)

ERRORS = []
FAILED = set()
HISTORY = []  # closed/older listings from the big lists, used to recognize reposts


def log(msg):
    line = time.strftime("%Y-%m-%d %H:%M:%S UTC ", time.gmtime()) + msg
    print(line)
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def fail(source, e):
    FAILED.add(source)
    ERRORS.append(f"{source}: {e}")
    log(f"{source} failed: {e}")


def fetch(url):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read().decode("utf-8")


def get_json(url):
    return json.loads(fetch(url))


def norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


NAMES = CONFIG.get("names", {})
STARTUP_NAMES = {norm(NAMES.get(s, s)) for g in CONFIG.get("startups", {}).values() for s in g}
STARTUP_NAMES |= {norm(n) for n in CONFIG.get("extra_startup_names", [])}
YC_NAMES = {norm(n) for n in CONFIG.get("yc", [])}


def title_term(title):
    if GRAD_YEAR_RE.search(title):
        return "Check posting"
    found = sorted({"Fall 2027" for m in TITLE_TERM_RE.finditer(title)})
    return ", ".join(found) or "Check posting"


def role_ok(title):
    return bool(ROLE_RE.search(title)) and not EXCLUDE_RE.search(title)


def board_match(title):
    """Career pages don't tag terms: any software co-op/intern not marked summer/fall."""
    return bool(COOP_RE.search(title)) and role_ok(title) and not WRONG_TERM_RE.search(title)


def list_match(title):
    """General lists mix every season: require Fall 2027 (or a co-op with no
    other season named) in the title."""
    if not (COOP_RE.search(title) and role_ok(title)) or GRAD_YEAR_RE.search(title):
        return False
    if TITLE_TERM_RE.search(title):
        return True
    return bool(re.search(r"\bco-?op\b", title, re.I)) and not WRONG_TERM_RE.search(title)


def job(source_key, jid, source, company, title, term, location, url, posted=None, remote=None):
    company = html.unescape(company or "").strip()
    title = html.unescape(title or "").strip()
    location = html.unescape(location or "").strip()
    return {
        "id": f"{source_key}:{jid}", "source": source, "company": company, "title": title,
        "term": term, "location": location, "url": url, "posted": posted,
        "remote": bool(remote) if remote is not None else bool(REMOTE_RE.search(location)),
        "startup": norm(company) in STARTUP_NAMES or source == "Startup",
        "yc": norm(company) in YC_NAMES,
    }


# ---------------------------------------------------------------- sources

def from_simplify():
    url = ("https://raw.githubusercontent.com/SimplifyJobs/Summer2027-Internships/"
           "dev/.github/scripts/listings.json")
    out = []
    for x in get_json(url):
        terms = TERMS.intersection(x.get("terms", []))
        if not x.get("active") or not x.get("is_visible", True):
            if terms:  # closed Fall 2027 listing
                HISTORY.append({"company": x["company_name"], "title": x["title"]})
            continue
        if not terms or x.get("category") not in CATEGORIES or not ROLE_RE.search(x["title"]):
            continue
        out.append(job("simplify", x["id"], "Simplify", x["company_name"], x["title"],
                       ", ".join(sorted(terms)), ", ".join(x.get("locations", [])[:2]),
                       x["url"], x.get("date_posted")))
    return out


def from_vansh():
    url = ("https://raw.githubusercontent.com/vanshb03/Summer2027-Internships/"
           "dev/.github/scripts/listings.json")
    out = []
    for x in get_json(url):
        season = x.get("season")
        is_2027 = season == "Fall" and ("2027" in x["title"] or "2026" not in x["title"]
                                        and (x.get("date_posted") or 0) >= VANSH_FALL_SINCE)
        if not x.get("active") or not x.get("is_visible", True):
            if is_2027:  # closed Fall 2027 listing
                HISTORY.append({"company": x["company_name"], "title": x["title"]})
            continue
        if not is_2027 or not role_ok(x["title"]):
            continue
        out.append(job("vansh", x["id"], "Vansh list", x["company_name"], x["title"],
                       "Fall 2027", ", ".join(x.get("locations", [])[:2]),
                       x["url"], x.get("date_posted")))
    return out


MD_LINK = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")


def strip_md(s):
    s = MD_LINK.sub(lambda m: m.group(1), s)
    return re.sub(r"[*_`]", "", s).strip()


def from_jobright():
    """Jobright publishes the Intern-list daily listings (last 7 days) on GitHub."""
    out = []
    for repo in CONFIG.get("jobright_repos", []):
        text = fetch(f"https://raw.githubusercontent.com/jobright-ai/{repo}/master/README.md")
        last_company = ""
        for line in text.splitlines():
            if not line.startswith("|") or line.startswith("| -") or "Job Title" in line:
                continue
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if len(cells) < 5:
                continue
            company = strip_md(cells[0])
            if company in ("↳", ""):
                company = last_company
            last_company = company
            links = MD_LINK.findall(cells[1])
            title = strip_md(cells[1])
            if not links or not list_match(title):
                continue
            link = links[0][1].split("?")[0]
            jid = link.rstrip("/").rsplit("/", 1)[-1]
            out.append(job("jobright", jid, "Intern-list", company, title, title_term(title),
                           cells[2], link, month_day_to_epoch(cells[4]),
                           "remote" in cells[3].lower()))
    return out


HREF = re.compile(r'href="([^"]+)"')
TAGS = re.compile(r"<[^>]+>")


def from_speedyapply():
    text = fetch("https://raw.githubusercontent.com/speedyapply/2027-SWE-College-Jobs/main/README.md")
    out = []
    for line in text.splitlines():
        if not line.startswith("|") or "<strong>" not in line:
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 5:
            continue
        company = TAGS.sub("", cells[0]).strip()
        title = TAGS.sub("", cells[1]).strip()
        if not list_match(title):
            continue
        hrefs = [h for c in cells[3:] for h in HREF.findall(c) if "imgur" not in h]
        if not hrefs:
            continue
        url = hrefs[0]
        jid = hashlib.sha1(url.encode()).hexdigest()[:16]
        age = re.match(r"(\d+)\s*([hdwm])", TAGS.sub("", cells[-1]).strip())
        posted = None
        if age:
            unit = {"h": 3600, "d": 86400, "w": 7 * 86400, "m": 30 * 86400}[age.group(2)]
            posted = int(time.time()) - int(age.group(1)) * unit
        out.append(job("speedy", jid, "SpeedyApply", company, title, title_term(title),
                       TAGS.sub("", cells[2]).strip(), url, posted))
    return out


def month_day_to_epoch(s):
    """'Dec 21' -> epoch for that date (this year, or last year if that's in the future)."""
    try:
        t = time.strptime(f"{s.strip()} {time.gmtime().tm_year}", "%b %d %Y")
        epoch = int(time.mktime(t))
        return epoch - 365 * 86400 if epoch > time.time() + 86400 else epoch
    except Exception:
        return None


def iso_to_epoch(s):
    try:
        return int(time.mktime(time.strptime(s[:19], "%Y-%m-%dT%H:%M:%S")))
    except Exception:
        return None


def from_board(platform, slug, startup):
    name = NAMES.get(slug, slug)
    source = "Startup" if startup else "Company page"
    key = f"{platform}:{slug}"
    out = []

    def add(jid, title, loc, url, posted):
        if board_match(title):
            out.append(job(key, jid, source, name, title, title_term(title), loc, url, posted))

    if platform == "gh":
        for j in get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")["jobs"]:
            # updated_at changes on edits, so only first_published counts as a post date
            add(j["id"], j["title"], (j.get("location") or {}).get("name"), j["absolute_url"],
                iso_to_epoch(j.get("first_published") or ""))
    elif platform == "lever":
        for j in get_json(f"https://api.lever.co/v0/postings/{slug}?mode=json"):
            created = j.get("createdAt")
            add(j["id"], j["text"], j.get("categories", {}).get("location"), j["hostedUrl"],
                created // 1000 if created else None)
    elif platform == "ashby":
        for j in get_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")["jobs"]:
            remote = j.get("isRemote")
            loc = j.get("location") or ""
            if remote and "remote" not in loc.lower():
                loc = (loc + " (Remote)").strip()
            add(j["id"], j["title"], loc, j["jobUrl"], iso_to_epoch(j.get("publishedAt") or ""))
    return out


PLATFORMS = {"greenhouse": "gh", "lever": "lever", "ashby": "ashby"}
LIST_SOURCES = {"simplify": from_simplify, "vansh": from_vansh,
                "jobright": from_jobright, "speedy": from_speedyapply}


def configured_sources():
    keys = set(LIST_SOURCES)
    for group in ("companies", "startups"):
        for p, slugs in CONFIG.get(group, {}).items():
            keys |= {f"{PLATFORMS[p]}:{s}" for s in slugs}
    return keys


def collect():
    tasks = [(k, f, ()) for k, f in LIST_SOURCES.items()]
    tasks += [(f"{PLATFORMS[p]}:{slug}", from_board, (PLATFORMS[p], slug, group == "startups"))
              for group in ("companies", "startups")
              for p, slugs in CONFIG.get(group, {}).items() for slug in slugs]
    jobs = []
    with ThreadPoolExecutor(12) as ex:
        futures = [(k, ex.submit(f, *args)) for k, f, args in tasks]
        for k, fut in futures:
            try:
                jobs += fut.result()
            except Exception as e:
                fail(k, e)
    return jobs


# ---------------------------------------------------------------- state & output

def src_key(job_id):
    return job_id.rsplit(":", 1)[0]


SUFFIXES = re.compile(r"\b(inc|llc|ltd|corp|corporation|co|company|technologies|technology|"
                      r"systems|group|labs|holdings|the)\b", re.I)


def fingerprint(j):
    """Same job listed by several sources -> same fingerprint, so you get one push."""
    company = norm(SUFFIXES.sub(" ", j["company"]))[:14]
    title = re.sub(r"\(.*?\)|\b(spring|winter|summer|fall)\b|\b20\d\d\b|\b'?\d\d\b", " ",
                   j["title"], flags=re.I)
    return company + "|" + norm(title)[:40]


def push(title, body, url=None, tags="briefcase"):
    if not TOPIC:
        log("NTFY_TOPIC not set; skipping push")
        return
    headers = {"Title": title.encode("utf-8"), "Tags": tags, **UA}
    if url:
        headers["Click"] = url
    req = urllib.request.Request(f"https://ntfy.sh/{TOPIC}", data=body.encode("utf-8"),
                                 headers=headers)
    urllib.request.urlopen(req, timeout=30).read()


def load_json(path, default):
    try:
        return json.loads(path.read_text("utf-8"))
    except Exception:
        return default


def main():
    STATE_DIR.mkdir(exist_ok=True)
    DOCS.mkdir(exist_ok=True)
    dry = "--dry-run" in sys.argv
    if "--test" in sys.argv:
        push("Co-op watcher (cloud) is set up", "Checks now run hourly in the cloud, "
             "even when your computer is off.", tags="white_check_mark")
        log("test push sent")
        return

    jobs = collect()
    previous = load_json(DATA_FILE, {"jobs": []})["jobs"]
    if FAILED:  # keep last good listings for sources that failed this run
        jobs += [j for j in previous if src_key(j["id"]) in FAILED]
    jobs = list({j["id"]: j for j in jobs}.values())

    state = load_json(STATE_FILE, None)
    first_run = state is None or state.get("_terms") != sorted(TERMS)
    seen = dict(state or {})
    known = set(seen.pop("_sources", []))
    fps = set(seen.pop("_fps", []))
    seen.pop("_terms", None)
    now = int(time.time())

    unseen = [j for j in jobs if j["id"] not in seen]
    fps |= {fingerprint(j) for j in jobs if j["id"] in seen}
    alerts = []
    closed = {fingerprint(h) for h in HISTORY}
    max_age = CONFIG.get("max_alert_age_days", 3) * 86400
    skipped = {"repost": 0, "old": 0}
    for j in unseen:
        fp = fingerprint(j)
        quiet = first_run or src_key(j["id"]) not in known or fp in fps
        seen[j["id"]] = 0 if (first_run or src_key(j["id"]) not in known) else now
        if not quiet:
            if fp in closed:  # same company + role was listed before and closed: a repost
                skipped["repost"] += 1
                log(f"skip repost: {j['company']} | {j['title']}")
            elif j.get("posted") and now - j["posted"] > max_age:  # not a fresh release
                skipped["old"] += 1
                log(f"skip old posting: {j['company']} | {j['title']}")
            else:
                alerts.append(j)
        fps.add(fp)

    if first_run:
        log(f"watching {', '.join(sorted(TERMS))}: recorded {len(jobs)} current listings quietly, alerts start next check")
    newly_quiet = sorted({src_key(j["id"]) for j in unseen} - known) if not first_run else []
    if newly_quiet:
        log(f"new sources recorded quietly: {', '.join(newly_quiet)}")

    cap = CONFIG.get("max_pushes_per_run", 10)
    for j in alerts[:cap]:
        log(f"NEW: {j['company']} | {j['title']} | {j['url']}")
        if dry:
            continue
        kind = "startup co-op" if j["startup"] else "co-op"
        extra = " · Remote" if j["remote"] else ""
        try:
            push(f"New {kind}: {j['company']}", f"{j['title']}\n{j['term']} · {j['location']}{extra}",
                 j["url"], tags="rocket" if j["startup"] else "briefcase")
        except Exception as e:
            fail("ntfy", e)
    if len(alerts) > cap:
        log(f"{len(alerts) - cap} more new listings not pushed individually")
        if not dry:
            try:
                push(f"+{len(alerts) - cap} more new co-ops", "Open your Co-op Watcher dashboard.",
                     CONFIG.get("dashboard_url"))
            except Exception as e:
                fail("ntfy", e)
    log(f"checked {len(jobs)} listings, {len(alerts)} new"
        + (f" ({skipped['repost']} reposts, {skipped['old']} older postings skipped)"
           if any(skipped.values()) else ""))

    if dry:
        return
    seen["_sources"] = sorted(known | configured_sources())
    seen["_fps"] = sorted(fps)
    seen["_terms"] = sorted(TERMS)
    STATE_FILE.write_text(json.dumps(seen), "utf-8")

    # One dashboard row per job even when several sources list it.
    rank = {"Company page": 0, "Startup": 0, "Simplify": 1, "Vansh list": 2,
            "SpeedyApply": 3, "Intern-list": 4}
    groups = {}
    for j in jobs:
        groups.setdefault(fingerprint(j), []).append({**j, "first_seen": seen.get(j["id"], 0)})
    rows = []
    for g in groups.values():
        g.sort(key=lambda r: (r["term"] == "Check posting", rank.get(r["source"], 9)))
        best = dict(g[0])
        known_times = [r["first_seen"] for r in g if r["first_seen"]]
        best["first_seen"] = 0 if any(r["first_seen"] == 0 for r in g) else min(known_times or [0])
        best["remote"] = any(r["remote"] for r in g)
        best["startup"] = any(r["startup"] for r in g)
        best["yc"] = any(r["yc"] for r in g)
        best["also"] = sorted({r["source"] for r in g} - {best["source"]})
        rows.append(best)
    rows.sort(key=lambda r: r["id"])
    data = {"jobs": rows, "companies": CONFIG.get("companies", {}),
            "startup_boards": sum(len(v) for v in CONFIG.get("startups", {}).values()),
            "sources": ["Simplify", "Vansh list", "Intern-list (Jobright)", "SpeedyApply",
                        "Company & startup career pages"]}
    blob = json.dumps(data, ensure_ascii=False, sort_keys=True)
    if not DATA_FILE.exists() or DATA_FILE.read_text("utf-8") != blob:
        DATA_FILE.write_text(blob, "utf-8")

    lines = LOG_FILE.read_text("utf-8").splitlines()
    LOG_FILE.write_text("\n".join(lines[-400:]) + "\n", "utf-8")
    offline = FAILED >= configured_sources()
    status = {"checked_at": now, "log": lines[-15:],
              "errors": (["Every source failed on the last check, so these are the previous "
                          "listings. It'll retry next hour."] if offline else ERRORS[:20])}
    STATUS_FILE.write_text(json.dumps(status, ensure_ascii=False), "utf-8")


if __name__ == "__main__":
    main()
