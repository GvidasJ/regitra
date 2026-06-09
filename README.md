# Regitra free-slot watcher

Watches the **Regitra driver portal** (`vp.regitra.lt`) for an **earlier free
practical-exam slot** and alerts you the instant one appears, so you can grab it
before it's gone.

Built for one concrete goal:

| What        | Value                                                      |
| ----------- | ---------------------------------------------------------- |
| Category    | **A** (motorcycle)                                         |
| Branches    | **Vilnius** and **Utena**                                  |
| Vehicle     | **both** — your own bike *and* Regitra's bike              |
| Window      | any free slot from **today** up to your current booking (you have one in July / *"Liepos men."*) |
| On a hit    | **alert only** — desktop pop-up + sound + email; it brings the tab to the front so **you** book it (it does not book for you) |

---

## Why it needs a real browser (read this first)

Regitra changed how booking works. The exam calendar now lives **behind a
login** — you authenticate with **Smart-ID / e-banking** through Lithuania's
national gateway (`regitra.prisijungti.lt`) — and the site sits behind an
aggressive firewall. **There is no public "free slots" API** you can just poll
anymore.

So the only reliable way to read **your** logged-in calendar is to drive a
**real Chrome window that you have logged into once**. That's what this tool
does with [Playwright](https://playwright.dev/python/):

1. It opens a real Chrome window with a saved profile (so you stay logged in).
2. **You** log in once with Smart-ID and open **one tab per view** you want to
   watch (each filtered to category **A**).
3. The tool refreshes each tab on a polite interval, finds free (**green**)
   slots inside your date window, and alerts you the moment a *new* one shows up.

> ⚠️ This is a personal convenience tool for watching **your own** exam
> availability. Keep the polling interval reasonable (the default is ~90s) —
> hammering a government site can get your IP blocked and is against their terms.
> The tool never books anything for you; you always confirm the slot yourself.

---

## 1. Install

You need **Python 3.10+**.

```bash
cd regitra
pip install -r requirements.txt
python -m playwright install chromium      # one-time browser download
```

## 2. Configure (optional but recommended)

```bash
cp config.example.json config.json
```

Open `config.json` and set at least:

- **`watch_until`** — set this to your **current booked date** (the July one),
  or the day before it. You'll only get alerted for slots **on or before** this
  date, i.e. genuinely *earlier* than what you already have. `watch_from`
  defaults to today.
- **`targets`** — the list of views, in the order you'll open the tabs. The
  defaults already are: Vilnius-own, Vilnius-Regitra, Utena-own, Utena-Regitra.
  These names are just used to label alerts ("which tab?").
- **`poll_interval_seconds`** — how often to refresh (default 90).
- **`alerts`** — turn `desktop` / `sound` / `email` on or off.

## 3. Email alerts (optional)

If you enabled `"email": true`, set these environment variables (or copy
`.env.example` → `.env` and `source .env`):

```bash
export SMTP_HOST="smtp.gmail.com"
export SMTP_PORT="465"
export SMTP_USER="gvidas.cr@gmail.com"
export SMTP_PASS="your-gmail-app-password"   # NOT your normal password
export ALERT_EMAIL_TO="gvidas.cr@gmail.com"
```

For Gmail, create an **App Password** at
<https://myaccount.google.com/apppasswords> and use that as `SMTP_PASS`.
Secrets are read from the environment only — nothing is hard-coded or committed.

## 4. Run it

```bash
python regitra_watcher.py
```

Then follow the on-screen steps:

1. **Log in** in the Chrome window that opens (Smart-ID / e-banking).
2. **Open one tab per view** you want to watch, each filtered to **category A**,
   in the same order as your `targets` list:
   1. Vilnius — my own motorcycle
   2. Vilnius — Regitra's motorcycle
   3. Utena — my own motorcycle
   4. Utena — Regitra's motorcycle
3. Switch back to the terminal and press **ENTER**.

It now refreshes each tab on a loop and watches for earlier free slots. When one
appears you get a **desktop notification + sound + email**, and that tab is
brought to the front so you can book it. Press **Ctrl+C** to stop.

Your login is saved in `.userdata/` (git-ignored), so next time you usually
won't need to log in again — though Regitra may expire the session after a few
hours, in which case the tool tells you to log in again.

---

## Calibration: `--inspect` (do this if it never finds slots)

I built the green-slot detector from Regitra's documented behaviour (free =
green cells, taken = grey), but I couldn't test it against the **live logged-in
page** (it's behind Smart-ID, unreachable from where this was built). If a run
keeps saying "no earlier slots" even when you can *see* free green slots, run:

```bash
python regitra_watcher.py --inspect
```

Log in, open a calendar tab that **has visible free slots**, press ENTER, and it
prints every cell type with its **colour and CSS class**, plus a few text
samples, and lists any **JSON endpoints** the page called (saved under
`captures/`). Two ways to use that:

- **DOM tweak** — spot the colour/class of a free cell and put a custom snippet
  in `config.json` → `detector_js` (a JS arrow function returning
  `[{text, label, color, cls}, ...]`).
- **API mode** — if you find a JSON endpoint that returns the slots, enable
  `api_detector` in `config.json` and set `url_contains`, `date_field`,
  `time_field`, and (if present) `available_field` / `available_value`.

Send me the `--inspect` output and I'll wire in the exact selector for you.

### Quick single pass

```bash
python regitra_watcher.py --once
```

Runs one detection pass over the open tabs and exits — handy for testing alerts.

---

## How it decides a slot is a "hit"

- It reads candidate cells, parses a **date** out of the text (handles
  `2026-07-15`, `15.07.2026`, `15.07`, and Lithuanian month names like
  *"Liepos 15"*) and a **time** (`HH:MM`).
- A cell counts only if its date is within **`watch_from … watch_until`**.
- Each unique slot alerts **once**; if it disappears and comes back later, you're
  alerted again. After a hit, that tab stops auto-refreshing for a few minutes
  (`hot_cooldown_seconds`) so you can book in peace.

## Files

| File                  | What it is                                              |
| --------------------- | ------------------------------------------------------- |
| `regitra_watcher.py`  | The program you run.                                    |
| `config.example.json` | Copy to `config.json` and edit. All knobs explained above. |
| `.env.example`        | Copy to `.env` for email (SMTP) secrets.                |
| `requirements.txt`    | One dependency: `playwright`.                           |
| `.userdata/`          | Your saved Chrome login (auto-created, git-ignored).    |
| `captures/`           | JSON the page fetched, saved during `--inspect`.        |

## Troubleshooting

- **"Playwright is not installed"** → `pip install -r requirements.txt` then
  `python -m playwright install chromium`.
- **It opens then immediately says logged out** → finish the Smart-ID login in
  the browser, then press ENTER in the terminal.
- **No desktop pop-up** → on Linux you need `notify-send` (`sudo apt install
  libnotify-bin`); macOS/Windows work out of the box. Sound + email still fire.
- **No email** → check `SMTP_USER`/`SMTP_PASS` are exported in the same shell,
  and that you used a Gmail **App Password**, not your account password.
- **Never finds slots** → run `--inspect` (see above) and send me the output.

---

*Personal-use tool. Be considerate with the polling interval, respect Regitra's
terms of service, and always confirm the booking yourself.*
