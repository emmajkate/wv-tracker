"""
WV Election Tracker - Clarity Scraper
Pulls live results from West Virginia Secretary of State (Clarity Elections)
and pushes them to Firebase Realtime Database for the dashboard to consume.

Run it: python scraper.py
Run it on a schedule: deploy to Render/Railway/GitHub Actions, run every 3-5 min.
"""

import os
import time
import json
import re
import sys
import urllib.request
import urllib.error
import urllib.parse
from datetime import datetime, timezone

# Force unbuffered stdout so Render shows logs in real time
try:
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
except Exception:
    pass

# ============================================================
# CONFIG  --  set these via env vars OR edit directly here
# ============================================================
STATE = "WV"
CLARITY_BASE = f"https://results.enr.clarityelections.com/{STATE}"

# Election Identifier (EID) — found at /elections.json after polls close.
# Leave blank to auto-discover.
EID_OVERRIDE = os.environ.get("CLARITY_EID", "").strip()

# Firebase Realtime Database URL — looks like:
#   https://YOUR-PROJECT.firebaseio.com
# OR
#   https://wv-tracker-default-rtdb.firebaseio.com
FIREBASE_URL = os.environ.get(
    "FIREBASE_URL",
    "https://wv-tracker-default-rtdb.firebaseio.com"
).rstrip("/")

# Optional database secret if you've locked the DB with auth rules.
FIREBASE_SECRET = os.environ.get("FIREBASE_SECRET", "").strip()

# How often to poll (only matters in --loop mode). Default 3 min.
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "180"))

# ============================================================
# TARGET RACES  --  pulled from the client's spreadsheet
# Match candidate full names exactly as they appear on the ballot.
# If a name shows up wrong in results, the SOS uses a different form
# (e.g. "Charles 'Dutch' Staggs") — update the matchers below.
# ============================================================
TARGET_RACES = [
    # (id, chamber, district_label, support_candidate, oppose_candidate_or_None)
    ("hd6",   "House",  "HD 6",  "Don DeWitt",                "Jeff Stephens"),
    ("hd9",   "House",  "HD 9",  "Betsy Kelly",               None),
    ("hd11",  "House",  "HD 11", "Andrew Borkowski",          None),
    ("hd12",  "House",  "HD 12", "Charles Hartzog",           "Vernon Criss"),
    ("hd13",  "House",  "HD 13", "Melissa McCrady",           "Scot Heckert"),
    ("hd47",  "House",  "HD 47", "Mary Catherine Tuckwiller", None),
    ("hd48",  "House",  "HD 48", "Gregory Watt",              None),
    ("hd69",  "House",  "HD 69", "Danny Hamrick",             None),
    ("hd72",  "House",  "HD 72", "Megan Krajewski",           "Clay Riley"),
    ("hd74",  "House",  "HD 74", "Guy Ward",                  None),
    ("hd87",  "House",  "HD 87", "Charles Staggs",            "Gary Howell"),  # "Dutch" nickname may differ
    ("sd1",   "Senate", "SD 1",  "Laura Chapman",             "Joe Eddy"),
    ("sd8",   "Senate", "SD 8",  "Kevan Bartlett",            None),
    ("sd10",  "Senate", "SD 10", "Jonathan Comer",            "Vince Deeds"),
    ("sd15",  "Senate", "SD 15", "Darren Thorne",             None),
    ("sd17a", "Senate", "SD 17", "Chris Pritt",               "Tom Takubo"),
    ("sd17b", "Senate", "SD 17", "Anne Charnock",             "Michael Jarrouj"),
]


# ============================================================
# HTTP helpers
# ============================================================
def http_get(url, timeout=30, retries=3):
    """Fetch with browser-like headers. Retries on 429/503 with backoff."""
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept": "application/json, text/html, */*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "identity",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
        "Referer": "https://results.enr.clarityelections.com/",
        "Origin": "https://results.enr.clarityelections.com",
    }
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            last_err = exc
            if exc.code == 429 or exc.code == 503:
                wait = (attempt + 1) * 30
                print(f"[http] {exc.code} on attempt {attempt+1}, waiting {wait}s...", file=sys.stderr)
                time.sleep(wait)
                continue
            raise
        except Exception as exc:
            last_err = exc
            time.sleep(5)
            continue
    raise last_err if last_err else RuntimeError(f"Failed after {retries} retries")


def http_put_json(url, payload, timeout=20):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="PUT", headers={
        "Content-Type": "application/json",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


# ============================================================
# Clarity discovery
# ============================================================
def discover_eid():
    """Find the current 2026 primary election EID by checking elections.json."""
    if EID_OVERRIDE:
        print(f"[discover] Using override EID: {EID_OVERRIDE}")
        return EID_OVERRIDE
    try:
        raw = http_get(f"{CLARITY_BASE}/elections.json")
        data = json.loads(raw)
        # Manifest format varies — usually a list of {EID, ElectionDate, ElectionName}
        elections = data.get("Election", data) if isinstance(data, dict) else data
        # Find the newest by date that mentions "Primary" and 2026
        best = None
        for e in elections if isinstance(elections, list) else []:
            name = (e.get("ElectionName") or e.get("EName") or "").lower()
            date = (e.get("ElectionDate") or e.get("EDate") or "")
            if "2026" in date and "primary" in name:
                eid = str(e.get("EID") or e.get("eid") or "")
                if eid:
                    best = eid
                    break
        if best:
            print(f"[discover] Found 2026 primary EID: {best}")
            return best
    except Exception as exc:
        print(f"[discover] elections.json fetch failed: {exc}", file=sys.stderr)
    print("[discover] Could not auto-find EID. Set CLARITY_EID env var.", file=sys.stderr)
    return None


def get_current_version(eid):
    """Clarity uses a version directory that bumps every time data updates."""
    # Method 1: current_ver.txt (fastest)
    try:
        raw = http_get(f"{CLARITY_BASE}/{eid}/current_ver.txt").strip()
        if raw.isdigit():
            return raw
    except Exception:
        pass
    # Method 2: current_ver.json
    try:
        raw = http_get(f"{CLARITY_BASE}/{eid}/current_ver.json")
        m = re.search(r'"current_ver"\s*:\s*"?(\d+)"?', raw)
        if m:
            return m.group(1)
    except Exception:
        pass
    return None


def fetch_summary(eid, ver):
    """Pull the contest-level results JSON."""
    # Try a few candidate paths — Clarity skins vary slightly.
    candidates = [
        f"{CLARITY_BASE}/{eid}/{ver}/json/en/summary.json",
        f"{CLARITY_BASE}/{eid}/{ver}/json/summary.json",
        f"{CLARITY_BASE}/{eid}/{ver}/en/summary.json",
    ]
    last_err = None
    for url in candidates:
        try:
            raw = http_get(url)
            return json.loads(raw), url
        except Exception as exc:
            last_err = exc
            continue
    raise RuntimeError(f"Could not fetch summary.json. Last error: {last_err}")


# ============================================================
# Race matching
# ============================================================
def norm(s):
    """Loose normalization for matching candidate names."""
    if not s:
        return ""
    s = s.lower()
    s = re.sub(r'["\'""''`]', "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def name_match(target, candidate):
    """Match by last name + first initial. Robust to nicknames, middle names, and
    candidates who appear under a middle name (e.g. slate has 'Kevan Bartlett',
    Clarity has 'T. KEVAN BARTLETT'). Allows match if target's first initial appears
    as ANY initial in the candidate name."""
    t = norm(target).split()
    c = norm(candidate).split()
    if not t or not c:
        return False
    if t[-1] != c[-1]:
        return False
    # Same last name. Now check first initial against all initials in candidate name.
    target_initial = t[0][:1]
    # Strip trailing dots/punctuation on each candidate token
    candidate_initials = [tok.rstrip(".").rstrip(",")[:1] for tok in c[:-1]]
    return target_initial in candidate_initials


def contest_matches_district(contest_name, chamber, district_label, race_id=""):
    """Match Clarity contest names. Real format:
       'HOUSE OF DELEGATES, 6th District - REP'
       'STATE SENATOR, 1st Senatorial District - REP'
       'STATE SENATOR, 17th Senatorial District - REP - UNEXPIRED TERM'
    """
    name = norm(contest_name)
    num = re.search(r"\d+", district_label)
    if not num:
        return False
    num = num.group(0)
    chamber_l = chamber.lower()
    if chamber_l == "house":
        if "house of delegates" not in name and "delegate" not in name:
            return False
    elif chamber_l == "senate":
        # Clarity uses "STATE SENATOR" (singular)
        if "senator" not in name and "senate" not in name:
            return False
    # District number must appear, in either order
    # Forms seen: "district 6" | "6th district" | "6th senatorial district"
    pattern = (
        rf"\bdistrict\s+0*{num}\b"
        rf"|\b0*{num}(?:st|nd|rd|th)\s+(?:senatorial\s+|congressional\s+)?district\b"
    )
    if not re.search(pattern, name):
        return False
    # Handle SD17a (full term) vs SD17b (unexpired term):
    # We tag the race_id with "a" suffix for full-term, "b" for unexpired
    rid = race_id.lower()
    if rid.endswith("a"):
        # Full term only — exclude unexpired
        if "unexpired" in name:
            return False
    elif rid.endswith("b"):
        # Unexpired only
        if "unexpired" not in name:
            return False
    return True


# ============================================================
# Extract races from Clarity summary
# ============================================================
def parse_summary(summary):
    """
    Clarity WV summary.json is a top-level JSON ARRAY of contest objects:
      [
        {
          "C": "HOUSE OF DELEGATES, 6th District - REP",
          "CH": ["DON DeWITT", "JEFF STEPHENS"],
          "V":  [0, 0],
          "PCT":[0, 0],
          "P":  ["REP","REP"],
          "T": 0,        # total votes
          "TP": 1,       # total precincts
          "PR": 0,       # precincts reporting
          ...
        }, ...
      ]
    """
    contests = None
    # Top-level can be a list (most common in WV) or a dict wrapping a list
    if isinstance(summary, list):
        contests = summary
    elif isinstance(summary, dict):
        for k in ("Contests", "contests", "C"):
            if k in summary and isinstance(summary[k], list):
                contests = summary[k]
                break
        if not contests:
            for v in summary.values():
                if isinstance(v, list) and v and isinstance(v[0], dict):
                    contests = v
                    break

    out = []
    for c in (contests or []):
        if not isinstance(c, dict):
            continue
        name = c.get("C") or c.get("cn") or c.get("ContestName") or c.get("name") or ""
        # Only Republican contests — that's the slate
        cat = (c.get("CAT") or "").lower()
        if "republican" not in cat and "- rep" not in name.lower():
            continue
        choices_raw = c.get("CH") or c.get("Choices") or c.get("choices") or []
        votes_raw = c.get("V") or c.get("Votes") or []
        pct_raw = c.get("PCT") or c.get("Percent") or []

        # Compute reporting %: PR (precincts reporting) / TP (total precincts) * 100
        tp = c.get("TP") or 0
        pr = c.get("PR") or 0
        reporting = None
        if tp:
            try:
                reporting = round(100.0 * float(pr) / float(tp), 1)
            except Exception:
                reporting = None

        parsed_choices = []
        # Detect parallel-array format (CH is list of strings)
        if choices_raw and isinstance(choices_raw[0], str):
            for i, cname in enumerate(choices_raw):
                v = 0
                if i < len(votes_raw):
                    try: v = int(votes_raw[i])
                    except Exception: v = 0
                p = None
                if i < len(pct_raw):
                    try: p = float(pct_raw[i])
                    except Exception: p = None
                parsed_choices.append({"name": cname, "votes": v, "pct": p})
        else:
            # Object-per-choice fallback
            for ch in choices_raw:
                if not isinstance(ch, dict): continue
                cname = (ch.get("BN") or ch.get("CN") or ch.get("BallotName")
                         or ch.get("name") or ch.get("Choice") or "")
                v = ch.get("V") or ch.get("VT") or ch.get("Votes") or ch.get("votes") or 0
                p = ch.get("P") or ch.get("PE") or ch.get("Percent") or None
                try: v = int(v)
                except Exception: v = 0
                parsed_choices.append({"name": cname, "votes": v, "pct": p})
        out.append({"contest": name, "choices": parsed_choices, "reporting": reporting,
                    "total_votes": c.get("T", 0)})
    return out


# ============================================================
# Build dashboard payload
# ============================================================
def build_payload(parsed_contests, eid, ver):
    races_out = {}
    for race_id, chamber, district_label, support_name, oppose_name in TARGET_RACES:
        contest = next(
            (c for c in parsed_contests
             if contest_matches_district(c["contest"], chamber, district_label, race_id)),
            None
        )

        support_votes = None
        oppose_votes = None
        total_votes = None
        reporting = None
        all_choices = []

        if contest:
            reporting = contest.get("reporting")
            for ch in contest["choices"]:
                all_choices.append({"name": ch["name"], "votes": ch["votes"]})
                if name_match(support_name, ch["name"]):
                    support_votes = ch["votes"]
                if oppose_name and name_match(oppose_name, ch["name"]):
                    oppose_votes = ch["votes"]
            total_votes = sum(ch["votes"] for ch in contest["choices"])

        races_out[race_id] = {
            "chamber": chamber,
            "district": district_label,
            "support_name": support_name,
            "oppose_name": oppose_name,
            "support_votes": support_votes,
            "oppose_votes": oppose_votes,
            "total_votes": total_votes,
            "reporting": reporting,
            "all_choices": all_choices,
            "contest_matched": contest["contest"] if contest else None,
        }

    return {
        "races": races_out,
        "meta": {
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "eid": eid,
            "version": ver,
            "source": f"{CLARITY_BASE}/{eid}/{ver}/",
        },
    }


# ============================================================
# Firebase push
# ============================================================
def push_to_firebase(payload):
    if not FIREBASE_URL or "YOUR-PROJECT" in FIREBASE_URL:
        print("[firebase] FIREBASE_URL not configured — skipping push", file=sys.stderr)
        print(json.dumps(payload, indent=2)[:2000])
        return False
    url = f"{FIREBASE_URL}/live.json"
    if FIREBASE_SECRET:
        url += f"?auth={urllib.parse.quote(FIREBASE_SECRET)}"
    try:
        http_put_json(url, payload)
        print(f"[firebase] pushed {len(payload['races'])} races OK")
        return True
    except Exception as exc:
        print(f"[firebase] push failed: {exc}", file=sys.stderr)
        return False


# ============================================================
# Main run
# ============================================================
def run_once():
    print(f"\n=== run @ {datetime.now().isoformat(timespec='seconds')} ===")
    eid = discover_eid()
    if not eid:
        # No EID yet — push an empty heartbeat so the dashboard knows we're alive
        push_to_firebase({
            "races": {},
            "meta": {
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "eid": None,
                "version": None,
                "status": "Awaiting results. Polls close 7:30 PM ET."
            }
        })
        return

    ver = get_current_version(eid) or "1"
    print(f"[fetch] EID={eid} ver={ver}")
    try:
        summary, url = fetch_summary(eid, ver)
        print(f"[fetch] OK from {url}")
    except Exception as exc:
        print(f"[fetch] FAILED: {exc}", file=sys.stderr)
        return

    parsed = parse_summary(summary)
    print(f"[parse] {len(parsed)} contests")

    payload = build_payload(parsed, eid, ver)
    matched = sum(1 for r in payload["races"].values() if r["contest_matched"])
    print(f"[match] matched {matched}/{len(TARGET_RACES)} target races")
    if matched < len(TARGET_RACES):
        for rid, r in payload["races"].items():
            if not r["contest_matched"]:
                print(f"  - {rid} ({r['district']}) not matched")

    push_to_firebase(payload)


def run_loop():
    while True:
        try:
            run_once()
        except Exception as exc:
            print(f"[loop] error: {exc}", file=sys.stderr)
        print(f"[loop] sleeping {POLL_SECONDS}s")
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--loop":
        run_loop()
    else:
        run_once()
