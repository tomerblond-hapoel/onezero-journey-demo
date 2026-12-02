"""Journey engine: decides, day by day, what one customer receives.

Everything it knows comes from journey.json, the same file the slides and mockups
are built from. The engine adds only the logic a journey tool would run:
time rules (send window, Shabbat, holidays, the rest day), the one-message-a-day cap,
conditions on what the customer already did, reactions to events, and the exits.

It is a state machine, not a calendar: every morning it looks at what the customer
did (deposit, card, wallet started, app visits, push on or off, exit events) and only
then picks at most one outgoing message and one pop-up.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

JOURNEY = json.loads((Path(__file__).parent / "journey.json").read_text(encoding="utf-8"))
RULES = JOURNEY["rules"]
PLACEHOLDER = re.compile(r"{{\s*([a-z_]+)\s*(?:\|([^}]*))?}}")
APP_OPEN_TIME = dt.time(19, 0)       # assumption: an active customer opens the app once a day in the evening
ACTION_TIME = dt.time(20, 30)        # assumption: the customer acts in the evening, after that day's message
EXIT_CHECK_TIME = dt.time(8, 30)     # exit events are checked before the day's first send
DELIVERY_TIME = dt.time(12, 0)       # the courier's "delivered" event
WEEKDAYS_HE = ["שני", "שלישי", "רביעי", "חמישי", "שישי", "שבת", "ראשון"]
EXIT_HE = {x["id"]: x["he"] for x in JOURNEY["exits"]["immediate"]}


def t(hhmm: str) -> dt.time:
    h, m = hhmm.split(":")
    return dt.time(int(h), int(m))


@dataclass
class Customer:
    join: dt.datetime                      # when the account was opened (day 0)
    phone: str = "ios"                     # ios | android
    plan: str = "one"                      # zero | one | one_plus
    first_name: str | None = "דנה"
    push_at_start: bool = False            # already allowed notifications while opening the account
    allows_push_on_popup: bool = True      # says yes when the pop-up asks
    marketing_consent: bool = False        # agreed to marketing messages (spam law, section 30A)
    sms_ok: bool = True                    # False = asked not to get SMS: everything goes by short email
    deposit_day: int | None = None         # day of the first deposit, None = never in 7 days
    card_day: int | None = None            # day of the first card transaction
    card_delivered_day: int = 4            # the brief: 3-5 days
    variant: str = "A"                     # A = card first, B = deposit first
    group: str = "treatment"               # treatment | control
    holidays: tuple[dt.date, ...] = ()
    # --- scenario layer
    app_active: bool = True                # True: opens the app every evening. False: never again after day 0
    deposit_at_open: bool = False          # already deposited during the account opening
    deposit_started_day: int | None = None # started a deposit that hasn't landed (ניוד, salary letter, transfer on its way)
    push_off_day: int | None = None        # turned notifications off in the middle of the journey
    exit_event: str | None = None          # opt_out | complaint | fraud | restricted
    exit_day: int = 3

    def __post_init__(self):
        # Couriers don't deliver on Shabbat: a delivery that would fall on a Saturday comes on Sunday.
        if (self.join.date() + dt.timedelta(days=self.card_delivered_day)).weekday() == 5:
            self.card_delivered_day += 1


@dataclass
class Event:
    day: int
    when: dt.datetime
    kind: str          # outgoing | popup | action | reaction | info | skip | exit
    channel: str = ""
    msg_id: str = ""
    goal: str = ""
    content: dict = field(default_factory=dict)
    note: str = ""


# ---------------------------------------------------------------- time rules
def is_quiet(when: dt.datetime, holidays: tuple[dt.date, ...] = ()) -> bool:
    """Friday 12:00 to Sunday 09:00, and the same shape around every holiday:
    the eve from 12:00, the whole holiday, and the next morning until 09:00."""
    q = RULES["quiet"]
    wd, tm = when.weekday(), when.time()
    if wd == q["from_weekday"] and tm >= t(q["from_time"]):
        return True
    if wd == 5:  # Saturday
        return True
    if wd == q["to_weekday"] and tm < t(q["to_time"]):
        return True
    d = when.date()
    for h in holidays:
        if d == h:
            return True
        if d == h - dt.timedelta(days=1) and tm >= t(q["from_time"]):
            return True
        if d == h + dt.timedelta(days=1) and tm < t(q["to_time"]):
            return True
    return False


def send_slot(date: dt.date, base: dt.time, earliest: dt.datetime | None,
              holidays: tuple[dt.date, ...]) -> dt.datetime | None:
    """The time a message may go out on this date, or None if the day has no legal slot."""
    w_from, w_to = t(RULES["send_window"]["from"]), t(RULES["send_window"]["to"])
    cand = dt.datetime.combine(date, max(base, w_from))
    if earliest and cand < earliest:
        cand = earliest
    if cand.time() > w_to:
        return None
    if is_quiet(cand, holidays):
        # On a Friday (or a holiday eve) an afternoon message moves to the morning, if that is still possible.
        morning = dt.datetime.combine(date, t(RULES["friday_send_time"]))
        if (not earliest or morning >= earliest) and not is_quiet(morning, holidays) and morning.time() >= w_from:
            return morning
        return None
    return cand


# ---------------------------------------------------------------- content
def fill(text: str, c: Customer, marketing_ok: bool = True) -> str:
    """marketing_ok=False: lines marked as marketing fall back to their (empty) fallback."""
    def value(name: str, fallback: str | None) -> str:
        ph = JOURNEY["placeholders"].get(name, {})
        if ph.get("marketing") and not marketing_ok:
            return fallback if fallback is not None else ""
        if name == "first_name":
            v = c.first_name
        elif name == "wallet":
            v = ph.get(c.phone)
        elif name in ("plan_benefit", "fx_line"):
            v = ph.get(c.plan)
        else:
            v = None
        if v:
            return v
        return fallback if fallback is not None else "{{MISSING:" + name + "}}"

    out = PLACEHOLDER.sub(lambda m: value(m.group(1), m.group(2)), text)
    out = out.replace("ל-הארנק", "לארנק").replace("ל-ארנק", "לארנק").replace("ב-הארנק", "בארנק")  # Hebrew prefix on the no-wallet fallback
    out = out.replace("היי ,", "היי,")  # no first name: "היי," on its own
    out = re.sub(r"[ \t]{2,}", " ", out)  # collapse spaces, but keep line breaks (the SMS signature)
    return re.sub(r"[ \t]*\n[ \t]*", "\n", out).strip()


def render(obj, c: Customer, marketing_ok: bool = True):
    if isinstance(obj, str):
        return fill(obj, c, marketing_ok)
    if isinstance(obj, list):
        return [render(x, c, marketing_ok) for x in obj]
    if isinstance(obj, dict):
        return {k: render(v, c, marketing_ok) for k, v in obj.items()}
    return obj


def build_link(lk: dict, channel: str, msg_id: str) -> dict:
    """Deep link for the app, a universal web link with UTM tags for tracking."""
    L = JOURNEY["links"]
    utm = L["utm"].format(channel=channel, id=msg_id)
    return {"screen_he": lk["screen_he"], "app": L["app"].format(path=lk["path"]),
            "url": L["web"].format(path=lk["path"]) + "?" + utm}


def short_email(push: dict) -> dict:
    """The same message as the push, as a short email, for a customer without push (and without SMS).
    An email opens with the name and the button carries the action, so the push's closing arrow goes."""
    w = next(x for x in JOURNEY["outgoing"] if x["id"] == "welcome")["email"]
    body = "היי {{first_name|}}, " + push["body"].removesuffix("←").rstrip()
    body += "" if body.endswith((".", "?")) else "."
    return {"subject": push["title"], "preheader": "", "headline": push["title"], "intro": body,
            "steps": [], "cta": "לפתיחת האפליקציה בנייד", "help": w["help"], "footer": w["footer"]}


# ---------------------------------------------------------------- the journey
def window(step: dict, c: Customer) -> tuple[int, int]:
    if "window_by_variant" in step:
        return tuple(step["window_by_variant"][c.variant])
    if "window_from_event" in step:
        a, b = step["window_from_event"]
        return c.card_delivered_day + a, c.card_delivered_day + b
    return tuple(step["window"])


def opens_at_night(c: Customer) -> bool:
    """Opened after the day's send window (from 20:00): nothing goes out on day 0, the welcome waits for 09:00."""
    return c.join.time() > t(RULES["send_window"]["to"])


def is_rest_day(c: Customer, d: int) -> bool:
    """Day 3 is a quiet day, unless Shabbat already gave the customer a break in days 0-4, or the customer opened
    at night, so day 0 already passed without a message (V12.1: no welcome email at night)."""
    if d not in RULES["rest_days"] or opens_at_night(c):
        return False
    return not any((c.join.date() + dt.timedelta(days=k)).weekday() == 5 for k in range(0, 5))


def condition_ok(cond: str, s: dict) -> bool:
    return {
        "always": True,
        "card_missing": not s["card"],
        "card_only_missing": s["deposit"] and not s["card"],   # deposited, card still open
        "deposit_missing": not s["deposit"] and not s.get("deposit_started"),
        "any_missing": not (s["card"] and s["deposit"]),
        "push_not_allowed": not s["push"],
    }[cond]


def missing_key(s: dict) -> str:
    if not s["card"] and not s["deposit"]:
        return "both"
    return "deposit" if not s["deposit"] else "card"


def pick_text(step: dict, state: dict, date: dt.date) -> dict:
    """The default text, or a variant: 'paid' (paid with the card before depositing; used once, on the first
    deposit ask after the payment) beats 'friday' (shopping for Shabbat)."""
    v = step.get("variants", {})
    if state["card"] and not state.get("paid_sent") and "paid" in v:
        return {**step, **v["paid"]}
    if date.weekday() == 4 and "friday" in v:
        return {**step, **v["friday"]}
    return step


def welcome_email(step: dict, state: dict) -> dict:
    """The welcome lists only the steps still open; a customer who deposited at opening sees the card alone."""
    e = dict(step["email"])
    e["steps"] = [s for s in e["steps"] if not state[s["goal"]]]
    e.update(e.pop("by_missing", {}).get(missing_key(state), {}))
    return e


def run(c: Customer) -> list[Event]:
    events: list[Event] = []
    state = {"card": False, "deposit": c.deposit_at_open, "push": c.push_at_start}
    sent: set[str] = set()
    shown: set[str] = set()
    sms_used = 0
    E = events.append
    E(Event(0, c.join, "info", note="החשבון נפתח. נכנסים למסע" + (" (קבוצת ביקורת)" if c.group == "control" else "")))
    if c.deposit_at_open:
        E(Event(0, c.join, "reaction", goal="deposit",
                note="בדיקה בכניסה: הלקוח כבר הפקיד בפתיחה. מתחיל ישר במסלול הכרטיס"))

    for d in range(0, 8):
        date = c.join.date() + dt.timedelta(days=d)
        earliest = c.join if d == 0 else None
        if c.deposit_started_day is not None and d == c.deposit_started_day + 1 and not state["deposit"]:
            state["deposit_started"] = True  # the money is on its way: no more deposit asks

        # Exit events are checked first: nothing from the journey goes out after them.
        if c.exit_event and d == c.exit_day:
            at = max(c.join, dt.datetime.combine(date, EXIT_CHECK_TIME))
            E(Event(d, at, "exit", note=f"יציאה מיידית: {EXIT_HE[c.exit_event]}. שום הודעה מהמסע אחרי זה"))
            return sorted(events, key=lambda e: e.when)

        if c.push_off_day == d:
            # From this day on push is off, and we don't ask again: someone who turned it off chose to.
            shown.add("popup_push_permission")
            if state["push"]:
                state["push"] = False
                E(Event(d, max(c.join, dt.datetime.combine(date, dt.time(8, 0))), "reaction",
                        note="הלקוח כיבה התראות: עובר לסולם (מייל קצר, ו-SMS רק לבקשות ההפקדה). לא מבקשים שוב"))

        if c.deposit_started_day == d and not state["deposit"]:
            E(Event(d, dt.datetime.combine(date, ACTION_TIME), "reaction", goal="deposit",
                    note="התחיל הפקדה שעוד לא הגיעה (ניוד או העברה בדרך): בקשות ההפקדה נעצרות"))
        if d == c.card_delivered_day:
            E(Event(d, dt.datetime.combine(date, DELIVERY_TIME), "info",
                    note="הכרטיס הפיזי נמסר (הדואר מדווח על המסירה)"))

        def popups():
            # In-app pop-up: at most one a day, only when the customer opens the app, paused in quiet hours.
            if d > 0 and not c.app_active:
                return
            open_at = c.join if d == 0 else dt.datetime.combine(date, APP_OPEN_TIME)
            if RULES["popups_pause_in_quiet"] and is_quiet(open_at, c.holidays):
                return
            cands = []
            for i, p in enumerate(JOURNEY["popups"]):
                a, b = window(p, c) if ("window_from_event" in p or "window_by_variant" in p) else tuple(p["window"])
                if p["id"] in shown or not (a <= d <= b) or not condition_ok(p["condition"], state):
                    continue
                cands.append(((p["priority"], b, i), p))
            if not cands:
                return
            p = min(cands, key=lambda x: x[0])[1]
            shown.add(p["id"])
            content = render(p, c)
            content["link"] = build_link(p["link"], "popup", p["id"])
            E(Event(d, open_at, "popup", "popup", p["id"], p["goal"], content))
            if p["id"] == "popup_push_permission" and c.allows_push_on_popup:
                state["push"] = True
                E(Event(d, open_at, "reaction", note="הלקוח אישר התראות: מעכשיו פוש"))

        def outgoing():
            # At most one a day. Order: real event, then must-send, then the one closest to expiring.
            # On Friday morning a card message goes first (shopping for Shabbat).
            rest = is_rest_day(c, d)
            cands = []
            for i, s in enumerate(JOURNEY["outgoing"]):
                a, b = window(s, c)
                if s["id"] in sent or not (a <= d <= b) or not condition_ok(s["condition"], state):
                    continue
                if c.group == "control" and s["id"] != "welcome":
                    continue  # the control group gets only the welcome email (what every new account gets anyway)
                is_event = s["trigger"].startswith("event")
                if rest and not is_event:
                    continue  # rest day: only real events
                friday_card = date.weekday() == 4 and s["goal"] == "card"
                # The last ask for a goal, on its last day, beats even an event (the event still shows as a pop-up).
                # "Last day" = the last day it can still go out: if the rest of its window is Shabbat, today is it.
                last_day = s.get("last_ask") and all(
                    send_slot(c.join.date() + dt.timedelta(days=k), t(s["send_time"]) if s["send_time"] != "now"
                              else t(RULES["send_window"]["from"]), None, c.holidays) is None
                    for k in range(d + 1, b + 1))
                first = -1 if last_day else 0 if is_event else 1 if s.get("must_send") else 2
                rank = (first, 0 if friday_card else 1, b, i)
                cands.append((rank, s))
            # A real event still has tomorrow; a message whose window ends today does not. That one goes first,
            # and the event waits a day (the pop-up tells the news in the app the same evening).
            expiring = any(r[0] > 0 and window(x, c)[1] == d and not x["trigger"].startswith("event") for r, x in cands)
            cands = [((3,) + r[1:], x) if (expiring and r[0] == 0 and window(x, c)[1] > d) else (r, x) for r, x in cands]
            timed = []
            for rank, s in sorted(cands, key=lambda x: x[0]):
                base = c.join.time() if s["send_time"] == "now" and d == 0 else (
                    t(RULES["send_window"]["from"]) if s["send_time"] == "now" else t(s["send_time"]))
                floor = earliest
                if s["trigger"] == "event:card_delivered" and d == c.card_delivered_day:
                    floor = dt.datetime.combine(date, DELIVERY_TIME)  # never before the event itself
                slot = send_slot(date, base, floor, c.holidays)
                if s["id"] == "welcome" and d == 0 and RULES.get("welcome_any_hour") and not is_quiet(c.join, c.holidays):
                    slot = c.join  # the welcome email confirms what the customer just did: it goes out at once, even at night
                if slot is not None:  # no legal slot today (e.g. Friday afternoon): not a candidate today
                    timed.append((s, slot))
            # Decisions happen in real time. On the delivery day, a message whose slot comes before the
            # delivery is decided without knowing about it; the "card arrived" push then waits for the
            # next allowed day (its window is two days), and that evening's pop-up carries the news.
            phases = [timed]
            if d == c.card_delivered_day:
                known_at = dt.datetime.combine(date, DELIVERY_TIME)
                phases = [[x for x in timed if x[1] < known_at and not x[0]["trigger"].startswith("event")],
                          [x for x in timed if x[1] >= known_at]]
            for phase in phases:
                for s, slot in phase:
                    # A pop-up on the same goal earlier that day does not block the push: the push reaches
                    # the customer outside the app, the pop-up only inside it (reviewer's call, 1 Dec).
                    return send(s, slot)

        def send(s: dict, slot: dt.datetime):
            nonlocal sms_used
            if s["channel"] == "email":
                channel, payload = "email", welcome_email(s, state) if s["id"] == "welcome" else s["email"]
            else:
                src = pick_text(s, state, date)
                # Ladder: push if allowed; else SMS only where the step has one (deposit asks), at most two
                # in the journey; else a short email built from the push text.
                if state["push"]:
                    channel, payload = "push", src["push"]
                elif "sms" in src and c.sms_ok and sms_used < RULES["max_sms_per_journey"]:
                    channel, payload = "sms", src["sms"]
                    sms_used += 1
                else:
                    channel, payload = "email", short_email(src["push"])
                    if "email_subject" in s:  # the email version may need its own subject line
                        payload = {**payload, "subject": s["email_subject"], "headline": s["email_subject"]}
                if channel != "sms" and src.get("push") is s.get("variants", {}).get("paid", {}).get("push"):
                    state["paid_sent"] = True  # the 'paid first' wording goes out once
            sent.add(s["id"])
            # Outgoing channels carry marketing lines only with consent (spam law); in-app surfaces always may.
            content = render(payload, c, marketing_ok=c.marketing_consent)
            eng = JOURNEY["engagement"]
            # A quiet customer gets the chat help line in emails; a push stays one line with one action.
            if not c.app_active and d >= eng["quiet_help_from_day"] and channel == "email":
                content["help"] = eng["quiet_help_line"]
            if channel != "sms":
                content["link"] = build_link(s["link"], channel, s["id"])
            E(Event(d, slot, "outgoing", channel, s["id"], s["goal"], content))

        if c.group == "control":
            outgoing()  # welcome email only (filtered inside); no pop-ups, banner steps or later messages
        if c.group == "treatment":
            # Day 0: the pop-up comes first (part of the opening session). Later days: the message goes
            # out during the day and the pop-up waits for the evening app visit.
            if d == 0:
                popups(); outgoing()
            else:
                outgoing(); popups()

        # The customer's own actions happen in the evening, after that day's message.
        act_at = max(dt.datetime.combine(date, ACTION_TIME), c.join + dt.timedelta(minutes=5))
        if c.card_day == d and not state["card"]:
            state["card"] = True
            E(Event(d, act_at, "action", goal="card", note="עסקה ראשונה בכרטיס"))
            if not state["deposit"]:
                E(Event(d, act_at, "reaction", goal="card",
                        note="בתוך האפליקציה: 'העסקה הראשונה עברה'. הבאנר עובר להפקדה, והודעות הכרטיס נעצרות"))
        if c.deposit_day == d and not state["deposit"]:
            state["deposit"] = True
            E(Event(d, act_at, "action", goal="deposit", note="הפקדה ראשונה"))
            if not state["card"]:
                E(Event(d, act_at, "reaction", goal="deposit",
                        note="בתוך האפליקציה: 'הכסף נכנס'. הבאנר עובר לכרטיס, והודעות ההפקדה נעצרות"))
        if state["card"] and state["deposit"]:
            E(Event(d, act_at, "exit", note="שתי המטרות הושגו: הבאנר מברך, ויוצאים מהמסע"))
            return sorted(events, key=lambda e: e.when)

    nj = JOURNEY["exits"]["next_journey"]
    nxt = nj["no_deposit"] if not state["deposit"] else nj["deposit_no_card"] if not state["card"] else ""
    end = dt.datetime.combine(c.join.date() + dt.timedelta(days=7), dt.time(23, 59))
    E(Event(7, end, "exit", note="סוף יום 7. " + nxt))
    return sorted(events, key=lambda e: e.when)


def banner_state(card: bool, deposit: bool) -> dict:
    key = "both_done" if card and deposit else "card_done" if card else "deposit_done" if deposit else "none_done"
    return {"key": key, **JOURNEY["banner"]["states"][key], "link": JOURNEY["banner"]["link_by_state"][key]}


def placeholder_problems() -> list[str]:
    """Every placeholder in every text must carry a fallback, or a customer could see a hole."""
    problems = []

    def walk(obj, path):
        if isinstance(obj, str):
            for m in PLACEHOLDER.finditer(obj):
                if m.group(2) is None:
                    problems.append(f"{path}: {{{{{m.group(1)}}}}} has no fallback")
        elif isinstance(obj, dict):
            for k, v in obj.items():
                walk(v, f"{path}.{k}")
        elif isinstance(obj, list):
            for i, v in enumerate(obj):
                walk(v, f"{path}[{i}]")

    for key in ("outgoing", "popups", "banner"):
        walk(JOURNEY[key], key)
    return problems
