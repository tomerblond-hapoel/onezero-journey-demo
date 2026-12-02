"""Does the checker catch real mistakes? Plant one bug at a time in a copy of the engine
and count how many customers the checker flags. A check that flags 0 is a check that doesn't work.

(The SMS cap in the engine is a second guard: journey.json gives an SMS text to the two deposit
asks only, so removing the cap alone changes nothing. 'SMS for the card' plants the real risk.)

    python3 mutation_test.py
"""
from __future__ import annotations

import itertools
import sys
import types
from pathlib import Path

import check_rules

SRC = (Path(__file__).parent / "engine.py").read_text(encoding="utf-8")

CODE_BUGS = {
    "exit events ignored": ('if c.exit_event and d == c.exit_day:', 'if False:'),
    "rest day ignored": ('if rest and not is_event:', 'if False:'),
    "no tracked link": ('content["link"] = build_link(s["link"], channel, s["id"])', 'pass'),
    "push-off not respected": ('state["push"] = False\n', 'pass\n'),
    "pop-ups for quiet customers": ('if d > 0 and not c.app_active:', 'if False:'),
    "'paid first' deposit wording never chosen": ('if state["card"] and not state.get("paid_sent") and "paid" in v:', 'if False:'),
    "'paid first' wording sent twice": ('state["paid_sent"] = True  #', 'pass  #'),
}

# Bugs that need two changes to be real (each guard alone already blocks the risk).
COMBO_BUGS = {
    "event message before the event (both guards removed)": [
        ('floor = dt.datetime.combine(date, DELIVERY_TIME)', 'pass'),
        ('phases = [timed]\n            if d == c.card_delivered_day:', 'phases = [timed]\n            if False:')],
    "marketing lines without consent (benefit line back in a push)": [
        ('marketing_ok=c.marketing_consent)', 'marketing_ok=True)')],
}


def data_bug_fx_in_push(J):
    s = next(s for s in J["outgoing"] if s["id"] == "card_reminder")
    s["push"]["body"] = s["push"]["body"].replace("\u00a0←", " {{fx_line|}}\u00a0←")



def data_bug_sms_for_card(J):
    for s in J["outgoing"]:
        if s["goal"] == "card" and "push" in s:
            s["sms"] = {"body": "ONE ZERO: הכרטיס שלך מוכן."}


def data_bug_day7_deposit(J):
    next(s for s in J["outgoing"] if s["id"] == "deposit_reminder")["window"] = [5, 7]


def data_bug_account_number(J):
    s = next(s for s in J["outgoing"] if s["id"] == "first_transfer")
    s["push"]["body"] = s["push"]["body"].replace("\u00a0←", " מספר החשבון: 18-001-482915\u00a0←")


def data_bug_push_full_stop(J):
    s = next(s for s in J["outgoing"] if s["id"] == "card_wallet")
    s["push"]["body"] = s["push"]["body"].removesuffix("\u00a0←") + "."


def data_bug_sms_no_signature(J):
    s = next(s for s in J["outgoing"] if s["id"] == "deposit_reminder")
    s["sms"]["body"] = s["sms"]["body"].split("\n\n")[0]


DATA_BUGS = {
    "push ending with a full stop (old style)": data_bug_push_full_stop,
    "SMS without the bank's signature": data_bug_sms_no_signature,
    "SMS for the card": data_bug_sms_for_card,
    "deposit ask on day 7": data_bug_day7_deposit,
    "account number in a push": data_bug_account_number,
}


def mutant(src: str, data_fix=None):
    m = types.ModuleType("mutant")
    m.__dict__["__file__"] = __file__
    sys.modules["mutant"] = m  # dataclasses look the module up by name
    exec(compile(src, "mutant", "exec"), m.__dict__)
    if data_fix:
        data_fix(m.JOURNEY)
    return m


def flagged(m) -> int:
    real_run = check_rules.run
    check_rules.run = m.run
    try:
        cases = itertools.chain(itertools.islice(check_rules.customers(), 0, None, 23), check_rules.scenarios())
        return sum(bool(check_rules.check(c)) for c in cases)
    finally:
        check_rules.run = real_run


def main():
    ok = True
    for name, (old, new) in CODE_BUGS.items():
        assert old in SRC, f"mutation target not found: {name}"
        n = flagged(mutant(SRC.replace(old, new, 1)))
        ok &= n > 0
        print(f"{'CAUGHT' if n else 'MISSED'}  {name}: {n:,} customers flagged")
    for name, pairs in COMBO_BUGS.items():
        src = SRC
        for old, new in pairs:
            assert old in src, f"mutation target not found: {name}"
            src = src.replace(old, new, 1)
        n = flagged(mutant(src, data_bug_fx_in_push if "marketing" in name else None))
        ok &= n > 0
        print(f"{'CAUGHT' if n else 'MISSED'}  {name}: {n:,} customers flagged")
    for name, fix in DATA_BUGS.items():
        n = flagged(mutant(SRC, fix))
        ok &= n > 0
        print(f"{'CAUGHT' if n else 'MISSED'}  {name}: {n:,} customers flagged")
    print("RESULT:", "every planted bug was caught" if ok else "a planted bug was missed")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
