"""Automatic QC scoring for a saved clinical (doctor) assessment.

Same scoring rules as data_qc.py: every check is True (passed), False (failed)
or None (not applicable / could not be verified). Score = passed / (passed +
failed) * 100 and a session is "Passed" only when every applicable check passes.

This module is pure: it never touches the database or storage. The runner
(services/assessment_qc_runner.py) gathers the inputs, including facts read from
the uploaded DICOM files and the uploaded report (services/assessment_qc_files.py).

Clinical thresholds (finding rules, risk-class tolerance) are constants below so
they can be reviewed and tuned in one place.
"""
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .data_qc import QCResult

CHECK_LABELS = {
    "birads_complete": "BIRADS and density entered for both breasts",
    "birads4_subcategory": "BIRADS 4 has a sub-category (4A / 4B / 4C)",
    "birads_findings_consistent": "BIRADS is consistent with the findings entered",
    "views_uploaded": "All four mammography views uploaded (CC and MLO, left and right)",
    "report_uploaded": "Mammography report uploaded",
    "dicom_valid": "View files are valid, non-empty DICOM (.dcm) files",
    "dicom_view_match": "Each DICOM file matches the side and view it was uploaded as",
    "dicom_no_duplicates": "The same image is not uploaded in more than one view",
    "dicom_same_study": "All views belong to the same patient / study",
    "report_birads_match": "BIRADS entered matches the uploaded mammography report",
    "report_density_match": "Density entered matches the uploaded mammography report",
    "risk_birads_consistent": "Risk class is consistent with the BIRADS entered",
    "risk_snehitha_consistent": "Risk class is consistent with the questionnaire risk (Snehitha)",
}

# --- tunable clinical rules --------------------------------------------------
VIEW_SLOTS = {
    "mammo_cc_left": ("L", "CC", "CC Left"),
    "mammo_cc_right": ("R", "CC", "CC Right"),
    "mammo_mlo_left": ("L", "MLO", "MLO Left"),
    "mammo_mlo_right": ("R", "MLO", "MLO Right"),
}
REPORT_SLOT = "mammo_reading"

RISK_RANK = {"baseline risk": 0, "evident risk": 1, "significant risk": 2, "high risk": 3}
# Lowest-effort expected risk rank for the highest BIRADS entered (BIRADS 0 = incomplete: not checked).
BIRADS_EXPECTED_RISK_RANK = {1: 0, 2: 0, 3: 1, 4: 2, 5: 3, 6: 3}
RISK_BIRADS_MAX_GAP = 1        # flagged when the risk class is 2 or more levels away
RISK_SNEHITHA_MAX_GAP = 2      # flagged when 3 levels apart (e.g. Baseline vs High)

# "Positive" findings. BIRADS 1 (negative) must have none; BIRADS 1-2 must not have the severe ones.
POSITIVE_FINDINGS = ("masses", "calcification", "skin_thickening", "nipple_retraction",
                     "architectural_distortion", "focal_asymmetry", "asymmetry", "lymph_nodes")


@dataclass
class FileFacts:
    """What was read from one uploaded view file. Unknown values are None."""
    file_name: str = ""
    size: Optional[int] = None
    readable: Optional[bool] = None        # parsed as DICOM
    laterality: Optional[str] = None       # "L" | "R"
    view: Optional[str] = None             # "CC" | "MLO"
    sop_uid: Optional[str] = None
    patient_id: Optional[str] = None
    study_uid: Optional[str] = None
    md5: Optional[str] = None


@dataclass
class ReportFacts:
    """What was found in the uploaded report text."""
    readable: bool = False
    birads: Dict[str, "ReportBirads"] = field(default_factory=dict)   # "right" | "left" | "overall"
    densities: List[str] = field(default_factory=list)


@dataclass
class ReportBirads:
    number: int
    sub: str = ""


@dataclass
class AssessmentInput:
    right: Dict[str, Any]
    left: Dict[str, Any]
    doctor_risk_class: Optional[str] = None
    snehitha_category: Optional[str] = None
    attachments: Dict[str, str] = field(default_factory=dict)          # file_type -> file_name
    file_facts: Optional[Dict[str, FileFacts]] = None                   # None = files not inspected
    report: Optional[ReportFacts] = None                                # None = report not inspected


# --- helpers -----------------------------------------------------------------
def _birads_num(v: Any) -> Optional[int]:
    try:
        n = int(str(v).strip())
    except (TypeError, ValueError):
        return None
    return n if 0 <= n <= 6 else None


def _sub(v: Any) -> str:
    m = re.search(r"[ABC]", str(v or "").upper())
    return m.group(0) if m else ""


def _risk_rank(v: Optional[str]) -> Optional[int]:
    return RISK_RANK.get(str(v or "").strip().lower())


def _sides(inp: AssessmentInput):
    return (("Right", inp.right or {}), ("Left", inp.left or {}))


# --- Tier 1: entered data ----------------------------------------------------
def _check_complete(inp, details):
    bad = []
    for label, b in _sides(inp):
        if _birads_num(b.get("birads")) is None:
            bad.append(f"{label} breast BIRADS is missing")
        if str(b.get("density") or "").strip().upper() not in ("A", "B", "C", "D"):
            bad.append(f"{label} breast density is missing")
    details["birads_complete"] = bad
    return not bad


def _check_birads4_sub(inp, details):
    fours = [(label, b) for label, b in _sides(inp) if _birads_num(b.get("birads")) == 4]
    if not fours:
        return None
    bad = [f"{label} breast is BIRADS 4 but has no sub-category" for label, b in fours if not _sub(b.get("birads_4_sub"))]
    details["birads4_subcategory"] = bad
    return not bad


def _findings(b: Dict[str, Any]) -> List[str]:
    return [f for f in POSITIVE_FINDINGS if b.get(f)]


def _check_findings(inp, details):
    entered = [(label, b, _birads_num(b.get("birads"))) for label, b in _sides(inp)]
    entered = [(label, b, n) for label, b, n in entered if n is not None and n != 0]
    if not entered:
        return None
    bad = []
    for label, b, n in entered:
        found = _findings(b)
        suspicious_calc = b.get("calcification") and str(b.get("calcification_type") or "").lower() == "suspicious"
        malignant_node = b.get("lymph_nodes") and str(b.get("lymph_nodes_type") or "").lower() == "malignant"
        if n == 1 and found:
            bad.append(f"{label} breast is BIRADS 1 (negative) but findings are entered: {', '.join(found)}")
        elif n <= 2:
            if suspicious_calc:
                bad.append(f"{label} breast is BIRADS {n} but calcification is marked suspicious")
            if malignant_node:
                bad.append(f"{label} breast is BIRADS {n} but lymph nodes are marked malignant")
            if b.get("architectural_distortion"):
                bad.append(f"{label} breast is BIRADS {n} but architectural distortion is marked")
        elif n >= 4 and not found and not str(b.get("comments") or "").strip():
            bad.append(f"{label} breast is BIRADS {n} but no supporting finding or comment is entered")
    details["birads_findings_consistent"] = bad
    return not bad


# --- uploads -----------------------------------------------------------------
def _check_views_uploaded(inp, details):
    missing = [lbl for slot, (_, _, lbl) in VIEW_SLOTS.items() if slot not in inp.attachments]
    details["views_uploaded"] = [f"Missing: {', '.join(missing)}"] if missing else []
    return not missing


def _check_report_uploaded(inp, details):
    return REPORT_SLOT in inp.attachments


def _check_dicom_valid(inp, details):
    uploaded = {s: inp.attachments[s] for s in VIEW_SLOTS if s in inp.attachments}
    if not uploaded:
        return None
    bad = []
    for slot, name in uploaded.items():
        label = VIEW_SLOTS[slot][2]
        if not str(name or "").lower().endswith(".dcm"):
            bad.append(f"{label}: '{name}' does not have a .dcm extension")
        facts = (inp.file_facts or {}).get(slot)
        if facts is not None:
            if facts.size == 0:
                bad.append(f"{label}: file is empty")
            elif facts.readable is False:
                bad.append(f"{label}: file could not be read as DICOM")
    details["dicom_valid"] = bad
    return not bad


def _inspected(inp):
    return {s: f for s, f in (inp.file_facts or {}).items() if s in VIEW_SLOTS and f is not None and f.readable}


def _check_dicom_view_match(inp, details):
    facts = _inspected(inp)
    bad, checked = [], 0
    for slot, f in facts.items():
        side, view, label = VIEW_SLOTS[slot]
        if f.laterality is None and f.view is None:
            continue
        checked += 1
        if f.laterality and f.laterality != side:
            bad.append(f"{label}: file says {'left' if f.laterality == 'L' else 'right'} breast")
        if f.view and f.view != view:
            bad.append(f"{label}: file says {f.view} view")
    if not checked:
        return None
    details["dicom_view_match"] = bad
    return not bad


def _check_no_duplicates(inp, details):
    facts = _inspected(inp)
    if len(facts) < 2:
        return None
    seen: Dict[str, str] = {}
    bad = []
    for slot, f in facts.items():
        key = f.sop_uid or f.md5
        if not key:
            continue
        if key in seen:
            bad.append(f"{VIEW_SLOTS[slot][2]} and {seen[key]} are the same image")
        else:
            seen[key] = VIEW_SLOTS[slot][2]
    details["dicom_no_duplicates"] = bad
    return not bad


def _check_same_study(inp, details):
    """All views must carry the same patient ID (a different study UID for the same patient is tolerated)."""
    facts = _inspected(inp)
    ids = {f.patient_id for f in facts.values() if f.patient_id}
    if len(facts) < 2 or not ids:
        return None
    ok = len(ids) == 1
    details["dicom_same_study"] = [] if ok else ["Views carry different patient IDs"]
    return ok


# --- report matching ---------------------------------------------------------
_BIRADS_RE = re.compile(
    r"BI[\s\-]?RADS?[\s:\-#]*(?:CATEGORY|CAT\.?|SCORE|ASSESSMENT)?[\s:\-#]*([0-6])\s*([ABC])?(?![0-9A-Za-z])",
    re.IGNORECASE,
)
_SIDE_RE = re.compile(r"\b(right|left|rt|lt|bilateral|both)\b", re.IGNORECASE)
_DENSITY_RE = re.compile(r"(?i:acr|density|composition)[^.\n]{0,40}?\b([A-D])\b(?![a-z])")
_DENSITY_WORDS = (
    (re.compile(r"almost entirely fatty|entirely fatty", re.I), "A"),
    (re.compile(r"scattered (?:areas of )?fibroglandular", re.I), "B"),
    (re.compile(r"heterogeneously dense", re.I), "C"),
    (re.compile(r"extremely dense", re.I), "D"),
)


def parse_report_text(text: Optional[str]) -> ReportFacts:
    """Extract BIRADS (per side when stated) and density letters from report text."""
    if not text or len(text.strip()) < 15:
        return ReportFacts(readable=False)
    t = re.sub(r"[ \t]+", " ", text)
    facts = ReportFacts(readable=True)

    def put(side, number, sub):
        cur = facts.birads.get(side)
        if cur is None or (number, sub) > (cur.number, cur.sub):
            facts.birads[side] = ReportBirads(number, sub)

    for m in _BIRADS_RE.finditer(t):
        number, sub = int(m.group(1)), (m.group(2) or "").upper()
        before = t[max(0, m.start() - 70):m.start()]
        sides = list(_SIDE_RE.finditer(before))
        word = sides[-1].group(1).lower() if sides else None
        if word is None:
            after = _SIDE_RE.search(t[m.end():m.end() + 25])
            word = after.group(1).lower() if after else None
        if word in ("right", "rt"):
            put("right", number, sub)
        elif word in ("left", "lt"):
            put("left", number, sub)
        elif word in ("bilateral", "both"):
            put("right", number, sub)
            put("left", number, sub)
        put("overall", number, sub)

    dens = [m.group(1) for m in _DENSITY_RE.finditer(t)]
    dens += [letter for rx, letter in _DENSITY_WORDS if rx.search(t)]
    facts.densities = sorted(set(dens))
    return facts


def _check_report_birads(inp, details):
    r = inp.report
    if r is None or not r.readable or not r.birads:
        return None
    bad, compared = [], 0
    entered = {"right": _birads_num((inp.right or {}).get("birads")), "left": _birads_num((inp.left or {}).get("birads"))}
    subs = {"right": _sub((inp.right or {}).get("birads_4_sub")), "left": _sub((inp.left or {}).get("birads_4_sub"))}
    per_side = [s for s in ("right", "left") if s in r.birads and entered[s] is not None]
    if per_side:
        for s in per_side:
            compared += 1
            rb = r.birads[s]
            if rb.number != entered[s]:
                bad.append(f"{s.title()} breast: entered BIRADS {entered[s]}, mammography report says BIRADS {rb.number}{rb.sub}")
            elif rb.number == 4 and rb.sub and subs[s] and rb.sub != subs[s]:
                bad.append(f"{s.title()} breast: entered BIRADS 4{subs[s]}, mammography report says 4{rb.sub}")
    else:
        nums = [n for n in entered.values() if n is not None]
        if not nums:
            return None
        compared += 1
        top = max(nums)
        if r.birads["overall"].number != top:
            bad.append(f"Highest BIRADS entered is {top}, mammography report says BIRADS {r.birads['overall'].number}{r.birads['overall'].sub}")
    if not compared:
        return None
    details["report_birads_match"] = bad
    return not bad


def _check_report_density(inp, details):
    r = inp.report
    if r is None or not r.readable or not r.densities:
        return None
    entered = {str((b or {}).get("density") or "").strip().upper() for b in (inp.right, inp.left)} - {""}
    if not entered:
        return None
    ok = any(d in entered for d in r.densities)
    details["report_density_match"] = [] if ok else [
        f"Density entered is {'/'.join(sorted(entered))}, mammography report says {'/'.join(r.densities)}"]
    return ok


# --- risk --------------------------------------------------------------------
def _check_risk_birads(inp, details):
    rank = _risk_rank(inp.doctor_risk_class)
    nums = [n for n in (_birads_num((inp.right or {}).get("birads")), _birads_num((inp.left or {}).get("birads"))) if n]
    if rank is None or not nums:
        return None
    top = max(nums)
    expected = BIRADS_EXPECTED_RISK_RANK[top]
    ok = abs(rank - expected) <= RISK_BIRADS_MAX_GAP
    details["risk_birads_consistent"] = [] if ok else [
        f"Risk class '{inp.doctor_risk_class}' does not fit BIRADS {top} (expected around '{_rank_name(expected)}')"]
    return ok


def _check_risk_snehitha(inp, details):
    rank, sn = _risk_rank(inp.doctor_risk_class), _risk_rank(inp.snehitha_category)
    if rank is None or sn is None:
        return None
    ok = abs(rank - sn) <= RISK_SNEHITHA_MAX_GAP
    details["risk_snehitha_consistent"] = [] if ok else [
        f"Doctor risk class '{inp.doctor_risk_class}' is far from the questionnaire risk '{inp.snehitha_category}'"]
    return ok


def _rank_name(rank: int) -> str:
    return next((k.title() for k, v in RISK_RANK.items() if v == rank), str(rank))


# --- entry point --------------------------------------------------------------
def evaluate_assessment(inp: AssessmentInput) -> QCResult:
    details: Dict[str, List[str]] = {}
    checks: Dict[str, Optional[bool]] = {
        "birads_complete": _check_complete(inp, details),
        "birads4_subcategory": _check_birads4_sub(inp, details),
        "birads_findings_consistent": _check_findings(inp, details),
        "views_uploaded": _check_views_uploaded(inp, details),
        "report_uploaded": _check_report_uploaded(inp, details),
        "dicom_valid": _check_dicom_valid(inp, details),
        "dicom_view_match": _check_dicom_view_match(inp, details),
        "dicom_no_duplicates": _check_no_duplicates(inp, details),
        "dicom_same_study": _check_same_study(inp, details),
        "report_birads_match": _check_report_birads(inp, details),
        "report_density_match": _check_report_density(inp, details),
        "risk_birads_consistent": _check_risk_birads(inp, details),
        "risk_snehitha_consistent": _check_risk_snehitha(inp, details),
    }
    if checks["report_uploaded"] is False:
        details["report_uploaded"] = ["No mammography report uploaded"]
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
