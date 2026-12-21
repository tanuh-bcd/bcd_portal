"""Automatic data-quality (QC) scoring for a submitted questionnaire session.

Supports questionnaire versions 1 and 2 (QC_VERSIONS); per-version question keys live in PROFILES.

Each check is True (passed), False (failed) or None (not applicable for this
submission). Score = passed / (passed + failed) * 100. A session is "Passed"
only when every applicable check passes (100%).

Generic checks are driven by the questionnaire definition (required, type,
min/max, options, conditional parent/trigger); a few cross-answer plausibility
rules use v2 question keys.
"""
import re
import datetime
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

QC_VERSIONS = (1, 2)

CHECK_LABELS = {
    "required_complete": "All required questions answered",
    "valid_options": "Selected answers match the allowed options",
    "numeric_valid": "Numeric answers are numbers within allowed range",
    "known_questions": "All submitted questions exist in the questionnaire",
    "text_quality": "Free-text answers are meaningful (no junk/placeholder)",
    "age_plausible": "Age is plausible (18-100)",
    "bmi_plausible": "Height and weight give a plausible BMI (12-60)",
    "menarche_plausible": "Age at first period is plausible and below current age",
    "parity_consistent": "Pregnancy / birth counts are consistent",
    "completion_time": "Completion time is not implausibly fast",
    "subject_id_valid": "Subject ID present, meaningful and not duplicated",
    "institute_valid": "Institution name matches a registered hospital",
    "unknown_share": "Not too many \"I don't know\" / \"prefer not to say\" answers",
    "ai_inputs_usable": "Risk-model inputs are answered (not blank / \"I don't know\")",
    "ages_consistent": "Ages given are consistent with each other and with current age",
}

AGE_KEY = "V2_Q03"
HEIGHT_KEY = "V2_Q04"
WEIGHT_KEY = "V2_Q05"
MENARCHE_KEY = "V2_Q11A"
BIRTH_KEY = "V2_Q13"
PREGNANCY_TOTAL_KEY = "V2_Q13A"
FULLTERM_KEY = "V2_Q13B"
MISCARRIAGE_KEY = "V2_Q13C"
TERMINATION_KEY = "V2_Q13D"
SUBJECT_ID_KEY = "V2_Q01"
INSTITUTE_KEY = "V2_Q02"

# Mirrors FRONTEND_REQUIRED_KEYS in PublicQuestionnairePage.js: mandatory on the
# form regardless of the DB is_required flag (only when visible).
FRONTEND_REQUIRED_KEYS = {
    "V2_Q11", "V2_Q11A", "V2_Q11_CYCLES", "V2_Q11B", "V2_Q17",
    "V2_Q19", "V2_Q22", "V2_Q23", "V2_Q24", "V2_Q25",
}

# The form's required rules and numeric inputs changed on 2026-12-17. Sessions
# started before FORM_RULES_CUTOFF skip the required-answers check (requiredness
# at that time is unknowable) and may carry option-range answers for the two
# questions below.
FORM_RULES_CUTOFF = datetime.datetime(2026, 12, 18)
LEGACY_RANGE_ANSWERS = {
    "less than 25", "25 to 29", "after 30",
    "less than 24 months", "greater than 24 months",
}

# Accepted wherever a question offers "unknown / not applicable" style answers.
_SENTINELS = {"i don't know", "i do not know", "dont know", "don't know", "unknown",
              "not applicable", "n/a", "prefer not to say", "not sure"}

# Question keys used by the cross-answer rules, per questionnaire version.
PROFILES = {
    2: dict(age=AGE_KEY, height=HEIGHT_KEY, weight=WEIGHT_KEY, menarche=MENARCHE_KEY,
            birth=BIRTH_KEY, child_count=None, pregnancies=PREGNANCY_TOTAL_KEY,
            fullterm=FULLTERM_KEY, miscarriage=MISCARRIAGE_KEY, termination=TERMINATION_KEY,
            subject=SUBJECT_ID_KEY, institute=INSTITUTE_KEY),
    1: dict(age="V1_Q003", height="V1_Q004", weight="V1_Q005", menarche="V1_Q012",
            birth="V1_Q017", child_count="V1_Q018", pregnancies=None,
            fullterm=None, miscarriage=None, termination=None,
            subject="V1_Q001", institute="V1_HOSPITAL"),
}

# --- v1 key resolution -------------------------------------------------------
# v1 sessions were stored before question keys existed: ~90% of rows have only the
# question text, and some use the old Q1..Q47 keys. These maps resolve them to V1 keys.
LEGACY_KEY_TO_V1 = {
    "Q1": "V1_Q003", "Q2": "V1_Q004", "Q3": "V1_Q005", "Q9": "V1_Q011", "Q10": "V1_Q012",
    "Q14": "V1_Q017", "Q15": "V1_Q018", "Q44": "V1_Q001", "Q45": "V1_HOSPITAL", "Q47": "V1_Q002",
}
V1_TEXT_ALIASES = {
    "enter your patient id(if any, else leave):": "V1_Q001",
    "enter your subject id:": "V1_Q001",
    "institute name": "V1_HOSPITAL",
    "institute name:": "V1_HOSPITAL",
    "enter the hospital id(if any, else leave):": "V1_HOSPITAL",
    "enter the institution name (if any, else leave)": "V1_HOSPITAL",
    "weight_kg": "V1_Q005",
    "height_cm": "V1_Q004",
    "what was your age when you had your first menstrual period?": "V1_Q012",
    "what age were you when you had your first menstrual period? (please enter a number)": "V1_Q012",
}


def _norm_text(t: Any) -> str:
    return re.sub(r"\s+", " ", ("" if t is None else str(t)).strip().lower())


def build_v1_text_index(rows) -> Dict[str, str]:
    """normalised question text -> V1 key, from the v1 Question rows plus aliases."""
    idx = {_norm_text(r.question): r.question_key for r in rows if r.question_key}
    idx.update(V1_TEXT_ALIASES)
    return idx


def resolve_v1_answers(data_rows, text_index: Dict[str, str]) -> Dict[str, Any]:
    """data_rows: iterable of (question_key, question_text, answer) -> {V1 key: answer}.
    Rows that cannot be mapped are dropped rather than guessed."""
    out: Dict[str, Any] = {}
    for key, quest, ans in data_rows:
        resolved = None
        if key and str(key).startswith("V1_"):
            resolved = key
        elif key and key in LEGACY_KEY_TO_V1:
            resolved = LEGACY_KEY_TO_V1[key]
        else:
            resolved = text_index.get(_norm_text(quest)) or LEGACY_KEY_TO_V1.get(str(quest or "").strip())
        if resolved and resolved not in out:
            out[resolved] = ans
    return out


def normalize_live_answers(version: int, answers: Dict[str, Any]) -> Dict[str, Any]:
    """Live submissions already carry keys; map old Qn keys for v1."""
    if version != 1:
        return answers
    return {LEGACY_KEY_TO_V1.get(k, k): v for k, v in answers.items()}


# Answers that carry no information. "Not applicable" is excluded: it is a legitimate
# routing answer, not a non-answer.
UNKNOWN_ANSWERS = {"i don't know", "i do not know", "don't know", "dont know", "unknown",
                   "not sure", "prefer not to say", "i do not wish to answer"}
UNKNOWN_SHARE_LIMIT = 0.30      # flag when >= 30% of answered questions are non-answers...
UNKNOWN_MIN_COUNT = 5           # ...and there are at least this many of them

# Inputs of calculate_snehitha_risk (public.py) for v2. A missing/"I don't know" value
# is silently treated as 0 there, which distorts the risk score.
MODEL_INPUTS = [  # (key, label, kind, applies_when)
    ("V2_Q03", "Age", "number", None),
    ("V2_Q11A", "Age at first period", "number", None),
    ("V2_Q13", "Whether she has given birth", "text", None),
    ("V2_Q13_AGE_FIRST_BIRTH", "Age at first birth", "number", ("V2_Q13", "yes")),
    ("V2_Q13E", "Breastfeeding duration", "text", ("V2_Q13", "yes")),
    ("V2_Q17A", "Relationship of the relative with cancer", "text", ("V2_Q17", "yes")),
]
# "Age at <event>" answers that cannot exceed the person's current age.
EVENT_AGE_KEYS = {
    "V2_Q11A": "first period", "V2_Q11B": "menopause/surgery", "V2_Q21B": "thyroid diagnosis",
    "V2_Q21F": "thyroid treatment", "V2_Q25A": "PCOS diagnosis", "V2_Q13_AGE_FIRST_BIRTH": "first birth",
}
MAX_PLAUSIBLE_PREGNANCIES = 12

MIN_SECONDS_PER_ANSWER = 1.5
MIN_TOTAL_SECONDS = 20

# Junk free text. "No" / "NA" / "Nil" are valid in optional detail fields, so
# they are only treated as placeholders for the subject ID.
_JUNK_EXACT = {
    "xx", "xxx", "xxxx", "test", "testing", "asdf", "asd", "qwerty",
    "abc", "abcd", "123", "1234", "aaa", "aaaa", "...", "-", "--",
}
_ID_PLACEHOLDERS = _JUNK_EXACT | {
    "na", "n/a", "none", "nil", "null", "no", "ebxcxaja", "subject id", "id", "unknown", "0", "00", "000",
}


@dataclass
class QuestionDef:
    key: str
    response_type: str                 # text_field | option | numbers_only
    input_type: Optional[str] = None
    is_required: bool = False
    min_value: Optional[float] = None
    max_value: Optional[float] = None
    options: List[str] = field(default_factory=list)
    other_option_id: Optional[str] = None
    parent_key: Optional[str] = None
    trigger_answer: Optional[str] = None


@dataclass
class QCResult:
    score: int
    status: str                        # "Passed" | "Review"
    passed_checks: int
    total_checks: int
    checks: Dict[str, Optional[bool]]
    failed: List[str]
    details: Dict[str, List[str]]


def _norm(v: Any) -> str:
    if isinstance(v, (list, tuple)):
        return ", ".join(str(x).strip() for x in v if str(x).strip())
    return "" if v is None else str(v).strip()


def _split_values(v: Any) -> List[str]:
    if isinstance(v, (list, tuple)):
        return [str(x).strip() for x in v if str(x).strip()]
    s = _norm(v)
    return [s] if s else []


def _to_float(v: Any) -> Optional[float]:
    try:
        return float(_norm(v))
    except (TypeError, ValueError):
        return None


def _is_junk_text(s: str) -> bool:
    t = s.strip().lower()
    if not t:
        return False
    if t in _JUNK_EXACT:
        return True
    if len(t) >= 3 and len(set(t)) == 1:
        return True
    letters = re.sub(r"[^a-z]", "", t)
    return len(letters) >= 5 and not re.search(r"[aeiouy]", letters)


def _matches_all_options(value: Any, options: List[str], allow_other: bool) -> bool:
    """True when every selected value is an allowed option. Checkbox answers are
    stored joined with ', ' and some options contain commas, so segment the
    string against the option list instead of naively splitting."""
    allowed = {o.strip().lower() for o in options} | _SENTINELS

    def ok_token(t: str) -> bool:
        t = t.strip().lower()
        return t in allowed or (allow_other and (t == "other" or t.startswith("other:") or t.startswith("others")))

    parts = value if isinstance(value, (list, tuple)) else None
    if parts is not None:
        return all(ok_token(str(x)) for x in parts if str(x).strip())
    text_val = _norm(value)
    if ok_token(text_val):
        return True
    pieces = [p for p in text_val.split(", ")]
    # reachable[i]: pieces[:i] can be segmented into allowed options
    reachable = [True] + [False] * len(pieces)
    for i in range(len(pieces)):
        if not reachable[i]:
            continue
        for j in range(i + 1, len(pieces) + 1):
            if ok_token(", ".join(pieces[i:j])):
                reachable[j] = True
    return reachable[-1]


def _trigger_values(trigger: Optional[str]) -> set:
    return {t.strip().lower() for t in str(trigger or "").split("|") if t.strip()}


def _is_visible(d: QuestionDef, defs: Dict[str, QuestionDef], answers: Dict[str, Any], _depth=0) -> bool:
    """Same rules as the form: a question shows when its parent chain shows and,
    if it has a trigger, the parent's answer matches one of its `|`-separated
    values. Repeat (trimester) questions show only for a parent count > 0."""
    if not d.parent_key or _depth > 10:
        return True
    parent = defs.get(d.parent_key)
    if parent is None:
        return True
    if not _is_visible(parent, defs, answers, _depth + 1):
        return False
    given_raw = _norm(answers.get(d.parent_key))
    if (d.input_type or "") == "repeat_select":
        n = _to_float(given_raw)
        return bool(n and n > 0)
    wanted = _trigger_values(d.trigger_answer)
    if not wanted:
        return True
    given = {given_raw.lower()} | {v.lower() for v in _split_values(answers.get(d.parent_key))}
    return bool(wanted & given)


def evaluate_session(
    answers: Dict[str, Any],
    defs: Dict[str, QuestionDef],
    start_time: Optional[datetime.datetime] = None,
    end_time: Optional[datetime.datetime] = None,
    registered_hospitals: Optional[set] = None,
    duplicate_subject_id: bool = False,
    question_text: Optional[Dict[str, str]] = None,
    version: int = 2,
) -> QCResult:
    K = PROFILES[version]
    qt = question_text or {}

    def name(k: str) -> str:
        return qt.get(k) or k

    checks: Dict[str, Optional[bool]] = {}
    details: Dict[str, List[str]] = {k: [] for k in CHECK_LABELS}
    answered = {k: v for k, v in answers.items() if _norm(v) != ""}

    # 1. required + visible questions answered
    # Required-ness is a property of the form at submission time. The DB flags have
    # since changed, so sessions from before FORM_RULES_CUTOFF cannot be judged fairly.
    legacy_form = start_time is not None and start_time < FORM_RULES_CUTOFF
    if legacy_form or not defs or version == 1:
        checks["required_complete"] = None
    else:
        missing = [k for k, d in defs.items()
                   if (d.is_required or k in FRONTEND_REQUIRED_KEYS)
                   and _is_visible(d, defs, answers) and _norm(answers.get(k)) == ""]
        details["required_complete"] = [f"Not answered: {name(k)}" for k in missing]
        checks["required_complete"] = not missing

    # 2. option answers must be defined options
    opt_applicable = False
    for k, v in answered.items():
        d = defs.get(k)
        if not d or d.response_type != "option" or not d.options:
            continue
        opt_applicable = True
        if not _matches_all_options(v, d.options, allow_other=True):
            details["valid_options"].append(f"{name(k)}: '{_norm(v)}' is not an allowed option")
    # v1 answers span several form revisions (option wording changed, some answers were
    # stored in the respondent's language), so option validity is only judged for v2.
    if version == 1:
        details["valid_options"] = []
    checks["valid_options"] = (not details["valid_options"]) if (opt_applicable and version != 1) else None

    # 3. numeric answers parse and sit inside [min, max]
    num_applicable = False
    for k, v in answered.items():
        d = defs.get(k)
        if not d or d.response_type != "numbers_only":
            continue
        if _norm(v).lower() in _SENTINELS or _norm(v).lower() in LEGACY_RANGE_ANSWERS:
            continue
        if d.options and _matches_all_options(v, d.options, allow_other=False):
            continue   # sessions from earlier form versions answered with option ranges
        num_applicable = True
        n = _to_float(v)
        if n is None or (d.min_value is not None and n < d.min_value) or (d.max_value is not None and n > d.max_value):
            lo = "-" if d.min_value is None else f"{d.min_value:g}"
            hi = "-" if d.max_value is None else f"{d.max_value:g}"
            details["numeric_valid"].append(f"{name(k)}: '{_norm(v)}' (allowed {lo} to {hi})")
    checks["numeric_valid"] = (not details["numeric_valid"]) if num_applicable else None

    # (Hidden-question answers are not scored: the form itself submits answers for
    # questions it hides, so that signal reflects the form, not the respondent.)

    # 5. submitted keys exist in this version
    unknown = [k for k in answers if defs and k not in defs] if version != 1 else []
    details["known_questions"] = [f"Unknown question key: {k}" for k in unknown]
    checks["known_questions"] = (not unknown) if (defs and version != 1) else None

    # 6. junk free text (subject ID and institution have their own checks)
    text_keys = [k for k in answered if k in defs and defs[k].response_type == "text_field"
                 and k not in (K['subject'], K['institute'])]
    details["text_quality"] = [f"{name(k)}: '{_norm(answered[k])}' looks like a placeholder"
                               for k in text_keys if _is_junk_text(_norm(answered[k]))]
    checks["text_quality"] = (not details["text_quality"]) if text_keys else None

    # 7. age
    age = _to_float(answers.get(K['age']))
    checks["age_plausible"] = (18 <= age <= 100) if age is not None else None
    if checks["age_plausible"] is False:
        details["age_plausible"] = [f"Age entered: {age:g}"]

    # 8. BMI
    h, w = _to_float(answers.get(K['height'])), _to_float(answers.get(K['weight']))
    if h and w:
        bmi = w / ((h / 100) ** 2)
        checks["bmi_plausible"] = 12 <= bmi <= 60
        if not checks["bmi_plausible"]:
            details["bmi_plausible"] = [f"Height {h:g} cm, weight {w:g} kg gives BMI {bmi:.1f}"]
    else:
        checks["bmi_plausible"] = None

    # 9. menarche age
    men = _to_float(answers.get(K['menarche']))
    if men is not None:
        checks["menarche_plausible"] = 8 <= men <= 20 and (age is None or men < age)
        if not checks["menarche_plausible"]:
            details["menarche_plausible"] = [f"Age at first period: {men:g}" + (f", current age: {age:g}" if age is not None else "")]
    else:
        checks["menarche_plausible"] = None

    # 10. parity consistency
    gave_birth = _norm(answers.get(K['birth'])).lower()
    total = _to_float(answers.get(K['pregnancies'])) if K['pregnancies'] else None
    parts = [_to_float(answers.get(k)) if k else None
             for k in (K['fullterm'], K['miscarriage'], K['termination'])]
    children = _to_float(answers.get(K['child_count'])) if K['child_count'] else None
    if gave_birth == "no" and children not in (None, 0):
        details["parity_consistent"].append(f"No births reported but number of children is {children:g}")
    if gave_birth == "no" and total not in (None, 0):
        details["parity_consistent"].append(f"No births reported but total pregnancies is {total:g}")
    if total is not None and any(p is not None for p in parts) and sum(p or 0 for p in parts) > total:
        details["parity_consistent"].append(
            f"Full-term + miscarriages + terminations ({sum(p or 0 for p in parts):g}) exceed total pregnancies ({total:g})")
    if details["parity_consistent"]:
        checks["parity_consistent"] = False
    elif gave_birth or total is not None or children is not None:
        checks["parity_consistent"] = True
    else:
        checks["parity_consistent"] = None

    # 11. completion time
    if start_time and end_time and answered:
        secs = (end_time - start_time).total_seconds()
        floor = max(MIN_TOTAL_SECONDS, MIN_SECONDS_PER_ANSWER * len(answered))
        checks["completion_time"] = secs >= floor
        if not checks["completion_time"]:
            details["completion_time"] = [f"Completed in {secs:.0f}s for {len(answered)} answers (minimum {floor:.0f}s)"]
    else:
        checks["completion_time"] = None

    # 12. subject ID
    if K['subject'] in answers:
        sid = _norm(answers.get(K['subject']))
        reason = None
        if duplicate_subject_id:
            reason = f"Subject ID '{sid}' already used in this hospital"
        elif not sid or sid.lower() in _ID_PLACEHOLDERS or len(sid) < 3:
            reason = f"Subject ID '{sid}' is missing or a placeholder"
        checks["subject_id_valid"] = reason is None
        if reason:
            details["subject_id_valid"] = [reason]
    else:
        checks["subject_id_valid"] = None

    # 13. institution
    if registered_hospitals is not None and K['institute'] in answers:
        inst = _norm(answers.get(K['institute']))
        checks["institute_valid"] = inst in registered_hospitals
        if not checks["institute_valid"]:
            details["institute_valid"] = [f"Institution '{inst}' is not a registered hospital"]
    else:
        checks["institute_valid"] = None

    # 14. too many non-answers (v2 only)
    if version == 2 and defs:
        considered = {k: v for k, v in answered.items() if k in defs}
        non_answers = [k for k, v in considered.items() if _norm(v).lower() in UNKNOWN_ANSWERS]
        share = len(non_answers) / len(considered) if considered else 0
        checks["unknown_share"] = not (len(non_answers) >= UNKNOWN_MIN_COUNT and share >= UNKNOWN_SHARE_LIMIT)
        if not checks["unknown_share"]:
            details["unknown_share"] = [
                f"{len(non_answers)} of {len(considered)} answered questions ({share:.0%}) are "
                f"\"I don't know\" / \"prefer not to say\""]
    else:
        checks["unknown_share"] = None

    # 15. risk-model inputs usable (v2 only)
    if version == 2:
        for key, label, kind, when in MODEL_INPUTS:
            if when and _norm(answers.get(when[0])).lower() != when[1]:
                continue
            val = _norm(answers.get(key))
            if val == "":
                details["ai_inputs_usable"].append(f"{label}: not answered")
            elif val.lower() in UNKNOWN_ANSWERS or val.lower() == "not applicable":
                details["ai_inputs_usable"].append(f"{label}: '{val}' (cannot be used by the risk model)")
            elif kind == "number" and _to_float(val) is None and val.lower() not in LEGACY_RANGE_ANSWERS:
                details["ai_inputs_usable"].append(f"{label}: '{val}' is not a number")
        checks["ai_inputs_usable"] = not details["ai_inputs_usable"]
    else:
        checks["ai_inputs_usable"] = None

    # 16. ages consistent with each other and with current age (v2 only)
    if version == 2:
        ev = {k: _to_float(answers.get(k)) for k in EVENT_AGE_KEYS}
        for k, label in EVENT_AGE_KEYS.items():
            if age is not None and ev[k] is not None and ev[k] > age:
                details["ages_consistent"].append(f"Age at {label} ({ev[k]:g}) is above current age ({age:g})")
        fp, fb, mp = ev["V2_Q11A"], ev["V2_Q13_AGE_FIRST_BIRTH"], ev["V2_Q11B"]
        if fp is not None and fb is not None and fb < fp:
            details["ages_consistent"].append(f"First birth at {fb:g} is before first period at {fp:g}")
        if fp is not None and mp is not None and mp < fp:
            details["ages_consistent"].append(f"Menopause/surgery at {mp:g} is before first period at {fp:g}")
        preg = _to_float(answers.get(PREGNANCY_TOTAL_KEY))
        if preg is not None and preg > MAX_PLAUSIBLE_PREGNANCIES:
            details["ages_consistent"].append(f"{preg:g} pregnancies is implausibly high")
        has_any = age is not None and any(v is not None for v in ev.values()) or preg is not None
        checks["ages_consistent"] = (not details["ages_consistent"]) if has_any else None
    else:
        checks["ages_consistent"] = None

    applicable = [v for v in checks.values() if v is not None]
    passed = sum(1 for v in applicable if v)
    score = round(100 * passed / len(applicable)) if applicable else 100
    return QCResult(
        score=score,
        status="Passed" if score == 100 else "Review",
        passed_checks=passed,
        total_checks=len(applicable),
        checks=checks,
        failed=[k for k, v in checks.items() if v is False],
        details={k: v for k, v in details.items() if v},
    )


def checks_payload(result: QCResult) -> List[Dict[str, Any]]:
    """Per-check rows for storage and the details modal."""
    return [
        {
            "key": key,
            "label": label,
            "result": "na" if result.checks.get(key) is None else ("passed" if result.checks[key] else "failed"),
            "reasons": result.details.get(key, []),
        }
        for key, label in CHECK_LABELS.items()
    ]


def question_defs_from_rows(rows) -> Dict[str, QuestionDef]:
    """Build QuestionDefs from Question ORM rows (options relationship loaded lazily)."""
    by_id = {r.id: r for r in rows}
    defs: Dict[str, QuestionDef] = {}
    for r in rows:
        if not r.question_key:
            continue
        parent = by_id.get(r.parent_question_id) if r.parent_question_id else None
        defs[r.question_key] = QuestionDef(
            key=r.question_key,
            response_type=r.response_type,
            input_type=r.input_type,
            is_required=bool(r.is_required),
            min_value=r.min_value,
            max_value=r.max_value,
            options=[o.option_value for o in (r.options or [])],
            other_option_id=r.other_option_id,
            parent_key=parent.question_key if parent else None,
            trigger_answer=r.trigger_answer,
        )
    return defs
