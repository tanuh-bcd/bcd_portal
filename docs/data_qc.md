# Data QC — end-to-end documentation

*Generated 2026-12-21 from the live scoring code, question definitions and `session_qc_table`. Regenerate with `PYTHONPATH=. python -m backend.src.jobs.generate_data_qc_doc`.*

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
View details click  ->  GET /api/v1/doctor/sessions/{id}/qc       (full per-check breakdown)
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
| 1 | All required questions answered | Every required question that is visible on the form is answered, including questions the form forces mandatory (V2_Q11, Q11A, Q11_CYCLES, Q11B, Q17, Q19, Q22, Q23, Q24, Q25). Visibility follows the form: pipe-separated trigger values, repeat (trimester) questions only when the count > 0. Skipped for sessions started before 2026-12-18 (what was required then cannot be known). | n/a | ✔ |
| 2 | Selected answers match the allowed options | Each selected answer is a defined option. Multi-select answers are matched even when an option contains a comma. "Other: …", "I don't know", "Not applicable", "Prefer not to say" are accepted. | n/a | ✔ |
| 3 | Numeric answers are numbers within allowed range | Numeric questions hold a number inside the question's min–max. "I don't know"/"Not applicable" and the older range answers ("Less than 25", "25 to 29", "After 30", "Less than 24 months", "Greater than 24 months") are accepted. | ✔ | ✔ |
| 4 | All submitted questions exist in the questionnaire | Every submitted key exists in the questionnaire version. | n/a | ✔ |
| 5 | Free-text answers are meaningful (no junk/placeholder) | Free text is not junk: test, testing, asdf, qwerty, abc, 123, xxx, repeated characters (aaaa), or 5+ letters with no vowel. "No", "NA", "Nil" are valid here. | ✔ | ✔ |
| 6 | Age is plausible (18-100) | Age 18–100. | ✔ | ✔ |
| 7 | Height and weight give a plausible BMI (12-60) | BMI = weight ÷ height² between 12 and 60. | ✔ | ✔ |
| 8 | Age at first period is plausible and below current age | Age at first period 8–20 and below current age. | ✔ | ✔ |
| 9 | Pregnancy / birth counts are consistent | v2: full-term + miscarriages + terminations ≤ total pregnancies; "no births" ⇒ no pregnancy count. v1: "no births" ⇒ child count 0/blank. | ✔ | ✔ |
| 10 | Completion time is not implausibly fast | Time from session start to submit ≥ max(20 s, 1.5 s × answered questions). | ✔ | ✔ |
| 11 | Subject ID present, meaningful and not duplicated | Present, ≥ 3 characters, not a placeholder (na, nil, test, 0, id …), and not reused by an earlier session in the same hospital. | ✔ | ✔ |
| 12 | Institution name matches a registered hospital | Institution name matches a registered hospital. | ✔ | ✔ |
| 13 | Not too many "I don't know" / "prefer not to say" answers | Fails when ≥ 5 answers **and** ≥ 30 % of answered questions are non-answers ("I don't know", "Prefer not to say", "I do not wish to answer", "Not sure"). "Not applicable" is a routing answer and is not counted. | n/a | ✔ |
| 14 | Risk-model inputs are answered (not blank / "I don't know") | The inputs of the risk model are present and usable: age, age at first period, whether she has given birth; if births = Yes also age at first birth and breastfeeding duration; if relatives with cancer = Yes also the relationship. Blank or "I don't know" fails — `calculate_snehitha_risk` silently treats these as 0, which distorts the risk score. Older range answers are accepted. | n/a | ✔ |
| 15 | Ages given are consistent with each other and with current age | No "age at …" answer (first period, menopause/surgery, thyroid diagnosis/treatment, PCOS diagnosis, first birth) is above current age; first birth not before first period; menopause not before first period; total pregnancies ≤ 12. | n/a | ✔ |

**Why some checks are v1-n/a.** v1 data spans several form revisions: ~90 % of v1 answers were stored without a question key, option wording changed over time, and some answers are stored in the respondent's language (e.g. "नहीं" for "No"). Judging those against today's options or required-ness would wrongly fail most sessions, so v1 is scored on the checks that stay meaningful.

**Tunable thresholds** (all constants at the top of `backend/src/core/data_qc.py`): `UNKNOWN_SHARE_LIMIT`, `UNKNOWN_MIN_COUNT`, `MIN_SECONDS_PER_ANSWER`, `MIN_TOTAL_SECONDS`, `MAX_PLAUSIBLE_PREGNANCIES`, `FORM_RULES_CUTOFF`, plus the age (18–100), BMI (12–60) and first-period (8–20) bounds in `evaluate_session`.

**Deliberately not included**
* *Hidden-question answered* — measured, then removed: the form itself submits answers for questions it hides (e.g. "Consistency" in 1,371 of 2,292 "No" sessions), so the check measured the form, not the respondent.
* *Straight-lining* (≥ 90 % identical option answers) — measured on real data: 0 of 3,446 v2 sessions, so no check was added.
* *Keystroke / attention-check signals* — not captured by the frontend today; a possible phase 2 on the same engine.

## 5. Results

Live numbers from `session_qc_table` on 2026-12-21.

### All sessions (v1 + v2)

**5,009 sessions** — Passed 4,272 (85.3%), Review 737 (14.7%), mean score 97.9%.

| Score band | Sessions | Share |
|---|---|---|
| 100% (Passed) | 4,272 | 85.3% |
| 90–99% | 467 | 9.3% |
| 80–89% | 164 | 3.3% |
| 70–79% | 40 | 0.8% |
| Below 70% | 66 | 1.3% |

| Check | Applicable | Failed | Fail rate | Not applicable |
|---|---|---|---|---|
| All required questions answered | 90 | 0 | 0.0% | 4,919 |
| Selected answers match the allowed options | 3,467 | 1 | 0.0% | 1,542 |
| Numeric answers are numbers within allowed range | 4,986 | 110 | 2.2% | 23 |
| All submitted questions exist in the questionnaire | 3,483 | 19 | 0.5% | 1,526 |
| Free-text answers are meaningful (no junk/placeholder) | 1,485 | 0 | 0.0% | 3,524 |
| Age is plausible (18-100) | 4,985 | 19 | 0.4% | 24 |
| Height and weight give a plausible BMI (12-60) | 4,970 | 92 | 1.9% | 39 |
| Age at first period is plausible and below current age | 4,307 | 19 | 0.4% | 702 |
| Pregnancy / birth counts are consistent | 4,969 | 144 | 2.9% | 40 |
| Completion time is not implausibly fast | 5,009 | 9 | 0.2% | 0 |
| Subject ID present, meaningful and not duplicated | 4,884 | 40 | 0.8% | 125 |
| Institution name matches a registered hospital | 4,907 | 7 | 0.1% | 102 |
| Not too many "I don't know" / "prefer not to say" answers | 3,483 | 73 | 2.1% | 0 |
| Risk-model inputs are answered (not blank / "I don't know") | 3,483 | 385 | 11.1% | 0 |
| Ages given are consistent with each other and with current age | 3,216 | 18 | 0.6% | 267 |

### Questionnaire v2

**3,483 sessions** — Passed 2,922 (83.9%), Review 561 (16.1%), mean score 98.3%.

| Score band | Sessions | Share |
|---|---|---|
| 100% (Passed) | 2,922 | 83.9% |
| 90–99% | 467 | 13.4% |
| 80–89% | 75 | 2.2% |
| 70–79% | 3 | 0.1% |
| Below 70% | 16 | 0.5% |

| Check | Applicable | Failed | Fail rate | Not applicable |
|---|---|---|---|---|
| All required questions answered | 90 | 0 | 0.0% | 3,393 |
| Selected answers match the allowed options | 3,467 | 1 | 0.0% | 16 |
| Numeric answers are numbers within allowed range | 3,467 | 0 | 0.0% | 16 |
| All submitted questions exist in the questionnaire | 3,483 | 19 | 0.5% | 0 |
| Free-text answers are meaningful (no junk/placeholder) | 1,485 | 0 | 0.0% | 1,998 |
| Age is plausible (18-100) | 3,467 | 0 | 0.0% | 16 |
| Height and weight give a plausible BMI (12-60) | 3,467 | 4 | 0.1% | 16 |
| Age at first period is plausible and below current age | 3,177 | 1 | 0.0% | 306 |
| Pregnancy / birth counts are consistent | 3,467 | 143 | 4.1% | 16 |
| Completion time is not implausibly fast | 3,483 | 0 | 0.0% | 0 |
| Subject ID present, meaningful and not duplicated | 3,446 | 10 | 0.3% | 37 |
| Institution name matches a registered hospital | 3,462 | 3 | 0.1% | 21 |
| Not too many "I don't know" / "prefer not to say" answers | 3,483 | 73 | 2.1% | 0 |
| Risk-model inputs are answered (not blank / "I don't know") | 3,483 | 385 | 11.1% | 0 |
| Ages given are consistent with each other and with current age | 3,216 | 18 | 0.6% | 267 |

### Questionnaire v1

**1,526 sessions** — Passed 1,350 (88.5%), Review 176 (11.5%), mean score 97.0%.

| Score band | Sessions | Share |
|---|---|---|
| 100% (Passed) | 1,350 | 88.5% |
| 90–99% | 0 | 0.0% |
| 80–89% | 89 | 5.8% |
| 70–79% | 37 | 2.4% |
| Below 70% | 50 | 3.3% |

| Check | Applicable | Failed | Fail rate | Not applicable |
|---|---|---|---|---|
| All required questions answered | 0 | 0 | - | 1,526 |
| Selected answers match the allowed options | 0 | 0 | - | 1,526 |
| Numeric answers are numbers within allowed range | 1,519 | 110 | 7.2% | 7 |
| All submitted questions exist in the questionnaire | 0 | 0 | - | 1,526 |
| Free-text answers are meaningful (no junk/placeholder) | 0 | 0 | - | 1,526 |
| Age is plausible (18-100) | 1,518 | 19 | 1.3% | 8 |
| Height and weight give a plausible BMI (12-60) | 1,503 | 88 | 5.9% | 23 |
| Age at first period is plausible and below current age | 1,130 | 18 | 1.6% | 396 |
| Pregnancy / birth counts are consistent | 1,502 | 1 | 0.1% | 24 |
| Completion time is not implausibly fast | 1,526 | 9 | 0.6% | 0 |
| Subject ID present, meaningful and not duplicated | 1,438 | 30 | 2.1% | 88 |
| Institution name matches a registered hospital | 1,445 | 4 | 0.3% | 81 |
| Not too many "I don't know" / "prefer not to say" answers | 0 | 0 | - | 0 |
| Risk-model inputs are answered (not blank / "I don't know") | 0 | 0 | - | 0 |
| Ages given are consistent with each other and with current age | 0 | 0 | - | 0 |

### By hospital (top 20 by sessions, v1 + v2)

| Hospital | Sessions | Passed | Review | Mean score |
|---|---|---|---|---|
| KOVAI MEDICAL CENTER AND HOSPITAL | 947 | 913 | 34 | 99.7% |
| JSS Hospital | 488 | 327 | 161 | 96.0% |
| Sudarsana Scans and Colour Doppler Centre | 461 | 437 | 24 | 99.5% |
| Sri Chamundeshwari Medical College Hospital & Research Institute | 451 | 436 | 15 | 99.6% |
| Balco Medical Centre | 437 | 258 | 179 | 96.3% |
| Global Health Limited | 399 | 363 | 36 | 99.3% |
| Shanmuga Hospital Limited | 348 | 329 | 19 | 99.5% |
| G Kuppuswamy Naidu Memorial Hospital | 339 | 328 | 11 | 99.8% |
| Vydehi Institute of Medical Sciences & Research Centre | 248 | 216 | 32 | 96.8% |
| Test | 208 | 130 | 78 | 90.9% |
| Manipal Hospitals | 170 | 152 | 18 | 99.1% |
| GEMS Hospital | 165 | 155 | 10 | 99.3% |
| KIMS Amalapuram | 148 | 148 | 0 | 100.0% |
| (unknown) | 85 | 24 | 61 | 75.1% |
| MedUnited Hospital | 30 | 17 | 13 | 94.1% |
| Aster Ramesh Hospital Guntur | 27 | 2 | 25 | 91.9% |
| Malla Reddy Vishwavidyapeeth Hospital | 17 | 11 | 6 | 96.8% |
| Apollo Institute of Medical Sciences & Research | 11 | 11 | 0 | 100.0% |
| Nizams Institute of Medical Sciences | 11 | 8 | 3 | 97.8% |
| Telerad Foundation | 9 | 4 | 5 | 94.0% |

## 6. Per-question checks — v2 (67 questions)

| # | Key | Question | Type | Visible when | Checks applied |
|---|---|---|---|---|---|
| 1 | V2_Q01 | Enter Subject ID (if any, else leave) | text | Always | ID present, ≥3 chars, not placeholder, not duplicated in hospital |
| 2 | V2_Q02 | Enter the Institution Name (If any, else leave) | hospital-select | Always | Matches a registered hospital; Counts toward the 'I don't know' share |
| 3 | V2_Q03 | What is your current age? (Please enter a number - years) | number | Always | Required (if visible); Number within 18–120; Age 18–100; Risk-model input: answered, not 'I don't know' |
| 4 | V2_Q04 | What is your current height in cms? | number | Always | Required (if visible); Number within 100–300; BMI 12–60 (height + weight) |
| 5 | V2_Q05 | What is your current weight in kgs? | number | Always | Required (if visible); Number within 30–500; BMI 12–60 (height + weight) |
| 6 | V2_Q06 | Where have you lived for most of your life? (Please select your state or union territory) | select | Always | Required (if visible); One of 36 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 7 | V2_Q07 | What is your approximate monthly household income? | radio | Always | Required (if visible); One of 8 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 8 | V2_Q08 | What is the highest level of education you have completed? | radio | Always | Required (if visible); One of 8 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 9 | V2_Q09 | Have you been diagnosed with diabetes? | radio | Always | Required (if visible); One of 3 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 10 | V2_Q10 | Have you been diagnosed with high blood pressure (hypertension)? | radio | Always | Required (if visible); One of 3 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 11 | V2_Q11 | What is your current menstrual/surgical status? | radio | Always | Required (if visible); One of 5 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 12 | V2_Q11A | At what age did you attain your first period? | number_or_unknown | Under V2_Q11 | Required (if visible); Number within 8–30; 8–20 and below current age; Risk-model input: answered, not 'I don't know'; Age ≤ current age |
| 13 | V2_Q11_CYCLES | Are your menstrual cycles regular? | radio | Under V2_Q11 | Required (if visible); One of 3 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 14 | V2_Q11B | At what age did you attain menopause or undergo the surgery? (Select Not Applicable if you | number_or_unknown | Under V2_Q11 | Required (if visible); Number within 20–100; Age ≤ current age; ≥ first-period age |
| 15 | V2_Q12 | What is your Marital Status? | radio | Always | One of 3 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 16 | V2_Q13 | Have you given birth to one or more children? | radio | Always | Required (if visible); One of 3 defined options (or 'Other…' / I don't know); Parity: 'No' ⇒ no counts; Risk-model input: answered, not 'I don't know'; Counts toward the 'I don't know' share |
| 17 | V2_Q13_AGE_FIRST_BIRTH | Please enter your age at first child birth (in years) | number | V2_Q13 = Yes | Required (if visible); Number within 10–60; Risk-model input: answered, not 'I don't know' (when V2_Q13 = Yes); Age ≤ current age; ≥ first-period age |
| 18 | V2_Q13A | How many times have you been pregnant in total? (Include all live births, miscarriages, st | number | V2_Q13 = Yes | Number within 0–120; Parity: ≥ full-term + miscarriages + terminations; ≤ 12 |
| 19 | V2_Q13B | Number of full-term pregnancies (>=37 weeks) | number | V2_Q13 = Yes | Number within 0–120; Parity: counts ≤ total pregnancies |
| 20 | V2_Q13C | Number of miscarriages | number | V2_Q13 = Yes | Number within 0–120; Parity: counts ≤ total pregnancies |
| 21 | V2_Q13C_TRIMESTERS | Trimester for each miscarriage | repeat_select | V2_Q13C > 0 | Required (if visible); One of 2 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 22 | V2_Q13D | Number of terminations | number | V2_Q13 = Yes | Number within 0–120; Parity: counts ≤ total pregnancies |
| 23 | V2_Q13D_TRIMESTERS | Trimester for each termination | repeat_select | V2_Q13D > 0 | Required (if visible); One of 2 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 24 | V2_Q13E | What is the total duration of breast feeding? (in months) | number | V2_Q13 = Yes | Required (if visible); Number within 0–240; Risk-model input: answered, not 'I don't know' (when V2_Q13 = Yes) |
| 25 | V2_Q14 | Have you smoked cigarettes, bidis, or used any other form of tobacco? (e.g., chewing tobac | radio | Always | Required (if visible); One of 3 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 26 | V2_Q16 | Do you consume alcohol? | radio | Always | Required (if visible); One of 3 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 27 | V2_Q17 | Have any relatives been diagnosed with any type of cancer? | radio | Always | Required (if visible); One of 3 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 28 | V2_Q17A | Please enter the relationship with the relative? | radio | V2_Q17 = Yes | Required (if visible); One of 3 defined options (or 'Other…' / I don't know); Risk-model input: answered, not 'I don't know' (when V2_Q17 = Yes); Counts toward the 'I don't know' share |
| 29 | V2_Q17B | Please enter the age of diagnosis? | number_or_unknown | V2_Q17 = Yes | Required (if visible); Number within 0–120 |
| 30 | V2_Q17C | Please specify which types of cancer? | checkbox | V2_Q17 = Yes | Required (if visible); One of 9 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 31 | V2_Q17D | Is the person alive? | radio | V2_Q17 = Yes | Required (if visible); One of 3 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 32 | V2_Q18 | Please select your ethnicity | select | Always | One of 8 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 33 | V2_Q17E | If no, age of demise? | number | V2_Q17D = No | Number within 0–120 |
| 34 | V2_Q19 | Have you ever undergone a Breast Examination (BE)? | radio | Always | Required (if visible); One of 3 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 35 | V2_Q19A | If No, Would you like to perform a Self Breast Examination with the help of a small video? | radio | V2_Q19 = No | One of 2 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 36 | V2_Q19A1 | During B.E. was any lump or mass detected? | radio | Under V2_Q19 | One of 3 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 37 | V2_Q19A2 | If yes, specify location | radio | V2_Q19A1 = Yes | One of 4 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 38 | V2_Q19A3 | If yes, specify size | radio | V2_Q19A1 = Yes | One of 4 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 39 | V2_Q19A4 | Consistency | radio | V2_Q19A1 = Yes | One of 4 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 40 | V2_Q19B | If yes, When did you undergo Clinical Breast Examination? | radio | V2_Q19 = Yes | One of 4 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 41 | V2_Q19B1 | After the CBE were you advised to follow up? | radio | Under V2_Q19B | One of 3 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 42 | V2_Q19B2 | If yes, select all that apply | checkbox | V2_Q19B1 = Yes | One of 5 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 43 | V2_Q19B3 | Any previous diagnosis reporting? | text | Under V2_Q19B | Not junk text |
| 44 | V2_Q20 | Have you ever been diagnosed with any type of cancer? | radio | Always | Required (if visible); One of 3 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 45 | V2_Q20A | Please specify which types of cancer | checkbox | V2_Q20 = Yes | Required (if visible); One of 8 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 46 | V2_Q21 | Have you ever been diagnosed with any thyroid disease or condition?  | radio | Always | One of 3 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 47 | V2_Q21A | If yes, Which condition were you diagnosed with? | checkbox | V2_Q21 = Yes | One of 9 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 48 | V2_Q21B | What was your age at the time of diagnosis of thyroid disease? | number | V2_Q21 = Yes | Number within 0–120; Age ≤ current age |
| 49 | V2_Q21C | Are you currently taking, or have you ever taken, prescription medications for a thyroid c | checkbox | V2_Q21 = Yes | One of 6 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 50 | V2_Q21D | What is the total duration of your thyroid medication use? | radio | V2_Q21 = Yes | One of 4 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 51 | V2_Q21E | Have you undergone any of the following treatments for the same: | checkbox | V2_Q21 = Yes | One of 5 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 52 | V2_Q21F | Your age at the time of treatment: | number | V2_Q21 = Yes | Number within 0–120; Age ≤ current age |
| 53 | V2_Q22 | Have you ever undergone any fertility treatments or assisted reproductive technologies? Se | checkbox | Always | Required (if visible); One of 7 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 54 | V2_Q23 | Have you ever used any of the following methods of contraception? | checkbox | Always | Required (if visible); One of 9 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 55 | V2_Q23A | Duration of use (years/months) | text | Under V2_Q23 | Not junk text |
| 56 | V2_Q23B | What was the medication ? Select all that apply | checkbox | Under V2_Q23 | One of 7 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 57 | V2_Q24 | Have you ever used Hormone Replacement Therapy (HRT)? | radio | Always | Required (if visible); One of 3 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 58 | V2_Q24A | For how long did you use Hormone Replacement Therapy? | number | V2_Q24 = Yes | Number within 0–120 |
| 59 | V2_Q24B | What type of Hormone Replacement Therapy did you receive? Select all that apply | checkbox | V2_Q24 = Yes | One of 6 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 60 | V2_Q25 | Have you ever been formally diagnosed with Polycystic Ovary Syndrome (PCOS)? | radio | Always | Required (if visible); One of 3 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 61 | V2_Q25A | Approximate Age at diagnosis | number | V2_Q25 = Yes | Number within 0–120; Age ≤ current age |
| 62 | V2_Q25B | Have you taken medication for PCOS? Select all that apply | checkbox | V2_Q25 = Yes | One of 5 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 63 | V2_Q26 | Have you ever undergone genetic testing for hereditary cancer risk?  | select | Always | One of 4 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 64 | V2_Q26A | Which mutations were detected? | checkbox | V2_Q26 = Mutation Detected | One of 9 defined options (or 'Other…' / I don't know); Counts toward the 'I don't know' share |
| 65 | V2_Q27 | Hip and Waist measurements: | group | Always | Counts toward the 'I don't know' share |
| 66 | V2_Q27A | Hip Circumference | number | Under V2_Q27 | Number within 0–120 |
| 67 | V2_Q27B | Waist Circumference | number | Under V2_Q27 | Number within 0–120 |

## 7. Per-question checks — v1 (44 questions)

v1 answers are matched to these questions by key, by the old `Qn` key, or by question text; answers that cannot be mapped are ignored rather than guessed. Required-answered, valid-option and known-question checks are **not** applied to v1.

| # | Key | Question | Type | Visible when | Checks applied |
|---|---|---|---|---|---|
| 1 | V1_Q001 | Enter your Patient ID | text | Always | ID present, ≥3 chars, not placeholder, not duplicated in hospital |
| 2 | V1_Q002 | What is your Gender? | radio | Always | — |
| 3 | V1_Q003 | What is your current age? (Please enter a number - years) | number | Always | Number within 18–120; Age 18–100 |
| 4 | V1_Q004 | What is your current height in cms? | number | Always | Number within 100–300; BMI 12–60 (height + weight) |
| 5 | V1_Q005 | What is your current Weight in kgs? | number | Always | Number within 30–500; BMI 12–60 (height + weight) |
| 6 | V1_Q006 | Which state or union territory best represents the place where you have lived for a signif | select | Always | — |
| 7 | V1_Q007 | What is your approximate annual household income? | radio | Always | — |
| 8 | V1_Q008 | What is the highest level of education you have completed? | radio | Always | — |
| 9 | V1_Q009 | Have you been diagnosed with diabetes? | radio | Always | — |
| 10 | V1_Q010 | Have you been diagnosed with high blood pressure (hypertension)? | radio | Always | — |
| 11 | V1_Q011 | Have you had a menstrual period? | radio | V1_Q002 = Yes | — |
| 12 | V1_Q012 | At what age did you get your first menstrual period? | number | Under V1_Q011 | Number within 8–100; 8–20 and below current age |
| 13 | V1_Q013 | Are your menstrual periods occurring at regular intervals? | radio | Under V1_Q011 | — |
| 14 | V1_Q016 | What is your Marital Status? | radio | Always | — |
| 15 | V1_Q017 | Have you given birth to one or more children? | radio | V1_Q002 = Yes | Parity: 'No' ⇒ no counts |
| 16 | V1_Q018 | Please enter the Number of children you have given birth to? | number | Under V1_Q017 | Number within 1–120; Parity: 0/blank if births = No |
| 17 | V1_Q019 | Please select your age at first child birth? | radio | Under V1_Q017 | — |
| 18 | V1_Q020 | What is the total duration of breast feeding? | radio | Under V1_Q017 | — |
| 19 | V1_Q021 | Have you smoked cigarettes, bidis, or used any other form of tobacco (e.g., chewing tobacc | radio | Always | — |
| 20 | V1_Q022 | Do you consume alcohol? | radio | Always | — |
| 21 | V1_Q023 | Have any relatives been diagnosed with any type of cancer? | radio | Always | — |
| 22 | V1_Q024 | Please enter the relation with relative? | radio | Under V1_Q023 | — |
| 23 | V1_Q025 | Please enter the age of diagnosis? | number | Under V1_Q023 | Number within 1–120 |
| 24 | V1_Q026 | Please specify which types of cancer? | checkbox | Under V1_Q023 | — |
| 25 | V1_Q027 | Is the person alive? | radio | V1_Q023 = No | — |
| 26 | V1_Q028 | Age of death | number | Under V1_Q023 | Number within 1–120 |
| 27 | V1_Q029 | Please select your ethnicity: | select | Always | — |
| 28 | V1_Q030 | Have you ever undergone a Breast Examination (BE)? | radio | V1_Q002 = Yes | — |
| 29 | V1_Q031 | When was the last BE performed? | radio | Under V1_Q030 | — |
| 30 | V1_Q032 | What was the result of BE? | radio | Under V1_Q030 | — |
| 31 | V1_Q033 | After the BE, were you advised for further investigation or follow-up? | radio | V1_Q030 = Yes | — |
| 32 | V1_Q034 | Please specify what was recommended next: | checkbox | Under V1_Q033 | — |
| 33 | V1_Q035 | During BE, was any lump or mass detected in your breast? | radio | V1_Q002 = Yes | — |
| 34 | V1_Q036 | If Yes, specify location: | radio | Under V1_Q035 | — |
| 35 | V1_Q037 | Size (approximate if known): | radio | Under V1_Q035 | — |
| 36 | V1_Q038 | Consistency: | radio | Under V1_Q035 | — |
| 37 | V1_Q039 | Did you experience breast pain or tenderness during examination? | radio | Always | — |
| 38 | V1_Q040 | If Yes, was it localized (one spot) or generalized (spread across a wider area)? | radio | Under V1_Q039 | — |
| 39 | V1_Q041 | Have you undergone a mammogram? | radio | Always | — |
| 40 | V1_Q042 | If you are familiar with the breast density from the mammogram, please provide it here: | radio | Under V1_Q041 | — |
| 41 | V1_Q043 | Have you had a breast biopsy? | radio | Always | — |
| 42 | V1_Q044 | Result of Biopsy (BIRAD Assessment) | radio | Under V1_Q043 | — |
| 43 | V1_Q045 | Have you ever been diagnosed with any type of cancer? | radio | Always | — |
| 44 | V1_Q046 | Please specify which types of cancer? | checkbox-plus-text | Under V1_Q045 | — |

## 8. Technical reference

**Table** `bcd_questionnaire.session_qc_table` (migration `database/migrations/20261219_add_session_qc_table.sql`)

| Column | Meaning |
|---|---|
| `session_id` (PK) | Links to `session_table.session_id` |
| `questionnaire_version` | 1 or 2 |
| `qc_score` / `qc_status` | 0–100 and `Passed` / `Review` |
| `passed_checks` / `total_checks` | Applicable checks passed / counted |
| `checks_json` | Per-check `{key, label, result: passed / failed / na, reasons[]}` |
| `created_at` | When the score was written |

**API**
* `GET /api/v1/doctor/sessions` → each item gains `data_qc_score` (int|null) and `data_qc_status` (`Passed`|`Review`|null) — **only** for Test / Tanuh Foundation users.
* `GET /api/v1/doctor/sessions/{id}/qc` → `{score, status, passed_checks, total_checks, checks[]}`; 403 for other hospitals, 404 if the session has no QC row.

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
