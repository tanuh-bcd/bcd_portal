"""Generate docs/data_qc.md: end-to-end Data QC documentation with live results.

Rules and per-question tables come from the scoring code and the question
definitions; results come from session_qc_table, so the document never drifts.

    PYTHONPATH=. python -m backend.src.jobs.generate_data_qc_doc
"""
import collections
import datetime
import json
import re
from pathlib import Path

from sqlalchemy import text

from ..core import data_qc as dq
from ..db.session import get_db, get_questionnaire_db
from ..models.models import Question

OUT = Path(__file__).resolve().parents[3] / "docs" / "data_qc.md"
L = dq.CHECK_LABELS
INSTITUTE_TEXTS = (
    "Institute Name", "Institute Name:", "Enter the Hospital ID(If any, else leave):",
    "Enter the Institution Name (if any, else leave)", "Enter the Institution Name (If any, else leave)", "Q45",
)


def _pct(n, d):
    return f"{100 * n / d:.1f}%" if d else "-"


# ---------------------------------------------------------------- per-question rules
def rules_for(r, version):
    K = dq.PROFILES[version]
    key, out = r.question_key, []
    if version == 2 and (r.is_required or key in dq.FRONTEND_REQUIRED_KEYS):
        out.append("Required (if visible)")
    if r.response_type == "option" and r.options and version == 2 and (r.input_type or "") != "group":
        out.append(f"One of {len(r.options)} defined options (or 'Other…' / I don't know)")
    if r.response_type == "numbers_only":
        lo = "-" if r.min_value is None else f"{r.min_value:g}"
        hi = "-" if r.max_value is None else f"{r.max_value:g}"
        out.append(f"Number within {lo}–{hi}")
    if r.response_type == "text_field" and key not in (K["subject"], K["institute"]):
        out.append("Not junk text")
    if key == K["age"]:
        out.append("Age 18–100")
    if key in (K["height"], K["weight"]):
        out.append("BMI 12–60 (height + weight)")
    if key == K["menarche"]:
        out.append("8–20 and below current age")
    if key == K["birth"]:
        out.append("Parity: 'No' ⇒ no counts")
    if key == K["child_count"]:
        out.append("Parity: 0/blank if births = No")
    if key == K["pregnancies"]:
        out.append("Parity: ≥ full-term + miscarriages + terminations; ≤ 12")
    if key in (K["fullterm"], K["miscarriage"], K["termination"]):
        out.append("Parity: counts ≤ total pregnancies")
    if key == K["subject"]:
        out.append("ID present, ≥3 chars, not placeholder, not duplicated in hospital")
    if key == K["institute"]:
        out.append("Matches a registered hospital")
    if version == 2:
        for mk, label, _kind, when in dq.MODEL_INPUTS:
            if key == mk:
                out.append("Risk-model input: answered, not 'I don't know'"
                           + (f" (when {when[0]} = {when[1].title()})" if when else ""))
        if key in dq.EVENT_AGE_KEYS:
            out.append("Age ≤ current age" + ("; ≥ first-period age" if key in ("V2_Q11B", "V2_Q13_AGE_FIRST_BIRTH") else ""))
        if r.response_type == "option":
            out.append("Counts toward the 'I don't know' share")
    return out or ["—"]


def question_table(app_db, version):
    rows = app_db.query(Question).filter(Question.version_number == version) \
        .order_by(Question.display_order, Question.id).all()
    by = {r.id: r for r in rows}
    lines = ["| # | Key | Question | Type | Visible when | Checks applied |", "|---|---|---|---|---|---|"]
    for i, r in enumerate(rows, 1):
        p = by.get(r.parent_question_id)
        if not p:
            vis = "Always"
        elif (r.input_type or "") == "repeat_select":
            vis = f"{p.question_key} > 0"
        elif r.trigger_answer:
            vis = f"{p.question_key} = {r.trigger_answer.replace('|', ' / ')}"
        else:
            vis = f"Under {p.question_key}"
        q = re.sub(r"\s+", " ", r.question).replace("|", "/")[:90]
        lines.append(f"| {i} | {r.question_key} | {q} | {r.input_type or r.response_type} | {vis} | "
                     + "; ".join(rules_for(r, version)) + " |")
    return "\n".join(lines), len(rows)


# ---------------------------------------------------------------- results
def load_results(q_db):
    rows = q_db.execute(text(
        "SELECT c.session_id, c.questionnaire_version, c.qc_score, c.qc_status, c.checks_json, "
        "       (SELECT MIN(d.answer) FROM session_data_table d WHERE d.session_id = c.session_id "
        "        AND (d.question_key IN ('V2_Q02','V1_HOSPITAL') OR d.question IN :inst)) AS hospital "
        "FROM session_qc_table c"
    ).bindparams(__import__("sqlalchemy").bindparam("inst", expanding=True)), {"inst": list(INSTITUTE_TEXTS)}).fetchall()
    return [{"sid": r[0], "v": r[1], "score": r[2], "status": r[3],
             "checks": json.loads(r[4]), "hospital": r[5] or "(unknown)"} for r in rows]


BUCKETS = [("100% (Passed)", lambda s: s == 100), ("90–99%", lambda s: 90 <= s < 100),
           ("80–89%", lambda s: 80 <= s < 90), ("70–79%", lambda s: 70 <= s < 80), ("Below 70%", lambda s: s < 70)]


def summary_block(rows, label):
    n = len(rows)
    if not n:
        return f"### {label}\n\nNo sessions.\n"
    passed = sum(r["status"] == "Passed" for r in rows)
    mean = sum(r["score"] for r in rows) / n
    out = [f"### {label}", "",
           f"**{n:,} sessions** — Passed {passed:,} ({_pct(passed, n)}), Review {n - passed:,} ({_pct(n - passed, n)}), mean score {mean:.1f}%.", "",
           "| Score band | Sessions | Share |", "|---|---|---|"]
    for name, fn in BUCKETS:
        c = sum(fn(r["score"]) for r in rows)
        out.append(f"| {name} | {c:,} | {_pct(c, n)} |")
    stats = {k: collections.Counter() for k in L}
    for r in rows:
        for c in r["checks"]:
            stats[c["key"]][c["result"]] += 1
    out += ["", "| Check | Applicable | Failed | Fail rate | Not applicable |", "|---|---|---|---|---|"]
    for k, lab in L.items():
        st = stats[k]
        app = st["passed"] + st["failed"]
        out.append(f"| {lab} | {app:,} | {st['failed']:,} | {_pct(st['failed'], app)} | {st['na']:,} |")
    return "\n".join(out) + "\n"


def hospital_block(rows):
    by = collections.defaultdict(list)
    for r in rows:
        by[r["hospital"]].append(r["score"])
    out = ["| Hospital | Sessions | Passed | Review | Mean score |", "|---|---|---|---|---|"]
    for h, scores in sorted(by.items(), key=lambda kv: -len(kv[1]))[:20]:
        p = sum(s == 100 for s in scores)
        out.append(f"| {h} | {len(scores):,} | {p:,} | {len(scores) - p:,} | {sum(scores) / len(scores):.1f}% |")
    return "\n".join(out)


def build() -> str:
    q_db, app_db = next(get_questionnaire_db()), next(get_db())
    rows = load_results(q_db)
    v1, v2 = [r for r in rows if r["v"] == 1], [r for r in rows if r["v"] == 2]
    t2, n2 = question_table(app_db, 2)
    t1, n1 = question_table(app_db, 1)
    today = datetime.date.today().isoformat()

    return f"""# Data QC — end-to-end documentation

*Generated {today} from the live scoring code, question definitions and `session_qc_table`. Regenerate with `PYTHONPATH=. python -m backend.src.jobs.generate_data_qc_doc`.*

## 1. What it is

Every submitted questionnaire gets an automatic **Data QC score**: the percentage of applicable quality checks it passes. **100 % = "Passed"** (shown green); anything lower is "Review". The Clinician view shows it in a **Data QC** column (e.g. `85%, View details`), and *View details* explains exactly which checks failed and why. The column is visible **only to logins of the Test and Tanuh Foundation hospitals**.

The goal is to find submissions that are incomplete, inconsistent, careless, or unusable by the risk model — **without blocking the respondent** (QC never rejects a submission).

## 2. How it works end to end

```
Respondent submits  ->  POST /api/submit
   1. answers saved to session_data_table, risk score computed (unchanged)
   2. _record_data_qc() runs right after the commit (errors are swallowed: QC can never fail a submission)
        - loads the question definitions for the session's version
        - evaluate_session(): runs the checks, produces score + per-check reasons
        - INSERT into session_qc_table (score, status, passed/total, checks_json)
Clinician view      ->  GET /api/v1/doctor/sessions              (adds data_qc_score / data_qc_status)
View details click  ->  GET /api/v1/doctor/sessions/{{id}}/qc       (full per-check breakdown)
Older sessions      ->  python -m backend.src.jobs.backfill_data_qc   (one-off, re-runnable)
```

Visibility is enforced **on the backend** (not just hidden in the UI): the list endpoint omits QC fields, and `/qc` returns **403**, unless the logged-in user's hospital is `Test` or `Tanuh Foundation`.

## 3. Scoring

* Each check is **Passed**, **Failed**, or **Not applicable** (skipped — it neither helps nor hurts the score).
* **Score = passed ÷ (passed + failed) × 100**, rounded. All checks weigh the same.
* **Passed** = 100 %. Otherwise **Review**.
* Colours in the UI: Passed green · 70 % and above amber · below 70 % red. Sessions with no QC row show `-`.

## 4. Parameters (15 session-level checks)

| # | Check | Rule | v1 | v2 |
|---|---|---|---|---|
| 1 | {L['required_complete']} | Every required question that is visible on the form is answered, including questions the form forces mandatory (V2_Q11, Q11A, Q11_CYCLES, Q11B, Q17, Q19, Q22, Q23, Q24, Q25). Visibility follows the form: pipe-separated trigger values, repeat (trimester) questions only when the count > 0. Skipped for sessions started before 2026-12-18 (what was required then cannot be known). | n/a | ✔ |
| 2 | {L['valid_options']} | Each selected answer is a defined option. Multi-select answers are matched even when an option contains a comma. "Other: …", "I don't know", "Not applicable", "Prefer not to say" are accepted. | n/a | ✔ |
| 3 | {L['numeric_valid']} | Numeric questions hold a number inside the question's min–max. "I don't know"/"Not applicable" and the older range answers ("Less than 25", "25 to 29", "After 30", "Less than 24 months", "Greater than 24 months") are accepted. | ✔ | ✔ |
| 4 | {L['known_questions']} | Every submitted key exists in the questionnaire version. | n/a | ✔ |
| 5 | {L['text_quality']} | Free text is not junk: test, testing, asdf, qwerty, abc, 123, xxx, repeated characters (aaaa), or 5+ letters with no vowel. "No", "NA", "Nil" are valid here. | ✔ | ✔ |
| 6 | {L['age_plausible']} | Age 18–100. | ✔ | ✔ |
| 7 | {L['bmi_plausible']} | BMI = weight ÷ height² between 12 and 60. | ✔ | ✔ |
| 8 | {L['menarche_plausible']} | Age at first period 8–20 and below current age. | ✔ | ✔ |
| 9 | {L['parity_consistent']} | v2: full-term + miscarriages + terminations ≤ total pregnancies; "no births" ⇒ no pregnancy count. v1: "no births" ⇒ child count 0/blank. | ✔ | ✔ |
| 10 | {L['completion_time']} | Time from session start to submit ≥ max(20 s, 1.5 s × answered questions). | ✔ | ✔ |
| 11 | {L['subject_id_valid']} | Present, ≥ 3 characters, not a placeholder (na, nil, test, 0, id …), and not reused by an earlier session in the same hospital. | ✔ | ✔ |
| 12 | {L['institute_valid']} | Institution name matches a registered hospital. | ✔ | ✔ |
| 13 | {L['unknown_share']} | Fails when ≥ {dq.UNKNOWN_MIN_COUNT} answers **and** ≥ {int(dq.UNKNOWN_SHARE_LIMIT * 100)} % of answered questions are non-answers ("I don't know", "Prefer not to say", "I do not wish to answer", "Not sure"). "Not applicable" is a routing answer and is not counted. | n/a | ✔ |
| 14 | {L['ai_inputs_usable']} | The inputs of the risk model are present and usable: age, age at first period, whether she has given birth; if births = Yes also age at first birth and breastfeeding duration; if relatives with cancer = Yes also the relationship. Blank or "I don't know" fails — `calculate_snehitha_risk` silently treats these as 0, which distorts the risk score. Older range answers are accepted. | n/a | ✔ |
| 15 | {L['ages_consistent']} | No "age at …" answer (first period, menopause/surgery, thyroid diagnosis/treatment, PCOS diagnosis, first birth) is above current age; first birth not before first period; menopause not before first period; total pregnancies ≤ {dq.MAX_PLAUSIBLE_PREGNANCIES}. | n/a | ✔ |

**Why some checks are v1-n/a.** v1 data spans several form revisions: ~90 % of v1 answers were stored without a question key, option wording changed over time, and some answers are stored in the respondent's language (e.g. "नहीं" for "No"). Judging those against today's options or required-ness would wrongly fail most sessions, so v1 is scored on the checks that stay meaningful.

**Tunable thresholds** (all constants at the top of `backend/src/core/data_qc.py`): `UNKNOWN_SHARE_LIMIT`, `UNKNOWN_MIN_COUNT`, `MIN_SECONDS_PER_ANSWER`, `MIN_TOTAL_SECONDS`, `MAX_PLAUSIBLE_PREGNANCIES`, `FORM_RULES_CUTOFF`, plus the age (18–100), BMI (12–60) and first-period (8–20) bounds in `evaluate_session`.

**Deliberately not included**
* *Hidden-question answered* — measured, then removed: the form itself submits answers for questions it hides (e.g. "Consistency" in 1,371 of 2,292 "No" sessions), so the check measured the form, not the respondent.
* *Straight-lining* (≥ 90 % identical option answers) — measured on real data: 0 of 3,446 v2 sessions, so no check was added.
* *Keystroke / attention-check signals* — not captured by the frontend today; a possible phase 2 on the same engine.

## 5. Results

Live numbers from `session_qc_table` on {today}.

{summary_block(rows, 'All sessions (v1 + v2)')}
{summary_block(v2, 'Questionnaire v2')}
{summary_block(v1, 'Questionnaire v1')}
### By hospital (top 20 by sessions, v1 + v2)

{hospital_block(rows)}

## 6. Per-question checks — v2 ({n2} questions)

{t2}

## 7. Per-question checks — v1 ({n1} questions)

v1 answers are matched to these questions by key, by the old `Qn` key, or by question text; answers that cannot be mapped are ignored rather than guessed. Required-answered, valid-option and known-question checks are **not** applied to v1.

{t1}

## 8. Technical reference

**Table** `bcd_questionnaire.session_qc_table` (migration `database/migrations/20261219_add_session_qc_table.sql`)

| Column | Meaning |
|---|---|
| `session_id` (PK) | Links to `session_table.session_id` |
| `questionnaire_version` | 1 or 2 |
| `qc_score` / `qc_status` | 0–100 and `Passed` / `Review` |
| `passed_checks` / `total_checks` | Applicable checks passed / counted |
| `checks_json` | Per-check `{{key, label, result: passed / failed / na, reasons[]}}` |
| `created_at` | When the score was written |

**API**
* `GET /api/v1/doctor/sessions` → each item gains `data_qc_score` (int|null) and `data_qc_status` (`Passed`|`Review`|null) — **only** for Test / Tanuh Foundation users.
* `GET /api/v1/doctor/sessions/{{id}}/qc` → `{{score, status, passed_checks, total_checks, checks[]}}`; 403 for other hospitals, 404 if the session has no QC row.

**Frontend** `frontend/src/pages/DoctorPage.js`: the "Data QC" column (before *Actions*) and the details modal (failed checks first, each with its reasons).

**Code map**

| File | Role |
|---|---|
| `backend/src/core/data_qc.py` | The checks, scoring, v1 key resolution |
| `backend/src/api/public.py` | `_record_data_qc()` hook after submit |
| `backend/src/api/doctor.py` | Visibility rule, list fields, `/qc` endpoint |
| `backend/src/schemas/schemas.py` | `DataQCDetail`, list-item fields |
| `backend/src/jobs/backfill_data_qc.py` | Score existing sessions |
| `backend/src/jobs/generate_data_qc_doc.py` | Generates this document |
| `backend/tests/test_data_qc.py` | Unit + API + hook tests |
| `backend/src/services/data_qc_alerts.py` | Low-score alert email: who gets it, what it says, logging, safety rules |
| `backend/src/jobs/send_data_qc_alerts.py` | CLI: list / preview / send / retry alerts |
| `backend/tests/test_data_qc_alerts.py` | Alert tests (mail is always mocked) |
| `database/migrations/20261221_add_data_qc_alert_log.sql` | `session_qc_alert_log` table (`bcd_questionnaire`) |
| `database/migrations/20261221_add_data_qc_alert_template.sql` | Email template `data_qc_low_score_alert` (`bcd_application2`) |

## 9. Low-score alert email (off by default)

When a **live** submission scores **below 50 %** (`DATA_QC_ALERT_THRESHOLD`), the hospital's registered contact (name and email from the `hospitals` table) is emailed the **Subject ID, hospital, submission time, score, and every failed check with its reason**, plus what to do next. Subject: `PinkShield AI | Data quality alert - Subject <ID> - QC <score>% - <hospital>`.

| Rule | Behaviour |
|---|---|
| Switch | **Nothing is sent unless `DATA_QC_ALERT_ENABLED=true`.** Default is off; with it off the code reads and sends nothing. |
| When | Only from the live submit hook (right after the score is stored) or the explicit CLI. The backfill never sends, so scoring old sessions cannot email anyone. |
| Threshold | Score strictly below `DATA_QC_ALERT_THRESHOLD` (default 50). |
| Start date | Only sessions started on/after `DATA_QC_ALERT_START_DATE` (default 2026-12-21, UTC) are alerted; older submissions are never emailed. |
| No duplicates | `session_qc_alert_log` has one row per session (`sent` / `failed` / `skipped`); a session is never alerted twice unless forced. |
| Skipped, not sent | Test / Tanuh Foundation / Pilot Study -Test hospitals, contacts at `tanuh.ai`, and hospitals with no matching registered contact. Each skip is logged with its reason. |
| Test mode | `DATA_QC_ALERT_TEST_RECIPIENT=<address>` redirects **every** alert to that address (and ignores the skip rules), with a "TEST MODE" banner naming who would normally have received it. |
| Failures | A failed or errored send is logged and **never** affects the patient's submission. `--retry-failed` re-sends failed ones. |
| Content | HTML template in the DB (`email_templates.data_qc_low_score_alert`), editable without a deploy. All values are HTML-escaped; at most 5 reasons are shown per check. |
| Optional settings | `DATA_QC_ALERT_CC_EMAILS`, `DATA_QC_ALERT_REPLY_TO`, `DATA_QC_ALERT_FROM_EMAIL`, `DATA_QC_ALERT_EXCLUDED_HOSPITALS`, `DATA_QC_ALERT_EXCLUDED_RECIPIENT_DOMAINS`. Sending uses the portal's existing SMTP settings. |

```bash
# Setup (once per database)
mysql < database/migrations/20261221_add_data_qc_alert_log.sql
mysql < database/migrations/20261221_add_data_qc_alert_template.sql

# Safe commands - read and print only, never send
PYTHONPATH=. python -m backend.src.jobs.send_data_qc_alerts --pending              # which sessions qualify
PYTHONPATH=. python -m backend.src.jobs.send_data_qc_alerts --session-id <ID>      # preview the exact email

# Sending (needs DATA_QC_ALERT_ENABLED=true; use DATA_QC_ALERT_TEST_RECIPIENT while testing)
PYTHONPATH=. python -m backend.src.jobs.send_data_qc_alerts --session-id <ID> --send
PYTHONPATH=. python -m backend.src.jobs.send_data_qc_alerts --retry-failed
```

## 10. Operations

```bash
# 1. Create the table on a new database (the backfill also creates it if missing)
mysql < database/migrations/20261219_add_session_qc_table.sql

# 2. Score existing sessions (idempotent; skips sessions already scored)
PYTHONPATH=. python -m backend.src.jobs.backfill_data_qc --dry-run     # preview, writes nothing
PYTHONPATH=. python -m backend.src.jobs.backfill_data_qc               # write
PYTHONPATH=. python -m backend.src.jobs.backfill_data_qc --rescore --versions 2   # re-score after changing a rule

# 3. Tests
.venv/bin/python -m pytest backend/tests/test_data_qc.py

# 4. Refresh this document
PYTHONPATH=. python -m backend.src.jobs.generate_data_qc_doc
```

After changing any rule or threshold, run a `--dry-run --rescore` first to see the effect, then `--rescore` to apply it.
Sessions submitted through a deployment that does not yet have the hook have no QC row; the next backfill run scores them.
If the database refuses direct connections (your IP changed), set `USE_CLOUD_SQL_CONNECTOR=true` to connect with Google credentials instead.

## 11. Known limitations

* Thresholds (BMI 12–60, completion-time floor, 30 % non-answer share, …) are reasoned defaults and should be reviewed against clinical expectations.
* Sessions before 2026-12-18 are not judged on required-ness; v1 skips option and required checks (see §4).
* Completion time is session-start → submit; it includes consent and cannot isolate answering time.
* QC reflects data quality, not truthfulness: consistent-but-false answers cannot be detected.
* Pilot-study rows come from a different schema and have no Data QC.
* Alerts fire only for live submissions after the feature is enabled; sessions already below 50 % are not emailed retroactively (list them with `--pending`).
"""


if __name__ == "__main__":
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(build(), encoding="utf-8")
    print(f"wrote {OUT} ({len(OUT.read_text().splitlines())} lines)")
