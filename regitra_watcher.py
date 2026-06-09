#!/usr/bin/env python3
"""
Regitra free-slot watcher
=========================

Watches the Regitra driver portal (https://vp.regitra.lt) for *earlier* free
practical-exam slots and alerts you the moment one appears, so you can grab it
yourself before someone else does.

It is built for one concrete job:

    * Category .............. A (motorcycle)
    * Branches .............. Vilnius and Utena
    * Vehicle ............... both "my own bike" and "Regitra's bike"
    * Window ................ any free slot from today up to your current
                             booking (you have one in July / "Liepos men.")

Why a real browser?
-------------------
The booking calendar lives behind a login (Smart-ID / e-banking via
regitra.prisijungti.lt) and an aggressive web-application-firewall. There is no
public slot API anymore. The only reliable way to read *your* logged-in
calendar is to drive a real Chrome window that you have logged into once. This
tool does exactly that with Playwright:

    1. It opens a real Chrome window with a persistent profile.
    2. You log in once with Smart-ID and open one browser TAB per view you want
       to watch (each filtered to category A: Vilnius-own, Vilnius-Regitra,
       Utena-own, Utena-Regitra).
    3. The tool then refreshes each tab on a polite interval, looks for free
       (green) slots inside your date window, and alerts you (desktop pop-up +
       sound + email) the instant a new one shows up. It does NOT book for you
       (alert-only) - it just brings that tab to the front so you can book.

See README.md for full setup. Run `python regitra_watcher.py --inspect` after
logging in if the green-slot detection needs a one-line tweak for the live page.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import random
import re
import smtplib
import ssl
import subprocess
import sys
import time
import unicodedata
from datetime import date, datetime
from email.message import EmailMessage

# --------------------------------------------------------------------------- #
# Defaults (overridable via config.json - see config.example.json)
# --------------------------------------------------------------------------- #

DEFAULT_CONFIG = {
    "base_url": "https://vp.regitra.lt/",
    "category": "A",
    # Watch window. "today" is resolved at runtime. Set watch_until to your
    # current booked date (or the day before it) so you only get alerted for
    # slots that are genuinely EARLIER than what you already have.
    "watch_from": "today",
    "watch_until": "2026-07-31",
    # Polling. Be polite: hammering a government WAF can get your IP blocked.
    "poll_interval_seconds": 90,
    "jitter_seconds": 30,
    "render_wait_seconds": 4,        # let the SPA finish drawing after reload
    "between_tabs_seconds": 1.5,
    "hot_cooldown_seconds": 240,     # after a hit, stop auto-reloading that tab
    # The views you intend to open, in the order you will open the tabs.
    # Used only to give your tabs friendly names in alerts. If a "url" is given
    # the tool will auto-open it for you.
    "targets": [
        {"name": "Vilnius - my own motorcycle", "url": None},
        {"name": "Vilnius - Regitra's motorcycle", "url": None},
        {"name": "Utena - my own motorcycle", "url": None},
        {"name": "Utena - Regitra's motorcycle", "url": None}
    ],
    "alerts": {"desktop": True, "sound": True, "email": False},
    # Optional: a custom JS detector (string). Leave null to use the built-in
    # green-cell detector. Use --inspect to figure out what you need here.
    "detector_js": None,
    # Optional: parse a JSON API response instead of the DOM. Off by default.
    # Enable + fill in after finding the slot endpoint with --inspect.
    "api_detector": {
        "enabled": False,
        "url_contains": "",
        "date_field": "date",
        "time_field": "time",
        "available_field": None,
        "available_value": True
    }
}

USERDATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".userdata")
CAPTURE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "captures")

# --------------------------------------------------------------------------- #
# Built-in detectors (run in the page, return data to Python)
# --------------------------------------------------------------------------- #

# Finds candidate "free slot" cells: interactive, not disabled, and either
# green-ish or carrying a free/available/laisvas-style class, that contain a
# time or date. Heuristic by design - calibrate with --inspect if needed.
DETECTOR_JS = r"""
() => {
  const out = [];
  const seen = new Set();
  const isGreen = (c) => {
    const m = c && c.match(/rgba?\((\d+),\s*(\d+),\s*(\d+)/i);
    if (!m) return false;
    const r = +m[1], g = +m[2], b = +m[3];
    // green-dominant and clearly not a grey cell
    return g > 90 && g >= r * 1.12 && g >= b * 1.12 && Math.abs(r - b) < 90;
  };
  const POS = /(free|avail|laisv|galim|atvir|select)/i;
  const NEG = /(disabled|occupied|uzimt|busy|grey|gray|full|nelais|negal|past)/i;
  const sel = 'td, button, a, [role="button"], [role="gridcell"],' +
              '[class*="cell"], [class*="slot"], [class*="time"],' +
              '[class*="laik"], [class*="lais"], [class*="free"], [class*="avail"]';
  document.querySelectorAll(sel).forEach((el) => {
    if (el.children && el.children.length > 3) return;       // skip containers
    const cls = (el.className && el.className.toString) ? el.className.toString() : '';
    const disabled = el.disabled ||
                     el.getAttribute('aria-disabled') === 'true' ||
                     NEG.test(cls);
    if (disabled) return;
    const bg = getComputedStyle(el).backgroundColor;
    const txt = (el.getAttribute('aria-label') || el.title || el.textContent || '')
                  .trim().replace(/\s+/g, ' ');
    if (!txt) return;
    const looksLikeSlot =
      /\d{1,2}[:.]\d{2}/.test(txt) ||
      /\d{4}[-.]\d{2}[-.]\d{2}/.test(txt) ||
      /\d{1,2}\s*(d\.|val)/i.test(txt);
    const positive = POS.test(cls) || isGreen(bg);
    if (!(positive && (looksLikeSlot || POS.test(cls)))) return;
    const key = txt + '|' + bg;
    if (seen.has(key)) return;
    seen.add(key);
    out.push({
      text: txt.slice(0, 160),
      label: (el.getAttribute('aria-label') || '').slice(0, 160),
      color: bg,
      cls: cls.slice(0, 160)
    });
  });
  return out;
}
"""

# Diagnostic dump for --inspect: what cell-like elements exist, their colours
# and classes, plus a few text samples. Helps pin the right selector fast.
INSPECT_JS = r"""
() => {
  const stats = {};
  const samples = [];
  const sel = 'td, button, a, [role="button"], [role="gridcell"],' +
              '[class*="cell"], [class*="slot"], [class*="time"],' +
              '[class*="laik"], [class*="lais"]';
  document.querySelectorAll(sel).forEach((el) => {
    const cls = (el.className && el.className.toString) ? el.className.toString() : '';
    const bg = getComputedStyle(el).backgroundColor;
    const txt = (el.getAttribute('aria-label') || el.title || el.textContent || '')
                  .trim().replace(/\s+/g, ' ').slice(0, 60);
    const k = el.tagName + ' | ' + bg + ' | ' + cls.slice(0, 70);
    stats[k] = (stats[k] || 0) + 1;
    if (txt && samples.length < 50) samples.push(el.tagName + '  ' + bg + '  "' + txt + '"');
  });
  return { url: location.href, title: document.title, stats, samples };
}
"""

# --------------------------------------------------------------------------- #
# Lithuanian-aware date / time parsing
# --------------------------------------------------------------------------- #

_LT_MONTHS = {
    "sausio": 1, "vasario": 2, "kovo": 3, "balandzio": 4, "geguzes": 5,
    "birzelio": 6, "liepos": 7, "rugpjucio": 8, "rugsejo": 9, "spalio": 10,
    "lapkricio": 11, "gruodzio": 12,
}


def _strip_diacritics(s: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c)
    ).lower()


def extract_date(text: str, default_year: int) -> date | None:
    """Best-effort: pull a calendar date out of free-form slot text."""
    if not text:
        return None
    # 1) ISO-ish: 2026-07-15 / 2026.07.15
    m = re.search(r"(20\d{2})[-./](\d{1,2})[-./](\d{1,2})", text)
    if m:
        return _safe_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    # 2) DMY: 15.07.2026 / 15-07-2026
    m = re.search(r"\b(\d{1,2})[-./](\d{1,2})[-./](20\d{2})\b", text)
    if m:
        return _safe_date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    # 3) Lithuanian month name (+ optional explicit year)
    stripped = _strip_diacritics(text)
    yr_match = re.search(r"(20\d{2})", stripped)
    year = int(yr_match.group(1)) if yr_match else default_year
    for name, num in _LT_MONTHS.items():
        if name in stripped:
            day = (
                re.search(r"(\d{1,2})\s*" + name, stripped)
                or re.search(name + r"[^\d]{0,4}(\d{1,2})", stripped)
                or re.search(r"(\d{1,2})\s*d", stripped)
            )
            if day:
                return _safe_date(year, num, int(day.group(1)))
    # 4) Day.month only: 15.07 (avoid clashing with HH:MM times -> require '.')
    m = re.search(r"\b(\d{1,2})\.(\d{1,2})\b(?!\s*[:.]\d)", text)
    if m and 1 <= int(m.group(2)) <= 12:
        return _safe_date(default_year, int(m.group(2)), int(m.group(1)))
    return None


def _safe_date(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None


def extract_time(text: str) -> str:
    if not text:
        return ""
    # Prefer an unambiguous colon time (HH:MM) - this is what Regitra shows.
    m = re.search(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", text)
    if not m:
        # Fallback for dotted times (HH.MM): first remove date tokens so we
        # don't read a "15.07" date as "15:07".
        cleaned = re.sub(r"20\d{2}[-./]\d{1,2}[-./]\d{1,2}", " ", text)
        cleaned = re.sub(r"\b\d{1,2}[-./]\d{1,2}[-./]20\d{2}\b", " ", cleaned)
        # bare DD.MM date - strip only when the 2nd part is a valid month, so
        # dotted times like 16.30 / 11.45 survive as time candidates.
        cleaned = re.sub(
            r"\b(\d{1,2})\.(\d{1,2})\b",
            lambda m: " " if 1 <= int(m.group(2)) <= 12 else m.group(0),
            cleaned,
        )
        m = re.search(r"\b([01]?\d|2[0-3])\.([0-5]\d)\b", cleaned)
    return f"{int(m.group(1)):02d}:{m.group(2)}" if m else ""


# --------------------------------------------------------------------------- #
# Alerts: desktop notification, sound, email
# --------------------------------------------------------------------------- #

def log(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def notify_desktop(title: str, message: str) -> None:
    sysname = platform.system()
    try:
        if sysname == "Darwin":
            safe_t = title.replace('"', "'")
            safe_m = message.replace('"', "'")
            subprocess.run(
                ["osascript", "-e",
                 f'display notification "{safe_m}" with title "{safe_t}" sound name "Glass"'],
                check=False, timeout=10,
            )
        elif sysname == "Linux":
            subprocess.run(["notify-send", "-u", "critical", title, message],
                           check=False, timeout=10)
        elif sysname == "Windows":
            ps = (
                "Add-Type -AssemblyName System.Windows.Forms;"
                f"[System.Windows.Forms.MessageBox]::Show("
                f"'{message}','{title}')"
            )
            subprocess.Popen(["powershell", "-NoProfile", "-Command", ps])
    except Exception as exc:  # never let an alert crash the watcher
        log(f"(desktop notice failed: {exc})")


def play_sound() -> None:
    # Always ring the terminal bell.
    sys.stdout.write("\a")
    sys.stdout.flush()
    sysname = platform.system()
    try:
        if sysname == "Darwin":
            for _ in range(3):
                subprocess.run(["afplay", "/System/Library/Sounds/Glass.aiff"],
                               check=False, timeout=8)
        elif sysname == "Linux":
            for player in (["paplay", "/usr/share/sounds/freedesktop/stereo/complete.oga"],
                           ["aplay", "/usr/share/sounds/alsa/Front_Center.wav"]):
                if subprocess.run(player, check=False,
                                  stderr=subprocess.DEVNULL).returncode == 0:
                    break
            else:
                for _ in range(5):
                    sys.stdout.write("\a"); sys.stdout.flush(); time.sleep(0.3)
        elif sysname == "Windows":
            import winsound
            for _ in range(3):
                winsound.Beep(880, 400)
                winsound.Beep(1175, 400)
    except Exception as exc:
        log(f"(sound failed: {exc})")


def send_email(subject: str, body: str) -> None:
    host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
    port = int(os.environ.get("SMTP_PORT", "465"))
    user = os.environ.get("SMTP_USER", "")
    password = os.environ.get("SMTP_PASS", "")
    to_addr = os.environ.get("ALERT_EMAIL_TO", "gvidas.cr@gmail.com")
    from_addr = os.environ.get("ALERT_EMAIL_FROM", user)
    if not user or not password:
        log("(email skipped: set SMTP_USER and SMTP_PASS to enable email alerts)")
        return
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = to_addr
    msg.set_content(body)
    try:
        if port == 465:
            with smtplib.SMTP_SSL(host, port, context=ssl.create_default_context()) as s:
                s.login(user, password)
                s.send_message(msg)
        else:
            with smtplib.SMTP(host, port) as s:
                s.starttls(context=ssl.create_default_context())
                s.login(user, password)
                s.send_message(msg)
        log(f"(email sent to {to_addr})")
    except Exception as exc:
        log(f"(email failed: {exc})")


def raise_alert(cfg: dict, label: str, slot: dict) -> None:
    when = slot.get("date_iso", "?")
    tm = slot.get("time", "")
    title = "REGITRA: earlier slot found!"
    line = f"{label}: {when} {tm}".strip()
    body = (
        f"A free A-category slot matched your watch window.\n\n"
        f"  View : {label}\n"
        f"  Date : {when}  {tm}\n"
        f"  Text : {slot.get('text', '')}\n\n"
        f"Open the Regitra tab that just came to the front and book it now."
    )
    log("=" * 60)
    log(f"*** SLOT FOUND -> {line}")
    log("=" * 60)
    alerts = cfg.get("alerts", {})
    if alerts.get("desktop", True):
        notify_desktop(title, line)
    if alerts.get("sound", True):
        play_sound()
    if alerts.get("email", False):
        send_email(f"[Regitra] {line}", body)


# --------------------------------------------------------------------------- #
# Optional generic JSON slot scanner (used only if api_detector.enabled)
# --------------------------------------------------------------------------- #

def scan_json_for_slots(obj, cfg: dict, default_year: int) -> list[dict]:
    api = cfg.get("api_detector", {})
    date_field = api.get("date_field", "date")
    time_field = api.get("time_field", "time")
    avail_field = api.get("available_field")
    avail_value = api.get("available_value", True)
    found: list[dict] = []

    def walk(node):
        if isinstance(node, dict):
            if date_field in node:
                if avail_field is None or node.get(avail_field) == avail_value:
                    raw = f"{node.get(date_field, '')} {node.get(time_field, '')}"
                    d = extract_date(str(raw), default_year)
                    if d:
                        found.append({
                            "text": raw.strip(),
                            "date_iso": d.isoformat(),
                            "time": extract_time(str(raw)) or str(node.get(time_field, "")),
                            "date_obj": d,
                        })
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(obj)
    return found


# --------------------------------------------------------------------------- #
# Page helpers
# --------------------------------------------------------------------------- #

LOGIN_HINTS = ("prisijung", "login", "signin", "/auth", "identity")


def is_usable_page(pg) -> bool:
    url = (pg.url or "")
    return bool(url) and not url.startswith(("about:", "chrome:", "devtools:"))


def is_login_page(pg) -> bool:
    url = (pg.url or "").lower()
    return any(h in url for h in LOGIN_HINTS)


def detect_dom_slots(pg, cfg: dict, default_year: int,
                     watch_from: date, watch_until: date) -> list[dict]:
    js = cfg.get("detector_js") or DETECTOR_JS
    try:
        raw = pg.evaluate(js)
    except Exception as exc:
        log(f"  (detector error: {exc})")
        return []
    hits = []
    for item in raw or []:
        text = f"{item.get('text', '')} {item.get('label', '')}"
        d = extract_date(text, default_year)
        if not d or not (watch_from <= d <= watch_until):
            continue
        hits.append({
            "text": item.get("text", ""),
            "date_iso": d.isoformat(),
            "date_obj": d,
            "time": extract_time(text),
            "color": item.get("color", ""),
        })
    return hits


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #

def load_config(path: str) -> dict:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))  # deep copy
    if path and os.path.exists(path):
        with open(path, "r", encoding="utf-8") as fh:
            user_cfg = json.load(fh)
        _deep_merge(cfg, user_cfg)
        log(f"Loaded config from {path}")
    else:
        log("No config.json found - using built-in defaults.")
    return cfg


def _deep_merge(base: dict, extra: dict) -> None:
    for k, v in extra.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _deep_merge(base[k], v)
        else:
            base[k] = v


def resolve_window(cfg: dict) -> tuple[date, date]:
    wf = cfg.get("watch_from", "today")
    watch_from = date.today() if wf == "today" else _parse_iso(wf)
    watch_until = _parse_iso(cfg.get("watch_until", "2026-07-31"))
    return watch_from, watch_until


def _parse_iso(s: str) -> date:
    return datetime.strptime(s, "%Y-%m-%d").date()


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def launch_context(p):
    os.makedirs(USERDATA_DIR, exist_ok=True)
    common = dict(
        user_data_dir=USERDATA_DIR,
        headless=False,
        viewport={"width": 1280, "height": 900},
        args=["--disable-blink-features=AutomationControlled"],
    )
    # Prefer real Chrome if installed; fall back to bundled Chromium.
    try:
        return p.chromium.launch_persistent_context(channel="chrome", **common)
    except Exception:
        return p.chromium.launch_persistent_context(**common)


def attach_capture(pg, inspect: bool, api_substr: str) -> None:
    def handler(response):
        try:
            req = response.request
            if req.resource_type not in ("xhr", "fetch"):
                return
            ct = response.headers.get("content-type", "")
            if "json" not in ct:
                return
            url = response.url
            CAPTURES.append({"url": url, "status": response.status, "ct": ct})
            del CAPTURES[:-200]
            if api_substr and api_substr in url:
                try:
                    LAST_JSON[url] = response.json()
                except Exception:
                    pass
            if inspect:
                os.makedirs(CAPTURE_DIR, exist_ok=True)
                safe = re.sub(r"[^A-Za-z0-9._-]", "_", url)[-120:]
                try:
                    with open(os.path.join(CAPTURE_DIR, safe + ".json"), "w",
                              encoding="utf-8") as fh:
                        fh.write(response.text())
                except Exception:
                    pass
        except Exception:
            pass

    pg.on("response", handler)


CAPTURES: list[dict] = []
LAST_JSON: dict[str, object] = {}


def adopt_pages(ctx, cfg: dict, inspect: bool):
    api = cfg.get("api_detector", {})
    api_substr = api.get("url_contains", "") if api.get("enabled") else ""
    pages = [pg for pg in ctx.pages if is_usable_page(pg)]
    names = [t.get("name", f"Tab {i+1}") for i, t in enumerate(cfg.get("targets", []))]
    labels = {}
    for i, pg in enumerate(pages):
        labels[pg] = names[i] if i < len(names) else f"Tab {i+1}"
        attach_capture(pg, inspect, api_substr)
    return pages, labels


def run_inspect(ctx, cfg: dict) -> None:
    pages, labels = adopt_pages(ctx, cfg, inspect=True)
    if not pages:
        log("No usable tabs open. Log in and open a calendar tab first.")
        return
    log(f"Inspecting {len(pages)} tab(s)...\n")
    for pg in pages:
        try:
            data = pg.evaluate(INSPECT_JS)
        except Exception as exc:
            log(f"  inspect failed: {exc}")
            continue
        print(f"\n===== {labels.get(pg)} =====")
        print(f"  url   : {data.get('url')}")
        print(f"  title : {data.get('title')}")
        print("  cell types (count | TAG | bg-color | class):")
        for k, n in sorted(data.get("stats", {}).items(), key=lambda x: -x[1])[:25]:
            print(f"    {n:4d}  {k}")
        print("  text samples:")
        for s in data.get("samples", [])[:20]:
            print(f"    {s}")
    if CAPTURES:
        print("\n===== JSON endpoints seen (possible slot API) =====")
        for c in CAPTURES[-25:]:
            print(f"  {c['status']}  {c['url']}")
        print(f"\n  Full bodies saved under: {CAPTURE_DIR}")
    print("\nTip: if free slots use a colour/class above, set detector_js or")
    print("api_detector in config.json accordingly. See README.md.")


def watch_loop(ctx, cfg: dict, run_once: bool) -> None:
    watch_from, watch_until = resolve_window(cfg)
    default_year = watch_from.year
    interval = cfg.get("poll_interval_seconds", 90)
    jitter = cfg.get("jitter_seconds", 30)
    render_wait = cfg.get("render_wait_seconds", 4)
    between = cfg.get("between_tabs_seconds", 1.5)
    hot_cd = cfg.get("hot_cooldown_seconds", 240)
    api = cfg.get("api_detector", {})

    pages, labels = adopt_pages(ctx, cfg, inspect=False)
    if not pages:
        log("No calendar tabs are open - nothing to watch. Open them and rerun.")
        return

    log(f"Watching {len(pages)} tab(s) for free A-category slots "
        f"between {watch_from} and {watch_until}.")
    for pg in pages:
        log(f"   - {labels.get(pg)}  ({pg.url})")
    log(f"Poll every ~{interval}s (+/-{jitter}s). Alert-only; press Ctrl+C to stop.\n")

    seen: dict[tuple, int] = {}
    hot: dict[object, float] = {}
    login_warned = False
    cycle = 0

    while True:
        cycle += 1
        for pg in list(pages):
            if pg not in ctx.pages:           # tab was closed
                continue
            label = labels.get(pg, "Tab")
            if pg in hot and time.time() < hot[pg]:
                continue                       # cooling down after a hit
            try:
                pg.reload(wait_until="domcontentloaded", timeout=45000)
            except Exception as exc:
                log(f"  [{label}] reload failed: {exc}")
                continue
            time.sleep(render_wait)

            if is_login_page(pg):
                if not login_warned:
                    log(f"  [{label}] looks logged out -> please log in again in the browser.")
                    notify_desktop("Regitra: please log in",
                                   "Your session expired - log in again to keep watching.")
                    login_warned = True
                continue
            login_warned = False

            hits = detect_dom_slots(pg, cfg, default_year, watch_from, watch_until)
            if api.get("enabled"):
                for url, body in list(LAST_JSON.items()):
                    if api.get("url_contains", "") in url:
                        for s in scan_json_for_slots(body, cfg, default_year):
                            if watch_from <= s["date_obj"] <= watch_until:
                                hits.append(s)

            for s in hits:
                key = (label, s["date_iso"], s.get("time", ""), s.get("text", ""))
                if key in seen and seen[key] >= cycle - 3:
                    seen[key] = cycle
                    continue
                seen[key] = cycle
                raise_alert(cfg, label, s)
                try:
                    pg.bring_to_front()
                except Exception:
                    pass
                hot[pg] = time.time() + hot_cd

            if not hits:
                log(f"  [{label}] no earlier slots (cycle {cycle}).")
            time.sleep(between)

        # prune stale "seen" keys so a slot that vanishes can re-alert later
        seen = {k: v for k, v in seen.items() if v >= cycle - 5}

        if run_once:
            log("Single pass done (--once).")
            return
        nap = max(5, interval + random.randint(-jitter, jitter))
        time.sleep(nap)


def main() -> int:
    ap = argparse.ArgumentParser(description="Watch Regitra for earlier free exam slots.")
    ap.add_argument("--config", default="config.json", help="path to config.json")
    ap.add_argument("--inspect", action="store_true",
                    help="dump what the open tabs look like (calibration aid) and exit")
    ap.add_argument("--once", action="store_true", help="run a single detection pass and exit")
    args = ap.parse_args()

    cfg = load_config(args.config)
    watch_from, watch_until = resolve_window(cfg)

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("Playwright is not installed.\n"
              "  pip install -r requirements.txt\n"
              "  python -m playwright install chromium", file=sys.stderr)
        return 1

    print("\n" + "=" * 64)
    print(" REGITRA free-slot watcher")
    print(f"   category : {cfg.get('category')}")
    print(f"   window   : {watch_from}  ->  {watch_until}")
    print(f"   alerts   : " + ", ".join(k for k, v in cfg.get("alerts", {}).items() if v))
    print("=" * 64 + "\n")

    with sync_playwright() as p:
        ctx = launch_context(p)
        # Make sure there is at least one page, pointed at the portal.
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        if not is_usable_page(page):
            try:
                page.goto(cfg.get("base_url", "https://vp.regitra.lt/"),
                          wait_until="domcontentloaded", timeout=45000)
            except Exception:
                pass
        # Auto-open any target that supplied an explicit URL.
        for t in cfg.get("targets", []):
            if t.get("url"):
                try:
                    np = ctx.new_page()
                    np.goto(t["url"], wait_until="domcontentloaded", timeout=45000)
                except Exception:
                    pass

        if args.inspect:
            print("INSPECT MODE. In the Chrome window: log in (Smart-ID / e-banking)")
            print("and open a calendar tab that shows free (green) slots.\n")
        else:
            print("STEP 1. In the Chrome window: log in (Smart-ID / e-banking).")
            print("STEP 2. Open ONE TAB per view you want to watch, each filtered to")
            print("        category A, in this order so alerts are named correctly:")
            for i, t in enumerate(cfg.get("targets", []), 1):
                print(f"          {i}. {t.get('name')}")
            print("STEP 3. Come back here and press ENTER to start watching.\n")
        try:
            input("Press ENTER when ready (Ctrl+C to abort)... ")
        except (EOFError, KeyboardInterrupt):
            print()
            return 0

        try:
            if args.inspect:
                run_inspect(ctx, cfg)
            else:
                watch_loop(ctx, cfg, run_once=args.once)
        except KeyboardInterrupt:
            log("Stopped by user. Bye!")
        finally:
            try:
                ctx.close()
            except Exception:
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
