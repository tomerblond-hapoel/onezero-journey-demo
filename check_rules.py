"""Pre-launch check: run the journey for every kind of customer and prove the rules hold.

    python3 check_rules.py

Part 1 covers every join weekday and time, push yes/no, phones and plans, both A/B
variants, every day the customer might deposit or pay (or never), every day the plastic
card might arrive, marketing consent, SMS opt-out, active vs quiet customers, treatment
and control. Part 2 adds the scenarios: exit events on every day, push turned off on
every day, a deposit made at account opening. Part 3: a holiday.
Exits with code 1 if any rule breaks, so it can block a launch.
"""
from __future__ import annotations

import datetime as dt
import itertools
import re
import sys

from engine import JOURNEY, RULES, Customer, placeholder_problems, run


def is_quiet(when: dt.datetime, holidays: tuple[dt.date, ...] = ()) -> bool:
    """Written again here on purpose, not imported from the engine: if the engine's
    time logic has a bug, an imported copy would share it and the check would pass."""
    wd, h = when.weekday(), when.hour + when.minute / 60
    if (wd == 4 and h >= 12) or wd == 5 or (wd == 6 and h < 9):
        return True
    d = when.date()
    return any(d == x or (d == x - dt.timedelta(days=1) and h >= 12) or (d == x + dt.timedelta(days=1) and h < 9)
               for x in holidays)


GOAL_OF = {s["id"]: s["goal"] for s in JOURNEY["outgoing"]}
EVENT_MSGS = {s["id"] for s in JOURNEY["outgoing"] if s["trigger"].startswith("event")}
W_FROM = dt.time(*map(int, RULES["send_window"]["from"].split(":")))
W_TO = dt.time(*map(int, RULES["send_window"]["to"].split(":")))
MONDAY = dt.date(2026, 12, 7)  # any week works; the loop shifts the join weekday
LONG_NUMBER = re.compile(r"\d{5,}|\d{2,3}[- ]\d{3}[- ]?\d{3,}")  # looks like an account number

# Every value of a placeholder marked as marketing (plan benefit, FX line, campaign slot).
MARKETING_VALUES = [v for ph in JOURNEY["placeholders"].values() if ph.get("marketing")
                    for k, v in ph.items() if k not in ("marketing", "he", "fallback") and isinstance(v, str) and v]


EMOJI = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]")
SMS_SIGNATURE = "\n\nבברכה,\nבנק ONE ZERO"
PAID_FIRST = {o["id"]: o["variants"]["paid"]["push"]["title"] for o in JOURNEY["outgoing"]
              if "paid" in o.get("variants", {})}


def check(c: Customer) -> list[str]:
    ev = run(c)
    errs = []
    out = [e for e in ev if e.kind == "outgoing"]
    pops = [e for e in ev if e.kind == "popup"]
    exit_at = next(e.when for e in ev if e.kind == "exit")
    day_start = lambda d: dt.datetime.combine(c.join.date() + dt.timedelta(days=d), dt.time(0, 0))
    done_dep = lambda d: (c.deposit_at_open or (c.deposit_day is not None and d > c.deposit_day)
                          or (c.deposit_started_day is not None and d > c.deposit_started_day))
    done_card = lambda d: c.card_day is not None and d > c.card_day

    per_day = {}
    sms = 0
    paid_seen = False
    for e in out:
        per_day[e.when.date()] = per_day.get(e.when.date(), 0) + 1
        g = GOAL_OF[e.msg_id]
        text = str(e.content)
        if is_quiet(e.when, c.holidays):
            errs.append(f"sent in quiet hours: {e.msg_id} at {e.when:%a %H:%M}")
        night_welcome = e.msg_id == "welcome" and e.day == 0 and e.when == c.join and RULES.get("welcome_any_hour")
        if not night_welcome and not (W_FROM <= e.when.time() <= W_TO):
            errs.append(f"sent outside 09:00-20:00: {e.msg_id} at {e.when:%H:%M}")
        if e.channel not in RULES["outgoing_channels"]:
            errs.append(f"channel not allowed: {e.channel}")
        if e.when > exit_at:
            errs.append(f"sent after exit: {e.msg_id}")
        if (g == "card" and done_card(e.day)) or (g == "deposit" and done_dep(e.day)):
            errs.append(f"asked for a goal already done: {e.msg_id} on day {e.day}")
        shabbat_break = any((c.join.date() + dt.timedelta(days=k)).weekday() == 5 for k in range(0, 5))
        # Opened at night: day 0 passes without any message, which is the customer's quiet day
        shabbat_break = shabbat_break or c.join.time() > W_TO
        if e.day in RULES["rest_days"] and not shabbat_break and e.msg_id not in EVENT_MSGS:
            errs.append(f"scheduled message on the rest day: {e.msg_id}")
        if e.day == 7 and g != "card":
            errs.append(f"day 7 message that is not about the card: {e.msg_id}")
        delivered_at = dt.datetime.combine(c.join.date() + dt.timedelta(days=c.card_delivered_day), dt.time(12, 0))
        if e.msg_id in EVENT_MSGS and e.when < delivered_at:
            errs.append(f"event message before the event: {e.msg_id}")
        if e.channel == "push":
            # House style (ONE ZERO's own pushes): one line ending with the arrow, no full stop, no name, no emoji
            body, title = e.content.get("body", ""), e.content.get("title", "")
            if not body.endswith("←") or body.rstrip("← ").endswith(".") or "היי" in body or EMOJI.search(title + body):
                errs.append(f"push not in house style: {e.msg_id}")
        if e.msg_id in PAID_FIRST and e.channel != "sms":
            # Paid with the card before depositing: the FIRST deposit ask after it celebrates the payment, once
            is_paid = PAID_FIRST[e.msg_id] in (e.content.get("title"), e.content.get("subject"))
            if is_paid != (done_card(e.day) and not paid_seen):
                errs.append(f"deposit ask without the right 'paid first' wording: {e.msg_id} on day {e.day}")
            paid_seen |= is_paid
        if e.channel == "sms":
            sms += 1
            if not e.content.get("body", "").endswith(SMS_SIGNATURE):
                errs.append(f"SMS without the bank's signature: {e.msg_id}")
            # SMS = a call to action with exactly one deep link, on the bank's own domain, to the message's screen
            # (Tomer, 2 Dec): it opens the app on that screen and never asks for a code or details
            body = e.content.get("body", "")
            links = re.findall(r"[\w.-]+\.[a-z]{2,}/[^\s'\"]*", body)
            if links != ["onezerobank.com/app/account"] or any(x in text for x in ("http", "www", "app://")):
                errs.append(f"SMS without its one deep link to the account screen, or with another link: {e.msg_id}")
            if not c.sms_ok:
                errs.append(f"SMS to a customer who asked for none: {e.msg_id}")
            if g != "deposit":
                errs.append(f"SMS for something other than the deposit: {e.msg_id}")
        else:
            lk = e.content.get("link", {})
            if f"utm_content={e.msg_id}" not in lk.get("url", "") or not lk.get("app"):
                errs.append(f"message without a tracked link: {e.msg_id}")
        if e.channel == "push" and c.push_off_day is not None and e.day >= c.push_off_day:
            errs.append(f"push after the customer turned push off: {e.msg_id}")
        if e.channel in ("push", "sms") and LONG_NUMBER.search(text):
            errs.append(f"account-like number in {e.channel}: {e.msg_id}")
        if not c.marketing_consent and any(v and v in text for v in MARKETING_VALUES):
            errs.append(f"marketing line without consent: {e.msg_id}")
        if "MISSING" in text:
            errs.append(f"placeholder without value: {e.msg_id}")
    errs += [f"{n} outgoing messages on {d}" for d, n in per_day.items() if n > RULES["max_outgoing_per_day"]]
    if sms > RULES["max_sms_per_journey"]:
        errs.append(f"{sms} SMS in the journey")

    pop_days = {}
    for p in pops:
        pop_days[p.when.date()] = pop_days.get(p.when.date(), 0) + 1
        if RULES["popups_pause_in_quiet"] and is_quiet(p.when, c.holidays):
            errs.append(f"pop-up in quiet hours: {p.msg_id}")
        if p.when > exit_at:
            errs.append(f"pop-up after exit: {p.msg_id}")
        if not c.app_active and p.day > 0:
            errs.append(f"pop-up for a customer who never opened the app: {p.msg_id}")
        if (p.goal == "deposit" and done_dep(p.day)) or (p.goal == "card" and done_card(p.day)):
            errs.append(f"pop-up for a goal already done: {p.msg_id}")
        if "utm_content=" + p.msg_id not in p.content.get("link", {}).get("url", ""):
            errs.append(f"pop-up without a tracked link: {p.msg_id}")
    errs += [f"{n} pop-ups on {d}" for d, n in pop_days.items() if n > RULES["max_popups_per_day"]]

    if c.exit_event:
        cut = max(c.join, day_start(c.exit_day))
        if any(e.when >= cut for e in out + pops):
            errs.append(f"message after the exit event ({c.exit_event})")
    if c.group == "control" and (pops or any(e.msg_id != "welcome" for e in out)):
        errs.append("control group received journey messages beyond the welcome email")
    if c.group == "treatment" and not c.exit_event and not any(e.msg_id == "welcome" for e in out):
        # Allowed only if the customer finished both goals before the first legal slot.
        if exit_at.date() > c.join.date() + dt.timedelta(days=3):
            errs.append("welcome never sent")
    return errs


def customers():
    """Part 1: every customer profile x every day the customer might act."""
    joins = [dt.time(8, 0), dt.time(11, 0), dt.time(15, 30), dt.time(21, 30)]
    days = [None, 0, 1, 2, 3, 4, 5, 6, 7]
    # phone, plan and consent change only the words; these four profiles cover every text path,
    # including a plan with marketing lines and no consent.
    profiles = [("ios", "one", False), ("android", "one_plus", True), ("android", "zero", False), ("ios", "one_plus", False)]
    for wd, jt, push, allow, prof, variant, dep, card, deliv, sms_ok, active in itertools.product(
            range(7), joins, (False, True), (False, True), profiles, ("A", "B"), days, days, (3, 4, 5),
            (True, False), (True, False)):
        if push and not allow:
            continue  # allows_push_on_popup does not matter when push is already on
        phone, plan, consent = prof
        join = dt.datetime.combine(MONDAY + dt.timedelta(days=wd), jt)
        yield Customer(join=join, phone=phone, plan=plan, first_name=None if plan == "zero" else "דנה",
                       push_at_start=push, allows_push_on_popup=allow, deposit_day=dep, card_day=card,
                       card_delivered_day=deliv, variant=variant, marketing_consent=consent, sms_ok=sms_ok,
                       app_active=active)
    # Control: it must simply receive nothing.
    for wd, jt, dep, card in itertools.product(range(7), joins, days, days):
        yield Customer(join=dt.datetime.combine(MONDAY + dt.timedelta(days=wd), jt), deposit_day=dep,
                       card_day=card, group="control")


def scenarios():
    """Part 2: events in the middle of the journey, on every day they could happen."""
    base = itertools.product(range(7), (dt.time(11, 0), dt.time(21, 30)), ("start", "popup", "never"), ("A", "B"),
                             (None, 2, 6), (None, 1, 5), (3, 5), (True, False))
    extras = ([{"exit_event": x, "exit_day": d} for x in ("opt_out", "complaint", "fraud", "restricted") for d in range(8)]
              + [{"push_off_day": d} for d in range(8)]
              + [{"deposit_started_day": d} for d in range(7)]
              + [{"deposit_at_open": True}])
    for (wd, jt, push, variant, dep, card, deliv, active), ex in itertools.product(base, extras):
        if ex.get("deposit_at_open") and dep is not None:
            continue
        yield Customer(join=dt.datetime.combine(MONDAY + dt.timedelta(days=wd), jt),
                       push_at_start=push == "start", allows_push_on_popup=push != "never", variant=variant,
                       deposit_day=dep, card_day=card, card_delivered_day=deliv, app_active=active, **ex)


# Text lengths: Hebrew SMS is UCS-2, so 70 characters is one segment. Push and email limits follow the
# lock-screen / inbox guidance (Braze, Litmus). Checked with a long first name and the quiet-customer help line.
LONG_NAME, WALLET = "אלכסנדרה", "Google Pay"
# Push in ONE ZERO's own style: a short hook title and ONE line of action. SMS: up to 3 Hebrew segments (67 each).
LIMITS = {"sms.body": 201, "push.title": 40, "push.body": 70, "email.subject": 45, "email.preheader": 90}


def length_problems() -> list[str]:
    import re
    def fill(t: str) -> str:
        t = re.sub(r"\{\{first_name\|[^}]*\}\}", LONG_NAME, t)
        t = re.sub(r"\{\{wallet\|[^}]*\}\}", WALLET, t)
        return re.sub(r"\{\{[a-z_]+\|([^}]*)\}\}", r"\1", t)
    out = []
    for o in JOURNEY["outgoing"]:
        blocks = [("", o)] + [(f" ({k})", v) for k, v in o.get("variants", {}).items()]
        for tag, b in blocks:
            for ch in ("push", "sms", "email"):
                for field in ("title", "body", "subject", "preheader"):
                    key = f"{ch}.{field}"
                    if key not in LIMITS or field not in b.get(ch, {}):
                        continue
                    text = fill(b[ch][field])
                    if len(text) > LIMITS[key]:
                        out.append(f"{o['id']}{tag} {key}: {len(text)} > {LIMITS[key]} chars")
    return out


def coverage_problems() -> list[str]:
    """Fair help whatever the weekday: a customer who does nothing, opening on any day at any hour (variant A,
    push allowed), gets 3 deposit asks and at least 2 card messages, plus the welcome email."""
    bad = []
    for active in (False, True):
        for wd in range(7):
            for hour in range(0, 24):
                c = Customer(join=dt.datetime.combine(MONDAY + dt.timedelta(days=wd), dt.time(hour, 0)), app_active=active)
                out = [e for e in run(c) if e.kind == "outgoing"]
                dep = sum(GOAL_OF[e.msg_id] == "deposit" for e in out)
                card = sum(GOAL_OF[e.msg_id] == "card" for e in out)
                if dep < 3 or card < 2 or not any(e.msg_id == "welcome" for e in out):
                    bad.append(f"join {c.join:%a %H:%M} (app {'active' if active else 'closed'}): {dep} deposit asks, {card} card messages")
    return bad


def main() -> int:
    problems = placeholder_problems()
    problems += ["COVERAGE: " + x for x in coverage_problems()]
    problems += ["LENGTH: " + x for x in length_problems()]
    for p in problems[:20]:
        print("PROBLEM:", p)
    print(f"Coverage: every opening weekday and hour checked (3 deposit asks, 2+ card messages): "
          f"{'OK' if not any(p.startswith('COVERAGE') for p in problems) else 'FAILED'}")

    n = failed = 0
    examples = []

    def test(c):
        nonlocal n, failed
        n += 1
        errs = check(c)
        if errs:
            failed += 1
            if len(examples) < 10:
                examples.append((c, errs))

    for c in customers():
        test(c)
    n1 = n
    for c in scenarios():
        test(c)
    n2 = n - n1
    # Part 3: a Tuesday holiday must silence its eve afternoon, the day and the next morning.
    hol = (MONDAY + dt.timedelta(days=1),)
    for wd in range(7):
        for dep, card in ((None, None), (3, None), (None, 5)):
            test(Customer(join=dt.datetime.combine(MONDAY - dt.timedelta(days=7 - wd), dt.time(11, 0)),
                          deposit_day=dep, card_day=card, holidays=hol))

    print(f"Customers simulated: {n:,}  (profiles x behaviour: {n1:,} · mid-journey scenarios: {n2:,} · holiday: {n - n1 - n2})")
    print(f"Rule breaks: {failed:,}")
    for c, errs in examples:
        print(f"  join {c.join:%a %H:%M}, push={c.push_at_start}, active={c.app_active}, dep={c.deposit_day}, "
              f"card={c.card_day}, deliv={c.card_delivered_day}, var={c.variant}: {errs[:3]}")
    if problems or failed:
        print("RESULT: launch blocked")
        return 1
    print("RESULT: all rules hold. Ready to launch.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
