# Job application email tracker

Checks your Gmail every few minutes and uses Claude to spot emails about your job applications. It sorts them into Gmail labels and shows them on a local dashboard at http://localhost:8765.

| Category | Gmail label |
|---|---|
| Interview invite / assessment / offer | `Jobs/Interview` (+ notification) |
| Rejection | `Jobs/Declined` |
| Position closed, filled, on hold, withdrawn | `Jobs/Not Relevant` |
| Application received / still reviewing | `Jobs/Under Review` |

Each email also gets a company label (`Jobs/Companies/<name>`). Job alerts, newsletters and unrelated mail are left alone.

The dashboard has:

- **Pipeline:** every application, grouped by stage, with a one-line summary and the next step.
- **Matches:** new openings that suit you, found every hour in free job sources (optional, see [Job search](#job-search-optional)).
- **Calendar:** interviews found in your emails, your flights (picked out of airline booking emails from the last year), and upcoming events from your Google Calendar.
- **Company briefs:** for each company you're interviewing with, Claude searches the web and writes a short brief (what they do, size, stage, recent news, the tech stack and talking points for your role). Briefs refresh every 30 days.
- **Google sign-in button:** when Google's sign-in expires, you renew it from the dashboard, even when the app runs headless on a server.

Every morning you get a summary of the last day's job emails: a pop-up on macOS, or a phone push on Linux (via Home Assistant, optional).

> **Requirements:** macOS or Linux, Python 3.10+, a Gmail account, and an Anthropic API key. Everything runs on your own machine. Your emails go only to Gmail and to the Anthropic API.

---

## 1. Get the code

```sh
git clone <this-repo-url> CVintervieweTracker
cd CVintervieweTracker
```

## 2. Install the dependencies

With [uv](https://docs.astral.sh/uv/) (recommended):

```sh
uv venv --python 3.12 .venv
uv pip install -r requirements.txt
```

Or with plain Python:

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

## 3. Add your Anthropic API key

1. Create a key at https://platform.claude.com (*API Keys*). The account needs billing set up.
2. Copy the example settings file and paste in your key:

   ```sh
   cp .env.example .env
   ```

   ```
   ANTHROPIC_API_KEY=sk-ant-your-key-here
   ```

`.env` is git-ignored, so your key never gets committed. A real `ANTHROPIC_API_KEY` environment variable takes priority over the file.

**Cost:** Claude reads each email only once (the results are saved in `jobmail.db`). Before that, a Gmail search drops most emails that aren't about jobs. The first run reads the last 30 days, so it costs the most. After that you pay only for new emails.

## 4. Set up Gmail and Google Calendar access (about 10 minutes, one time)

Each person needs **their own** Google Cloud project and `credentials.json`. Don't share yours.

### 4.1 Create a project and turn on the Gmail and Calendar APIs

1. Go to https://console.cloud.google.com and sign in with the Gmail account you want to track.
2. Click the project picker at the top → **New project** → give it any name (e.g. `job-tracker`) → **Create**. Make sure the new project is selected.
3. Open **APIs & Services → Library**, search for **Gmail API**, and click **Enable**.
4. Go back to the Library, search for **Google Calendar API**, and click **Enable** too.

### 4.2 Set up the OAuth consent screen

1. Go to **APIs & Services → OAuth consent screen**. In the newer console this is called **Google Auth Platform**. Click **Get started**.
2. **App information:** any app name (e.g. `Job tracker`), and your email as the support email.
3. **Audience:** choose **External**.
4. **Contact information:** your email. Accept the policy and click **Create**.
5. Go to **Audience** (older console: *Test users*), click **Add users**, and add **your own Gmail address**. If you skip this step, Google blocks the sign-in with *"Access blocked: app has not completed the Google verification process"*.

You don't need to publish or verify the app. It stays in **Testing** mode, which is fine for personal use.

### 4.3 Create the OAuth client and download `credentials.json`

1. Go to **Credentials** (or **Clients** in Google Auth Platform) → **Create credentials → OAuth client ID**.
2. Application type: **Desktop app**. Use any name, then click **Create**.
3. Click **Download JSON**.
4. Rename the file to `credentials.json` and put it in the project folder, next to `jobmail.py`.

### 4.4 First sign-in

On the first run (next step), a browser window opens and asks you to sign in to Google:

- You will see **"Google hasn't verified this app"**. That's expected, because it's your own app. Click **Continue** (or **Advanced → Go to Job tracker (unsafe)**).
- Allow both permissions:
  - **Read, compose and send emails / manage labels** (`gmail.modify`). The app uses this only to read emails and add labels. It never sends or deletes anything.
  - **See your calendars** (`calendar.readonly`). This is read-only, so the app can't change your calendar.

The sign-in is saved to `token.json`, so you only do it once.

**No browser on this machine** (e.g. a server or Raspberry Pi)? Run the app once in a terminal: it prints a Google link to open on any device, and you paste back the address Google sends you to.

> **Signed out after 7 days?** Google expires the sign-in for apps in *Testing* mode after about a week. The dashboard warns you a day before and shows a **Sign in to Google** button when it expires. You can also delete `token.json` and run the app again. If you publish your Google app (step 4.2), set `GOOGLE_SIGNIN_DAYS=0` in `.env`.

## 5. Run it

```sh
.venv/bin/python jobmail.py                # dashboard + check Gmail every 15 min
.venv/bin/python jobmail.py --interval 5   # check every 5 min
.venv/bin/python jobmail.py --days 90      # look further back on the first run (default 30)
.venv/bin/python jobmail.py --once         # sort once and exit, no dashboard
.venv/bin/python jobmail.py --no-browser   # don't open the dashboard on start
.venv/bin/python jobmail.py --alert-now    # show the daily summary pop-up right now
```

The dashboard opens at http://localhost:8765. You can also run `./open_dashboard.sh`, which starts the app in the background if it isn't already running and then opens the dashboard.

## Settings (`.env`)

All settings are optional except the API key. See `.env.example`.

| Setting | Default | What it does |
|---|---|---|
| `ANTHROPIC_API_KEY` | — | Required. |
| `DAILY_ALERT_TIME` | `09:00` | Time of the daily summary. Leave empty to turn it off. |
| `DASHBOARD_PORT` | `8765` | Dashboard port. |
| `DASHBOARD_HOST` | `127.0.0.1` | Set to `0.0.0.0` so other devices on your network can open the dashboard. |
| `DASHBOARD_NAME` | — | Publishes the dashboard as `http://<name>.local` (Bonjour on macOS, `avahi-utils` on Linux). |
| `DASHBOARD_PASSWORD` | — | Password that other devices must enter (any username works; this machine never asks). |
| `GOOGLE_SIGNIN_DAYS` | `7` | How long a Google sign-in lasts, for the expiry warning. `0` once your Google app is published. |
| `HA_URL` | `http://127.0.0.1:8123` | Home Assistant address, for phone notifications. |
| `HA_TOKEN` | — | Home Assistant long-lived access token. |
| `HA_NOTIFY` | — | Home Assistant notify service, e.g. `mobile_app_my_phone`. |
| `QUIET_HOURS` | — | No phone notifications between these times, e.g. `00:00-08:00`. They are held and sent when it ends. |

### Open it from your phone or other computers

```
DASHBOARD_HOST=0.0.0.0
DASHBOARD_PORT=80
DASHBOARD_NAME=jobs
DASHBOARD_PASSWORD=pick-something
```

Other devices on the same network can then open **http://jobs.local**. If `.local` names don't work on a device, use the machine's IP address instead (it's printed when the app starts).

### Phone notifications (Linux)

On macOS, notifications use the built-in notification center. On Linux, the app can push to your phone through the [Home Assistant](https://www.home-assistant.io/) companion app:

1. In Home Assistant, open your profile → **Security** → create a **long-lived access token**.
2. Find your phone's notify service under **Developer tools → Actions** (it looks like `notify.mobile_app_<phone>`).
3. Add to `.env`:

   ```
   HA_TOKEN=your-token
   HA_NOTIFY=mobile_app_<phone>
   ```

You then get a push for each new job update, the daily summary, and a warning when the Google sign-in is about to expire. Set `DASHBOARD_HOST=0.0.0.0` too, so tapping a notification opens the dashboard.

## Job search (optional)

The app can check free job sources every hour and show new openings that suit you in the **Matches** tab, with a notification for each. It compares words and uses no AI, so it adds nothing to your Anthropic bill.

| Source | What it gives |
|---|---|
| Company career boards | The full listing, from the companies in `job_boards.txt`. |
| [SecretHunter](https://secrethunter.io) | New job titles from thousands of Israeli companies. When the link names the company's own board (Greenhouse, Lever, Ashby, SmartRecruiters), the full listing is read there. The rest are listed last, under "Title only", and send no notification. |
| LinkedIn job alerts | The jobs LinkedIn emails to your Gmail. Create the alerts on LinkedIn first. |

1. Copy the example and edit it. `job_search.json` is git-ignored.

   ```sh
   cp job_search.example.json job_search.json
   ```

   | Setting | What it does |
   |---|---|
   | `titles` | Keep openings with one of these in the title. |
   | `skip_titles` | Drop openings with one of these in the title. |
   | `places` | Cities you'd work in. Listings that only say "Israel" are kept too. |
   | `on_site` | `true` to keep fully on-site jobs. |
   | `skills` | Looked for in the listing. The match score is the share of these it mentions. |
   | `min_skills` | Drop listings that mention fewer of your skills than this. |
   | `flag` | Requirements to point out on the match, such as tools you don't know well. |

2. Try one search:

   ```sh
   .venv/bin/python jobmail.py --search-once
   ```

3. Restart the app.

**LinkedIn:** search for jobs on LinkedIn, set your filters and turn on the job alert with email delivery. Don't point automated tools at LinkedIn itself: it doesn't allow that and can restrict your account.

**Adding a company:** add a line to `job_boards.txt`. For `https://boards.greenhouse.io/acme` write `greenhouse acme`; for `https://www.comeet.com/jobs/acme/12.345` write `comeet acme/12.345`.

Listings at companies you already applied to are shown in their own column with the application's current status, and a role you already applied for sends no notification. Listings it already showed you are skipped. Sort by best fit, publish date or source site. Only some sources give a publish date; the others say so and come last. Set `JOB_SEARCH_INTERVAL` in `.env` to change the 60 minutes between searches.

## Start automatically (optional)

Run the app once by hand first, so that `token.json` exists.

### macOS (launchd)

1. Copy the template and replace every `/path/to/CVintervieweTracker` with your folder (run `pwd` in the project folder):

   ```sh
   cp jobmail.plist.example ~/Library/LaunchAgents/local.jobmail.plist
   ```

2. Load it:

   ```sh
   launchctl load ~/Library/LaunchAgents/local.jobmail.plist
   ```

Logs go to `jobmail.log`. To stop it: `launchctl unload ~/Library/LaunchAgents/local.jobmail.plist`.

Tip: in Safari, open http://localhost:8765 and choose *File → Add to Dock* to get a dashboard app icon.

### Linux (systemd)

1. Copy the template and replace `YOUR_USER` and `/path/to/CVintervieweTracker`:

   ```sh
   sudo cp jobmail.service.example /etc/systemd/system/jobmail.service
   sudo nano /etc/systemd/system/jobmail.service
   ```

2. Start it:

   ```sh
   sudo systemctl daemon-reload
   sudo systemctl enable --now jobmail
   ```

Logs: `journalctl -u jobmail -f`. To stop it: `sudo systemctl disable --now jobmail`.

## Troubleshooting

| Problem | Fix |
|---|---|
| `Missing credentials.json` | Do step 4.3 and put the file next to `jobmail.py`. |
| `Set ANTHROPIC_API_KEY in .env` | Do step 3. |
| "Access blocked … has not completed the Google verification process" | Add your Gmail address as a test user (step 4.2, part 5). |
| Dashboard says Google sign-in expired / `invalid_grant` | Click **Sign in to Google** on the dashboard, or delete `token.json` and run again. |
| `Gmail API has not been used in project … or it is disabled` | Enable the Gmail API (step 4.1) in the **same** project as your OAuth client. |
| Calendar tab says "Google Calendar not synced" | Enable the **Google Calendar API** (step 4.1, part 4). The calendar syncs again on the next check, or click **Check now**. Email sorting keeps working while the calendar is off. |
| Want to re-sort everything from scratch | Stop the app and delete `jobmail.db`. Gmail labels that were already added stay. |
| Port already in use | The app is already running (maybe as a service). Open the dashboard instead, or set a different `DASHBOARD_PORT`. |

## Files

| File | In git? | What it is |
|---|---|---|
| `jobmail.py` | yes | The app: Gmail polling, Claude sorting, company briefs, dashboard server. |
| `dashboard.html` | yes | The dashboard page. |
| `job_search.example.json` | yes | Template for `job_search.json`. |
| `job_boards.txt` | yes | Company career boards the job search reads. |
| `requirements.txt` | yes | Python dependencies. |
| `.env.example` | yes | Template for `.env`. |
| `open_dashboard.sh` | yes | Starts the app if needed and opens the dashboard. |
| `jobmail.plist.example` | yes | macOS launchd template for starting at login. |
| `jobmail.service.example` | yes | Linux systemd template. |
| `.env` | **no** | Your API key and settings. |
| `job_search.json` | **no** | What the job search looks for. |
| `credentials.json` | **no** | Your Google OAuth client. |
| `token.json`, `.google_signin` | **no** | Your Google sign-in (Gmail + Calendar) and when it was made. |
| `jobmail.db`, `jobmail.log`, `.daily_alert` | **no** | Your local data. |

**Never commit `.env`, `credentials.json` or `token.json`.** They give access to your Anthropic account and your Gmail. They're already in `.gitignore`.
