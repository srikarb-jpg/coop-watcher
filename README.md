# Co-op Watcher

Watches for new Spring and Winter 2027 software, data and ML co-ops and off-season
internships, sends a phone notification for each new one, and keeps a searchable
dashboard. It runs every hour on GitHub Actions, so it works when my computer is off.

**Sources**
- SimplifyJobs off-season list
- vanshb03 Summer2027-Internships (Spring and Winter listings)
- Jobright / Intern-list daily lists (Software Engineering, Data Analysis)
- SpeedyApply 2027 SWE list
- About 75 company and startup career pages on Greenhouse, Lever and Ashby

**How it works**
- `watcher.py` collects listings, filters them to Spring/Winter 2027 software roles,
  and merges the same job when several sources list it.
- New listings are pushed to my phone through [ntfy](https://ntfy.sh). The topic is
  stored as the `NTFY_TOPIC` repository secret.
- `state/seen.json` remembers what has already been alerted. `docs/` is the dashboard,
  served by GitHub Pages.
- When a source is unreachable, its last good listings are kept, so the dashboard
  never goes blank.

**Change what it watches:** edit `config.json` (terms, role keywords, company and
startup boards). Newly added boards are recorded quietly on their first check, so
they don't flood the phone.

**Run it by hand:** Actions tab → *Co-op watch* → *Run workflow*.
