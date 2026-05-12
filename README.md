# WV Primary Tracker — Deploy Guide

This is a two-piece system that gives your clients a public URL where they can watch live primary results for your 16 target races.

```
┌──────────────┐    every 3 min    ┌──────────┐    every 30 sec    ┌──────────────┐
│   WV SOS     │ ─────────────────▶│  Firebase │ ─────────────────▶│  Client      │
│  Clarity API │                   │  (live DB)│                   │  dashboard   │
└──────────────┘    scraper.py     └──────────┘    dashboard.html  └──────────────┘
```

You'll need ~15-20 minutes and accounts on two free services:
- **Firebase** (Google) — for the live database
- **Render** OR **GitHub Actions** — to run the scraper every 3 minutes

## Step 1 — Create the Firebase database (~5 min)

1. Go to <https://console.firebase.google.com/> and click **Add project**.
2. Name it anything (e.g. `wv-tracker`). Skip Google Analytics. Create.
3. In the left sidebar, click **Build → Realtime Database**.
4. Click **Create Database**. Pick a region (us-central is fine). Start in **test mode** for tonight — this allows public reads/writes for 30 days. Good enough for one election night.
5. You'll see a URL at the top like `https://wv-tracker-default-rtdb.firebaseio.com`. **Copy this.** This is your `FIREBASE_URL`.

> Test-mode rules are public. If you'd like to lock writes down to just the scraper (so a stranger who finds the URL can't overwrite data), see **Locking down Firebase** at the bottom.

## Step 2 — Update both files with your Firebase URL

**`scraper.py`** — find this line near the top:
```python
FIREBASE_URL = os.environ.get(
    "FIREBASE_URL",
    "https://YOUR-PROJECT-default-rtdb.firebaseio.com"
).rstrip("/")
```
Replace `YOUR-PROJECT-default-rtdb` with your actual URL — OR set it as an env var on Render.

**`dashboard.html`** — find this line in the `<script>` block:
```js
const FIREBASE_URL = "https://YOUR-PROJECT-default-rtdb.firebaseio.com";
```
Replace with your URL. (This one *must* be edited directly since it runs in the browser.)

## Step 3 — Test the scraper locally first

```
python3 scraper.py
```

You should see output like:
```
=== run @ 2026-05-12T16:42 ===
[discover] Found 2026 primary EID: 12XXXX
[fetch] EID=12XXXX ver=1
[fetch] OK from https://results.enr.clarityelections.com/WV/12XXXX/1/json/en/summary.json
[parse] 184 contests
[match] matched 17/17 target races
[firebase] pushed 17 races OK
```

If `discover` can't find the EID (likely before polls close), it just heartbeats. That's fine.

If `match` says fewer than 17, scroll up — it'll tell you which races didn't match. Edit the candidate names in `TARGET_RACES` to match how the SOS spells them (e.g. nicknames, Jr., middle initials).

## Step 4 — Deploy the scraper to run every 3 minutes

### Option A — Render (easiest, recommended)

1. Push these files to a GitHub repo (or zip them; Render also takes direct upload via their CLI).
2. Go to <https://render.com/> and sign up (free).
3. New → **Background Worker**. Connect your repo.
4. Settings:
    - **Build Command:** `pip install -r requirements.txt` (file is provided — only stdlib, nothing to install actually, but Render requires the command)
    - **Start Command:** `python scraper.py --loop`
    - **Environment Variables:**
        - `FIREBASE_URL` = your Firebase URL
        - `POLL_SECONDS` = `180`  (3 min — faster wastes Firebase quota)
        - `CLARITY_EID` = leave empty unless auto-discovery fails
4. Deploy. Render's free tier handles this easily (~32MB RAM, near-zero CPU).

### Option B — GitHub Actions (also free, fully serverless)

Use the included `.github/workflows/scrape.yml`. After pushing to GitHub:
1. Repo → **Settings → Secrets and variables → Actions → New repository secret**
2. Add `FIREBASE_URL` with your URL
3. The workflow runs every 3 min. Polls close 7:30 PM ET — the workflow runs midnight UTC to 6 AM UTC on May 13 to cover the count.

> Heads-up: GitHub's cron isn't sub-minute precise — actual interval may drift to 5-10 min during high-load periods. Render is steadier.

## Step 5 — Host the dashboard publicly

The dashboard is a single static HTML file. Three free ways to put it online:

**Netlify Drop (30 seconds, no signup):**
1. Go to <https://app.netlify.com/drop>
2. Drag `dashboard.html` onto the page
3. You get a URL like `random-words-12345.netlify.app/dashboard.html`. Share that.

**Cloudflare Pages or Vercel:** push the folder, get a URL with a custom domain option.

**GitHub Pages:** put `dashboard.html` in a repo, enable Pages in settings, get `yourname.github.io/wv-tracker`.

## Tonight's checklist

- **Now:** Steps 1–5. Deploy scraper, deploy dashboard, send yourself the URL, confirm dashboard loads (it'll show "Awaiting results" until ~8 PM).
- **6:00 PM ET:** Send the dashboard URL to your clients with a one-liner: *"Results start flowing around 8. Page refreshes itself — no need to reload."*
- **7:30 PM ET:** Polls close. Scraper picks up the new EID automatically.
- **8:00–11:00 PM ET:** Watch the dashboard fill in. Each card will turn from grey "AWAITING" to green/red as numbers come in.
- **If something breaks:** Connection error in the bottom-right toast → check Render logs. Numbers look off → check that race's `contest_matched` in Firebase console to verify the SOS spelling matched.

## Locking down Firebase (optional, recommended for after tonight)

In Firebase Console → Realtime Database → Rules, replace with:

```json
{
  "rules": {
    "live": {
      ".read": true,
      ".write": "auth != null"
    }
  }
}
```

Then create a Firebase service account, download the JSON key, and have the scraper auth with it. (Ask for the upgrade — it's another ~10 min.) For one election night with test rules, you're fine.

## Files

| File | What it does |
|---|---|
| `scraper.py` | Pulls Clarity → pushes to Firebase |
| `dashboard.html` | The public-facing page your clients see |
| `requirements.txt` | Empty (stdlib only) but Render expects it |
| `.github/workflows/scrape.yml` | Optional GitHub Actions schedule |
| `README.md` | This file |

## Troubleshooting

**"Awaiting results" never changes after 8 PM:**
The Clarity EID for the 2026 primary may take a few minutes to publish after polls close. Run `scraper.py` manually and check the discover step. If still empty by 8:30, manually find the EID:
1. Go to <https://sos.wv.gov/elections/Pages/HistElecResults.aspx>
2. Click "2026 Primary Election"
3. Copy the EID from the URL (the first big number after `/WV/`)
4. Set it on Render as `CLARITY_EID=<number>` and redeploy.

**Some race names don't match:**
Edit `TARGET_RACES` in `scraper.py`. The matcher uses last name + first initial, so middle names and suffixes shouldn't matter, but nicknames vs given names will.

**Dashboard shows "Connection error":**
Either the Firebase URL is wrong, or Firebase rules deny reads. Check the URL in `dashboard.html` matches Firebase console exactly.
