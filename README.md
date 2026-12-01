# מסע ההפעלה: 7 הימים הראשונים · תרגיל של מועמד

**תרגיל בית של מועמד (תומר בלונד) לתפקיד Marketing Automation & GTM Specialist. זה לא אתר רשמי של ONE ZERO,
וכל הנתונים מומצאים.**

**ההדמיה החיה:** index.html. בוחרים לקוח, או בונים אחד (יום ושעת פתיחה, מתי מפקיד, מתי משלם, האם מאשר
התראות), ורואים את השבוע שלו על הטלפון, צעד אחרי צעד, עם הסיבה לכל הודעה.

## Candidate exercise (not an official ONE ZERO site)
A 7-day activation journey (first deposit + first card transaction), built as a state machine that reacts to
each customer. `journey.json` holds every text and rule; `engine.py` decides what each customer gets each day;
`check_rules.py` checks the rules (at most one outgoing message a day, nothing on Shabbat, exits, consent) on
every combination of opening day, hour and behaviour; `mutation_test.py` plants bugs to prove the checker
catches them. Every week in the demo page comes from the same engine. Built with Claude Code from my
decisions. Made-up data only.

Run the checks: `python3 check_rules.py` and `python3 mutation_test.py`
