"""
Munich appointment watcher + auto-booker (stadt.muenchen.de, ZMS booking widget).

Flow (mapped against the live site):
  Step 1 Leistung : cookie banner -> tick "Ich bin kein Bot." -> Weiter
  Step 2 Termin   : page loads all free slots (available-calendar JSON, which
                    we read from the page's own traffic) -> pick day tile ->
                    pick time button -> Weiter  (server RESERVES the slot here)
  Step 3 Kontakt  : first name, last name, e-mail, phone -> Weiter
  Step 4 Übersicht: tick "Elektronische Kommunikation" -> "Termin reservieren"
  Then: the city e-mails an activation link. You MUST click it within 30 min,
        otherwise the reservation expires. (Logging in to a Bürgerservice
        account would skip this, but the script does not do that.)

Slot choice (times are local Munich time):
  1. today: earliest slot >= now + MIN_LEAD_MIN (2 h = up to 1.5 h travel
     + 30 min to get ready), i.e. ideally something 2-3 h from now
  2. otherwise: the nearest later day, its earliest slot
  Slots sooner than MIN_LEAD_MIN are never booked (you could not make it).

Your details live in booking_details.json next to this script (git-ignored):
    {"first_name": "...", "last_name": "...", "email": "...", "phone": "..."}

Usage:
    python3 test.py            # watch the emergency service; book if DRY_RUN=False
    python3 test.py --test     # run the whole flow on a busy test service,
                               # stops BEFORE the final booking click
    python3 test.py --test --book   # same, but really books (to test end-to-end;
                                    # cancel it afterwards via the e-mail link)

Setup (once):  pip install playwright && playwright install chromium
"""

import datetime as dt
import json
import platform
import re
import subprocess
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

from playwright.sync_api import sync_playwright, Page

# ------------------------------------------------------------------ settings
EMERGENCY_URL = ("https://stadt.muenchen.de/buergerservice/terminvereinbarung.html"
                 "#/services/10339027/locations/10187259")
TEST_URL = ("https://stadt.muenchen.de/buergerservice/terminvereinbarung.html"
            "#/services/1063475")

DRY_RUN = False              # True: go up to the final button but don't click it
MIN_LEAD_MIN = 120          # never book a slot sooner than this (travel + getting ready)
OFFICE_IDS = None           # e.g. {"10489"} to restrict offices; None = any

FAST_SECONDS = 20           # during release windows
SLOW_SECONDS = 180          # rest of the day
DETAILS_FILE = Path(__file__).with_name("booking_details.json")
TZ = ZoneInfo("Europe/Berlin")
APP = "zms-appointment"     # the booking web component (shadow DOM)

MONTHS_DE = ["Januar", "Februar", "März", "April", "Mai", "Juni", "Juli",
             "August", "September", "Oktober", "November", "Dezember"]
NO_SLOT_RE = re.compile(r"kein(e)?\s+(freien\s+)?termin", re.I)


# ------------------------------------------------------------------ helpers
def log(msg: str) -> None:
    print(f"{dt.datetime.now(TZ):%a %H:%M:%S}  {msg}", flush=True)


def in_release_window(now: dt.datetime) -> bool:
    """
    | Days | Fast window | Outside the window |
    |---|---|---|
    | Mon, Wed, Fri (`wd in (0, 2, 4)`) | **06:25 – 07:15** → pause 20 s between checks | pause 3 min |
    | Tue, Thu (`wd in (1, 3)`) | **07:25 – 08:15** → pause 20 s between checks | pause 3 min |
    | Sat, Sun | no fast window | pause 3 min all day |
    """
    wd, t = now.weekday(), now.time()
    if wd in (0, 2, 4):
        return dt.time(6, 25) <= t <= dt.time(7, 15)
    if wd in (1, 3):
        return dt.time(7, 25) <= t <= dt.time(8, 15)
    return False


def alert(title: str, msg: str) -> None:
    print(f"\n*** {title}: {msg} ***\n", flush=True)
    try:
        system = platform.system()
        if system == "Darwin":
            subprocess.run(["osascript", "-e",
                            f'display notification "{msg}" with title "{title}" sound name "Glass"'])
        elif system == "Windows":
            import winsound
            for _ in range(5):
                winsound.Beep(1200, 400)
        else:
            subprocess.run(["notify-send", "-u", "critical", title, msg])
    except Exception:
        pass
    for _ in range(5):
        print("\a", end="", flush=True)
        time.sleep(0.3)


def is_class_disabled(locator) -> bool:
    # The site greys out buttons with a CSS class, not the disabled attribute.
    return "disabled" in (locator.get_attribute("class") or "").split()


def button(app, text: str):
    return app.get_by_role("button", name=re.compile(rf"^\s*{text}\s*$"))


def wait_enabled(page: Page, locator, seconds: float = 10) -> bool:
    for _ in range(int(seconds * 4)):
        if locator.count() and not is_class_disabled(locator.first):
            return True
        page.wait_for_timeout(250)
    return False


def fmt(ts: int) -> str:
    return dt.datetime.fromtimestamp(ts, TZ).strftime("%a %d.%m. %H:%M")


# ------------------------------------------------------------------ slot data
class SlotData:
    """Collects slots from every available-calendar response the page loads."""

    def __init__(self):
        self.days: list[str] = []                   # dates with availability
        self.slots: dict[str, list[tuple[int, str]]] = {}   # date -> [(ts, office)]
        self.got_response = False

    def on_response(self, resp) -> None:
        if "available-calendar" not in resp.url:
            return
        self.got_response = True
        try:
            data = resp.json()
        except Exception:
            return
        days = data.get("availableDays") or []
        self.days = sorted({d["date"] for d in days if d.get("providerIDs")} | set(self.days))
        # Slots are only included for the requested range (usually one day).
        start, end = data.get("slotsStartDate"), data.get("slotsEndDate")
        for d in days:
            if start and end and not (start <= d["date"] <= end):
                continue
            found = []
            for office in d.get("offices") or []:
                oid = str(office.get("officeId"))
                if OFFICE_IDS and oid not in OFFICE_IDS:
                    continue
                found += [(int(ts), oid) for ts in office.get("appointments") or []]
            self.slots[d["date"]] = sorted(found)


def choose_slot(page: Page, app, data: SlotData):
    """Returns (ts, office_id) by the priority rules, or None."""
    now = dt.datetime.now(TZ)
    today = now.date().isoformat()
    earliest_ok = (now + dt.timedelta(minutes=MIN_LEAD_MIN)).timestamp()

    # 1. today, earliest slot you can still reach
    if today in data.days:
        reachable = [s for s in load_day(page, app, data, today) if s[0] >= earliest_ok]
        if reachable:
            return reachable[0]

    # 2. nearest later day, earliest slot (also guards against a slot shortly
    #    after midnight that would still be < 2 h away)
    for day in [d for d in data.days if d > today]:
        reachable = [s for s in load_day(page, app, data, day) if s[0] >= earliest_ok]
        if reachable:
            return reachable[0]
    return None


# ------------------------------------------------------------------ calendar UI
def show_month(page: Page, app, day: dt.date) -> None:
    target = f"{MONTHS_DE[day.month - 1]} {day.year}"
    for _ in range(8):
        header = app.locator("h3").filter(has_text=re.compile(r"\d{4}$")).first
        if header.count() and header.inner_text().strip() == target:
            return
        app.get_by_role("button", name="Nächster Monat").click()
        page.wait_for_timeout(1_000)


def load_day(page: Page, app, data: SlotData, day: str):
    """Make sure slots for `day` are loaded (clicking its tile if needed)."""
    if day in data.slots:
        return data.slots[day]
    d = dt.date.fromisoformat(day)
    show_month(page, app, d)
    tile = app.locator(f".muc-calendar-item[aria-label='{d.day} auswählen']")
    if not tile.count() or "disabled-tile" in (tile.first.get_attribute("class") or ""):
        return []
    tile.first.click()
    for _ in range(40):
        if day in data.slots:
            return data.slots[day]
        page.wait_for_timeout(250)
    return []


def click_slot(page: Page, app, ts: int, office: str) -> bool:
    day = dt.datetime.fromtimestamp(ts, TZ).date()
    show_month(page, app, day)
    tile = app.locator(f".muc-calendar-item[aria-label='{day.day} auswählen']").first
    if "selected" not in (tile.get_attribute("class") or "").split():
        tile.click()
        page.wait_for_timeout(1_500)

    slot = app.locator(f"#provider-{office}-timeslot-{ts}")
    # Times are paged by hour ("Früher" / "Später"): walk forward, then back.
    for direction in ("Später", "Früher"):
        for _ in range(24):
            if slot.count() and slot.first.is_visible():
                slot.first.click()
                return True
            nav = button(app, direction)
            if not nav.count() or is_class_disabled(nav.first):
                break
            nav.first.click()
            page.wait_for_timeout(300)
    return False


# ------------------------------------------------------------------ flow
def start_flow(page: Page, url: str, data: SlotData) -> str:
    """Steps 1 -> 2. Returns 'slots', 'none' or 'error: ...'."""
    page.goto("about:blank")
    page.goto(url, wait_until="networkidle", timeout=60_000)

    try:
        btn = button(page, "Ablehnen")
        btn.wait_for(state="visible", timeout=4_000)
        btn.click()
    except Exception:
        pass  # cookie banner already answered

    app = page.locator(APP)
    try:
        app.get_by_text(re.compile(r"Ich bin kein Bot", re.I)).click(timeout=20_000)
        app.get_by_text(re.compile(r"Erfolgreich überprüft", re.I)).wait_for(timeout=30_000)
    except Exception:
        return "error: bot check failed"

    weiter = button(app, "Weiter")
    if not wait_enabled(page, weiter):
        return "error: 'Weiter' stayed disabled"
    weiter.first.click()

    for _ in range(25):  # wait for the slot data or the "no slot" message
        page.wait_for_timeout(1_000)
        callouts = [c.inner_text() for c in app.locator(".m-callout").all() if c.is_visible()]
        if any(NO_SLOT_RE.search(c) for c in callouts):
            return "none"
        if any(re.search(r"technisches Problem", c, re.I) for c in callouts):
            return "error: site reports a technical problem"
        if data.got_response and app.locator("button.timeslot").count():
            return "slots" if data.days else "none"
    return "error: step 2 did not settle"


def book(page: Page, data: SlotData, details: dict, dry_run: bool) -> str:
    """Steps 2 -> 4 for the best slot. Returns a status string."""
    app = page.locator(APP)
    choice = choose_slot(page, app, data)
    if not choice:
        return "slots exist but none reachable in time"
    ts, office = choice
    log(f"picking {fmt(ts)} (office {office})")

    if not click_slot(page, app, ts, office):
        return "error: could not click the chosen slot"

    weiter = button(app, "Weiter")
    if not wait_enabled(page, weiter):
        return "error: 'Weiter' after slot stayed disabled"
    with page.expect_response(lambda r: "reserve-appointment" in r.url, timeout=20_000) as ri:
        weiter.first.click()
    resp = ri.value
    if not resp.ok or "processId" not in resp.text():
        return f"error: reservation refused (HTTP {resp.status}), slot probably taken"
    log(f"slot HELD on server: {fmt(ts)}")

    # Step 3: contact
    app.locator("#input-firstname").wait_for(timeout=15_000)
    app.locator("#input-firstname").fill(details["first_name"])
    app.locator("#input-lastname").fill(details["last_name"])
    app.locator("#input-mailaddress").fill(details["email"])
    if details.get("phone"):
        # The site accepts only "+" and digits (no spaces, dashes, brackets).
        app.locator("#input-telephonenumber").fill(re.sub(r"[^\d+]", "", details["phone"]))
    try:
        with page.expect_response(lambda r: "update-appointment" in r.url, timeout=10_000) as ri:
            button(app, "Weiter").first.click()
    except Exception:
        errors = app.get_by_text(re.compile(r"entspricht nicht|bitte geben sie|pflichtfeld|ungültig",
                                            re.I)).all_inner_texts()
        return "error: contact form rejected: " + (" | ".join(errors) or "no response")
    if not ri.value.ok:
        return f"error: contact step refused (HTTP {ri.value.status})"

    # Step 4: overview
    box = app.locator("#checkbox-electronic-communication")
    box.wait_for(state="attached", timeout=15_000)
    if not box.is_checked():
        box.check(force=True)
    final = button(app, "Termin reservieren")
    if not wait_enabled(page, final):
        return "error: 'Termin reservieren' stayed disabled"

    if dry_run:
        return f"DRY RUN: everything ready for {fmt(ts)}; final button NOT clicked"

    with page.expect_response(lambda r: "api/citizen" in r.url
                              and r.request.method == "POST", timeout=30_000) as ri:
        final.first.click()
    page.wait_for_timeout(5_000)
    log(f"final call: {ri.value.request.method} {ri.value.url.split('?')[0]} "
        f"-> HTTP {ri.value.status}")
    if not ri.value.ok:
        return f"error: final booking refused (HTTP {ri.value.status})"
    shown = " | ".join(c.inner_text().strip().replace("\n", " ")
                       for c in app.locator(".m-callout, h2").all() if c.is_visible())
    log(f"page says: {shown[:400]}")
    return f"BOOKED {fmt(ts)}: OPEN YOUR E-MAIL AND CLICK THE ACTIVATION LINK WITHIN 30 MIN"


def main() -> None:
    test_mode = "--test" in sys.argv
    url = TEST_URL if test_mode else EMERGENCY_URL
    dry_run = ("--book" not in sys.argv) if test_mode else DRY_RUN

    details = None
    if DETAILS_FILE.exists():
        details = json.loads(DETAILS_FILE.read_text())
    elif test_mode:
        details = {"first_name": "Test", "last_name": "Test", "email": "test@example.com"}
    log(f"mode={'TEST' if test_mode else 'EMERGENCY'} dry_run={dry_run} "
        f"auto-book={'yes' if details else 'NO (no booking_details.json, alert only)'}")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=bool(__import__("os").environ.get("HEADLESS")))
        page = browser.new_page(locale="de-DE", viewport={"width": 1280, "height": 1000})
        current = {"data": SlotData()}
        page.on("response", lambda r: current["data"].on_response(r))
        while True:
            data = current["data"] = SlotData()

            try:
                result = start_flow(page, url, data)
            except Exception as e:
                result = f"error: {e.__class__.__name__}"
            log(result if result != "slots" else f"slots on days: {', '.join(data.days)}")

            if result == "slots":
                if not details:
                    alert("SLOT FOUND", "Book it now in the open browser window!")
                    input("Press Enter to keep watching, Ctrl+C to quit...")
                    continue
                try:
                    outcome = book(page, data, details, dry_run)
                except Exception as e:
                    outcome = f"error during booking: {e.__class__.__name__}: {e}"
                log(outcome)
                shot = f"booking_{dt.datetime.now():%Y%m%d_%H%M%S}.png"
                page.screenshot(path=shot, full_page=True)

                if outcome.startswith(("BOOKED", "DRY RUN")):
                    alert("BOOKED" if outcome.startswith("BOOKED") else "READY (dry run)",
                          f"{outcome} - check browser & e-mail (screenshot {shot})")
                    input("Browser left open. Press Enter to quit...")
                    break
                if "taken" in outcome or "could not click" in outcome:
                    continue  # someone was faster: try again right away
                alert("CHECK PAGE", f"{outcome} (screenshot {shot})")
                input("Press Enter to keep watching, Ctrl+C to quit...")
                continue

            time.sleep(FAST_SECONDS if in_release_window(dt.datetime.now(TZ)) else SLOW_SECONDS)
        browser.close()


if __name__ == "__main__":
    main()
