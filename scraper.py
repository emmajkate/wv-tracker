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
def http_get(url, timeout=20):
    req = urllib.request.Request(url, headers={
        "User-Agent": "WVTracker/1.0 (election-night dashboard)",
        "Accept": "application/json, text/plain, */*",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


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
    """Match by last name + first initial. Robust to nicknames, middle names."""
    t = norm(target).split()
    c = norm(candidate).split()
    if not t or not c:
        return False
    if t[-1] != c[-1]:
        return False
    # Same last name. Now check first initial.
    return t[0][:1] == c[0][:1]


def contest_matches_district(contest_name, chamber, district_label):
    """Match e.g. 'HOUSE OF DELEGATES District 12' to chamber=House district=HD 12."""
    name = norm(contest_name)
    num = re.search(r"\d+", district_label)
    if not num:
        return False
    num = num.group(0)
    chamber_l = chamber.lower()
    if chamber_l == "house" and ("house of delegates" not in name and "delegate" not in name):
        return False
    if chamber_l == "senate" and "senate" not in name:
        return False
    # District number must appear as a token
    if not re.search(rf"\bdistrict\s+0*{num}\b|\b0*{num}(?:st|nd|rd|th)?\b", name):
        return False
    return True


# ============================================================
# Extract races from Clarity summary
# ============================================================
def parse_summary(summary):
    """
    Clarity summary.json typically has a 'Contests' list, each with:
      - C / cn (contest name)
      - CH (choices list) each with:
        - BN (ballot name / candidate)
        - VT (vote total)
        - PE (percent)
      - PRP (precincts reporting percent) or RR (reporting)
    Format varies per skin, so we try multiple keys.
    """
    contests = None
    if isinstance(summary, dict):
        for k in ("Contests", "contests", "C"):
            if k in summary and isinstance(summary[k], list):
                contests = summary[k]
                break

    if not contests:
        # Last resort: brute force find any list of dicts with names + choices
        for v in (summary.values() if isinstance(summary, dict) else []):
            if isinstance(v, list) and v and isinstance(v[0], dict):
                contests = v
                break

    out = []
    for c in (contests or []):
        name = c.get("C") or c.get("cn") or c.get("ContestName") or c.get("name") or ""
        choices = c.get("CH") or c.get("Choices") or c.get("choices") or []
        reporting = (c.get("PR") or c.get("PrecinctsReportingPercent")
                     or c.get("ReportingPercent") or c.get("RP") or None)
        parsed_choices = []
        for ch in choices:
            cname = (ch.get("BN") or ch.get("CN") or ch.get("BallotName")
                     or ch.get("name") or ch.get("Choice") or "")
            votes = ch.get("V") or ch.get("VT") or ch.get("Votes") or ch.get("votes") or 0
            pct = ch.get("P") or ch.get("PE") or ch.get("Percent") or None
            try:
                votes = int(votes)
            except Exception:
                votes = 0
            parsed_choices.append({"name": cname, "votes": votes, "pct": pct})
        out.append({"contest": name, "choices": parsed_choices, "reporting": reporting})
    return out


# ============================================================
# Build dashboard payload
# ============================================================
def build_payload(parsed_contests, eid, ver):
    races_out = {}
    for race_id, chamber, district_label, support_name, oppose_name in TARGET_RACES:
        contest = next(
            (c for c in parsed_contests
             if contest_matches_district(c["contest"], chamber, district_label)),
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
